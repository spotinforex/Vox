"""WebSocket ConversationRelay loop powered by Backboard (streaming or non-streaming)."""
from __future__ import annotations

import asyncio
import json
import statistics
import time

from backboard import BackboardAPIError, ToolCall
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from vox import config
from vox.domain.prompts import build_greeting, call_context
from vox.domain.tools import run_tool
from vox.domain.text_cleaner import clean_for_speech
from vox.logging_utils import ev, mask, ms
from vox.services.assistant import ensure_assistant
from vox.services.tasks import spawn_bg, t_created_mono
from vox.services.telephony import call_back_dropped

SERIOUS_START_TOOLS = {
    "search_listings",
    "create_listing",
    "update_listing",
    "place_order",
    "resume_negotiation",
    "set_order_logistics",
    "farmer_price",
    "buyer_reply",
}
SERIOUS_DONE_TOOLS = {
    "create_listing",
    "update_listing",
    "place_order",
    "farmer_price",
    "buyer_reply",
    "set_order_logistics",
    "cancel_listing",
    "cancel_order",
}
SERIOUS_ORDER_PURPOSES = {"farmer_offer", "buyer_counter", "buyer_logistics", "farmer_logistics"}


def _should_call_back_on_drop(s: dict) -> bool:
    """Only reconnect if the call dropped abruptly during serious order/negotiation/delivery talk."""
    if not s.get("phone"):
        return False
    if s.get("browser_call") and not str(s.get("phone")).startswith("+"):
        return False
    if s.get("dropped_retry"):  # never loop reconnect callbacks
        return False
    if s.get("ended_cleanly") or s.get("serious_completed"):
        return False
    if int(s.get("turn") or 0) < 1:  # ignore hangup on initial hello/greeting
        return False

    oid = s.get("order_id")
    purpose = s.get("purpose") or "inbound"
    if oid and purpose in SERIOUS_ORDER_PURPOSES:
        order = config.store.get_order(oid)
        if not order:
            return False
        if purpose == "farmer_offer":
            return order.get("status") in ("pending", "calling", "calling_farmer", "negotiating")
        if purpose == "buyer_counter":
            return order.get("status") == "awaiting_buyer"
        if purpose == "buyer_logistics":
            return order.get("logistics_status") == "awaiting_buyer"
        if purpose == "farmer_logistics":
            return order.get("logistics_status") == "awaiting_farmer"
    return bool(s.get("serious_active"))

router = APIRouter()


async def send_text(ws: WebSocket, token: str, last: bool) -> None:
    await ws.send_text(json.dumps({"type": "text", "token": clean_for_speech(token), "last": last}))


def msg_field(resp, key: str):
    return resp.messages[-1].get(key) if resp.messages else None


def _safe_transcript(fn, *args, **kwargs) -> None:
    """Persist transcript events without ever crashing a live voice call."""
    try:
        fn(*args, **kwargs)
    except Exception as err:
        ev("transcript_error", error=repr(err)[:200])


async def emit(ws: WebSocket, s: dict, tok: str, state: dict, t_prompt: float, turn: int) -> None:
    """Send one piece of reply text to Twilio and record time-to-first-word."""
    tok = clean_for_speech(tok)  
    if not state["first_sent"]:
        state["first_sent"] = True
        first_ms = ms(t_prompt)
        s["first_token_ms"].append(first_ms)
        ev("first_token", call_sid=s["call_sid"], turn=turn, ms_since_prompt=first_ms)
    state["chars"] += len(tok)
    state.setdefault("text_parts", []).append(tok)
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


async def consume_stream(ws: WebSocket, s: dict, events, state: dict, t_prompt: float, turn: int, t_req: float):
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
            # Only collect tool calls when Backboard is actually waiting for tool output.
            # Completed run_ended events echo historical tool_calls, which caused duplicate submits & replays.
            is_action_event = et == "tool_submit_required" or (
                et == "run_ended" and str(e.get("status", "")).upper() == "REQUIRES_ACTION"
            )
            found = extract_tool_calls(e) if is_action_event else []
            if found:
                calls = found
            if et not in seen and et != "reasoning_streaming":
                seen.add(et)  # discovery log: shows the real event shapes on your first tool turn
                ev(
                    "stream_event",
                    call_sid=s["call_sid"],
                    turn=turn,
                    type=et,
                    keys=sorted(e)[:15],
                    has_tool_calls=bool(found),
                )
    except BackboardAPIError as err:
        # The SDK raises when a run ends in a non-completed state, which a tool-call stop can look like.
        if not (calls and "requires_action" in str(err).lower()):
            raise
        ev("stream_ended_requires_action", call_sid=s["call_sid"], turn=turn)
    return calls, ttft, usage


LLM_TURN_RETRIES = 3
LLM_RETRY_BASE_S = 0.4
FILLER_DELAY_S = 2.0


async def _ensure_thread(s: dict, turn: int) -> bool:
    """Return True if this call just created/attached the thread (so caller should prepend CALL CONTEXT)."""
    sid = s["call_sid"]
    if s["thread_id"]:
        return False
    # If setup kicked off background pre-warming, wait for it instead of creating a second thread.
    pw = s.get("thread_task")
    if pw is not None:
        try:
            await pw
        except Exception:
            pass
        s["thread_task"] = None
        if s["thread_id"]:
            return True
    if not config.ASSISTANT_ID:
        ready = await ensure_assistant(max_attempts=2, base_s=0.5)
        if not ready:
            raise RuntimeError("LLM assistant is temporarily unavailable")
    t0 = time.perf_counter()
    thread = await _retry_llm(
        "create_thread",
        sid,
        turn,
        lambda: config.bb.create_thread(config.ASSISTANT_ID),
    )
    s["thread_id"] = str(thread.thread_id)
    ev("create_thread", call_sid=sid, ms=ms(t0), prewarmed=False)
    return True


async def _prewarm_thread(s: dict) -> None:
    """Create the Backboard thread while the caller listens to the instant auto-greeting."""
    if s.get("thread_id") or not config.ASSISTANT_ID:
        return
    t0 = time.perf_counter()
    try:
        thread = await config.bb.create_thread(config.ASSISTANT_ID)
        s["thread_id"] = str(thread.thread_id)
        ev("create_thread", call_sid=s["call_sid"], ms=ms(t0), prewarmed=True)
    except asyncio.CancelledError:
        raise
    except Exception as err:
        ev("prewarm_thread_error", call_sid=s["call_sid"], ms=ms(t0), error=repr(err)[:200])


async def _maybe_send_filler(ws: WebSocket, s: dict, state: dict, turn: int) -> None:
    """Speak a brief natural filler if the LLM/tool round hasn't emitted text after FILLER_DELAY_S."""
    try:
        await asyncio.sleep(FILLER_DELAY_S)
        if not state["first_sent"] and not state.get("filler_sent"):
            state["filler_sent"] = True
            filler = "Just a moment. "
            await send_text(ws, filler, False)
            ev("latency_filler", call_sid=s["call_sid"], turn=turn, after_ms=round(FILLER_DELAY_S * 1000))
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


def _is_retryable_llm_error(err: Exception) -> bool:
    if isinstance(err, asyncio.CancelledError):
        return False
    msg = repr(err).lower()
    if any(code in msg for code in ("402", "payment required", "401", "403", "400", "invalid api key")):
        return False
    return isinstance(err, (BackboardAPIError, OSError, asyncio.TimeoutError)) or any(
        tok in msg for tok in ("connection", "timeout", "502", "503", "504", "500", "temporarily unavailable")
    )


async def _retry_llm(op: str, sid: str | None, turn: int, fn, can_retry=None):
    for attempt in range(1, LLM_TURN_RETRIES + 1):
        try:
            return await fn()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            allow = (can_retry() if can_retry else True) and _is_retryable_llm_error(err)
            if not allow or attempt >= LLM_TURN_RETRIES:
                raise
            delay = LLM_RETRY_BASE_S * attempt
            ev(
                "llm_retry",
                call_sid=sid,
                turn=turn,
                op=op,
                attempt=attempt,
                max_attempts=LLM_TURN_RETRIES,
                delay_s=delay,
                error=repr(err)[:300],
            )
            await asyncio.sleep(delay)


async def _respond(ws: WebSocket, s: dict, user_text: str, t_prompt: float, turn: int) -> None:
    sid = s["call_sid"]
    if s["pending_run"]:  # a previous turn was cancelled mid-run (cancel_run is idempotent)
        t0 = time.perf_counter()
        try:
            await config.bb.cancel_run(s["thread_id"], s["pending_run"])
            ev("cancel_run", call_sid=sid, turn=turn, ms=ms(t0))
        except Exception as e:
            ev("cancel_run_error", call_sid=sid, turn=turn, ms=ms(t0), error=repr(e)[:300])
        s["pending_run"] = None
    if not s["context_sent"]:
        await _ensure_thread(s, turn)
        ctx = call_context(s)
        if s.get("auto_greeted"):
            ctx += f'\n(You ALREADY opened the call by saying: "{s["auto_greeted"]}". Do NOT greet again—continue directly from the caller\'s reply below.)'
        user_text = f"{ctx}\n\n{user_text}"
        s["context_sent"] = True
    if s["heard"] is not None:
        user_text = f'(You were interrupted. The caller only heard: "{s["heard"]}")\n{user_text}'
        s["heard"] = None

    state = {"first_sent": False, "filler_sent": False, "chars": 0, "text_parts": []}
    rounds, tools_used, outputs, submitted_ids = 0, [], None, set()
    filler_task = spawn_bg(_maybe_send_filler(ws, s, state, turn))
    try:
        while True:
            rounds += 1
            t_req = time.perf_counter()
            tid = s["thread_id"]
            op_name = "add_message" if outputs is None else "submit_tool_outputs"

            async def _call_round():
                if config.STREAM:
                    if outputs is None:
                        events = await config.bb.add_message(
                            thread_id=tid,
                            content=user_text,
                            llm_provider=config.PROVIDER,
                            model_name=config.MODEL,
                            stream=True,
                        )
                    else:
                        events = await config.bb.submit_tool_outputs_simple(
                            thread_id=tid, tool_outputs=outputs, stream=True
                        )
                    return await consume_stream(ws, s, events, state, t_prompt, turn, t_req)

                if outputs is None:
                    resp = await config.bb.add_message(
                        thread_id=tid,
                        content=user_text,
                        llm_provider=config.PROVIDER,
                        model_name=config.MODEL,
                        stream=False,
                    )
                else:
                    resp = await config.bb.submit_tool_outputs_simple(
                        thread_id=tid, tool_outputs=outputs, stream=False
                    )
                r_calls = (resp.tool_calls or []) if resp.status == "REQUIRES_ACTION" else []
                if r_calls and resp.run_id:
                    s["pending_run"] = resp.run_id
                r_usage = {
                    "input_tokens": msg_field(resp, "input_tokens"),
                    "output_tokens": msg_field(resp, "output_tokens"),
                }
                if resp.content:
                    await emit(ws, s, resp.content, state, t_prompt, turn)
                return r_calls, None, r_usage

            calls, ttft, usage = await _retry_llm(
                op_name,
                sid,
                turn,
                _call_round,
                can_retry=lambda: not state["first_sent"],
            )
            ev(
                "llm_round",
                call_sid=sid,
                turn=turn,
                round=rounds,
                provider=config.PROVIDER,
                model=config.MODEL,
                stream=config.STREAM,
                ttft_ms=ttft,
                total_ms=ms(t_req),
                tool_calls=len(calls),
                **usage,
            )
            # Guard against duplicate tool_call_id replays across rounds in the same turn.
            calls = [tc for tc in calls if tc.id not in submitted_ids]
            if not calls or rounds > config.MAX_TOOL_ROUNDS:
                if not calls:
                    s["pending_run"] = None  # run finished normally
                break
            outputs = []
            for tc in calls:
                submitted_ids.add(tc.id)
                t_tool = time.perf_counter()
                out = await run_tool(s, tc.function.name, tc.function.parsed_arguments)
                tools_used.append(tc.function.name)
                if tc.function.name in SERIOUS_START_TOOLS:
                    s["serious_active"] = True
                if tc.function.name in SERIOUS_DONE_TOOLS and out.get("ok") is True:
                    s["serious_completed"] = True
                linked_oid = out.get("order_id") or s.get("order_id")
                if linked_oid and out.get("ok") is not False:
                    _safe_transcript(config.store.link_call_to_order, sid, int(linked_oid))
                _safe_transcript(
                    config.store.append_call_message,
                    sid,
                    "tool",
                    f"{tc.function.name}({json.dumps(tc.function.parsed_arguments, default=str)}) -> {json.dumps(out, default=str)}",
                    turn,
                )
                ev(
                    "tool",
                    call_sid=sid,
                    turn=turn,
                    name=tc.function.name,
                    ms=ms(t_tool),
                    ok=out.get("ok"),
                    reason=out.get("reason") if out.get("ok") is False else None,
                )
                outputs.append({"tool_call_id": tc.id, "output": json.dumps(out)})

        if state["chars"] == 0:
            s["mishear_count"] += 1
            if s["mishear_count"] >= 2:
                fallback = "Sorry, I still couldn't catch that. Let's move on."
                s["mishear_count"] = 0
            else:
                fallback = "Sorry, I did not catch that. Could you say it again?"
            await emit(ws, s, fallback, state, t_prompt, turn)
            ev("empty_reply", call_sid=sid, turn=turn, mishear_count=s["mishear_count"])
        else:
            s["mishear_count"] = 0
        await send_text(ws, "", True)
        reply_text = "".join(state.get("text_parts") or []).strip()
        if reply_text:
            _safe_transcript(config.store.append_call_message, sid, "agent", reply_text, turn)
        s["t_last_done"] = time.perf_counter()
        ev("turn_done", call_sid=sid, turn=turn, total_ms=ms(t_prompt), rounds=rounds, tools=tools_used, chars=state["chars"])
    finally:
        filler_task.cancel()


async def respond(ws: WebSocket, s: dict, user_text: str, t_prompt: float) -> None:
    s["turn"] += 1
    turn = s["turn"]
    s["t_turn"] = t_prompt
    try:
        await _respond(ws, s, user_text, t_prompt, turn)
    except asyncio.CancelledError:  # caller sent a new prompt or hung up
        ev("turn_cancelled", call_sid=s["call_sid"], turn=turn, after_ms=ms(t_prompt))
        raise
    except Exception as e:
        s["ended_cleanly"] = True
        ev("turn_error", call_sid=s["call_sid"], turn=turn, after_ms=ms(t_prompt), error=repr(e)[:300])
        try:
            await send_text(ws, "Sorry, I'm having a problem right now. Please call back in a few minutes.", True)
            await ws.send_text(json.dumps({"type": "end"}))
        except Exception:
            pass


@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    s = None
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                ev("relay_error", call_sid=s["call_sid"] if s else None, detail="invalid JSON from relay")
                continue
            kind = msg.get("type")
            if kind == "setup":
                cp = msg.get("customParameters") or {}
                oid = cp.get("order_id")
                purpose = cp.get("purpose") or ("farmer_offer" if oid else "inbound")
                dropped_retry = str(cp.get("dropped_retry") or "") in ("1", "true", "True")
                caller_phone = str(cp.get("caller_phone") or "").strip() or None
                is_outbound = bool(oid) or dropped_retry or msg.get("from") == config.TWILIO_NUMBER
                s = {
                    "phone": caller_phone or (msg.get("to") if is_outbound else msg.get("from")),  # outbound: recipient is the "to"
                    "order_id": int(oid) if oid else None,
                    "purpose": purpose,
                    "dropped_retry": dropped_retry,
                    "browser_call": bool(caller_phone),
                    "serious_active": bool(oid and purpose in SERIOUS_ORDER_PURPOSES),
                    "serious_completed": False,
                    "ended_cleanly": False,
                    "call_sid": msg.get("callSid"),
                    "thread_id": None,
                    "thread_task": None,
                    "context_sent": False,
                    "pending_run": None,
                    "heard": None,
                    "task": None,
                    "turn": 0,
                    "mishear_count": 0,
                    "auto_greeted": None,
                    "t_start": time.perf_counter(),
                    "t_turn": None,
                    "t_last_done": None,
                    "first_token_ms": [],
                }
                fields = {}
                if oid:
                    if purpose in ("farmer_offer", "farmer_result", "farmer_logistics"):
                        config.store.update_order(s["order_id"], farmer_answered=True)
                        if s["order_id"] in t_created_mono:
                            fields["ring_to_connect_ms"] = ms(t_created_mono.pop(s["order_id"]))
                    elif purpose in ("buyer_result", "buyer_counter", "buyer_logistics"):
                        config.store.update_order(s["order_id"], buyer_answered=True, buyer_notify_status="delivered")
                ev(
                    "call_setup",
                    call_sid=s["call_sid"],
                    direction="outbound" if is_outbound else "inbound",
                    purpose=purpose,
                    caller=mask(s["phone"]),
                    **fields,
                )
                _safe_transcript(
                    config.store.start_call_log,
                    s["call_sid"],
                    s["phone"],
                    order_id=s["order_id"],
                    purpose=purpose,
                    direction="outbound" if is_outbound else "inbound",
                )
                greeting = build_greeting(s)
                s["auto_greeted"] = greeting
                await send_text(ws, greeting, True)
                _safe_transcript(config.store.append_call_message, s["call_sid"], "agent", greeting, 0)
                s["t_last_done"] = time.perf_counter()
                ev("auto_greeting", call_sid=s["call_sid"], purpose=purpose, chars=len(greeting))
                s["thread_task"] = spawn_bg(_prewarm_thread(s))
            elif kind == "prompt" and s:
                t = time.perf_counter()
                gap = round((t - s["t_last_done"]) * 1000) if s["t_last_done"] else None
                # gap = agent finished -> caller's next transcript arrived. Includes the caller listening,
                # speaking and Twilio's speech-to-text, so it is not pure network latency.
                prompt_text = msg.get("voicePrompt", "")
                _safe_transcript(config.store.append_call_message, s["call_sid"], "caller", prompt_text, s["turn"] + 1)
                ev(
                    "prompt",
                    call_sid=s["call_sid"],
                    turn=s["turn"] + 1,
                    chars=len(prompt_text),
                    lang=msg.get("lang"),
                    gap_since_agent_done_ms=gap,
                )
                if s["task"] and not s["task"].done():
                    s["task"].cancel()
                s["task"] = spawn_bg(respond(ws, s, prompt_text, t))
            elif kind == "interrupt" and s:
                spoken = msg.get("utteranceUntilInterrupt", "")
                ev(
                    "interrupt",
                    call_sid=s["call_sid"],
                    turn=s["turn"],
                    after_turn_start_ms=ms(s["t_turn"]) if s["t_turn"] else None,
                    spoken_chars=len(spoken),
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
            if s.get("thread_task"):
                s["thread_task"].cancel()
            ft = s["first_token_ms"]
            dur_s = round(time.perf_counter() - s["t_start"], 1)
            _safe_transcript(config.store.end_call_log, s["call_sid"], dur_s)
            ev(
                "call_end",
                call_sid=s["call_sid"],
                duration_s=dur_s,
                turns=s["turn"],
                first_token_p50_ms=round(statistics.median(ft)) if ft else None,
                first_token_max_ms=max(ft) if ft else None,
            )
            if _should_call_back_on_drop(s):
                spawn_bg(
                    call_back_dropped(
                        s["phone"],
                        order_id=s.get("order_id"),
                        purpose=s.get("purpose") or "inbound",
                    )
                )
