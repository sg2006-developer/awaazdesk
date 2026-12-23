# AwaazDesk

**A multilingual voice support agent that any small business can configure in minutes, built on Gnani's Indian-language speech stack.**

![Python](https://img.shields.io/badge/python-3.12-blue) ![FastAPI](https://img.shields.io/badge/FastAPI-WebSockets-009688) ![Tests](https://img.shields.io/badge/tests-100%20passing-brightgreen) ![Docker](https://img.shields.io/badge/docker-ready-2496ED) ![Speech](https://img.shields.io/badge/speech-Gnani%20Prisma%20%2B%20Timbre-orange)

📄 **[One-page solution pitch](PITCH.md)** · 🌐 **Live demo: [awaazdesk.onrender.com](https://awaazdesk.onrender.com)** (access code on request) · 🎓 **[Interview notes](docs/INTERVIEW_NOTES.md)**

A business owner describes their services, rules and FAQs. A caller then just *talks* in English, Hindi,
Telugu, Tamil or any of ten Indian languages (or mixes them). AwaazDesk listens with **Gnani Prisma v3.0**,
reasons over the business's approved knowledge with an LLM, answers aloud in the caller's language with
**Gnani Timbre**, and fills in a support ticket as the conversation happens.

**No keys? It still runs.** `docker compose up --build` starts a full demo with a mock speech provider and a
keyword-based local engine. See [Run without any keys](#run-without-any-keys-mock-mode).

![A live call with real Gnani speech: the caller speaks Hindi, then switches to Telugu (live caption); the ticket and per-turn latency fill in as they talk](docs/live-call.png)

<details><summary>More screenshots (agent studio, mock-mode call, ticket dashboard)</summary>

| | |
|---|---|
| ![Agent studio](docs/agent-studio.png) Agent studio (real providers) | ![Mock-mode voice call](docs/screenshots/live-call-mock.png) Hands-free call in mock mode: real VAD on the mic, scripted English → Hindi → Telugu transcripts |
| ![Ticket dashboard](docs/screenshots/ticket-dashboard.png) Ticket dashboard with status and language filters | ![Ticket detail](docs/screenshots/ticket-detail.png) Ticket detail: category, status, collected fields, evidence, transcript |

Mock-mode screenshots are in [`docs/screenshots/`](docs/screenshots/). They were taken with headless Chrome,
which fed a synthetic WAV in as the microphone.
</details>

---

## Features

- **Hands-free voice calls.** Streaming STT with server-side voice activity detection and *live partial
  captions*. Streaming TTS starts playing before synthesis finishes. **Barge-in**: talk over the agent
  and it stops.
- **Replies in the caller's language and script.** Prisma detects the language of each utterance. The LLM
  answers in it, with natural Hinglish for code-mixed callers. Timbre speaks it with a voice that can actually
  pronounce it.
- **Speech-aware replies.** The LLM writes a separate `spoken_reply` with IDs spelled out
  ("CD1042" → "C D one zero four two") because Timbre mispronounces raw codes.
- **Hears your brand names.** Business name, category keywords and custom terms go to Prisma as `keyterms`
  with a `topic`.
- **Safe by construction.** Answers cite approved knowledge. Escalations can't be downgraded by the model. Replies
  may not promise refunds, callbacks or timelines in *any* language; this is checked in code, with one corrective retry.
  Every call is pinned to the policy version it started on.
- **Ticket dashboard + API.** Search and filter conversations by status and language, open a ticket with its
  transcript and cited evidence, export JSON, or pull `/api/tickets` and `/api/tickets/summary` from another system.
- **Robust under flaky providers.** Bounded retries with jittered backoff, env-configurable timeouts, and a
  per-turn deadline. Failures produce a spoken or shown apology instead of a hung call.
- **Observable.** JSON logs carry a `request_id` and `call_id`. Per-turn events (`turn_completed`,
  `voice_turn_metrics`, `provider_retry`…) record timings and outcomes, never what the caller said.
- **Mock speech provider.** `SPEECH_PROVIDER=mock` runs the whole voice loop offline for demos and CI.

## Tech stack

| Layer | Choice |
| --- | --- |
| Backend | Python 3.12, FastAPI, Starlette WebSockets, httpx (pooled), `websockets` |
| Speech | Gnani **Prisma v3.0** (streaming + REST STT), Gnani **Timbre v2.5 / v3.0** (streaming + REST TTS), or the offline mock |
| Reasoning | Any OpenAI-compatible chat API in JSON mode (default: OpenRouter → Gemini 2.5 Flash); keyword-based local fallback |
| Storage | SQLAlchemy Core on SQLite (Postgres works through `DATABASE_URL`) |
| Frontend | Vanilla JS modules, AudioWorklet mic capture with an anti-aliasing resampler |
| Ops | `uv`, ruff, pytest, multi-stage Docker image, docker compose, Render Blueprint |

## Measured performance

Real Gnani + Gemini 2.5 Flash, caller audio streamed at real-time speed through the app's WebSocket
(`scripts/check_voice.py --live`, Nov 2026, Timbre v2.5 voices). One of two runs:

| Caller says (language) | Prisma heard | Reply language | Ticket | STT | LLM | Timbre audio | **Total** |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| Technician late (English) | …booking ID is CD-1042 | English | Technician delay → human | 151 ms | 2.13 s | 0.23 s | **2.52 s** |
| When to change filter (Hindi) | मेरे water purifier का filter… | Hindi | Filter replacement | 101 ms | 1.63 s | 0.29 s | **2.02 s** |
| Technician late (Telugu) | టెక్నీషియన్ ఇంకా రాలేదు… CD-2042 | Telugu | Technician delay → human | 174 ms | 1.67 s | 0.17 s | **2.02 s** |
| Double charge, refund (Hinglish) | मुझे double charge हुआ है… CD-3042 | Hindi | Payment issue → human | 100 ms | 1.73 s | 0.30 s | **2.13 s** |

Over both runs (8 turns): language detected correctly 8/8, every ticket correct, **median 2.06 s** from the
end of the caller's speech to the agent's voice (range 1.89–2.52 s). "Timbre audio" is the time until 250 ms
of reply audio is ready to play, which is when the caller actually starts hearing it. The LLM is ~80% of the wait.

## Architecture

```mermaid
flowchart LR
    subgraph Browser
        MIC[Mic → AudioWorklet<br/>16 kHz PCM16] --> WS
        WS[WebSocket client<br/>live.mjs] --> SPK[Gapless PCM player]
        UI[Studio · Live call · Dashboard<br/>app.js]
    end
    subgraph Server["AwaazDesk (FastAPI)"]
        GW["/ws/calls/{id}<br/>LiveCall"]
        API["/api/* REST<br/>guard + request-ID middleware"]
        ENG[engine.take_turn<br/>retrieval · LLM · guardrails]
        SP[speech.py<br/>provider switch]
        DB[(SQLite / Postgres<br/>versions · calls · tickets)]
    end
    subgraph Providers
        STT[Gnani Prisma v3.0]
        TTS[Gnani Timbre]
        MOCK[Mock STT/TTS<br/>offline]
        LLM[LLM, JSON mode]
    end
    WS <--> GW
    UI <--> API
    GW --> ENG
    API --> ENG
    ENG --> LLM
    ENG --> DB
    GW --> SP
    SP --> STT
    SP --> TTS
    SP -.SPEECH_PROVIDER=mock.-> MOCK
```

| Module | Responsibility |
| --- | --- |
| `app/speech.py` | Everything Gnani: REST + realtime STT/TTS, voice selection, recognition hints, protocol quirks, provider switch |
| `app/mock_speech.py` | Offline provider with the same interface: energy VAD, scripted transcripts, synthetic streamed audio |
| `app/live.py` | One live call: relays audio, runs turns in order, streams speech, barge-in, per-turn deadline, metrics |
| `app/engine.py` | Retrieval, LLM decision, validation and guardrails; `take_turn` is shared by typed and spoken turns |
| `app/providers.py` | Pooled HTTP client, timeouts, retries with backoff, LLM call, service-specific error messages |
| `app/tickets.py` | Flatten calls into tickets, filter them, build the dashboard summary |
| `app/store.py` | Versioned config, calls and tickets with optimistic concurrency (`ConflictError`) |
| `app/guard.py` | Access code, signed session cookie, rate limits, daily spend caps |
| `app/logs.py` | JSON/text log formatters with `request_id` / `call_id` context |
| `static/mic-worklet.js` | Real-time mic capture: 63-tap windowed-sinc low-pass filter, then resampling to 16 kHz |

### Call flow: one spoken turn

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller (browser)
    participant L as LiveCall (/ws/calls/{id})
    participant S as Prisma STT stream
    participant E as engine.take_turn
    participant M as LLM
    participant D as Store (SQLite)
    participant T as Timbre TTS (warm socket)

    C->>L: open WebSocket (same-origin + session cookie)
    L->>S: connect with keyterms + topic (indic-auto)
    L->>T: warm() connection in background
    L-->>C: ready, then greeting audio
    loop every 40 ms
        C->>L: PCM16 frame
        L->>S: re-chunked 1,024-byte frames
    end
    S-->>L: speech_start, partial transcripts
    L-->>C: live caption (partial)
    S-->>L: speech_end, final transcript + language
    L-->>C: final, thinking
    L->>E: take_turn(text, language) with a TURN_TIMEOUT_SECONDS deadline
    E->>M: approved knowledge + history (JSON mode, retries on 429/5xx)
    M-->>E: reply, spoken_reply, language, category, status, fields, source_ids
    E->>E: validate schema, script and forbidden-claim checks (one corrective retry), escalation rules
    E->>D: update_call(revision) for optimistic concurrency
    E-->>L: updated call + ticket
    L-->>C: call (ticket fills in)
    L->>T: stream(spoken_reply)
    T-->>L: PCM chunks (buffered to 250 ms first)
    L-->>C: audio_start, PCM chunks, metrics, audio_end
```

### Barge-in and failure paths

```mermaid
sequenceDiagram
    participant C as Caller
    participant L as LiveCall
    participant S as STT
    participant T as TTS
    participant E as Engine / LLM

    Note over L,T: Agent is speaking
    C->>L: caller starts talking
    S-->>L: partial with 2+ characters (a cough doesn't count)
    L->>T: cancel stream, drop socket, re-warm
    L-->>C: barge_in (browser flushes queued audio)

    Note over L,E: Provider trouble
    E->>E: connect error / 429 / 502-504 → retry with jittered backoff (HTTP_RETRIES)
    E-->>L: still failing → HTTPException with a safe message
    L-->>C: error event, the call stays open and the turn is not saved
    L->>L: turn exceeds TURN_TIMEOUT_SECONDS
    L-->>C: "The assistant took too long… please say that again"
    S-->>L: stream closed (15-min cap or network)
    L->>S: reconnect loop, typed messages still work meanwhile
```

## How it works (simply)

1. **Configure.** The owner fills in the Agent studio (or dictates notes, which an LLM turns into a draft) and
   publishes. Publishing creates an immutable *version*, and each call keeps the version it started on.
2. **Listen.** The browser captures the mic at the device rate (often 48 kHz), low-pass filters it and downsamples it to 16 kHz in an
   AudioWorklet, then streams 40 ms frames. The server re-chunks them into the exact 1,024-byte frames Prisma
   wants. Prisma's VAD decides when the caller stopped (600 ms of silence) and returns the text plus detected language.
3. **Decide.** Small knowledge bases (≤ 8,000 characters) go to the LLM whole, so a Telugu question can use
   English documents. Larger ones use keyword retrieval. The LLM must return strict JSON. Code then checks it:
   the schema, that cited sources exist, that the reply is in the caller's script, that no forbidden promise
   appears, and that escalation categories stay escalated.
4. **Speak.** The `spoken_reply` streams through a pre-warmed Timbre socket. Playback starts once 250 ms of
   audio is buffered, which avoids Timbre v3.0's blip-then-gap pattern.
5. **Record.** Every turn updates the ticket under an optimistic-concurrency revision, so two tabs can't
   overwrite each other.

## Things I learned about the Gnani APIs (verified against the live service)

These aren't in the docs (or differ from them) and shaped the design. Tests pin the behaviour down.

1. **Indic-script `keyterms` change the output script for every caller.** With the sample business's Devanagari
   keywords (फिल्टर, नहीं आया) in `keyterms`, Prisma wrote Telugu speech in Hindi script 3/3 times
   ("टेक्नीशियन इंका रालेदु"); without them, 3/3 correct. AwaazDesk now sends only Latin-script terms.
2. **Timbre v3.0 streams a ~60 ms chunk, then pauses ~1 s.** Played naively that's a blip and a gap, and a
   "first audio" metric based on the first chunk is ~1 s too optimistic. Timbre v2.5 had 250 ms of audio ready
   in a median 0.72 s versus 1.85 s for v3.0, so v2.5 (native voice per language) is the default, and every reply
   is buffered to 250 ms before playing.
3. **Live partials exist.** The STT `connected` message advertises `partials_enabled`; the header
   `x-partials: true` streams `partial_transcript` frames (`stable_text`/`volatile_text`), then `speech_end` +
   `final_transcript` instead of the documented `processing` + `transcript`.
4. **Streaming accepts one language code only.** The docs say v3.0 takes 1–4 comma-separated codes; over the
   WebSocket that returns "exactly one locale is required", so streaming uses `indic-auto`.
5. **TTS sends a second, data-less `complete`** ("Streaming completed") after each request; a reused
   connection must wait for `start` or the next reply appears to finish instantly.
6. **Opening a TTS WebSocket costs ~1.5 s,** so each call keeps one warm. There's no cancel message: after a
   barge-in the socket is dropped and re-warmed, and with Timbre v3.0 the next reply sometimes started up to 4 s
   late, consistent with the interrupted synthesis still running server-side.

App-side behaviours that came out of live testing: the LLM drifted into the previous turn's language (an
English request after Hindi turns got a Hindi reply), and despite the prompt it sometimes said a request was
"sent to the team" (हमने इसे टीम को भेज दिया है) or that staff "will assist you". Replies are now checked for the
caller's script and for forbidden claims in English, Hindi, Telugu and Tamil, with one corrective retry. And a short "సరే." followed by a pause was answered on its own, so utterances of one or two
words wait 1.2 s for the caller to continue.

## Getting started

### Prerequisites

- Python 3.12+ and [uv](https://docs.astral.sh/uv/), or just Docker
- Optional: a Gnani API key (Prisma + Timbre) and an OpenRouter (or other OpenAI-compatible) key

### Run without any keys (mock mode)

```sh
docker compose up --build          # http://localhost:8000
# or, without Docker:
uv sync --locked && make demo
```

The sample business is published automatically. Open **Live call → Start new call** and speak. Any voice
works: VAD is real, but the mock "hears" the next line of a scripted call (English filter question → Hindi
late technician → Telugu late technician → English refund demand) and replies with a placeholder tone. With no LLM
key the engine runs in a clearly labelled *limited local* mode: keyword lookup, no reasoning. The UI banner
states both.

### Run with real providers

```sh
cp .env.example .env          # add GNANI_API_KEY and OPENROUTER_API_KEY
uv sync --locked
make dev                      # uvicorn with reload and readable text logs, http://127.0.0.1:8000
```

Open **Agent studio → Save & publish**, then **Live call → Start new call**, allow the microphone, and talk.
Headphones give the cleanest barge-in. On speakers, untick *Let me interrupt* to switch to half-duplex.

### Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `SPEECH_PROVIDER` | `gnani` | `gnani` or `mock` (offline; compose defaults to `mock`) |
| `GNANI_API_KEY` | — | Prisma + Timbre; required when `SPEECH_PROVIDER=gnani` |
| `LLM_PROVIDER` | `openrouter` | `openrouter` or `compatible` |
| `OPENROUTER_API_KEY` / `OPENROUTER_MODEL` | — / `google/gemini-2.5-flash` | Hosted reasoning |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | — | Any OpenAI-compatible endpoint when `LLM_PROVIDER=compatible` |
| `DATABASE_URL` | `sqlite:///./data/awaazdesk.db` | SQLAlchemy URL (Postgres supported) |
| `AUTO_PUBLISH_SAMPLE` | `false` | Publish `sample_business.json` on an empty database |
| `HTTP_TIMEOUT_SECONDS` / `HTTP_CONNECT_TIMEOUT_SECONDS` | `30` / `5` | Outbound request timeouts |
| `HTTP_RETRIES` / `HTTP_RETRY_BACKOFF_SECONDS` | `2` / `0.4` | Extra attempts on connect errors and 429/502/503/504; backoff base |
| `TURN_TIMEOUT_SECONDS` | `45` | Max reasoning time for one live-call turn |
| `LOG_FORMAT` / `LOG_LEVEL` | `json` / `INFO` | `json` for production, `text` for local reading |
| `GNANI_STT_CONCURRENCY` / `GNANI_TTS_CONCURRENCY` | `2` / `2` | Concurrent REST speech requests |
| `DEMO_ACCESS_CODE`, `SESSION_SECRET` | — | Hosted-demo protection (see below) |
| `CALLS_PER_HOUR_PER_VISITOR`, `SPEECH_REQUESTS_PER_MINUTE`, `DAILY_CALL_LIMIT`, `DAILY_LLM_LIMIT`, `MAX_LIVE_CALLS`, `MAX_CALL_SECONDS` | 10, 20, 150, 800, 4, 300 | Spend and abuse limits |
| `MOCK_VAD_RMS`, `MOCK_STT_LATENCY_MS`, `MOCK_TTS_LATENCY_MS`, `MOCK_TTS_CHUNK_MS` | 500, 120, 150, 40 | Mock provider tuning |

If no LLM is configured, the app runs in *limited local* mode. If a configured provider fails, the error is
reported; the app never swaps in a fake answer without saying so.

### Run with Docker

```sh
make docker-build                       # multi-stage image, ~270 MB, non-root user, HEALTHCHECK on /api/ready
docker run --rm -p 8000:8000 -e SPEECH_PROVIDER=mock -e AUTO_PUBLISH_SAMPLE=true awaazdesk:local
make smoke                              # curl /api/health and /api/ready
```

`docker compose up --build` does the same with a named volume for the database, `cpus: 2` and a 512 MB memory limit.
It reads `.env` if present, so real keys switch it to real providers (set `SPEECH_PROVIDER=gnani` there).

### Run tests

```sh
make test       # uv run pytest -q: 100 offline tests, no credits used
make lint       # ruff
uv run python scripts/check_reasoning.py --live   # LLM decisions in English/Hindi/Telugu (uses credits)
uv run python scripts/check_voice.py --live       # full voice loop in 4 languages + latency table (uses credits)
```

The offline suite drives complete live calls over the WebSocket with fake and mock speech services: greeting,
partial → final → reply → spoken audio, barge-in on and off, typed text, a turn timeout, cross-origin rejection and a
missing key. It also covers the Gnani protocol handling, retries and backoff, JSON logging (including a check that
transcripts never reach the logs), the ticket API and the hosted-demo protections. One test runs a full keyless
voice call end to end through the mock provider.

**CI:** a GitHub Actions workflow (ruff, pytest, Docker build plus smoke test) is in
[`ci/github-actions-ci.yml`](ci/github-actions-ci.yml). To enable it, run `gh auth refresh -s workflow`, then
`mkdir -p .github/workflows && git mv ci/github-actions-ci.yml .github/workflows/ci.yml` and push.

## API reference

All `/api/*` routes except health, ready and access need the demo session cookie when `DEMO_ACCESS_CODE` is set.
State-changing requests must be same-origin. Every response carries an `X-Request-ID` header.

| Method & path | Purpose |
| --- | --- |
| `GET /api/health` | Liveness, plus which speech provider and reasoning mode are active |
| `GET /api/ready` | Readiness: the database answers (503 otherwise) |
| `GET/POST /api/access` | Check or submit the demo access code |
| `GET/PUT /api/business` | Read or save the draft config (`revision` for optimistic concurrency) |
| `POST /api/business/propose` | LLM turns owner notes into a draft config plus open questions |
| `POST /api/business/publish` | Freeze the draft as a new version |
| `GET /api/versions/{n}` | A published version |
| `POST /api/calls` · `GET /api/calls` · `GET /api/calls/{id}` | Start, list, read calls |
| `POST /api/calls/{id}/turn` | Typed turn `{text, revision}` → updated call + ticket |
| `POST /api/calls/{id}/end` | End a call |
| `GET /api/tickets?status=&category=&language=&q=` | Flattened tickets with filters |
| `GET /api/tickets/summary` | Counts by status, category and language; median reasoning time |
| `POST /api/stt` · `POST /api/tts` | Record-and-send STT (WAV) and one-shot TTS |
| `GET /api/voices` | Timbre voices and supported languages |
| `WS /ws/calls/{id}` | Live call: binary PCM16 both ways plus JSON events (`ready`, `partial`, `final`, `thinking`, `call`, `audio_start`, `metrics`, `barge_in`, `error`, `ended`) |

## Project structure

```text
awaazdesk/
├── app/
│   ├── main.py          # FastAPI app: routes, middleware (origin, access, request IDs), WebSocket entry
│   ├── live.py          # LiveCall: one hands-free call over a WebSocket
│   ├── engine.py        # retrieval + LLM decision + guardrails; take_turn
│   ├── speech.py        # Gnani Prisma/Timbre clients and the provider switch
│   ├── mock_speech.py   # offline STT/TTS for demos and tests
│   ├── providers.py     # HTTP client, timeouts, retries, LLM call
│   ├── tickets.py       # ticket views + summary
│   ├── store.py         # versioned config, calls, tickets (SQLAlchemy Core)
│   ├── guard.py         # access code, rate limits, spend caps
│   ├── logs.py          # structured logging
│   ├── schemas.py       # Pydantic models, language list
│   └── config.py        # LLM settings from env
├── static/              # index.html, app.js, live.mjs, audio.mjs, mic-worklet.js, style.css
├── tests/               # 100 offline tests (pytest)
├── scripts/             # live benchmark scripts (use real credits; opt-in with --live)
├── docs/                # screenshots, INTERVIEW_NOTES.md
├── ci/                  # GitHub Actions workflow (move into .github/workflows to enable)
├── Dockerfile · docker-compose.yml · Makefile · render.yaml · .env.example
└── sample_business.json # ClearDrop Care, a synthetic water-purifier service business
```

## Deployment

**Render (free tier).** The repo includes a `Dockerfile` and a `render.yaml` Blueprint.

1. Sign in at [render.com](https://render.com) with GitHub, then **New → Blueprint** and pick this repository.
2. Fill in the three secrets it asks for: `GNANI_API_KEY`, `OPENROUTER_API_KEY` and a `DEMO_ACCESS_CODE` of your choice.
3. Deploy. Open `https://<service>.onrender.com`, enter the access code and call.

A public URL could spend your credits, so the hosted demo is protected by:

| Protection | Default (env var) |
| --- | --- |
| Access code, then a signed `HttpOnly` session cookie (HTTP and WebSocket) | `DEMO_ACCESS_CODE` |
| New calls per visitor | 10 per hour (`CALLS_PER_HOUR_PER_VISITOR`) |
| Speech requests per visitor | 20 per minute (`SPEECH_REQUESTS_PER_MINUTE`) |
| Calls / LLM turns per day, all visitors | 150 / 800 (`DAILY_CALL_LIMIT`, `DAILY_LLM_LIMIT`) |
| Simultaneous live calls, max call length | 4, 5 minutes (`MAX_LIVE_CALLS`, `MAX_CALL_SECONDS`) |

Render's free tier sleeps after 15 idle minutes (first visit then takes ~50 s), and its disk is ephemeral, so
the demo resets on each restart; `AUTO_PUBLISH_SAMPLE=true` republishes the sample business so calls work at once. Everything a visitor creates is visible to other
visitors with the code, so keep the data synthetic.

**Elsewhere.** The image runs on any container host: Railway or Fly.io (set `PORT`; both terminate TLS, and
`--proxy-headers` is already on), or an EC2 box with `docker compose up -d` behind Caddy or nginx for HTTPS. The
microphone needs a secure context, so serve it over HTTPS anywhere except localhost. For more than one replica,
move `DATABASE_URL` to Postgres. Note that the rate limiter and live-call counter are in-process, so they would
need Redis to be shared.

## Limitations and future work

- **LLM latency is the bottleneck** (~1.7 s of ~2 s). Next: stream the LLM response and start TTS on the
  first sentence of `spoken_reply` while the ticket JSON is still generating.
- **Retrieval for large knowledge bases is lexical.** Small libraries (≤8,000 chars) go to the model
  whole, so a Telugu question can use English documents; larger ones need multilingual embeddings.
- **Turn-taking is silence-based.** A pause over 0.6 s mid-sentence ends the caller's turn; the agent may
  answer the first half (e.g. ask for a booking ID the caller was about to give). Semantic endpointing would help.
- **Telephony.** This is a browser simulator. Gnani ships LiveKit and Pipecat plugins and Timbre outputs
  8 kHz µ-law directly, which is the path to a real phone number.
- **Post-call analytics** with Gnani Batch STT (speaker separation, up to 4 h files).
- **Single business demo.** The hosted version is protected by an access code and spend limits, not by
  user accounts or multi-tenancy. Use synthetic data only; `data/awaazdesk.db` holds transcripts.
- **Mock mode is a demo, not a recogniser.** It proves the plumbing (VAD, turn-taking, streaming, barge-in,
  tickets) and keeps CI keyless. It says nothing about recognition accuracy.
- **Limited local mode is crude.** It matches category keywords across the whole conversation, so a call that starts
  with a filter question and then reports a late technician ends up as a technician delay. It exists so the app degrades
  visibly instead of failing.

Costs: OpenRouter billing is separate from Gnani credits. Gemini 2.5 Flash was $0.30/M input and
$2.50/M output tokens at setup; check current pricing before heavy use.
