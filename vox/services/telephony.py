"""Twilio outbound calls (farmer offer & buyer result), retries, and SMS fallback."""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from urllib.parse import urlencode

from vox import config
from vox.logging_utils import ev, mask, ms
from vox.services.tasks import spawn_bg, t_created_mono


def build_url(path: str, **params: Any) -> str:
    clean = {k: v for k, v in params.items() if v is not None}
    qs = urlencode(clean)
    return f"https://{config.PUBLIC_HOST}{path}?{qs}" if qs else f"https://{config.PUBLIC_HOST}{path}"


def _last_farmer_price(order: dict) -> float | None:
    for entry in reversed(order.get("history") or []):
        if entry.get("farmer_price") is not None:
            try:
                return float(entry["farmer_price"])
            except (TypeError, ValueError):
                return None
    return None


def _fmt_qty_sms(qty_tonnes: float | int) -> str:
    """Format stored metric tonnes as bags by default for SMS copy (100 kg standard bag)."""
    t = float(qty_tonnes)
    bags = t / 0.1
    if bags >= 1 or abs(bags - round(bags)) < 1e-6:
        b = round(bags, 1)
        b_txt = str(int(b)) if b.is_integer() else f"{b:g}"
        return f"{b_txt} bag" if b == 1 else f"{b_txt} bags"
    kg = round(t * 1000)
    return f"{kg}kg"


def build_buyer_sms(order: dict, purpose: str = "buyer_result") -> str:
    crop = order["crop"]
    qty_txt = _fmt_qty_sms(order["quantity_tonnes"])
    if purpose == "buyer_logistics":
        parts = [
            f"{order.get('pickup_date') or 'TBD'}",
            f"{order.get('pickup_time') or ''}".strip(),
        ]
        when = " ".join(p for p in parts if p)
        pay = (order.get("payment_method") or "TBD").replace("_", " ")
        return (
            f"Vox: Delivery proposal for order #{order['id']} ({qty_txt} {crop}): "
            f"{when}, pay {pay} (round {order.get('logistics_rounds') or 1}/3). "
            "Call Vox to accept or counter."
        )
    if purpose == "buyer_counter" and order["status"] == "awaiting_buyer":
        farmer_p = _last_farmer_price(order)
        price_txt = f"NGN {round(farmer_p):,}/bag" if farmer_p is not None else "a counter price"
        return (
            f"Vox: Order #{order['id']} ({qty_txt} {crop}), seller countered {price_txt} "
            f"(round {order['rounds']}/3). Call Vox to accept or counter."
        )
    if order["status"] == "confirmed":
        price = order["final_price"] if order.get("final_price") is not None else order["offer"]
        return (
            f"Vox: Order #{order['id']} ({qty_txt} {crop}) CONFIRMED at NGN {round(price):,}/bag. "
            "Saved in Vox."
        )
    if order["status"] == "callback_failed":
        return (
            f"Vox: Could not reach seller for order #{order['id']} ({qty_txt} {crop}). "
            "Our team will follow up shortly."
        )
    return (
        f"Vox: No deal yet on order #{order['id']} ({qty_txt} {crop}). "
        "Escalated; our team will follow up."
    )


async def send_buyer_sms(order_id: int, purpose: str = "buyer_result") -> bool:
    order = config.store.get_order(order_id)
    if not order:
        return False
    if order.get("buyer_notify_status") in ("sms_sending", "sms_sent", "delivered"):
        return True
    body = build_buyer_sms(order, purpose=purpose)
    # Claim before await so concurrent retries cannot send duplicate SMS messages.
    config.store.update_order(order_id, buyer_notify_status="sms_sending", buyer_sms_body=body)
    t0 = time.perf_counter()
    try:
        msg = await asyncio.to_thread(
            config.twilio.messages.create,
            to=order["buyer_phone"],
            from_=getattr(config, "SMS_FROM", None) or config.TWILIO_NUMBER,
            body=body,
            status_callback=build_url("/sms-status", order_id=order_id),
        )
    except Exception as e:
        config.store.update_order(order_id, buyer_notify_status="sms_failed")
        ev("buyer_sms_error", order_id=order_id, ms=ms(t0), error=repr(e)[:300], to=mask(order["buyer_phone"]))
        ev("operator_alert", order_id=order_id, kind="sms_failed", detail=repr(e)[:200])
        return False
    config.store.update_order(order_id, buyer_notify_status="sms_sent")
    ev(
        "buyer_sms_sent",
        order_id=order_id,
        ms=ms(t0),
        message_sid=getattr(msg, "sid", None),
        to=mask(order["buyer_phone"]),
    )
    return True


def build_farmer_sms(order: dict, purpose: str = "farmer_offer") -> str:
    crop = order["crop"]
    qty_txt = _fmt_qty_sms(order["quantity_tonnes"])
    if purpose == "farmer_logistics":
        when = " ".join(p for p in (order.get("pickup_date") or "TBD", order.get("pickup_time") or "") if p).strip()
        pay = (order.get("payment_method") or "TBD").replace("_", " ")
        return (
            f"Vox: Delivery proposal for order #{order['id']} ({qty_txt} {crop}): "
            f"{when}, pay {pay} (round {order.get('logistics_rounds') or 1}/3). "
            "We tried calling 3 times. Call Vox to accept or counter."
        )
    if purpose == "farmer_result":
        if order.get("status") == "confirmed":
            price = order["final_price"] if order.get("final_price") is not None else order["offer"]
            return (
                f"Vox: Order #{order['id']} ({qty_txt} {crop}) CONFIRMED at NGN {round(price):,}/bag. "
                "Call Vox to arrange delivery."
            )
        return (
            f"Vox: No deal reached on order #{order['id']} ({qty_txt} {crop}). "
            "Escalated; our team will follow up."
        )
    return (
        f"Vox: A buyer placed order #{order['id']} ({qty_txt} {crop}) at NGN {round(order['offer']):,}/bag. "
        "We tried calling 3 times. Call Vox back to continue."
    )


async def send_farmer_sms(order_id: int, purpose: str = "farmer_offer") -> bool:
    order = config.store.get_order(order_id)
    if not order:
        return False
    body = build_farmer_sms(order, purpose=purpose)
    t0 = time.perf_counter()
    try:
        msg = await asyncio.to_thread(
            config.twilio.messages.create,
            to=order["farmer_phone"],
            from_=getattr(config, "SMS_FROM", None) or config.TWILIO_NUMBER,
            body=body,
            status_callback=build_url("/sms-status", order_id=order_id, recipient="farmer"),
        )
    except Exception as e:
        ev("farmer_sms_error", order_id=order_id, purpose=purpose, ms=ms(t0), error=repr(e)[:300], to=mask(order["farmer_phone"]))
        ev("operator_alert", order_id=order_id, kind="farmer_sms_failed", purpose=purpose, detail=repr(e)[:200])
        return False
    ev(
        "farmer_sms_sent",
        order_id=order_id,
        purpose=purpose,
        ms=ms(t0),
        message_sid=getattr(msg, "sid", None),
        to=mask(order["farmer_phone"]),
    )
    return True


def build_receipt_sms(order: dict) -> str:
    price = order["final_price"] if order.get("final_price") is not None else order["offer"]
    qty_txt = _fmt_qty_sms(order["quantity_tonnes"])
    when = " ".join(p for p in (order.get("pickup_date") or "TBD", order.get("pickup_time") or "") if p).strip()
    loc = order.get("pickup_location") or "agreed location"
    pay = (order.get("payment_method") or "TBD").replace("_", " ")
    return (
        f"Vox Receipt #{order['id']}: {qty_txt} {order['crop']} "
        f"at NGN {round(price):,}/bag. Pickup: {when}, {loc}. Pay: {pay}."
    )


def build_cancelled_sms(order: dict, cancelled_by: str) -> str:
    qty_txt = _fmt_qty_sms(order["quantity_tonnes"])
    who = "buyer" if cancelled_by == "buyer" else "seller"
    return (
        f"Vox: Order #{order['id']} ({qty_txt} {order['crop']}) was CANCELLED by the {who}. "
        "Call Vox anytime to place a new order or update listings."
    )


async def send_order_cancelled_sms(order_id: int, cancelled_by: str) -> bool:
    """Notify the opposite party via SMS when a buyer or seller cancels an order."""
    order = config.store.get_order(order_id)
    if not order:
        return False
    recipient = "farmer" if cancelled_by == "buyer" else "buyer"
    phone = order.get("farmer_phone") if recipient == "farmer" else order.get("buyer_phone")
    if not phone:
        return False
    body = build_cancelled_sms(order, cancelled_by)
    t0 = time.perf_counter()
    try:
        msg = await asyncio.to_thread(
            config.twilio.messages.create,
            to=phone,
            from_=getattr(config, "SMS_FROM", None) or config.TWILIO_NUMBER,
            body=body,
            status_callback=build_url("/sms-status", order_id=order_id, recipient=recipient),
        )
        ev(
            "cancel_sms_sent",
            order_id=order_id,
            recipient=recipient,
            cancelled_by=cancelled_by,
            ms=ms(t0),
            message_sid=getattr(msg, "sid", None),
            to=mask(phone),
        )
        return True
    except Exception as e:
        ev("cancel_sms_error", order_id=order_id, recipient=recipient, ms=ms(t0), error=repr(e)[:200], to=mask(phone))
        return False


async def send_deal_receipt_sms(order_id: int) -> None:
    """Send a concise confirmation receipt SMS to both buyer and seller once price & delivery are agreed."""
    order = config.store.get_order(order_id)
    if not order:
        return
    body = build_receipt_sms(order)
    sender = getattr(config, "SMS_FROM", None) or config.TWILIO_NUMBER
    for recipient, phone in (("buyer", order.get("buyer_phone")), ("farmer", order.get("farmer_phone"))):
        if not phone:
            continue
        t0 = time.perf_counter()
        try:
            msg = await asyncio.to_thread(
                config.twilio.messages.create,
                to=phone,
                from_=sender,
                body=body,
                status_callback=build_url("/sms-status", order_id=order_id, recipient=recipient),
            )
            ev(
                "receipt_sms_sent",
                order_id=order_id,
                recipient=recipient,
                ms=ms(t0),
                message_sid=getattr(msg, "sid", None),
                to=mask(phone),
            )
        except Exception as e:
            ev("receipt_sms_error", order_id=order_id, recipient=recipient, ms=ms(t0), error=repr(e)[:200], to=mask(phone))


def escalate_farmer_unreachable(order_id: int, reason: str) -> None:
    order = config.store.get_order(order_id)
    if not order or order["status"] in ("confirmed", "escalated", "callback_failed"):
        return
    config.store.update_order(
        order_id,
        status="callback_failed",
        escalation_reason=reason,
        escalated_at=time.time(),
    )
    ev("order_escalated", order_id=order_id, status="callback_failed", reason=reason)
    spawn_bg(send_farmer_sms(order_id, purpose="farmer_offer"))
    trigger_buyer_notification(order_id)


async def call_farmer(
    order_id: int,
    attempt: int = 1,
    delay_s: float = 0.0,
    purpose: str = "farmer_offer",
) -> None:
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    order = config.store.get_order(order_id)
    if not order:
        return
    if purpose == "farmer_offer" and order["status"] not in ("pending", "calling", "negotiating", "calling_farmer"):
        return
    if purpose == "farmer_result" and order["status"] not in ("confirmed", "escalated", "callback_failed"):
        return
    if purpose == "farmer_logistics" and order.get("logistics_status") not in ("awaiting_farmer", "confirmed", "escalated"):
        return
    phone = order["farmer_phone"]
    voice_url = build_url("/voice", order_id=order_id, purpose=purpose)
    status_url = build_url("/twilio/status", order_id=order_id, purpose=purpose, attempt=attempt)
    t0 = time.perf_counter()
    try:
        call = await asyncio.to_thread(
            config.twilio.calls.create,
            to=phone,
            from_=config.TWILIO_NUMBER,
            url=voice_url,
            status_callback=status_url,
            status_callback_event=["completed"],
        )
        t_created_mono[order_id] = time.perf_counter()
        updates: dict[str, Any] = {
            "farmer_attempts": attempt,
            "farmer_call_sid": getattr(call, "sid", None),
            "farmer_last_status": "initiated",
        }
        if purpose == "farmer_offer":
            updates["status"] = "calling"
        config.store.update_order(order_id, **updates)
        ev(
            "twilio_calls_create",
            order_id=order_id,
            purpose=purpose,
            attempt=attempt,
            ms=ms(t0),
            call_sid=getattr(call, "sid", None),
            to=mask(phone),
        )
    except Exception as e:
        config.store.update_order(order_id, farmer_attempts=attempt, farmer_last_status="api_error")
        ev(
            "twilio_calls_create_error",
            order_id=order_id,
            purpose=purpose,
            attempt=attempt,
            ms=ms(t0),
            error=repr(e)[:300],
        )
        if attempt < config.MAX_CALL_ATTEMPTS:
            spawn_bg(
                call_farmer(
                    order_id,
                    attempt=attempt + 1,
                    delay_s=config.RETRY_BACKOFF_BASE_S * attempt,
                    purpose=purpose,
                )
            )
        elif purpose == "farmer_offer":
            escalate_farmer_unreachable(order_id, "Farmer callback failed after 3 attempts (call API error).")
        else:
            await send_farmer_sms(order_id, purpose=purpose)


async def call_buyer(
    order_id: int,
    attempt: int = 1,
    delay_s: float = 0.0,
    purpose: str = "buyer_result",
) -> None:
    """Call the buyer with a counter-offer or final outcome. Retries twice (3 total), then sends SMS."""
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    order = config.store.get_order(order_id)
    if not order:
        return
    if purpose == "buyer_result" and order["buyer_notify_status"] in ("delivered", "sms_sent"):
        return
    if purpose == "buyer_counter" and order["status"] != "awaiting_buyer":
        return
    if purpose == "buyer_logistics" and order.get("logistics_status") not in ("awaiting_buyer", "confirmed", "escalated"):
        return
    phone = order["buyer_phone"]
    voice_url = build_url("/voice", order_id=order_id, purpose=purpose)
    status_url = build_url("/twilio/status", order_id=order_id, purpose=purpose, attempt=attempt)
    t0 = time.perf_counter()
    try:
        call = await asyncio.to_thread(
            config.twilio.calls.create,
            to=phone,
            from_=config.TWILIO_NUMBER,
            url=voice_url,
            status_callback=status_url,
            status_callback_event=["completed"],
        )
        config.store.update_order(
            order_id,
            buyer_attempts=attempt,
            buyer_call_sid=getattr(call, "sid", None),
            buyer_last_status="initiated",
            buyer_notify_status="calling",
        )
        ev(
            "buyer_callback_create",
            order_id=order_id,
            purpose=purpose,
            attempt=attempt,
            ms=ms(t0),
            call_sid=getattr(call, "sid", None),
            to=mask(phone),
        )
    except Exception as e:
        config.store.update_order(order_id, buyer_attempts=attempt, buyer_last_status="api_error")
        ev(
            "buyer_callback_error",
            order_id=order_id,
            purpose=purpose,
            attempt=attempt,
            ms=ms(t0),
            error=repr(e)[:300],
        )
        if attempt < config.MAX_CALL_ATTEMPTS:
            spawn_bg(
                call_buyer(
                    order_id,
                    attempt=attempt + 1,
                    delay_s=config.RETRY_BACKOFF_BASE_S * attempt,
                    purpose=purpose,
                )
            )
        else:
            await send_buyer_sms(order_id, purpose=purpose)


def trigger_farmer_callback(order_id: int, purpose: str = "farmer_offer") -> None:
    """Reset per-round farmer call tracking and dial the farmer for the next round or final result."""
    order = config.store.get_order(order_id)
    if not order:
        return
    updates: dict[str, Any] = {
        "farmer_attempts": 0,
        "farmer_answered": False,
        "farmer_call_sid": None,
        "farmer_last_status": "queued",
    }
    if purpose == "farmer_offer":
        # Any previous buyer_counter call has completed; clear notification state for the next round/result.
        updates["buyer_notify_status"] = "none"
    config.store.update_order(order_id, **updates)
    spawn_bg(call_farmer(order_id, attempt=1, purpose=purpose))


def trigger_buyer_notification(order_id: int, purpose: str = "buyer_result") -> None:
    """Dial the buyer for a counter-offer, delivery logistics round, or final order result."""
    order = config.store.get_order(order_id)
    if not order:
        return
    if purpose == "buyer_result" and order["buyer_notify_status"] in ("queued", "calling", "delivered", "sms_sent"):
        # Only skip if a final buyer_result is already queued/sent; a completed counter round should still deliver the result.
        if order["buyer_notify_status"] == "delivered" and order["status"] in ("confirmed", "escalated", "callback_failed"):
            return
        if order["buyer_notify_status"] in ("queued", "calling"):
            return
    config.store.update_order(
        order_id,
        buyer_attempts=0,
        buyer_answered=False,
        buyer_call_sid=None,
        buyer_last_status="queued",
        buyer_notify_status="queued",
    )
    spawn_bg(call_buyer(order_id, attempt=1, purpose=purpose))


_drop_callback_last: dict[tuple[str, int | None], float] = {}
DROP_CALLBACK_COOLDOWN_S = 120.0
DROP_CALLBACK_DELAY_S = float(os.getenv("VOX_DROP_CALLBACK_DELAY_S", "3.0"))


async def call_back_dropped(
    phone: str,
    *,
    order_id: int | None = None,
    purpose: str = "inbound",
    delay_s: float | None = None,
) -> bool:
    """Call a user back once after an abrupt mid-conversation drop during serious order/negotiation talk."""
    key = (phone, order_id)
    now = time.time()
    last = _drop_callback_last.get(key, 0.0)
    if now - last < DROP_CALLBACK_COOLDOWN_S:
        ev("drop_callback_skipped", caller=mask(phone), order_id=order_id, purpose=purpose, reason="cooldown")
        return False
    _drop_callback_last[key] = now

    wait = DROP_CALLBACK_DELAY_S if delay_s is None else delay_s
    if wait > 0:
        await asyncio.sleep(wait)

    voice_url = build_url("/voice", order_id=order_id, purpose=purpose, dropped_retry="1")
    t0 = time.perf_counter()
    try:
        call = await asyncio.to_thread(
            config.twilio.calls.create,
            to=phone,
            from_=config.TWILIO_NUMBER,
            url=voice_url,
        )
        ev(
            "drop_callback_create",
            caller=mask(phone),
            order_id=order_id,
            purpose=purpose,
            ms=ms(t0),
            call_sid=getattr(call, "sid", None),
        )
        return True
    except Exception as e:
        ev("drop_callback_error", caller=mask(phone), order_id=order_id, purpose=purpose, ms=ms(t0), error=repr(e)[:300])
        return False
