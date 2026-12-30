# Vox

A voice-based agricultural marketplace for farmers and buyers in Nigeria without internet access. Built on **FastAPI**, **Twilio ConversationRelay**, **Backboard**, and **PostgreSQL (Supabase)** with a local SQLite fallback.

## Features

- **Caller recognition & instant welcome greeting**: Recognizes returning callers by phone number and greets them immediately (0 ms LLM wait) while pre-warming the Backboard thread in the background.
- **Voice registration, profiles & Nigerian location mapping**: Consent-based onboarding supporting `seller`, `buyer`, or `both` roles (`register_caller` / `update_profile`), listing create/update/cancel (`create_listing`, `update_listing`, `cancel_listing`), optional `grade` and `delivery_terms` (`farm_gate` / `seller_delivers`), and voice status lookup (`get_my_status`). All 36 states + FCT, capitals, and major cities are mapped in `vox/domain/locations.py` with fuzzy speech-to-text confirmation (`check_location`: *"Do you mean ...?"*).
- **Bags-first unit conversion**: Uses **bags** as the default quantity unit and asks the caller for `bag_weight_kg` (e.g., 50 kg or 100 kg). Uses `tonnes` only when the caller explicitly says tonnes. Raw numbers are converted in code (`vox/domain/units.py`) across `create_listing`, `update_listing`, `search_listings`, and `place_order`, rejecting tiny values that round to `0.0t`.
- **Perishability & shelf-life tracking**: Auto-infers whether produce is perishable and its default shelf life (`vox/domain/perishability.py`) with optional seller override (`is_perishable`, `shelf_life_days`). Expired listings are hidden from buyer search, `set_order_logistics` returns a `freshness_warning` if a proposed pickup date exceeds remaining shelf life, and the dashboard highlights expiring-soon and expired listings.
- **Privacy-safe buyer search**: Filters active, unexpired listings by crop and available quantity (top 3 cheapest) without exposing `min_price` or phone numbers.
- **3-round price negotiation in code**: Deterministic pricing rules (`vox/domain/haggle.py`) alternate between seller (`farmer_offer`) and buyer (`buyer_counter`) callbacks for up to 3 rounds, then confirm or escalate.
- **3-round delivery & payment negotiation**: Once price is confirmed, `pickup_date`, `pickup_time`, `pickup_location`, and `payment_method` (`cash_on_delivery`, `bank_transfer`, or `escrow`) go through the same back-and-forth loop via `set_order_logistics` (`buyer_logistics` / `farmer_logistics`), with strict turn/change guards so initial proposals or changed counter terms never auto-confirm.
- **Stock reservation & deal receipts**: Active orders reserve `reserved_tonnes` on the listing to prevent double-selling (released on cancel or escalation, consumed on confirmation). Once both price and delivery/payment terms are confirmed, Vox sends a concise GSM-7 `NGN` receipt SMS to both buyer and seller.
- **Order cancellation & rate limiting**: Buyers and sellers can cancel pending or active orders before completion (`cancel_order`), releasing reserved stock and sending a cancellation SMS to the other party. Cancelling a listing (`cancel_listing`) also cancels active orders on it and notifies affected buyers. `VOX_MAX_ORDERS_PER_HOUR` (default `10`) limits outbound callback chains per phone number to protect Twilio credit.
- **Resume missed orders & negotiations**: Returning buyers or sellers with an active price or delivery negotiation (or sellers who missed a buyer's order after 3 failed calls with `callback_failed`) are greeted with a recap and asked whether to continue (`resume_negotiation`) or buy/sell something new.
- **Dropped-call recovery**: If a call cuts off abruptly during serious order, negotiation, or delivery talk (not casual hello/hi hangups), Vox waits briefly (`VOX_DROP_CALLBACK_DELAY_S`, default `3.0s`) and calls back once with `dropped_retry=1` to pick up where it left off (120s cooldown prevents loops).
- **Retries & SMS fallback (buyer & seller)**: Every outbound call retries up to 3 times. If a buyer or seller is still unreachable, Vox sends a GSM-7 `NGN` SMS with delivery tracking (`POST /sms-status?recipient=buyer|farmer`) and operator alerting.
- **Call transcript storage & review**: Every buyer and seller conversation (greeting, caller turns, agent replies, and tool calls) is saved in `call_logs` and `call_messages` and reviewable directly inside the operator dashboard.
- **Resilient startup & mid-call retries**: Exponential-backoff retries for Postgres/Supabase, Backboard assistant initialization, and transient mid-call LLM connection errors, plus a 2-second latency filler.
- **Read-only operator dashboard**: Auto-refreshing single-screen view at `/dashboard` showing KPIs, Escalation Queue (price escalations, delivery escalations, unreachable sellers, and failed buyer SMS), Orders with negotiation trails and transcript links, Listings (with available/reserved stock and grade/delivery terms), and Recent Conversations.
- **Latency logging**: Structured JSON-line events in `vox_events.jsonl` with a CLI summary script (`latency_report.py`).

## Full System Workflow

```mermaid
flowchart TD
    Start(["Caller dials Vox (no internet required)"]) --> Voice["Twilio hits POST /voice<br/>Returns TwiML ConversationRelay -> wss:///ws"]
    Voice --> Setup["WebSocket setup: lookup phone in DB<br/>Create call_logs row + instant auto-greeting<br/>Pre-warm Backboard thread in background"]

    Setup --> CallerType{"Caller status?"}
    CallerType -- "New caller" --> Register["Ask consent, name, location, role (seller/buyer/both)<br/>Check Nigeria 36 states + FCT map (check_location)<br/>Fuzzy STT mismatch -> ask 'Do you mean ...?'<br/>Read back & save via register_caller"]
    CallerType -- "Known caller + missed/active order" --> ResumeCheck{"Continue ongoing<br/>order/negotiation?"}
    ResumeCheck -- "Yes" --> Resume["resume_negotiation(order_id)<br/>Recap where it stopped & attach call"]
    ResumeCheck -- "No" --> Hub
    CallerType -- "Known caller" --> Hub["Main voice loop<br/>(streaming + barge-in + transcript saved)"]
    Register --> Hub

    Hub -- "Seller" --> SellerOps["create_listing / update_listing / cancel_listing<br/>Default unit: bags + bag_weight_kg (tonnes if stated)<br/>Optional grade & delivery_terms"]
    Hub -- "Buyer" --> Search["search_listings (crop + qty in bags/tonnes)<br/>Top 3 cheapest, hides min_price & phone"]
    Hub -- "Either" --> ProfileOps["get_my_status / update_profile / cancel_order"]

    Search --> Place["Read back offer_price & max_price<br/>place_order (checks rate limit & available stock)<br/>Reserves reserved_tonnes on listing"]
    Place --> PriceCall["Outbound call to seller<br/>purpose: farmer_offer (up to 3 attempts)"]
    Resume --> PriceCall

    PriceCall --> FarmerAns{"Seller answered<br/>within 3 tries?"}
    FarmerAns -- "No" --> FarmerMiss["Mark callback_failed<br/>Send seller SMS + notify buyer<br/>Surface in Escalation Queue"]
    FarmerAns -- "Yes" --> PriceRule["haggle() in code (farmer_price)"]

    PriceRule -- "Accept" --> Confirmed["Order confirmed<br/>Consume reserved stock<br/>Call buyer (buyer_result)"]
    PriceRule -- "Counter (rounds 1 to 2)" --> BuyerCounter["Mark awaiting_buyer<br/>Call buyer (buyer_counter)"]
    PriceRule -- "No deal on round 3" --> PriceEsc["Escalate order<br/>Release reserved stock<br/>Call buyer (buyer_result)<br/>Show in Escalation Queue"]

    BuyerCounter --> BuyerAns{"Buyer answered<br/>within 3 tries?"}
    BuyerAns -- "No" --> BuyerSMS["Send GSM-7 NGN SMS<br/>Track via /sms-status"]
    BuyerAns -- "Yes" --> BuyerRule["buyer_negotiate() in code (buyer_reply)"]
    BuyerRule -- "Accept" --> ConfirmedSeller["Order confirmed<br/>Consume stock & call seller (farmer_result)"]
    BuyerRule -- "Counter (rounds 1 to 2)" --> PriceCall
    BuyerRule -- "No deal on round 3" --> PriceEsc

    Confirmed --> Logistics["Delivery & payment terms (set_order_logistics)<br/>pickup_date, pickup_time, pickup_location, payment_method<br/>Initial proposal forces accept=false"]
    ConfirmedSeller --> Logistics
    Logistics --> LogCall["Call other party<br/>buyer_logistics / farmer_logistics<br/>(3 attempts -> SMS fallback if missed)"]
    LogCall --> LogRule{"Response in<br/>propose_logistics()"}
    LogRule -- "Accept (no changes, valid turn)" --> Done["logistics_status = confirmed<br/>Notify other party<br/>Send receipt SMS to BOTH buyer & seller"]
    LogRule -- "Counter (rounds 1 to 2)" --> LogCall
    LogRule -- "Disagree after 3 rounds" --> LogEsc["logistics_status = escalated<br/>Notify other party<br/>Show in Escalation Queue"]

    Hub -. "Abrupt drop mid order/negotiation" .-> DropCB["Wait VOX_DROP_CALLBACK_DELAY_S<br/>Call back once (dropped_retry=1, 120s cooldown)"]
    DropCB -.-> Voice
    Done --> Dash(["Operator Dashboard (/dashboard)<br/>KPIs, Escalations, Orders, Listings, Call Transcripts"])
    PriceEsc --> Dash
    LogEsc --> Dash
    FarmerMiss --> Dash
```

| Negotiation loop | What is negotiated | Call purposes | Max rounds | If unresolved |
| :--- | :--- | :--- | :--- | :--- |
| **Price** | Price per tonne | `farmer_offer` / `buyer_counter` | 3 | `status = "escalated"`, reserved stock released, Escalation Queue |
| **Delivery & payment** | `pickup_date`, `pickup_time`, `pickup_location`, `payment_method` | `buyer_logistics` / `farmer_logistics` | 3 | `logistics_status = "escalated"`, Escalation Queue |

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
    App->>DB: Lookup caller, active orders & start call_logs
    App-->>Twilio: Instant auto-greeting (0 ms LLM wait)
    App-)LLM: Pre-warm thread in background

    loop Conversation turns (streaming + barge-in)
        User->>Twilio: Speaks
        Twilio->>App: prompt (speech-to-text transcript)
        App->>DB: Save caller message to call_messages
        App->>LLM: add_message / tool outputs (3x retry)
        LLM-->>App: Tool calls or streamed text tokens
        App->>DB: Save tool calls & agent reply
        App-->>Twilio: text tokens (text-to-speech)
        Twilio-->>User: Speaks reply
    end

    Note over App,Twilio: Back-and-forth negotiation (up to 3 rounds each for price and delivery terms)
    App->>Twilio: calls.create (farmer_offer / buyer_counter / buyer_logistics / farmer_logistics / results)
    Twilio->>App: POST /twilio/status (no-answer / busy / failed -> retry x2)

    Note over App,Twilio: SMS fallback after 3 missed buyer or seller calls (+ deal receipt SMS)
    App->>Twilio: messages.create (GSM-7 NGN SMS)
    Twilio->>App: POST /sms-status?recipient=buyer|farmer (delivered / undelivered + ErrorCode)
```

- **Programmable Voice (`POST /voice`)**: Answers inbound calls and outbound callbacks, returning TwiML that hands the call off to ConversationRelay (optionally configured with an ElevenLabs voice via `Eleven_labs_voice_id`).
- **ConversationRelay WebSocket (`/ws`)**: Handles real-time speech-to-text and text-to-speech over a single WebSocket, streams partial LLM replies token by token for low latency, forwards `interrupt` events so callers can barge in naturally, and saves every turn to `call_messages`.
- **Outbound Callbacks (`twilio.calls.create`)**: Drives the 3-round ping-pong negotiation loops and dropped-call reconnects (`dropped_retry=1`). Price negotiation uses `farmer_offer`, `buyer_counter`, `buyer_result`, and `farmer_result`; delivery terms add `buyer_logistics` and `farmer_logistics`.
- **Call Status Tracking (`POST /twilio/status`)**: Watches for `no-answer`, `busy`, `failed`, or `canceled` to trigger up to 2 automatic retries across all buyer and seller callbacks. After 3 failed attempts, `farmer_offer` escalates (`callback_failed`), sends the seller an SMS, and notifies the buyer; every other callback sends an SMS directly to the unreachable party.
- **SMS Fallback, Receipts & Delivery Reports (`POST /sms-status`)**: Sends concise GSM-7 `NGN` updates after 3 missed buyer or seller calls (from `VOX_SMS_FROM` or `TWILIO_NUMBER`), plus confirmation receipts to both parties once price and delivery are agreed. Twilio posts real carrier outcomes (`delivered`, `undelivered`, `failed`) and `ErrorCode` values back to `/sms-status?order_id=...&recipient=buyer|farmer`; failed deliveries log `operator_alert` (and buyer SMS failures surface in the dashboard Escalation Queue).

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
│   │   ├── haggle.py                    # Deterministic price & delivery negotiation rules
│   │   ├── locations.py                 # Nigeria 36 states + FCT, capitals, cities & fuzzy match
│   │   ├── perishability.py             # Crop perishability, shelf life & pickup warnings
│   │   ├── prompts.py                   # BASE_PROMPT, build_greeting(), call_context()
│   │   ├── tools.py                     # Tool schemas & execution handlers
│   │   └── units.py                     # Bags-first produce unit conversion -> tonnes
│   ├── services/
│   │   ├── assistant.py                 # Backboard assistant bootstrap w/ retries
│   │   ├── tasks.py                     # Background task tracking
│   │   └── telephony.py                 # Outbound calls, retries, SMS fallback & receipts
│   ├── routes/
│   │   ├── voice.py                     # /voice, /twilio/status, /sms-status
│   │   ├── relay.py                     # /ws ConversationRelay loop, pre-warm, filler, transcripts
│   │   └── dashboard.py                 # /, /dashboard, /api/dashboard, /api/calls, /api/orders
│   └── static/dashboard.html            # Read-only operator dashboard & transcript modal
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
