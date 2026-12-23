"""External HTTP services. Secrets and provider credentials never reach the browser.

Robustness policy for every outbound call (LLM, Gnani REST):
- Timeouts: HTTP_TIMEOUT_SECONDS (default 30) overall, HTTP_CONNECT_TIMEOUT_SECONDS (default 5) to connect.
- Retries: up to HTTP_RETRIES (default 2) extra attempts, exponential backoff with jitter, for failures
  where a retry can help and cannot double-charge: connection errors (the request never arrived) and
  429/502/503/504 responses. A *read* timeout is not retried: the caller has already waited the full
  budget, and a second wait on a live phone call is worse than an honest error.
"""
import asyncio
import json
import logging
import os
import random
import time

import httpx
from fastapi import HTTPException

from .config import llm_settings

log = logging.getLogger("awaazdesk.providers")
RETRYABLE_STATUS = {429, 502, 503, 504}
MAX_RETRY_AFTER_SECONDS = 5.0

_client: httpx.AsyncClient | None = None


def _env_float(name, default):
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)


def client():
    """One pooled client: reusing TLS connections saves a handshake on every turn."""
    global _client
    if _client is None or _client.is_closed:
        timeout = httpx.Timeout(_env_float("HTTP_TIMEOUT_SECONDS", 30), connect=_env_float("HTTP_CONNECT_TIMEOUT_SECONDS", 5))
        _client = httpx.AsyncClient(timeout=timeout,
                                    limits=httpx.Limits(max_keepalive_connections=10, keepalive_expiry=120))
    return _client


def backoff_delay(attempt, retry_after=None):
    """Seconds to wait before retry number `attempt` (1-based): base * 2^(n-1) with full jitter."""
    if retry_after is not None:
        try:
            return min(float(retry_after), MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass
    base = _env_float("HTTP_RETRY_BACKOFF_SECONDS", 0.4)
    return random.uniform(0, base * 2 ** (attempt - 1))


async def close_client():
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def send_with_retries(url, service, **kwargs):
    """POST with bounded retries. Returns the final response (which may still be an error status)."""
    retries = max(0, int(_env_float("HTTP_RETRIES", 2)))
    started = time.perf_counter()
    for attempt in range(retries + 1):
        try:
            response = await client().post(url, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            if attempt == retries:
                log.warning("provider_unreachable", extra={"service": service, "attempts": attempt + 1, "error": type(exc).__name__})
                if isinstance(exc, httpx.TimeoutException):
                    raise HTTPException(504, f"{service} timed out. Your saved work is safe; retry the request.") from exc
                raise HTTPException(502, f"Could not reach {service}. Check the server's network connection.") from exc
            reason, retry_after = type(exc).__name__, None
        except httpx.TimeoutException as exc:
            log.warning("provider_timeout", extra={"service": service, "attempts": attempt + 1,
                                                    "elapsed_ms": round((time.perf_counter() - started) * 1000)})
            raise HTTPException(504, f"{service} timed out. Your saved work is safe; retry the request.") from exc
        except httpx.RequestError as exc:
            log.warning("provider_request_error", extra={"service": service, "error": type(exc).__name__})
            raise HTTPException(502, f"Could not reach {service}. Check the server's network connection.") from exc
        else:
            if response.status_code not in RETRYABLE_STATUS or attempt == retries:
                log.debug("provider_response", extra={"service": service, "status": response.status_code, "attempts": attempt + 1,
                                                       "elapsed_ms": round((time.perf_counter() - started) * 1000)})
                return response
            reason, retry_after = f"status {response.status_code}", response.headers.get("retry-after")
        delay = backoff_delay(attempt + 1, retry_after)
        log.info("provider_retry", extra={"service": service, "attempt": attempt + 1, "reason": reason, "delay_ms": round(delay * 1000)})
        await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def request(url, service="The AI model provider", **kwargs):
    response = await send_with_retries(url, service, **kwargs)
    if not response.is_success:
        # Do not return provider debug dumps or configuration to the browser.
        reasons = {401: "rejected the API key", 402: "reports that credits are exhausted",
                   403: "says the API key cannot use this service", 429: "is busy or rate limited; retry shortly"}
        reason = reasons.get(response.status_code, "rejected the request")
        log.warning("provider_error", extra={"service": service, "status": response.status_code})
        raise HTTPException(502, f"{service} {reason} (upstream {response.status_code}).")
    return response


async def reason(system, payload):
    settings = llm_settings()
    if not all(settings[k] for k in ("base_url", "key", "model")):
        raise HTTPException(503, "Reasoning provider is not configured.")
    url = settings["base_url"].rstrip("/") + "/chat/completions"
    body = {"model": settings["model"], "temperature": 0, "max_tokens": 4096,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
            "response_format": {"type": "json_object"}}
    headers = {"Authorization": "Bearer " + settings["key"]}
    if settings["provider"] == "openrouter":
        headers["X-Title"] = "AwaazDesk"
        body["provider"] = {"require_parameters": True, "data_collection": "deny"}
        if settings["model"] == "google/gemini-2.5-flash":
            body["reasoning"] = {"enabled": False}
    response = await request(url, service="The AI model provider", headers=headers, json=body)
    try:
        choice = response.json()["choices"][0]
        if choice.get("finish_reason") != "stop":
            raise ValueError("Incomplete model response")
        result = json.loads(choice["message"]["content"])
        if not isinstance(result, dict):
            raise ValueError("Expected a JSON object")
        return result
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise HTTPException(502, "Reasoning provider returned invalid JSON. No changes were saved.") from exc
