# Vox

A voice-based agricultural marketplace for farmers and buyers in Nigeria without internet access. Built on **FastAPI**, **Twilio ConversationRelay**, **Backboard**, and **PostgreSQL (Supabase)** with a local SQLite fallback.

## Features

- **Caller recognition & instant welcome greeting** — Recognizes returning callers by phone number and greets them immediately (0 ms LLM wait) while pre-warming the Backboard thread in the background.
- **Voice registration, profiles & listings** — Consent-based onboarding supporting `seller`, `buyer`, or `both` roles (`register_caller` / `update_profile`), listing create/update/cancel (`create_listing`, `update_listing`, `cancel_listing`), optional `grade` and `delivery_terms` (`farm_gate` / `seller_delivers`), and voice status lookup (`get_my_status`).
- **Unit conversion for Nigerian markets** — Callers can quote quantities in `tonnes`, `kg`, `bags_100kg`, or `bags_50kg` (`vox/domain/units.py`) across `create_listing`, `update_listing`, `search_listings`, and `place_order`; Vox converts raw numbers accurately to metric tonnes in code and rejects tiny values that round to `0.0t`.
- **Dropped-call recovery** — If a call cuts off abruptly during serious order, negotiation, or delivery talk (not casual hello/hi hangups), Vox waits briefly (`VOX_DROP_CALLBACK_DELAY_S`, default `3.0s`) and calls back once with `dropped_retry=1` to pick up where it left off (120s cooldown prevents loops).
- **Stock reservation & deal receipts** — Active orders reserve `reserved_tonnes` on the listing to prevent double-selling (released on cancel/escalation, consumed on confirmation). Once both price and delivery/payment terms are confirmed, Vox sends a concise GSM-7 `NGN` receipt SMS to **both** buyer and seller.
- **Order cancellation & rate limiting** — Buyers can cancel pending/active orders before confirmation (`cancel_order`), and `VOX_MAX_ORDERS_PER_HOUR` (default `10`) limits outbound callback chains per phone number to protect Twilio credit.
- **Privacy-safe buyer search** — Filters active listings by crop and requested quantity (top 3 cheapest) without exposing `min_price` or phone numbers.
- **3-round price negotiation in code** — Deterministic pricing rules (`vox/domain/haggle.py`) alternate between seller (`farmer_offer`) and buyer (`buyer_counter`) callbacks for up to 3 rounds, then confirm or escalate.
- **3-round delivery negotiation** — Once the price is confirmed, pickup date, pickup time, pickup location, and payment method (`cash_on_delivery`, `bank_transfer`, or `escrow`) are agreed through the same back-and-forth loop via `set_order_logistics`, escalating to a human operator if the buyer and seller still disagree after 3 rounds. See [Delivery & Payment Negotiation](#delivery--payment-negotiation).
- **Resume missed orders & negotiations** — Returning buyers or sellers with an active price or delivery negotiation — or sellers who missed a buyer's order after 3 failed calls (`callback_failed`) — are greeted with a recap and asked whether to continue (`resume_negotiation`) or buy/sell something new.
- **Retries & SMS fallback (buyer & seller)** — Every outbound call retries up to 3 times; if a buyer **or** seller is still unreachable, Vox sends a GSM-7 `NGN` SMS with delivery tracking (`POST /sms-status?recipient=buyer|farmer`) and operator alerting.
- **Resilient startup & mid-call retries** — Exponential-backoff retries for Postgres/Supabase, Backboard assistant initialization, and transient mid-call LLM connection errors, plus a 2-second latency filler.
- **Read-only operator dashboard** — Auto-refreshing single-screen view at `/dashboard` showing KPIs, Escalation Queue (price and delivery escalations, including failed SMS), Orders with negotiation trails and pickup/payment details, and Listings.
- **Latency logging** — Structured JSON-line events in `vox_events.jsonl` with a CLI summary script (`latency_report.py`).

## Delivery & Payment Negotiation

Delivery date, time, location, and payment method use the same 3-round back-and-forth loop as price haggling. If the buyer and seller still don't agree after 3 rounds, the order escalates to a human operator.

|                     | Price                            | Delivery terms                                                        |
| ------------------- | -------------------------------- | --------------------------------------------------------------------- |
| What is negotiated  | Price per tonne                  | `pickup_date`, `pickup_time`, `pickup_location`, `payment_method`     |
| Who calls whom      | `farmer_offer` / `buyer_counter` | `buyer_logistics` / `farmer_logistics`                                |
| Maximum rounds      | 3                                | 3 (`logistics_rounds`)                                                |
| If still unresolved | Escalate                         | `logistics_status = "escalated"` and an entry in the Escalation Queue |

### How It Works

1. After price is confirmed, either party proposes delivery terms via `set_order_logistics` (`pickup_date`, `pickup_time`, `pickup_location`, `payment_method`).
2. Vox automatically calls the other party (`purpose=buyer_logistics` or `purpose=farmer_logistics`) with the exact proposed date, time, location, and payment method.
3. The other party can:
   - **Accept** (`accept=true`) → only honored when it is the receiving party's turn and **no** terms were changed; marks `logistics_status="confirmed"`, logs `logistics_confirmed`, and calls the proposer back with the confirmation.
   - **Counter** (provide a new date, time, location, or payment method) → always treated as a counter-proposal (even if `accept=true` is passed alongside changed terms), increments `logistics_rounds`, prevents duplicate calls in the same round (`waiting_for_buyer` / `waiting_for_farmer`), and calls the other party back.
4. **Escalation after 3 rounds:** if terms are still countered once `logistics_rounds >= 3`, `logistics_status` becomes `"escalated"`, `escalation_reason` is recorded, the other party is notified, and the order surfaces in the operator dashboard's Escalation Queue.
5. **SMS fallback:** if either the buyer or the seller misses a delivery call (`buyer_logistics` / `farmer_logistics`) 3 times, the fallback SMS shares the proposed date, time, payment method, and round number.

```mermaid
flowchart TD
    A[Price confirmed] --> B[Either party proposes terms via set_order_logistics<br/>date, time, location, payment method]
    B --> C[Vox calls the other party<br/>purpose buyer_logistics or farmer_logistics]
    C --> D{Response}
    D -- accept --> E[logistics_status confirmed<br/>logistics_confirmed logged<br/>proposer called back with confirmation]
    D -- counter --> F[logistics_rounds increases by 1]
    F --> G{3 rounds reached?}
    G -- no --> H[Vox calls the other side with the counter-proposal]
    H --> D
    G -- yes --> I[logistics_status escalated<br/>escalation_reason recorded<br/>other party notified<br/>shown in Escalation Queue]
```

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

    Note over App,Twilio: Back-and-forth negotiation (up to 3 rounds each for price and delivery terms)
    App->>Twilio: calls.create (farmer_offer / buyer_counter / buyer_logistics / farmer_logistics / results)
    Twilio->>App: POST /twilio/status (no-answer / busy / failed -> retry x2)

    Note over App,Twilio: SMS fallback after 3 missed buyer or seller calls
    App->>Twilio: messages.create (GSM-7 NGN SMS)
    Twilio->>App: POST /sms-status?recipient=buyer|farmer (delivered / undelivered + ErrorCode)
```

- **Programmable Voice (`POST /voice`)** — Answers inbound calls and outbound callbacks, returning TwiML that hands the call off to ConversationRelay (optionally configured with an ElevenLabs voice via `Eleven_labs_voice_id`).
- **ConversationRelay WebSocket (`/ws`)** — Handles real-time speech-to-text and text-to-speech over a single WebSocket, streams partial LLM replies token by token for low latency, and forwards `interrupt` events so callers can barge in naturally.
- **Outbound Callbacks (`twilio.calls.create`)** — Drives the 3-round ping-pong negotiation loops. Price negotiation uses `farmer_offer`, `buyer_counter`, `buyer_result`, and `farmer_result`; delivery terms add `buyer_logistics` and `farmer_logistics`.
- **Call Status Tracking (`POST /twilio/status`)** — Watches for `no-answer`, `busy`, `failed`, or `canceled` to trigger up to 2 automatic retries across all buyer and seller callbacks. After 3 failed attempts, `farmer_offer` escalates (`callback_failed`), sends the seller an SMS, and notifies the buyer; every other callback sends an SMS directly to the unreachable party.
- **SMS Fallback & Delivery Reports (`POST /sms-status`)** — Sends concise GSM-7 `NGN` updates after 3 missed buyer **or** seller calls (from `VOX_SMS_FROM` or `TWILIO_NUMBER`), covering missed offers, counter-offers, delivery proposals, and final results. Twilio posts real carrier outcomes (`delivered`, `undelivered`, `failed`) and `ErrorCode` values back to `/sms-status?order_id=...&recipient=buyer|farmer`; failed deliveries log `operator_alert` (and buyer SMS failures surface in the dashboard Escalation Queue).

## Project Structure

```text
Vox/
├── main.py                              # Thin ASGI entry point (`uvicorn main:app`)
├── latency_report.py                    # Latency summary CLI for vox_events.jsonl
├── Dockerfile                           # Production container build (non-root, uv)
├── .dockerignore                        # Docker build context exclusions
├── vox/
│   ├── app.py                           # FastAPI app factory & lifespan hook
│   ├── config.py                        # Env configuration, clients, store wiring
│   ├── logging_utils.py                 # JSON-line event logger & formatting helpers
│   ├── store.py                         # SQLite fallback store & create_store() factory
│   ├── postgres_store.py                # Postgres/Supabase store (pooler + SSL + retries)
│   ├── domain/
│   │   ├── haggle.py                    # Deterministic negotiation state machine
│   │   ├── prompts.py                   # BASE_PROMPT, build_greeting(), call_context()
│   │   ├── tools.py                     # Tool schemas & execution handlers
│   │   └── units.py                     # Produce unit conversion (bags/kg -> tonnes)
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
   - Optional LLM/voice: `VOX_LLM_PROVIDER`, `VOX_MODEL`, `VOX_LANGUAGE`, `VOX_STREAM`, `Eleven_labs_voice_id`, `VOX_SMS_FROM`, `VOX_MAX_ORDERS_PER_HOUR`, `VOX_DROP_CALLBACK_DELAY_S`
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

### Running with Docker

```powershell
docker build -t vox .
docker run --rm -p 8000:8000 --env-file .env vox
```

The `Dockerfile` copies `certs/` for Supabase TLS verification (`VOX_DB_SSL_ROOT_CERT=certs/prod-ca-2021.crt`). On Linux deployments, use forward slashes in `VOX_DB_SSL_ROOT_CERT` and prefer Supabase's IPv4 pooler URI if your host lacks IPv6 routing.

## Utilities & Tests

```powershell
# Run automated tests (isolated from live DB/Twilio/Backboard)
.venv\Scripts\python.exe -m unittest discover -s tests -v

# Summarize latency logs
.venv\Scripts\python.exe latency_report.py

# Test SMS delivery to a Nigerian number
.venv\Scripts\python.exe scripts\test_sms.py {Your-Phone-Number}
```
