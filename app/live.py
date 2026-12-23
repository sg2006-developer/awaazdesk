"""A hands-free voice call over one browser WebSocket.

    browser mic --16 kHz PCM--> server --1,024-byte frames--> Gnani Prisma (VAD + partials)
    browser speaker <--PCM chunks-- server <--streamed audio-- Gnani Timbre <-- LLM reply

Client -> server: binary PCM16 frames, or JSON {"type": "text" | "settings" | "stop_speaking" | "end"}.
Server -> client: binary PCM16 (agent voice) and JSON events: ready, speech_start, partial, final,
thinking, call, audio_start, audio_end, barge_in, metrics, error, ended.
"""
import asyncio
import json
import logging
import os
import time

from fastapi import HTTPException, WebSocket, WebSocketDisconnect

from . import logs
from .engine import take_turn
from .speech import SAMPLE_RATE, SpeechError, realtime_stt, realtime_tts, recognition_hints

log = logging.getLogger("awaazdesk.live")
FRAGMENT_HOLD_SECONDS = 1.2
START_BUFFER_BYTES = SAMPLE_RATE * 2 // 4   # 250 ms of 16 kHz PCM16.   # How long a short utterance waits for the caller to continue.


def turn_timeout():
    """Upper bound on one reasoning step (LLM + corrective retry) before the caller hears an apology."""
    try:
        return float(os.getenv("TURN_TIMEOUT_SECONDS", "45"))
    except ValueError:
        return 45.0


def is_fragment(text, meta):
    """'Okay.', 'సరే', 'हाँ, तो' — short spoken bits that usually lead into the real request."""
    return meta is not None and len(text.split()) <= 2 and (meta.get("audio_ms") or 0) < 1500


class LiveCall:
    def __init__(self, ws: WebSocket, store, call_id, stt_factory=None, tts_factory=None, guard=None, max_seconds=None):
        self.ws, self.store, self.call_id = ws, store, call_id
        self.guard, self.max_seconds = guard, max_seconds
        self.stt_factory, self.tts_factory = stt_factory or realtime_stt, tts_factory or realtime_tts
        self.stt = None
        self.tts = None
        self.turns: asyncio.Queue = asyncio.Queue()
        self.speaking: asyncio.Task | None = None
        self.barge_in = True
        self.send_lock = asyncio.Lock()
        self.speech_ended_at = None
        self.stt_latency = None
        self.voice_ready = False
        self.speech_started = asyncio.Event()
        # Timbre can send a reply faster than real time, so the agent is still audible in the
        # browser after we finish sending. Track when playback should end to allow barge-in then too.
        self.playback_ends = 0.0

    def _duration(self):
        seconds = int(self.max_seconds or 0)
        return f"{seconds // 60} minutes" if seconds >= 120 else f"{seconds} seconds"

    # ------------------------------------------------------------ plumbing
    async def send(self, **event):
        async with self.send_lock:
            await self.ws.send_json(event)

    async def send_audio(self, chunk):
        async with self.send_lock:
            await self.ws.send_bytes(chunk)

    def config(self):
        call = self.store.call(self.call_id)
        return call, self.store.version(call["version"])["config"]

    # ------------------------------------------------------------ lifecycle
    async def run(self):
        logs.call_id.set(self.call_id)
        call, config = self.config()
        tasks = []
        opened = time.perf_counter()
        log.info("live_call_started", extra={"version": call["version"]})
        try:
            self.tts = self.tts_factory()
            self.tts.warm()
            last_agent = next((m["content"] for m in reversed(call["messages"]) if m["role"] == "assistant"), "")
            try:
                self.stt = self.stt_factory(recognition_hints(config, last_agent))
                await self.stt.open()
                self.voice_ready = True
            except (SpeechError, HTTPException) as exc:
                log.warning("stt_unavailable", extra={"error": str(getattr(exc, "detail", exc))})
                await self.send(type="error", message=f"{getattr(exc, 'detail', exc)} You can still type messages.")
            await self.send(type="ready", voice=self.voice_ready, sample_rate=SAMPLE_RATE, call=call)
            tasks = [asyncio.create_task(self.listen()), asyncio.create_task(self.take_turns())]
            if len(call["messages"]) == 1:  # Fresh call: speak the greeting.
                greeting = call["messages"][0]
                self.speaking = asyncio.create_task(self.speak(greeting["content"], greeting.get("language", "en-IN"), config))
            try:
                async with asyncio.timeout(self.max_seconds):
                    await self.read_client()
            except TimeoutError:
                call = self.store.end(self.call_id)
                await self.send(type="error", message=f"Demo calls are limited to {self._duration()}. The transcript and ticket are saved.")
                await self.send(type="ended", call=call)
        finally:
            log.info("live_call_closed", extra={"duration_s": round(time.perf_counter() - opened, 1), "voice": self.voice_ready})
            for task in tasks + [self.speaking]:
                if task and not task.done():
                    task.cancel()
            for service in (self.stt, self.tts):
                if service is not None:
                    try:
                        await service.close()
                    except Exception:  # Closing a half-open socket must not mask the real error.
                        log.debug("speech close failed", exc_info=True)

    async def read_client(self):
        try:
            while True:
                message = await self.ws.receive()
                if message["type"] == "websocket.disconnect":
                    return
                if message.get("bytes") is not None:
                    if self.stt is not None and self.voice_ready:
                        await self.stt.send(message["bytes"])
                    continue
                data = json.loads(message.get("text") or "{}")
                kind = data.get("type")
                if kind == "text" and str(data.get("text", "")).strip():
                    await self.interrupt()
                    self.speech_ended_at, self.stt_latency = time.perf_counter(), None
                    await self.turns.put((str(data["text"]).strip()[:12000], None, None))
                elif kind == "settings":
                    self.barge_in = bool(data.get("barge_in", True))
                elif kind == "stop_speaking":
                    await self.interrupt()
                elif kind == "end":
                    call = self.store.end(self.call_id)
                    await self.send(type="ended", call=call)
                    return
        except WebSocketDisconnect:
            return

    # ------------------------------------------------------------ speech in
    async def listen(self):
        """Relay Prisma events; reconnect if the streaming session closes (15-minute cap)."""
        if self.stt is None:
            return
        while True:
            if self.voice_ready:
                async for event in self.stt.events():
                    await self.on_stt_event(event)
                self.voice_ready = False
            await asyncio.sleep(1)
            try:
                await self.stt.open()
                self.voice_ready = True
            except SpeechError as exc:
                log.warning("STT reconnect failed: %s", exc)
                await asyncio.sleep(4)

    async def on_stt_event(self, event):
        kind = event["type"]
        if kind == "speech_start":
            self.speech_started.set()
            await self.send(type="speech_start")
        elif kind == "partial":
            # Barge-in on real words, not on a cough: wait for a non-empty partial.
            if self.barge_in and self.is_speaking() and len(event["text"].strip()) >= 2:
                await self.interrupt()
            await self.send(type="partial", text=event["text"])
        elif kind == "speech_end":
            self.speech_ended_at = time.perf_counter()
        elif kind == "final":
            if not event["text"]:
                return
            if self.is_speaking() and self.barge_in:
                await self.interrupt()
            self.stt_latency = event.get("latency_ms")
            self.speech_started.clear()
            await self.send(type="final", text=event["text"], language=event.get("language"))
            meta = {"stt_ms": event.get("latency_ms"), "audio_ms": event.get("audio_ms")}
            await self.turns.put((event["text"], event.get("language"), meta))
        elif kind == "error":
            await self.send(type="error", message=f"Transcription: {event['message']}")

    # ------------------------------------------------------------ turns
    async def take_turns(self):
        while True:
            text, language, meta = await self.turns.get()
            text, language, meta = await self.gather(text, language, meta)
            await self.send(type="thinking")
            try:
                call = self.store.call(self.call_id)
                async with asyncio.timeout(turn_timeout()):
                    call = await take_turn(self.store, self.call_id, text, call["revision"], language, meta, guard=self.guard)
            except HTTPException as exc:
                log.warning("turn_failed", extra={"status": exc.status_code, "detail": str(exc.detail)})
                await self.send(type="error", message=str(exc.detail))
                continue
            except TimeoutError:
                log.error("turn_timeout", extra={"timeout_s": turn_timeout()})
                await self.send(type="error", message="The assistant took too long to answer. Please say that again.")
                continue
            await self.send(type="call", call=call)
            reply = call["messages"][-1]
            _, config = self.config()
            self.speaking = asyncio.create_task(self.speak(reply.get("spoken") or reply["content"], reply.get("language", "en-IN"),
                                                           config, llm_ms=reply.get("meta", {}).get("llm_ms")))
            try:
                await self.speaking
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise

    async def gather(self, text, language, meta):
        """Merge what the caller said while we were busy, and let short fragments finish.

        Without this, "సరే." + pause + "how often do I change the filter?" becomes two turns,
        and the agent answers "Okay" on its own.
        """
        while True:
            while not self.turns.empty():
                more, more_language, more_meta = self.turns.get_nowait()
                text, language, meta = f"{text} {more}", more_language or language, more_meta
            if not is_fragment(text, meta):
                return text, language, meta
            try:
                await asyncio.wait_for(self.speech_started.wait(), FRAGMENT_HOLD_SECONDS)
                more, more_language, more_meta = await asyncio.wait_for(self.turns.get(), 20)
            except TimeoutError:
                return text, language, meta
            text, language, meta = f"{text} {more}", more_language or language, more_meta

    # ------------------------------------------------------------ speech out
    def is_speaking(self):
        sending = self.speaking is not None and not self.speaking.done()
        return sending or time.perf_counter() < self.playback_ends

    async def interrupt(self):
        if not self.is_speaking():
            return
        if self.speaking is not None and not self.speaking.done():
            self.speaking.cancel()
        self.playback_ends = 0.0
        await self.send(type="barge_in")   # The browser drops whatever it still has queued.

    async def play(self, audio):
        """Send agent audio and extend the estimated end of browser playback."""
        now = time.perf_counter()
        self.playback_ends = max(self.playback_ends, now) + len(audio) / (2 * SAMPLE_RATE)
        await self.send_audio(audio)

    async def speak(self, text, language, config, llm_ms=None):
        started = time.perf_counter()
        first_audio = None
        await self.send(type="audio_start", sample_rate=SAMPLE_RATE, language=language)
        pending = bytearray()
        try:
            async for chunk in self.tts.stream(text, language, config.get("voice")):
                if first_audio is not None:
                    await self.play(chunk)
                    continue
                # Timbre v3.0 sends a ~60 ms chunk, then nothing for ~1 s. Playing it at once
                # gives a blip and a gap, so hold the start until 250 ms of audio is ready and
                # measure "first audio" there: that is when the caller really starts hearing.
                pending.extend(chunk)
                if len(pending) >= START_BUFFER_BYTES:
                    first_audio = time.perf_counter()
                    await self.send(type="metrics", **self.metrics(started, first_audio, llm_ms))
                    await self.play(bytes(pending))
            if first_audio is None and pending:   # A reply shorter than the buffer.
                first_audio = time.perf_counter()
                await self.send(type="metrics", **self.metrics(started, first_audio, llm_ms))
                await self.play(bytes(pending))
        except (SpeechError, HTTPException) as exc:
            log.warning("tts_failed", extra={"error": str(getattr(exc, "detail", exc))})
            await self.send(type="error", message=f"{getattr(exc, 'detail', exc)} The text reply is shown above.")
        finally:
            if not asyncio.current_task().cancelling():
                await self.send(type="audio_end")

    def metrics(self, tts_started, first_audio, llm_ms):
        result = {"tts_ms": round((first_audio - tts_started) * 1000), "llm_ms": llm_ms, "stt_ms": self.stt_latency}
        if self.speech_ended_at and llm_ms is not None:
            # Caller stopped speaking -> first byte of the agent's voice.
            result["response_ms"] = round((first_audio - self.speech_ended_at) * 1000)
        self.speech_ended_at = None
        log.info("voice_turn_metrics", extra=result)
        return result
