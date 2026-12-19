"""Vox: voice marketplace on Twilio ConversationRelay (FastAPI + Backboard, streaming), with latency logging.

Run:
  pip install fastapi "uvicorn[standard]" twilio backboard-sdk python-dotenv
  .env: PUBLIC_HOST, TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_NUMBER, BACKBOARD_API_KEY
  uvicorn vox_server:app --port 8000
Point your Twilio number's Voice webhook at https://$PUBLIC_HOST/voice

Set VOX_STREAM=0 to fall back to non-streaming replies (default is streaming).
Latency events are written as JSON lines to stdout and to vox_events.jsonl.
Summarize them with:  python latency_report.py
"""
import asyncio
import json
import logging
import os
import statistics
import time
from contextlib import asynccontextmanager

from backboard import BackboardAPIError, BackboardClient, ToolCall
from dotenv import load_dotenv
from fastapi import FastAPI, Response, WebSocket, WebSocketDisconnect
from twilio.rest import Client

load_dotenv(override=True)  # the .env file wins over stale shell variables


def need(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing environment variable: {name}")
    return value


PUBLIC_HOST = need("PUBLIC_HOST")  # e.g. abc123.ngrok.app, no https://
TWILIO_NUMBER = need("TWILIO_NUMBER")
TWILIO_ACCOUNT_SID = need("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = need("TWILIO_AUTH_TOKEN")
BACKBOARD_API_KEY = need("BACKBOARD_API_KEY")
PROVIDER = os.getenv("VOX_LLM_PROVIDER", "openai")
MODEL = os.getenv("VOX_MODEL", "gpt-4o-mini")
LANGUAGE = os.getenv("VOX_LANGUAGE", "en-US")  # try en-NG; see ConversationRelay voice docs
LOG_FILE = os.getenv("VOX_LOG_FILE", "vox_events.jsonl")
STREAM = os.getenv("VOX_STREAM", "1") == "1"
MAX_TOOL_ROUNDS = 4

twilio = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
bb = BackboardClient(api_key=BACKBOARD_API_KEY, timeout=20)
ASSISTANT_ID: str | None = None


@asynccontextmanager
async def lifespan(_app):
    """Create (or update) the Backboard assistant once at startup; each call gets its own thread."""
    global ASSISTANT_ID
    t0 = time.perf_counter()
    existing = await bb.list_assistants(name="Vox", limit=1)
    if existing:
        a = await bb.update_assistant(existing[0].assistant_id, system_prompt=BASE_PROMPT, tools=BB_TOOLS)
    else:
        a = await bb.create_assistant(name="Vox", system_prompt=BASE_PROMPT, tools=BB_TOOLS)
    ASSISTANT_ID = str(a.assistant_id)
    ev("assistant_ready", assistant_id=ASSISTANT_ID, reused=bool(existing), ms=ms(t0))
    yield
    await bb.aclose()


app = FastAPI(lifespan=lifespan)

# In-memory store for the demo. Swap for SQLite/Postgres once the calls work.
USERS: dict[str, dict] = {}  # phone -> {name, location, role}
LISTINGS: list[dict] = []  # id == index + 1
ORDERS: dict[int, dict] = {}
_bg: set = set()


# ---------- Latency logging ----------
log = logging.getLogger("vox")
log.setLevel(logging.INFO)
log.propagate = False
for _h in (logging.StreamHandler(), logging.FileHandler(LOG_FILE, encoding="utf-8")):
    _h.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_h)


def ev(event: str, **fields):
    """One JSON line per event. 'ts' is wall-clock time, so events line up with Twilio's call logs."""
    log.info(json.dumps({"ts": round(time.time(), 3), "event": event, **fields}, default=str))


def ms(t0: float) -> int:
    """Milliseconds since t0 (a time.perf_counter() value)."""
    return round((time.perf_counter() - t0) * 1000)


def mask(phone: str | None) -> str:
    return "***" + phone[-4:] if phone else "?"


# ---------- 1. TwiML: connect the call to ConversationRelay ----------
@app.api_route("/voice", methods=["GET", "POST"])
async def voice(order_id: int | None = None):
    ev("voice_webhook", order_id=order_id)
    params = f'<Parameter name="order_id" value="{order_id}"/>' if order_id else ""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?><Response><Connect>'
        f'<ConversationRelay url="wss://{PUBLIC_HOST}/ws" language="{LANGUAGE}">'
        f"{params}</ConversationRelay></Connect></Response>"
    )
    return Response(xml, media_type="text/xml")


async def call_farmer(order_id: int):
    """Outbound call into the same /voice endpoint, with the order as context."""
    phone = LISTINGS[ORDERS[order_id]["listing_id"] - 1]["phone"]
    t0 = time.perf_counter()
    try:
        call = await asyncio.to_thread(
            twilio.calls.create,
            to=phone,
            from_=TWILIO_NUMBER,
            url=f"https://{PUBLIC_HOST}/voice?order_id={order_id}",
        )
    except Exception as e:
        ev("twilio_calls_create_error", order_id=order_id, ms=ms(t0), error=repr(e)[:300])
        return
    ORDERS[order_id]["t_created"] = time.perf_counter()
    ev("twilio_calls_create", order_id=order_id, ms=ms(t0), call_sid=getattr(call, "sid", None), to=mask(phone))


# ---------- 2. Business rules live in code, not in the LLM ----------
def haggle(order: dict, farmer_price: float) -> dict:
    order["rounds"] += 1
    cap = order["buyer_max"]
    if farmer_price <= order["offer"]:
        order["status"] = "confirmed"
        return {"action": "accept", "price": farmer_price}
    if farmer_price <= cap and order["rounds"] >= 2:  # don't cave in round 1
        order["status"] = "confirmed"
        return {"action": "accept", "price": farmer_price}
    if order["rounds"] >= 3 and farmer_price > cap:
        order["status"] = "escalated"
        return {"action": "escalate"}
    counter = min(cap, round((order["offer"] + farmer_price) / 2, -3))
    order["offer"] = counter
    return {"action": "counter", "price": counter}


TOOLS = [
    {
        "name": "register_caller",
        "description": "Save a new caller's profile after they confirm the details.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "location": {"type": "string"},
                "role": {"type": "string", "enum": ["seller", "buyer"]},
            },
            "required": ["name", "location", "role"],
        },
    },
    {
        "name": "create_listing",
        "description": "List produce for sale. Prices are naira per tonne.",
        "input_schema": {
            "type": "object",
            "properties": {
                "crop": {"type": "string"},
                "quantity_tonnes": {"type": "number"},
                "asking_price": {"type": "number"},
                "min_price": {"type": "number"},
            },
            "required": ["crop", "quantity_tonnes", "asking_price", "min_price"],
        },
    },
    {
        "name": "search_listings",
        "description": "Find available listings for a crop. Returns the 3 cheapest.",
        "input_schema": {
            "type": "object",
            "properties": {"crop": {"type": "string"}},
            "required": ["crop"],
        },
    },
    {
        "name": "place_order",
        "description": "Place a buyer's order. Triggers a call to the farmer.",
        "input_schema": {
            "type": "object",
            "properties": {
                "listing_id": {"type": "integer"},
                "quantity_tonnes": {"type": "number"},
                "offer_price": {"type": "number"},
                "max_price": {"type": "number"},
            },
            "required": ["listing_id", "quantity_tonnes", "offer_price", "max_price"],
        },
    },
    {
        "name": "farmer_price",
        "description": "Farmer callback only: report the price the farmer just stated.",
        "input_schema": {
            "type": "object",
            "properties": {"price": {"type": "number"}},
            "required": ["price"],
        },
    },
]

# Backboard takes OpenAI-style tool definitions
BB_TOOLS = [
    {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
    for t in TOOLS
]


async def run_tool(s: dict, name: str, a: dict) -> dict:
    phone = s["phone"]
    if name == "register_caller":
        USERS[phone] = dict(a)
        return {"ok": True}
    if name == "create_listing":
        if phone not in USERS:
            return {"ok": False, "reason": "caller not registered"}
        lid = len(LISTINGS) + 1
        LISTINGS.append({"id": lid, "phone": phone, "location": USERS[phone]["location"], **a})
        return {"ok": True, "listing_id": lid}
    if name == "search_listings":
        hits = [l for l in LISTINGS if a["crop"].lower() in l["crop"].lower()]
        hits.sort(key=lambda l: l["asking_price"])
        return {  # never expose min_price to buyers
            "results": [
                {
                    "listing_id": l["id"],
                    "farmer": USERS[l["phone"]]["name"],
                    "location": l["location"],
                    "quantity_tonnes": l["quantity_tonnes"],
                    "asking_price": l["asking_price"],
                }
                for l in hits[:3]
            ]
        }
    if name == "place_order":
        l = LISTINGS[int(a["listing_id"]) - 1]
        if a["max_price"] < l["min_price"]:
            return {"ok": False, "reason": "price too low for this seller"}
        oid = len(ORDERS) + 1
        ORDERS[oid] = {
            "listing_id": l["id"], "buyer_phone": phone, "quantity_tonnes": a["quantity_tonnes"],
            "offer": a["offer_price"], "buyer_max": a["max_price"], "rounds": 0, "status": "pending",
        }
        t = asyncio.create_task(call_farmer(oid))
        _bg.add(t)
        t.add_done_callback(_bg.discard)
        return {"ok": True, "order_id": oid}
    if name == "farmer_price":
        # TODO: when status becomes confirmed/escalated, call the buyer back.
        return haggle(ORDERS[s["order_id"]], a["price"])
    return {"ok": False, "reason": "unknown tool"}


# ---------- 3. Prompts ----------
# The assistant's system prompt is fixed at startup. Per-call context goes in the first message of each thread.
BASE_PROMPT = (
    "You are Vox, an automated AI phone assistant for a voice marketplace for farmers and buyers in Nigeria. "
    "This is a phone call: speak in short, plain sentences, no lists or markdown, one question at a time. "
    "Say you are an automated assistant when you greet. Prices are naira per tonne. "
    "Read back names, quantities and prices and get a clear yes before saving anything. "
    "Never invent prices or listings; use the tools. If you mishear twice, say so and move on. "
    "The first message of each call starts with a CALL CONTEXT block that tells you who is calling and what to do. "
    "Farmer callbacks: when the farmer states a price, call farmer_price and follow the result exactly: "
    "accept -> confirm the price and ask about pickup; counter -> offer that price; "
    "escalate -> say a Vox team member will call them. Never offer a price the tool did not give you."
)


def call_context(s: dict) -> str:
    if s["order_id"]:
        o = ORDERS[s["order_id"]]
        l = LISTINGS[o["listing_id"] - 1]
        return (
            f"CALL CONTEXT: outbound callback to the farmer who listed {l['crop']}. A buyer wants "
            f"{o['quantity_tonnes']} tonnes at {o['offer']} naira per tonne. Ask if they accept."
        )
    user = USERS.get(s["phone"])
    if user:
        return (
            f"CALL CONTEXT: inbound call from a known caller: {user}. Greet them by name. "
            "Sellers list produce; buyers search and order."
        )
    return (
        "CALL CONTEXT: inbound call from an unknown caller. Ask permission to save their details, then their "
        "name, location, and whether they sell or buy. Confirm, then call register_caller."
    )


# ---------- 4. WebSocket: the ConversationRelay loop (Backboard, streaming or not) ----------
async def send_text(ws: WebSocket, token: str, last: bool):
    await ws.send_text(json.dumps({"type": "text", "token": token, "last": last}))


def msg_field(resp, key: str):
    return resp.messages[-1].get(key) if resp.messages else None


async def emit(ws: WebSocket, s: dict, tok: str, state: dict, t_prompt: float, turn: int):
    """Send one piece of reply text to Twilio and record time-to-first-word."""
    if not state["first_sent"]:
        state["first_sent"] = True
        first_ms = ms(t_prompt)
        s["first_token_ms"].append(first_ms)
        ev("first_token", call_sid=s["call_sid"], turn=turn, ms_since_prompt=first_ms)
    state["chars"] += len(tok)
    await send_text(ws, tok, False)


def extract_tool_calls(e: dict) -> list:
    """Backboard's streaming tool-call event shape is undocumented, so look in the usual places."""
    raw = e.get("tool_calls")
    if not raw and isinstance(e.get("message"), dict):
        raw = e["message"].get("tool_calls")
    if not raw:
        for m in e.get("messages") or []:
            if isinstance(m, dict) and m.get("tool_calls"):
                raw = m["tool_calls"]
    calls = []
    for tc in raw if isinstance(raw, list) else []:
        try:
            calls.append(ToolCall.model_validate(tc))
        except Exception:
            ev("tool_call_parse_error", sample=str(tc)[:300])
    return calls


async def consume_stream(ws, s, events, state, t_prompt, turn, t_req):
    """Forward text deltas to Twilio as they arrive. Returns (tool_calls, ttft_ms, usage)."""
    calls, usage, seen, ttft = [], {}, set(), None
    try:
        async for e in events:
            if not isinstance(e, dict):
                continue
            if e.get("run_id"):
                s["pending_run"] = e["run_id"]
            for k in ("input_tokens", "output_tokens"):
                if e.get(k) is not None:
                    usage[k] = e[k]
            et = e.get("type")
            if et == "content_streaming":
                tok = e.get("content") or ""
                if tok:
                    if ttft is None:
                        ttft = ms(t_req)
                    await emit(ws, s, tok, state, t_prompt, turn)
                continue
            found = extract_tool_calls(e)
            if found:
                calls = found
            if et not in seen and et != "reasoning_streaming":
                seen.add(et)  # discovery log: shows the real event shapes on your first tool turn
                ev("stream_event", call_sid=s["call_sid"], turn=turn, type=et, keys=sorted(e)[:15],
                   has_tool_calls=bool(found))
    except BackboardAPIError as err:
        # The SDK raises when a run ends in a non-completed state, which a tool-call stop can look like.
        if not (calls and "requires_action" in str(err).lower()):
            raise
        ev("stream_ended_requires_action", call_sid=s["call_sid"], turn=turn)
    return calls, ttft, usage


async def _respond(ws: WebSocket, s: dict, user_text: str, t_prompt: float, turn: int):
    sid = s["call_sid"]
    if s["pending_run"]:  # a previous turn was cancelled mid-run (cancel_run is idempotent)
        t0 = time.perf_counter()
        try:
            await bb.cancel_run(s["thread_id"], s["pending_run"])
            ev("cancel_run", call_sid=sid, turn=turn, ms=ms(t0))
        except Exception as e:
            ev("cancel_run_error", call_sid=sid, turn=turn, ms=ms(t0), error=repr(e)[:300])
        s["pending_run"] = None
    if not s["thread_id"]:
        t0 = time.perf_counter()
        thread = await bb.create_thread(ASSISTANT_ID)
        s["thread_id"] = str(thread.thread_id)
        ev("create_thread", call_sid=sid, ms=ms(t0))
        user_text = f"{call_context(s)}\n\n{user_text}"
    if s["heard"] is not None:
        user_text = f'(You were interrupted. The caller only heard: "{s["heard"]}")\n{user_text}'
        s["heard"] = None

    state = {"first_sent": False, "chars": 0}
    rounds, tools_used, outputs = 0, [], None
    while True:
        rounds += 1
        t_req = time.perf_counter()
        tid = s["thread_id"]
        if STREAM:
            if outputs is None:
                events = await bb.add_message(
                    thread_id=tid, content=user_text, llm_provider=PROVIDER, model_name=MODEL, stream=True
                )
            else:
                events = await bb.submit_tool_outputs_simple(thread_id=tid, tool_outputs=outputs, stream=True)
            calls, ttft, usage = await consume_stream(ws, s, events, state, t_prompt, turn, t_req)
        else:
            if outputs is None:
                resp = await bb.add_message(
                    thread_id=tid, content=user_text, llm_provider=PROVIDER, model_name=MODEL, stream=False
                )
            else:
                resp = await bb.submit_tool_outputs_simple(thread_id=tid, tool_outputs=outputs, stream=False)
            calls = (resp.tool_calls or []) if resp.status == "REQUIRES_ACTION" else []
            if calls and resp.run_id:
                s["pending_run"] = resp.run_id
            usage = {"input_tokens": msg_field(resp, "input_tokens"), "output_tokens": msg_field(resp, "output_tokens")}
            ttft = None
            if resp.content:
                await emit(ws, s, resp.content, state, t_prompt, turn)
        ev(
            "llm_round", call_sid=sid, turn=turn, round=rounds, provider=PROVIDER, model=MODEL, stream=STREAM,
            ttft_ms=ttft, total_ms=ms(t_req), tool_calls=len(calls), **usage,
        )
        if not calls or rounds > MAX_TOOL_ROUNDS:
            if not calls:
                s["pending_run"] = None  # run finished normally
            break
        outputs = []
        for tc in calls:
            t_tool = time.perf_counter()
            out = await run_tool(s, tc.function.name, tc.function.parsed_arguments)
            tools_used.append(tc.function.name)
            ev("tool", call_sid=sid, turn=turn, name=tc.function.name, ms=ms(t_tool), ok=out.get("ok"))
            outputs.append({"tool_call_id": tc.id, "output": json.dumps(out)})

    if state["chars"] == 0:
        await emit(ws, s, "Sorry, I did not catch that. Could you say it again?", state, t_prompt, turn)
        ev("empty_reply", call_sid=sid, turn=turn)
    await send_text(ws, "", True)
    s["t_last_done"] = time.perf_counter()
    ev("turn_done", call_sid=sid, turn=turn, total_ms=ms(t_prompt), rounds=rounds, tools=tools_used, chars=state["chars"])


async def respond(ws: WebSocket, s: dict, user_text: str, t_prompt: float):
    s["turn"] += 1
    turn = s["turn"]
    s["t_turn"] = t_prompt
    try:
        await _respond(ws, s, user_text, t_prompt, turn)
    except asyncio.CancelledError:  # caller sent a new prompt or hung up
        ev("turn_cancelled", call_sid=s["call_sid"], turn=turn, after_ms=ms(t_prompt))
        raise
    except Exception as e:
        ev("turn_error", call_sid=s["call_sid"], turn=turn, after_ms=ms(t_prompt), error=repr(e)[:300])
        try:
            await send_text(ws, "Sorry, I'm having a problem right now. Please call back in a few minutes.", True)
            await ws.send_text(json.dumps({"type": "end"}))
        except Exception:
            pass


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    s = None
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            kind = msg["type"]
            if kind == "setup":
                oid = (msg.get("customParameters") or {}).get("order_id")
                s = {
                    "phone": msg["to"] if oid else msg["from"],  # outbound: farmer is the "to"
                    "order_id": int(oid) if oid else None,
                    "call_sid": msg.get("callSid"),
                    "thread_id": None,
                    "pending_run": None,
                    "heard": None,
                    "task": None,
                    "turn": 0,
                    "t_start": time.perf_counter(),
                    "t_turn": None,
                    "t_last_done": None,
                    "first_token_ms": [],
                }
                fields = {}
                if oid and ORDERS[s["order_id"]].get("t_created"):
                    # API accepted the call -> WebSocket connected: ringing + answer + Twilio connect time
                    fields["ring_to_connect_ms"] = ms(ORDERS[s["order_id"]]["t_created"])
                ev(
                    "call_setup", call_sid=s["call_sid"], direction="outbound" if oid else "inbound",
                    caller=mask(s["phone"]), **fields,
                )
                s["task"] = asyncio.create_task(
                    respond(ws, s, "(The call just connected. Greet the caller.)", time.perf_counter())
                )
            elif kind == "prompt" and s:
                t = time.perf_counter()
                gap = round((t - s["t_last_done"]) * 1000) if s["t_last_done"] else None
                # gap = agent finished -> caller's next transcript arrived. Includes the caller listening,
                # speaking and Twilio's speech-to-text, so it is not pure network latency.
                ev(
                    "prompt", call_sid=s["call_sid"], turn=s["turn"] + 1, chars=len(msg.get("voicePrompt", "")),
                    lang=msg.get("lang"), gap_since_agent_done_ms=gap,
                )
                if s["task"] and not s["task"].done():
                    s["task"].cancel()
                s["task"] = asyncio.create_task(respond(ws, s, msg["voicePrompt"], t))
            elif kind == "interrupt" and s:
                spoken = msg.get("utteranceUntilInterrupt", "")
                ev(
                    "interrupt", call_sid=s["call_sid"], turn=s["turn"],
                    after_turn_start_ms=ms(s["t_turn"]) if s["t_turn"] else None, spoken_chars=len(spoken),
                )
                if s["task"] and not s["task"].done():
                    s["task"].cancel()
                s["heard"] = spoken  # Backboard keeps the history server-side, so tell the model on the next turn
            elif kind == "error":
                ev("relay_error", call_sid=s["call_sid"] if s else None, detail=msg)
    except WebSocketDisconnect:
        pass
    finally:
        if s:
            if s["task"]:
                s["task"].cancel()
            ft = s["first_token_ms"]
            ev(
                "call_end", call_sid=s["call_sid"], duration_s=round(time.perf_counter() - s["t_start"], 1),
                turns=s["turn"], first_token_p50_ms=round(statistics.median(ft)) if ft else None,
                first_token_max_ms=max(ft) if ft else None,
            )

@app.get("/")
async def root():
    return {"message": "Server working"}

