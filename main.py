"""Vox: voice marketplace on Twilio ConversationRelay (FastAPI + Gemini), with latency logging.

Run:
  pip install fastapi "uvicorn[standard]" twilio google-genai python-dotenv
  .env: PUBLIC_HOST, TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_NUMBER, GEMINI_API_KEY
  uvicorn vox_server:app --port 8000
Point your Twilio number's Voice webhook at https://$PUBLIC_HOST/voice

Latency events are written as JSON lines to stdout and to vox_events.jsonl.
Summarize them with:  python latency_report.py
"""
import asyncio
import json
import logging
import os
import statistics
import time

from dotenv import load_dotenv
from fastapi import FastAPI, Response, WebSocket, WebSocketDisconnect
from google import genai
from google.genai import types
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
GEMINI_API_KEY = need("GEMINI_API_KEY")
MODEL = os.getenv("VOX_MODEL", "gemini-4-hydrogen")
LANGUAGE = os.getenv("VOX_LANGUAGE", "en-US")  # try en-NG; see ConversationRelay voice docs
LOG_FILE = os.getenv("VOX_LOG_FILE", "vox_events.jsonl")

twilio = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
gemini = genai.Client(api_key=GEMINI_API_KEY)
app = FastAPI()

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
        l = LISTINGS[int(a["listing_id"]) - 1]  # Gemini returns numbers as floats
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


# ---------- 3. Prompt ----------
def system_prompt(s: dict) -> str:
    base = (
        "You are Vox, an automated AI phone assistant for a voice marketplace for farmers and buyers in Nigeria. "
        "This is a phone call: speak in short, plain sentences, no lists or markdown, one question at a time. "
        "Say you are an automated assistant when you greet. Prices are naira per tonne. "
        "Read back names, quantities and prices and get a clear yes before saving anything. "
        "Never invent prices or listings; use the tools. If you mishear twice, say so and move on."
    )
    if s["order_id"]:
        o = ORDERS[s["order_id"]]
        l = LISTINGS[o["listing_id"] - 1]
        return base + (
            f" This is a callback to the farmer who listed {l['crop']}. A buyer wants {o['quantity_tonnes']} tonnes "
            f"at {o['offer']} naira per tonne. Ask if they accept. When they state a price, call farmer_price and "
            "follow the result exactly: accept -> confirm the price and ask about pickup; counter -> offer that price; "
            "escalate -> say a Vox team member will call them. Never offer a price the tool did not give you."
        )
    user = USERS.get(s["phone"])
    if user:
        return base + f" Known caller: {user}. Greet them by name. Sellers list produce; buyers search and order."
    return base + (
        " Unknown caller. Ask permission to save their details, then their name, location, and whether they "
        "sell or buy. Confirm, then call register_caller."
    )


# ---------- 4. WebSocket: the ConversationRelay loop ----------
GEMINI_TOOLS = [
    types.Tool(
        function_declarations=[
            {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]} for t in TOOLS
        ]
    )
]


def gen_config(s: dict) -> types.GenerateContentConfig:
    return types.GenerateContentConfig(
        system_instruction=system_prompt(s),
        tools=GEMINI_TOOLS,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        max_output_tokens=1024,
        thinking_config=types.ThinkingConfig(thinking_level="LOW"),  # default "high" is too slow for a phone call
    )


async def send_text(ws: WebSocket, token: str, last: bool):
    await ws.send_text(json.dumps({"type": "text", "token": token, "last": last}))


async def _respond(ws: WebSocket, s: dict, user_text: str, t_prompt: float, turn: int):
    sid = s["call_sid"]
    s["history"].append(types.Content(role="user", parts=[types.Part(text=user_text)]))
    first_sent, rounds, tools_used, chars = False, 0, [], 0
    while True:
        rounds += 1
        t_req = time.perf_counter()
        first_part_ms = ttft_ms = None
        usage = None
        parts = []
        stream = await gemini.aio.models.generate_content_stream(
            model=MODEL, contents=s["history"], config=gen_config(s)
        )
        connect_ms = ms(t_req)  # request sent and response headers received
        async for chunk in stream:
            usage = chunk.usage_metadata or usage
            if not chunk.candidates or not chunk.candidates[0].content:
                continue
            for p in chunk.candidates[0].content.parts or []:
                parts.append(p)  # keep parts as received (Gemini 3+ needs thought signatures echoed back)
                if first_part_ms is None:
                    first_part_ms = ms(t_req)
                if p.text and not p.thought:
                    if ttft_ms is None:
                        ttft_ms = ms(t_req)
                    if not first_sent:
                        first_sent = True
                        ev("first_token", call_sid=sid, turn=turn, ms_since_prompt=ms(t_prompt))
                        s["first_token_ms"].append(ms(t_prompt))
                    chars += len(p.text)
                    await send_text(ws, p.text, False)
        calls = [p.function_call for p in parts if p.function_call]
        ev(
            "llm_round", call_sid=sid, turn=turn, round=rounds, model=MODEL,
            connect_ms=connect_ms, first_part_ms=first_part_ms, ttft_ms=ttft_ms, total_ms=ms(t_req),
            prompt_tokens=getattr(usage, "prompt_token_count", None),
            output_tokens=getattr(usage, "candidates_token_count", None),
            thought_tokens=getattr(usage, "thoughts_token_count", None),
            tool_calls=len(calls),
        )
        if not parts:
            break
        s["history"].append(types.Content(role="model", parts=parts))
        if not calls:
            break
        responses = []
        for fc in calls:
            t_tool = time.perf_counter()
            out = await run_tool(s, fc.name, dict(fc.args or {}))
            tools_used.append(fc.name)
            ev("tool", call_sid=sid, turn=turn, name=fc.name, ms=ms(t_tool), ok=out.get("ok"))
            responses.append(
                types.Part(function_response=types.FunctionResponse(id=fc.id, name=fc.name, response={"result": out}))
            )
        s["history"].append(types.Content(role="user", parts=responses))
    await send_text(ws, "", True)
    s["t_last_done"] = time.perf_counter()
    ev("turn_done", call_sid=sid, turn=turn, total_ms=ms(t_prompt), rounds=rounds, tools=tools_used, chars=chars)


async def respond(ws: WebSocket, s: dict, user_text: str, t_prompt: float):
    s["turn"] += 1
    turn = s["turn"]
    s["t_turn"] = t_prompt
    try:
        await _respond(ws, s, user_text, t_prompt, turn)
    except asyncio.CancelledError:  # caller interrupted or hung up
        ev("turn_cancelled", call_sid=s["call_sid"], turn=turn, after_ms=ms(t_prompt))
        raise
    except Exception as e:
        ev("turn_error", call_sid=s["call_sid"], turn=turn, after_ms=ms(t_prompt), error=repr(e)[:300])
        try:
            await send_text(ws, "Sorry, I'm having a problem right now. Please call back in a few minutes.", True)
            await ws.send_text(json.dumps({"type": "end"}))
        except Exception:
            pass


def trim_last_assistant(s: dict, spoken: str):
    """After an interruption, keep only what the caller actually heard."""
    if not s["history"] or s["history"][-1].role != "model":
        return
    parts = s["history"][-1].parts or []
    if all(p.text and not p.function_call for p in parts):
        s["history"][-1] = types.Content(role="model", parts=[types.Part(text=spoken or "(interrupted)")])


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
                    "history": [],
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
                ev(
                    "interrupt", call_sid=s["call_sid"], turn=s["turn"],
                    after_turn_start_ms=ms(s["t_turn"]) if s["t_turn"] else None,
                    spoken_chars=len(msg.get("utteranceUntilInterrupt", "")),
                )
                if s["task"] and not s["task"].done():
                    s["task"].cancel()
                trim_last_assistant(s, msg.get("utteranceUntilInterrupt", ""))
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