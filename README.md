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
.venv\Scripts\python.exe scripts\test_sms.py +2348146072877
```
