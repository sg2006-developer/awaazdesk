"""Timeouts, retries, structured logs, request IDs and readiness."""
import asyncio
import functools
import json
import logging

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import engine, logs, providers
from app.live import LiveCall
from app.main import create_app
from app.store import Store


class ScriptedPost:
    """Replaces the pooled client's post(): each call pops the next response or exception."""

    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), 0

    async def __call__(self, url, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def run(url="https://x.invalid"):
    return asyncio.run(providers.request(url, service="Gnani speech synthesis"))


def test_retries_transient_status_then_succeeds(monkeypatch):
    post = ScriptedPost(httpx.Response(503), httpx.Response(429), httpx.Response(200, content=b"ok"))
    monkeypatch.setattr(providers.client(), "post", post)
    assert run().content == b"ok"
    assert post.calls == 3


def test_retries_connection_errors(monkeypatch):
    post = ScriptedPost(httpx.ConnectError("refused"), httpx.Response(200, content=b"ok"))
    monkeypatch.setattr(providers.client(), "post", post)
    assert run().content == b"ok" and post.calls == 2


def test_gives_up_after_configured_retries(monkeypatch):
    monkeypatch.setenv("HTTP_RETRIES", "1")
    post = ScriptedPost(httpx.Response(502), httpx.Response(502), httpx.Response(200))
    monkeypatch.setattr(providers.client(), "post", post)
    with pytest.raises(HTTPException) as error:
        run()
    assert post.calls == 2 and error.value.status_code == 502 and "upstream 502" in error.value.detail


def test_read_timeout_is_not_retried(monkeypatch):
    post = ScriptedPost(httpx.ReadTimeout("slow"), httpx.Response(200))
    monkeypatch.setattr(providers.client(), "post", post)
    with pytest.raises(HTTPException) as error:
        run()
    assert post.calls == 1 and error.value.status_code == 504


def test_client_errors_are_not_retried(monkeypatch):
    post = ScriptedPost(httpx.Response(401), httpx.Response(200))
    monkeypatch.setattr(providers.client(), "post", post)
    with pytest.raises(HTTPException) as error:
        run()
    assert post.calls == 1 and "rejected the API key" in error.value.detail


def test_backoff_honours_retry_after_with_a_cap():
    assert providers.backoff_delay(1, "2") == 2.0
    assert providers.backoff_delay(1, "120") == providers.MAX_RETRY_AFTER_SECONDS
    assert 0 <= providers.backoff_delay(3) <= 0.0 + 1e-9   # Backoff disabled in tests (conftest).


def test_timeouts_come_from_env(monkeypatch):
    asyncio.run(providers.close_client())
    monkeypatch.setenv("HTTP_TIMEOUT_SECONDS", "7")
    monkeypatch.setenv("HTTP_CONNECT_TIMEOUT_SECONDS", "2")
    timeout = providers.client().timeout
    assert timeout.read == 7 and timeout.connect == 2
    asyncio.run(providers.close_client())


# ------------------------------------------------------------- structured logs

def test_json_formatter_includes_context_and_extras():
    record = logging.LogRecord("awaazdesk.engine", logging.INFO, __file__, 1, "turn_completed", None, None)
    record.llm_ms, record.category = 1712, "Technician delay"
    rid, cid = logs.request_id.set("req-1"), logs.call_id.set("call-1")
    try:
        entry = json.loads(logs.JsonFormatter().format(record))
    finally:
        logs.request_id.reset(rid)
        logs.call_id.reset(cid)
    assert entry["event"] == "turn_completed" and entry["level"] == "INFO"
    assert entry["request_id"] == "req-1" and entry["call_id"] == "call-1"
    assert entry["llm_ms"] == 1712 and entry["category"] == "Technician delay"


def test_text_formatter_is_readable():
    record = logging.LogRecord("awaazdesk.http", logging.WARNING, __file__, 1, "request", None, None)
    record.status = 502
    line = logs.TextFormatter().format(record)
    assert "WARNING" in line and "awaazdesk.http: request" in line and "status=502" in line


def test_turn_logs_shape_not_words(tmp_path, monkeypatch, caplog):
    for name in ("OPENROUTER_API_KEY", "OPENROUTER", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    store = Store(f"sqlite:///{tmp_path / 'log.db'}")
    client = TestClient(create_app(store))
    logger = logging.getLogger("awaazdesk")
    logger.addHandler(caplog.handler)
    try:
        with client:
            revision = client.get("/api/business").json()["revision"]
            client.post("/api/business/publish", json={"revision": revision})
            call = client.post("/api/calls").json()
            client.post(f"/api/calls/{call['id']}/turn", json={"text": "My booking ID is CD1042 secret", "revision": 0})
    finally:
        logger.removeHandler(caplog.handler)
    turn = next(r for r in caplog.records if r.getMessage() == "turn_completed")
    assert turn.engine == "limited-local" and turn.call_id == call["id"]
    assert all("CD1042" not in json.dumps(vars(r), default=str) for r in caplog.records)


# ------------------------------------------------------------- HTTP surface

def make_client(tmp_path, **kwargs):
    return TestClient(create_app(Store(f"sqlite:///{tmp_path / 'r.db'}"), **kwargs))


def test_request_id_is_echoed_or_generated(tmp_path):
    with make_client(tmp_path) as client:
        assert client.get("/api/health", headers={"X-Request-ID": "abc123"}).headers["x-request-id"] == "abc123"
        assert len(client.get("/api/business").headers["x-request-id"]) == 16


def test_readiness_checks_the_database(tmp_path):
    with make_client(tmp_path) as client:
        assert client.get("/api/ready").json() == {"status": "ready", "database": True}


def test_readiness_reports_a_broken_database(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'r.db'}")
    with TestClient(create_app(store)) as client:
        store.engine.dispose()
        store.engine = __import__("sqlalchemy").create_engine(f"sqlite:///{tmp_path}/missing/dir/x.db")
        response = client.get("/api/ready")
    assert response.status_code == 503 and response.json()["database"] is False


def test_slow_turn_times_out_with_a_spoken_apology(tmp_path, monkeypatch):
    from tests.test_live import FakeSTT, FakeTTS, receive_until, start_call
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("GNANI_API_KEY", "test-gnani-key")
    monkeypatch.setenv("TURN_TIMEOUT_SECONDS", "0.2")

    async def slow_reason(system, payload):
        await asyncio.sleep(5)
    monkeypatch.setattr(engine, "reason", slow_reason)
    store = Store(f"sqlite:///{tmp_path / 'slow.db'}")
    app = create_app(store, live_call=functools.partial(LiveCall, stt_factory=FakeSTT, tts_factory=lambda: FakeTTS()))
    with TestClient(app) as client:
        call = start_call(client)
        with client.websocket_connect(f"/ws/calls/{call['id']}") as ws:
            receive_until(ws, "audio_end")          # Greeting.
            ws.send_json({"type": "text", "text": "Hello?"})
            events = receive_until(ws, "error")
            assert "took too long" in events[-1]["message"]
            ws.send_json({"type": "end"})
            receive_until(ws, "ended")
    assert len(store.call(call["id"])["messages"]) == 1   # Nothing half-saved.
