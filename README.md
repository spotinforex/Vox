# Vox

A voice-based agricultural marketplace for farmers and buyers in Nigeria without internet access. Built on **FastAPI**, **Twilio ConversationRelay**, **Backboard**, and **PostgreSQL (Supabase)** with a local SQLite fallback.

## Features

- **Caller recognition & instant welcome greeting** — Recognizes returning callers by phone number and greets them immediately (0 ms LLM wait) while pre-warming the Backboard thread in the background.
- **Voice registration & listings** — Consent-based caller onboarding, seller listing creation, and updates (`update_listing`) with ownership validation.
- **Privacy-safe buyer search** — Filters active listings by crop and requested quantity (top 3 cheapest) without exposing `min_price` or phone numbers.
- **3-round back-and-forth negotiation in code** — Deterministic pricing rules (`vox/domain/haggle.py`) alternate between seller (`farmer_offer`) and buyer (`buyer_counter`) callbacks for up to 3 rounds, then confirm or escalate.
- **Pickup & payment confirmation** — Confirmed orders capture pickup date, pickup location, and payment method (`cash_on_delivery`, `bank_transfer`, or `escrow`) via `set_order_logistics`.
- **Resume missed negotiations** — Returning buyers or sellers with an active negotiation are greeted with a recap and asked whether to continue (`resume_negotiation`) or start something new.
- **Retries & SMS fallback** — Outbound calls retry up to 3 times before sending a GSM-7 `NGN` SMS with delivery tracking (`POST /sms-status`) and operator alerting.
- **Resilient startup & mid-call retries** — Exponential-backoff retries for Postgres/Supabase, Backboard assistant initialization, and transient mid-call LLM connection errors, plus a 2-second latency filler.
- **Read-only operator dashboard** — Auto-refreshing single-screen view at `/dashboard` showing KPIs, Escalation Queue (including failed SMS), Orders with negotiation trails and pickup/payment details, and Listings.
- **Latency logging** — Structured JSON-line events in `vox_events.jsonl` with a CLI summary script (`latency_report.py`).

## How Twilio Powers Vox

Twilio acts as the telephony layer that lets farmers and buyers use Vox from any basic phone with no internet connection:

```mermaid
sequenceDiagram
    actor User as Caller (Buyer / Seller)
    participant Twilio as Twilio Voice & Relay
    participant App as Vox FastAPI Server
    participant LLM as Backboard LLM
    participant DB as Supabase / SQLite

    User->>Twilio: Inbound phone call
    Twilio->>App: POST /voice
    App-->>Twilio: TwiML <Connect><ConversationRelay url="wss://.../ws">
    Twilio->>App: WebSocket setup (from, to, callSid)
    App->>DB: Lookup caller & active negotiations
    App-->>Twilio: Instant auto-greeting (0 ms LLM wait)
    App-)LLM: Pre-warm thread in background

    loop Conversation turns (streaming + barge-in)
        User->>Twilio: Speaks
        Twilio->>App: prompt (speech-to-text transcript)
        App->>LLM: add_message / tool outputs (3x retry)
        LLM-->>App: Tool calls or streamed text tokens
        App-->>Twilio: text tokens (text-to-speech)
        Twilio-->>User: Speaks reply
    end

    Note over App,Twilio: Back-and-forth negotiation (up to 3 rounds)
    App->>Twilio: calls.create (farmer_offer / buyer_counter / result)
    Twilio->>App: POST /twilio/status (no-answer / busy / failed -> retry x2)

    Note over App,Twilio: SMS fallback after 3 missed buyer calls
    App->>Twilio: messages.create (GSM-7 NGN SMS)
    Twilio->>App: POST /sms-status (delivered / undelivered + ErrorCode)
```

- **Programmable Voice (`POST /voice`)** — Answers inbound calls and outbound callbacks, returning TwiML that hands the call off to ConversationRelay (optionally configured with an ElevenLabs voice via `Eleven_labs_voice_id`).
- **ConversationRelay WebSocket (`/ws`)** — Handles real-time speech-to-text and text-to-speech over a single WebSocket, streams partial LLM replies token by token for low latency, and forwards `interrupt` events so callers can barge in naturally.
- **Outbound Callbacks (`twilio.calls.create`)** — Drives the 3-round ping-pong negotiation loop across four call purposes: `farmer_offer`, `buyer_counter`, `buyer_result`, and `farmer_result`.
- **Call Status Tracking (`POST /twilio/status`)** — Watches for `no-answer`, `busy`, `failed`, or `canceled` to trigger up to 2 automatic retries, escalate unreachable sellers, or fall back to SMS for buyers.
- **SMS Fallback & Delivery Reports (`POST /sms-status`)** — Sends concise GSM-7 `NGN` updates after 3 missed buyer calls (from `VOX_SMS_FROM` or `TWILIO_NUMBER`). Twilio posts real carrier outcomes (`delivered`, `undelivered`, `failed`) and `ErrorCode` values back to `/sms-status`; failed deliveries log `operator_alert` and surface in the dashboard Escalation Queue.

## Project Structure

```text
Vox/
├── main.py                              # Thin ASGI entry point (`uvicorn main:app`)
├── latency_report.py                    # Latency summary CLI for vox_events.jsonl
├── vox/
│   ├── app.py                           # FastAPI app factory & lifespan hook
│   ├── config.py                        # Env configuration, clients, store wiring
│   ├── logging_utils.py                 # JSON-line event logger & formatting helpers
│   ├── store.py                         # SQLite fallback store & create_store() factory
│   ├── postgres_store.py                # Postgres/Supabase store (pooler + SSL + retries)
│   ├── domain/
│   │   ├── haggle.py                    # Deterministic negotiation state machine
│   │   ├── prompts.py                   # BASE_PROMPT, build_greeting(), call_context()
│   │   └── tools.py                     # Tool schemas & execution handlers
│   ├── services/
│   │   ├── assistant.py                 # Backboard assistant bootstrap w/ retries
│   │   ├── tasks.py                     # Background task tracking
│   │   └── telephony.py                 # Outbound calls, retries, SMS fallback
│   ├── routes/
│   │   ├── voice.py                     # /voice, /twilio/status, /sms-status
│   │   ├── relay.py                     # /ws ConversationRelay loop, pre-warming, filler
│   │   └── dashboard.py                 # /, /dashboard, /api/dashboard
│   └── static/dashboard.html            # Read-only operator dashboard UI
├── supabase/schema.sql                  # Postgres DDL + RLS + additive migrations
├── scripts/
│   ├── migrate_sqlite_to_postgres.py    # One-time SQLite -> Postgres migration
│   └── test_sms.py                      # Standalone Twilio SMS delivery test
└── tests/test_vox.py                    # Automated unit & integration tests
```

## Setup

1. **Install dependencies** (Python 3.13+):
   ```powershell
   uv sync
   ```
2. **Configure `.env`** (see `.env.example`):
   - Required: `PUBLIC_HOST`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_NUMBER`, `BACKBOARD_API_KEY`
   - Optional Postgres/Supabase: `DATABASE_URL`, `VOX_DB_BACKEND=postgres`, `VOX_DB_SSL_ROOT_CERT=certs/prod-ca-2021.crt`
   - Optional LLM/voice: `VOX_LLM_PROVIDER`, `VOX_MODEL`, `VOX_LANGUAGE`, `VOX_STREAM`, `Eleven_labs_voice_id`, `VOX_SMS_FROM`
   - If `DATABASE_URL` is omitted (`VOX_DB_BACKEND=auto`), Vox falls back to local SQLite (`vox.db`).
3. **Database schema (optional)**: Tables are created automatically on startup, or you can run `supabase/schema.sql` in the Supabase SQL Editor. To import existing `vox.db` rows:
   ```powershell
   .venv\Scripts\python.exe scripts\migrate_sqlite_to_postgres.py vox.db
   ```

## Running the App

```powershell
.venv\Scripts\python.exe -m uvicorn main:app --port 8000
```

- **Twilio Voice webhook:** `https://<PUBLIC_HOST>/voice`
- **Twilio Call/SMS status callbacks:** set automatically to `/twilio/status` and `/sms-status`
- **Operator Dashboard (read-only):** `http://localhost:8000/dashboard` (or `https://<PUBLIC_HOST>/dashboard`)

## Utilities & Tests

```powershell
# Run automated tests (isolated from live DB/Twilio/Backboard)
.venv\Scripts\python.exe -m unittest discover -s tests -v

# Summarize latency logs
.venv\Scripts\python.exe latency_report.py

# Test SMS delivery to a Nigerian number
.venv\Scripts\python.exe scripts\test_sms.py {Your-Phone-Number}
```
