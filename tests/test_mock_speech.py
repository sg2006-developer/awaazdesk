"""The offline speech provider: real VAD on caller audio, scripted transcripts, synthetic voice."""
import asyncio
import io
import wave

from fastapi.testclient import TestClient

from app import mock_speech, speech
from app.main import create_app
from app.mock_speech import SCRIPT, MockRealtimeSTT, MockRealtimeTTS, murmur
from app.store import Store

SILENCE = b"\x00\x00" * 16000      # 1 s at 16 kHz.


def collect(stt):
    events = []
    while not stt.queue.empty():
        event = stt.queue.get_nowait()
        if event and event["type"] != "connected":
            events.append(event)
    return events


def feed(stt, *chunks):
    async def go():
        await stt.open()
        for chunk in chunks:
            for start in range(0, len(chunk), 1280):     # 40 ms browser frames, like mic-worklet.js.
                await stt.send(chunk[start:start + 1280])
        return collect(stt)
    return asyncio.run(go())


def test_vad_turns_speech_into_the_next_script_line():
    stt = MockRealtimeSTT({})
    events = feed(stt, SILENCE, murmur(1.5), SILENCE, murmur(1.0), SILENCE)
    kinds = [e["type"] for e in events]
    assert kinds.count("speech_start") == 2 and kinds.count("final") == 2
    assert "partial" in kinds and kinds.index("speech_start") < kinds.index("partial") < kinds.index("speech_end")
    finals = [e for e in events if e["type"] == "final"]
    assert [(f["text"], f["language"]) for f in finals] == SCRIPT[:2]
    assert 1200 <= finals[0]["audio_ms"] <= 1700


def test_vad_ignores_silence_and_clicks():
    stt = MockRealtimeSTT({})
    events = feed(stt, SILENCE, murmur(0.1, amplitude=6000), SILENCE)
    assert not [e for e in events if e["type"] == "final"]


def test_quiet_background_noise_does_not_start_speech():
    stt = MockRealtimeSTT({})
    events = feed(stt, murmur(2.0, amplitude=300))
    assert events == []


def test_commit_finishes_the_current_utterance():
    async def go():
        stt = MockRealtimeSTT({})
        await stt.open()
        await stt.send(murmur(0.5))
        await stt.commit()
        return collect(stt)
    assert asyncio.run(go())[-1]["type"] == "final"


def test_mock_tts_streams_audio_proportional_to_text():
    async def go(text):
        return b"".join([chunk async for chunk in MockRealtimeTTS().stream(text, "hi-IN", None)])
    short, long = asyncio.run(go("Hi")), asyncio.run(go("A much longer reply " * 5))
    assert len(short) == int(0.6 * 16000) * 2 and len(long) > len(short)


def test_rest_endpoints_use_the_mock(monkeypatch):
    monkeypatch.setenv("SPEECH_PROVIDER", "mock")
    monkeypatch.delenv("GNANI_API_KEY", raising=False)
    audio = asyncio.run(speech.synthesize("Namaste", "hi-IN"))
    with wave.open(io.BytesIO(audio)) as wav:
        assert wav.getframerate() == 24000 and wav.getnchannels() == 1 and wav.getnframes() > 0
    note = asyncio.run(speech.transcribe(b"", None))
    assert note["model"] == "mock-stt" and "product model" in note["text"]
    monkeypatch.setattr(mock_speech, "_rest_turn", 0)
    assert asyncio.run(speech.transcribe(b"", {"keyterms": []}))["text"] == SCRIPT[0][0]


def test_provider_switch(monkeypatch):
    monkeypatch.delenv("GNANI_API_KEY", raising=False)
    assert speech.provider() == "gnani" and not speech.speech_configured()
    monkeypatch.setenv("SPEECH_PROVIDER", "MOCK")
    assert speech.provider() == "mock" and speech.speech_configured()
    assert isinstance(speech.realtime_stt({}), MockRealtimeSTT) and isinstance(speech.realtime_tts(), MockRealtimeTTS)


def test_full_voice_call_without_any_keys(tmp_path, monkeypatch):
    """The demo path: no Gnani key, no LLM key. Speak → scripted transcript → local engine → ticket → audio."""
    for name in ("GNANI_API_KEY", "OPENROUTER_API_KEY", "OPENROUTER", "LLM_API_KEY", "LLM_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPEECH_PROVIDER", "mock")
    store = Store(f"sqlite:///{tmp_path / 'mock.db'}")
    with TestClient(create_app(store)) as client:
        health = client.get("/api/health").json()
        assert health["speech_provider"] == "mock" and health["speech_configured"] and health["reasoning"] == "limited-local"
        revision = client.get("/api/business").json()["revision"]
        client.post("/api/business/publish", json={"revision": revision})
        call = client.post("/api/calls").json()
        with client.websocket_connect(f"/ws/calls/{call['id']}") as ws:
            seen, audio = [], 0

            def pump(until):
                nonlocal audio
                for _ in range(400):
                    message = ws.receive()
                    if message.get("bytes") is not None:
                        audio += len(message["bytes"])
                        continue
                    event = __import__("json").loads(message["text"])
                    seen.append(event)
                    if event["type"] == until:
                        return event
                raise AssertionError(f"no {until} in {[e['type'] for e in seen]}")

            assert pump("ready")["voice"] is True
            pump("audio_end")                                  # Greeting spoken by the mock voice.
            greeting_audio = audio
            ws.send_bytes(SILENCE[:6400] + murmur(1.2) + SILENCE)  # Caller speaks, then pauses.
            assert pump("final")["text"] == SCRIPT[0][0]
            call_event = pump("call")
            pump("audio_end")
            ws.send_json({"type": "end"})
            pump("ended")
    assert greeting_audio > 0 and audio > greeting_audio
    ticket = call_event["call"]["ticket"]
    assert ticket["engine"] == "limited-local" and ticket["category"] == "Filter replacement"
