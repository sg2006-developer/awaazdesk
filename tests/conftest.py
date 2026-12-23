import json

import pytest

from app import config


@pytest.fixture
def business():
    return json.loads((config.ROOT / "sample_business.json").read_text())


@pytest.fixture(autouse=True)
def fast_offline_defaults(monkeypatch):
    """No real backoff sleeps, real Gnani unless a test opts into the mock, no simulated latency."""
    monkeypatch.setenv("HTTP_RETRY_BACKOFF_SECONDS", "0")
    monkeypatch.delenv("SPEECH_PROVIDER", raising=False)
    for name in ("MOCK_STT_LATENCY_MS", "MOCK_TTS_LATENCY_MS", "MOCK_TTS_CHUNK_MS"):
        monkeypatch.setenv(name, "0")
