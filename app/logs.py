"""Structured logging: one JSON object per line, tagged with the request and call it belongs to.

    {"ts": "...", "level": "INFO", "logger": "awaazdesk.engine", "event": "turn_completed",
     "request_id": "3f2a...", "call_id": "9b1c...", "engine": "hosted-llm", "llm_ms": 1712}

Transcripts and replies are never logged: callers say booking IDs, phone numbers and names.
Log the shape of a turn (timings, category, status, language), not its content.
"""
import json
import logging
import os
import sys
from contextvars import ContextVar
from datetime import datetime, timezone

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
call_id: ContextVar[str | None] = ContextVar("call_id", default=None)

# Attributes every LogRecord has; anything else was passed through `extra=` and belongs in the output.
_RESERVED = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    def format(self, record):
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        for name, var in (("request_id", request_id), ("call_id", call_id)):
            if var.get():
                entry[name] = var.get()
        entry.update({k: v for k, v in vars(record).items() if k not in _RESERVED})
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """Readable local output with the same extra fields appended as key=value."""

    def format(self, record):
        extras = {k: v for k, v in vars(record).items() if k not in _RESERVED}
        if call_id.get():
            extras = {"call_id": call_id.get()[:8], **extras}
        line = f"{self.formatTime(record, '%H:%M:%S')} {record.levelname:<7} {record.name}: {record.getMessage()}"
        if extras:
            line += " " + " ".join(f"{k}={v}" for k, v in extras.items())
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


def setup_logging(level=None, fmt=None):
    """Configure the `awaazdesk` logger once. LOG_FORMAT=json (default) or text; LOG_LEVEL=INFO."""
    level = (level or os.getenv("LOG_LEVEL", "INFO")).upper()
    fmt = (fmt or os.getenv("LOG_FORMAT", "json")).lower()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(TextFormatter() if fmt == "text" else JsonFormatter())
    logger = logging.getLogger("awaazdesk")
    logger.handlers[:] = [handler]
    logger.setLevel(level)
    logger.propagate = False
    return logger
