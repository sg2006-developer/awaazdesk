"""Offline stand-in for Gnani Prisma (STT) and Timbre (TTS). Enable with SPEECH_PROVIDER=mock.

It lets anyone demo the whole call loop (mic → VAD → transcript → reply → audio → ticket) and lets
CI exercise it, with no API key and no credits. It has the same interface as the real classes in
`speech.py`, so `LiveCall` cannot tell them apart:

- MockRealtimeSTT does real voice-activity detection on the caller's PCM (RMS energy per 20 ms
  window, 600 ms of silence ends a turn, like Prisma's `x-min-silence-ms`), but instead of
  recognising words it "hears" the next line of a scripted multilingual conversation.
- MockRealtimeTTS streams a soft synthetic murmur whose length follows the text, chunked and
  paced faster than real time the way Timbre is, so playback, barge-in and latency metrics all work.

Nothing here pretends to be speech recognition; the UI labels the provider as "mock".
"""
import asyncio
import io
import math
import os
import struct
import wave

SAMPLE_RATE = 16000
WINDOW_SAMPLES = 320                 # 20 ms analysis windows.
WINDOW_BYTES = WINDOW_SAMPLES * 2
START_WINDOWS = 3                    # 60 ms of sound starts an utterance.
END_SILENCE_WINDOWS = 30             # 600 ms of silence ends it (matches the real Prisma setting).
MIN_SPEECH_WINDOWS = 12              # Shorter than 240 ms is a click or a cough: no transcript.
PARTIAL_EVERY_WINDOWS = 20           # A growing partial caption every 400 ms.

# What the mock "hears", in order. Chosen to cover the sample business: a knowledge answer,
# Hindi + Telugu escalations, and a refund demand. The real system detects these languages itself.
SCRIPT = [
    ("When should I change the filter in my water purifier?", "en-IN"),
    ("मेरा technician अभी तक नहीं आया, booking ID CD1042 है", "hi-IN"),
    ("టెక్నీషియన్ ఇంకా రాలేదు, నా బుకింగ్ ఐడి CD2042", "te-IN"),
    ("I was charged twice for my AMC, booking CD3042. I want a refund.", "en-IN"),
]
REQUIREMENTS_NOTE = ("We also install under-sink RO purifiers. Always ask for the product model. "
                     "Send any electrical safety complaint to a person.")

_rest_turn = 0


def _env_seconds(name, default_ms):
    try:
        return float(os.getenv(name, default_ms)) / 1000
    except ValueError:
        return default_ms / 1000


def rms(pcm):
    count = len(pcm) // 2
    if not count:
        return 0.0
    samples = struct.unpack(f"<{count}h", pcm[:count * 2])
    return math.sqrt(sum(s * s for s in samples) / count)


def murmur(seconds, rate=SAMPLE_RATE, amplitude=2200):
    """A quiet, speech-paced tone (two partials with a ~4 Hz 'syllable' envelope) as PCM16 bytes."""
    total = max(1, int(seconds * rate))
    frames = bytearray()
    for n in range(total):
        t = n / rate
        envelope = 0.5 - 0.5 * math.cos(2 * math.pi * 4 * t)
        fade = min(1.0, n / (0.02 * rate), (total - n) / (0.02 * rate))
        value = envelope * fade * (0.7 * math.sin(2 * math.pi * 196 * t) + 0.3 * math.sin(2 * math.pi * 392 * t))
        frames += struct.pack("<h", int(amplitude * value))
    return bytes(frames)


def reply_seconds(text):
    return min(6.0, max(0.6, len(text) * 0.055))


def next_script_line(turn):
    return SCRIPT[turn % len(SCRIPT)]


# ---------------------------------------------------------------- REST equivalents

async def transcribe(wav, hints=None):
    """Record-and-send STT. Without call hints it is the studio's 'speak requirements' button."""
    global _rest_turn
    await asyncio.sleep(_env_seconds("MOCK_STT_LATENCY_MS", 120))
    if hints is None:
        return {"text": REQUIREMENTS_NOTE, "language": "en-IN", "model": "mock-stt"}
    text, language = next_script_line(_rest_turn)
    _rest_turn += 1
    return {"text": text, "language": language, "model": "mock-stt"}


async def synthesize(text, language="auto", settings=None):
    await asyncio.sleep(_env_seconds("MOCK_TTS_LATENCY_MS", 150))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(murmur(reply_seconds(text), rate=24000))
    return buffer.getvalue()


# ---------------------------------------------------------------- realtime equivalents

class MockRealtimeSTT:
    """Energy-based VAD over the caller's audio; each detected utterance yields the next script line."""

    def __init__(self, hints=None):
        self.hints = hints or {}
        self.threshold = float(os.getenv("MOCK_VAD_RMS", "500"))
        self.queue: asyncio.Queue = asyncio.Queue()
        self._buffer = bytearray()
        self._open = False
        self.turn = 0
        self._reset()

    def _reset(self):
        self.in_speech = False
        self.loud_run = 0
        self.silent_run = 0
        self.speech_windows = 0

    async def open(self):
        self._open = True
        await self.queue.put({"type": "connected"})   # Swallowed by events(); mirrors Prisma's handshake.

    @property
    def is_open(self):
        return self._open

    async def send(self, pcm):
        if not self._open:
            return
        self._buffer.extend(pcm)
        while len(self._buffer) >= WINDOW_BYTES:
            window = bytes(self._buffer[:WINDOW_BYTES])
            del self._buffer[:WINDOW_BYTES]
            await self._analyse(rms(window) >= self.threshold)

    async def _analyse(self, loud):
        if not self.in_speech:
            self.loud_run = self.loud_run + 1 if loud else 0
            if self.loud_run >= START_WINDOWS:
                self.in_speech, self.speech_windows, self.silent_run = True, self.loud_run, 0
                await self.queue.put({"type": "speech_start"})
            return
        self.speech_windows += 1
        self.silent_run = 0 if loud else self.silent_run + 1
        text, _ = next_script_line(self.turn)
        if self.speech_windows % PARTIAL_EVERY_WINDOWS == 0 and self.silent_run == 0:
            words = text.split()
            shown = min(len(words), self.speech_windows // PARTIAL_EVERY_WINDOWS * 2)
            await self.queue.put({"type": "partial", "text": " ".join(words[:shown]), "stable": ""})
        if self.silent_run >= END_SILENCE_WINDOWS:
            spoken = self.speech_windows - self.silent_run
            self._reset()
            await self.queue.put({"type": "speech_end"})
            if spoken >= MIN_SPEECH_WINDOWS:
                await self.final(spoken * 20)

    async def final(self, audio_ms):
        text, language = next_script_line(self.turn)
        self.turn += 1
        await self.queue.put({"type": "final", "text": text, "language": language,
                              "latency_ms": round(_env_seconds("MOCK_STT_LATENCY_MS", 120) * 1000), "audio_ms": audio_ms})

    async def commit(self):
        """Force the end of the current utterance (same meaning as Prisma's commit)."""
        if self.in_speech:
            spoken = self.speech_windows - self.silent_run
            self._reset()
            await self.queue.put({"type": "speech_end"})
            await self.final(spoken * 20)

    async def events(self):
        while self._open:
            event = await self.queue.get()
            if event is None:
                return
            if event["type"] != "connected":
                yield event

    async def close(self):
        self._open = False
        await self.queue.put(None)


class MockRealtimeTTS:
    """Streams synthetic PCM in 100 ms chunks after a simulated first-byte latency."""

    CHUNK_BYTES = SAMPLE_RATE * 2 // 10

    def __init__(self):
        self.requests = []

    def warm(self):
        return None

    async def stream(self, text, language, settings):
        self.requests.append((text, language))
        audio = murmur(reply_seconds(text))
        await asyncio.sleep(_env_seconds("MOCK_TTS_LATENCY_MS", 150))
        pace = _env_seconds("MOCK_TTS_CHUNK_MS", 40)   # 100 ms of audio every 40 ms: faster than real time, like Timbre.
        for start in range(0, len(audio), self.CHUNK_BYTES):
            yield audio[start:start + self.CHUNK_BYTES]
            await asyncio.sleep(pace)

    async def close(self):
        return None
