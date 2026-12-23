# AwaazDesk: interview notes

## 30-second pitch

AwaazDesk is a voice support agent for small Indian businesses. The owner types in their services, rules and
FAQs. Customers then just talk, in English or any of nine Indian languages, or a mix. A FastAPI server streams
the caller's audio to Gnani Prisma for speech-to-text and asks an LLM for a strict-JSON decision grounded in the
business's own knowledge. It checks that decision in code, speaks the reply through Gnani Timbre, and fills in a
support ticket as the call goes. On the real APIs the median time from the caller stopping to the agent speaking
was 2.06 s over 8 benchmark turns, with the language and the ticket correct on all 8. It also runs fully offline
with a mock speech provider, so anyone can demo it with `docker compose up`.

## Architecture walkthrough (2 minutes)

1. **Browser.** An AudioWorklet captures the mic, low-pass filters it (63-tap windowed sinc) and resamples it to
   16 kHz PCM16. It sends 40 ms frames over one WebSocket and plays agent audio back gaplessly.
2. **`LiveCall` (server).** It sits between the browser and Gnani. Browsers can't set the `x-api-key-id` header
   on a WebSocket, and the key must stay server-side anyway. It re-chunks audio into Prisma's exact 1,024-byte
   frames, relays partial captions, queues turns so they never overlap, and handles barge-in.
3. **`engine.take_turn`.** This is the one code path for typed and spoken turns. Retrieval: small knowledge bases go
   to the LLM whole, larger ones get keyword search. Then the LLM call in JSON mode, Pydantic validation, and
   code-level guardrails: reply-script check, forbidden-claim regexes in four languages, escalations that can't be
   downgraded, and citations that must exist. At most one corrective retry.
4. **Store.** SQLAlchemy Core. Configs are versioned and immutable once published, and each call is pinned to
   its version. Writes use optimistic concurrency, so a stale revision gets a 409.
5. **Speech out.** A pre-warmed Timbre socket streams PCM. The first 250 ms are buffered before playback.
6. **Cross-cutting.** Request-ID middleware, JSON logs with `call_id`, retries with backoff, a per-turn
   deadline, access code, rate limits and spend caps for the public demo.

## Key design decisions and trade-offs

| Decision | Why | Trade-off |
| --- | --- | --- |
| Server proxies both speech sockets | Browser WebSockets can't send the auth header, and the key stays secret | Extra hop (~ms) and server bandwidth per call |
| Guardrails in code, not only in the prompt | Live tests showed the LLM still promised callbacks ("हमने इसे टीम को भेज दिया है") and drifted into the previous turn's language | Regexes need maintenance per language and can miss paraphrases |
| Whole small knowledge base to the LLM | Keyword retrieval fails when a Telugu question needs an English document | Token cost grows with the KB; capped at 8,000 characters |
| Barge-in on the first ≥ 2-character partial, not on `speech_start` | A cough shouldn't cut the agent off | ~100–200 ms slower to interrupt |
| Timbre v2.5 as the default voice | Reached 250 ms of audio in a median 0.72 s vs 1.85 s for v3.0 | v3.0 voices sound richer |
| Buffer 250 ms before playback | Timbre v3.0 sends a ~60 ms chunk, then pauses ~1 s | Adds up to 250 ms before the first sound |
| Retry connect errors and 429/5xx, **not** read timeouts | A connect failure never reached the server, so a retry is safe and cheap. A read timeout has already cost the full wait | A slow-but-alive provider gets one chance per turn |
| Per-turn deadline (`TURN_TIMEOUT_SECONDS`) | A hung LLM call must not leave a caller in silence | A very slow but valid answer gets dropped |
| Log the shape of a turn, never the words | Callers say booking IDs, names and phone numbers | Debugging needs the DB transcript, not the logs |
| Mock provider behind the same interface | Demos and CI without keys or credits; `LiveCall` can't tell the difference | Proves plumbing, not recognition quality |
| SQLite + SQLAlchemy Core | Zero setup for a single-business demo; Postgres through `DATABASE_URL` | In-process rate limits won't span replicas |

## Likely questions, with answers

**How do you keep latency down?** I measured each stage before optimising. Prisma finalises in about 150 ms and
Timbre has audio ready in about 0.3 s, but the LLM is about 80% of the 2 s. So I kept one Timbre socket warm (opening
one costs about 1.5 s), reused pooled HTTPS connections to the LLM, turned off reasoning tokens for Gemini Flash,
and picked the faster voice model. The next win is streaming the LLM and speaking its first sentence early.

**How do you stop the model from making promises it can't keep?** The prompt forbids it, but that wasn't enough in
live tests. After every decision, code checks the reply against forbidden-claim patterns in English, Hindi, Telugu
and Tamil, and checks that the reply's script matches the caller's language. If either fails, the model gets one
corrective retry with the specific problem named. If it still fails, the offending sentences are stripped. Escalation
categories and an existing `needs_human` status can't be downgraded by the model.

**What happens when Gnani or the LLM is down?** Connect errors and 429/502/503/504 are retried up to
`HTTP_RETRIES` times with jittered exponential backoff (`Retry-After` is honoured, capped at 5 s). Read timeouts
are not retried, because the caller has already waited. If a turn exceeds `TURN_TIMEOUT_SECONDS`, the caller gets
an apology and nothing half-finished is saved. If STT fails the call stays usable by typing, and a TTS failure
still shows the text reply. The STT stream reconnects on its own.

**Why a mock provider instead of just mocking in tests?** The tests already had fakes. The mock is a *runtime*
provider: it does real energy-based VAD on the caller's audio, with the same 600 ms silence rule, then emits the
next line of a scripted multilingual call and streams synthetic audio faster than real time, like Timbre. That
means the full stack, browser included, can be demoed and smoke-tested in Docker with no keys. One test runs a
complete keyless voice call through it.

**How do you handle concurrent edits?** Every draft, publish and call update is
`UPDATE … WHERE revision = :r`. If no row changes, the client is stale and gets a 409. Publishing bumps the
draft revision inside the same transaction, so a save and a publish can't race.

**How would you scale it?** Move to Postgres, move the rate limiter and live-call counter to Redis, and run
several stateless app replicas with sticky WebSocket routing. REST speech requests are already capped per process
by semaphores. For real phone calls, put a LiveKit or Pipecat telephony bridge in front of the same `LiveCall` logic.

**What does structured logging buy you?** Each line is JSON with `request_id` and `call_id`, so one call's
`live_call_started → turn_completed → voice_turn_metrics → live_call_closed` sequence can be filtered in any log
tool. Per-turn latency fields (`stt_ms`, `llm_ms`, `tts_ms`, `response_ms`) make the latency budget visible
in production, not just in a benchmark script.

**Why not use embeddings for retrieval?** With a few thousand characters, sending everything is both simpler and
more accurate across languages. Embeddings become necessary for large libraries, and they would need to be
multilingual. That is listed as future work.

## Metrics (all measured; small samples)

- Real Gnani + Gemini 2.5 Flash, 8 voice turns over two runs: language detected correctly **8/8**, tickets
  correct **8/8**, **median 2.06 s** from end of speech to agent audio (range 1.89–2.52 s). LLM ≈ 80% of the wait.
- Timbre time to 250 ms of audio: median 0.72 s (v2.5) vs 1.85 s (v3.0).
- Indic-script keyterms: Telugu speech came back in Hindi script 3/3 times; with Latin-only terms, 3/3 correct.
- Test suite: **100 offline tests**, all passing (`uv run pytest -q`, about 6 s).
- Docker image: about 270 MB (multi-stage, python:3.12-slim). The container reports healthy through `/api/ready`.
- Mock mode in Docker: about 0.3 s end-of-speech → first audio (simulated latencies, not a real-world number).

## What I would improve next

1. Stream the LLM output and start TTS on the first sentence of `spoken_reply`, the biggest remaining latency win.
2. Semantic end-of-turn detection, so a mid-sentence pause doesn't end the caller's turn.
3. Multilingual embeddings for large knowledge bases.
4. A real phone line through LiveKit or Pipecat with 8 kHz µ-law audio.
5. Multi-tenant accounts, Postgres and Redis-backed limits for a real deployment.
6. An evaluation set of recorded calls per language, to track accuracy over model or prompt changes.
