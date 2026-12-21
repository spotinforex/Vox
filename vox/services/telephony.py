"""Twilio outbound calls (farmer offer & buyer result), retries, and SMS fallback."""
from __future__ import annotations

import asyncio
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


def build_buyer_sms(order: dict) -> str:
    crop = order["crop"]
    qty = order["quantity_tonnes"]
    if order["status"] == "confirmed":
        price = order["final_price"] if order.get("final_price") is not None else order["offer"]
        return (
            f"Vox update: Order #{order['id']} for {qty:g} tonnes of {crop} is CONFIRMED "
            f"at {round(price):,} naira per tonne. A confirmation note is saved in Vox."
        )
    if order["status"] == "callback_failed":
        return (
            f"Vox update: We could not reach the farmer for order #{order['id']} "
            f"({qty:g} tonnes of {crop}). A Vox team member will follow up with you shortly."
        )
    return (
        f"Vox update: No agreement was reached yet on order #{order['id']} "
        f"({qty:g} tonnes of {crop}). We have escalated it and a Vox team member will follow up."
    )


async def send_buyer_sms(order_id: int) -> bool:
    order = config.store.get_order(order_id)
    if not order:
        return False
    if order["buyer_notify_status"] in ("sms_sent", "delivered"):
        return True
    body = build_buyer_sms(order)
    t0 = time.perf_counter()
    try:
        msg = await asyncio.to_thread(
            config.twilio.messages.create,
            to=order["buyer_phone"],
            from_=config.TWILIO_NUMBER,
            body=body,
        )
        config.store.update_order(order_id, buyer_notify_status="sms_sent", buyer_sms_body=body)
        ev(
            "buyer_sms_sent",
            order_id=order_id,
            ms=ms(t0),
            message_sid=getattr(msg, "sid", None),
            to=mask(order["buyer_phone"]),
        )
        return True
    except Exception as e:
        config.store.update_order(order_id, buyer_notify_status="sms_failed", buyer_sms_body=body)
        ev("buyer_sms_error", order_id=order_id, ms=ms(t0), error=repr(e)[:300], to=mask(order["buyer_phone"]))
        return False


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
    trigger_buyer_notification(order_id)


async def call_farmer(order_id: int, attempt: int = 1, delay_s: float = 0.0) -> None:
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    order = config.store.get_order(order_id)
    if not order or order["status"] not in ("pending", "calling"):
        return
    phone = order["farmer_phone"]
    voice_url = build_url("/voice", order_id=order_id, purpose="farmer_offer")
    status_url = build_url("/twilio/status", order_id=order_id, purpose="farmer_offer", attempt=attempt)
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
        config.store.update_order(
            order_id,
            status="calling",
            farmer_attempts=attempt,
            farmer_call_sid=getattr(call, "sid", None),
            farmer_last_status="initiated",
        )
        ev(
            "twilio_calls_create",
            order_id=order_id,
            purpose="farmer_offer",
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
            purpose="farmer_offer",
            attempt=attempt,
            ms=ms(t0),
            error=repr(e)[:300],
        )
        if attempt < config.MAX_CALL_ATTEMPTS:
            spawn_bg(call_farmer(order_id, attempt=attempt + 1, delay_s=config.RETRY_BACKOFF_BASE_S * attempt))
        else:
            escalate_farmer_unreachable(order_id, "Farmer callback failed after 3 attempts (call API error).")


async def call_buyer(order_id: int, attempt: int = 1, delay_s: float = 0.0) -> None:
    """Call the buyer with the order outcome. Retries twice (3 total attempts), then sends SMS."""
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    order = config.store.get_order(order_id)
    if not order or order["buyer_notify_status"] in ("delivered", "sms_sent"):
        return
    phone = order["buyer_phone"]
    voice_url = build_url("/voice", order_id=order_id, purpose="buyer_result")
    status_url = build_url("/twilio/status", order_id=order_id, purpose="buyer_result", attempt=attempt)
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
            attempt=attempt,
            ms=ms(t0),
            call_sid=getattr(call, "sid", None),
            to=mask(phone),
        )
    except Exception as e:
        config.store.update_order(order_id, buyer_attempts=attempt, buyer_last_status="api_error")
        ev("buyer_callback_error", order_id=order_id, attempt=attempt, ms=ms(t0), error=repr(e)[:300])
        if attempt < config.MAX_CALL_ATTEMPTS:
            spawn_bg(call_buyer(order_id, attempt=attempt + 1, delay_s=config.RETRY_BACKOFF_BASE_S * attempt))
        else:
            await send_buyer_sms(order_id)


def trigger_buyer_notification(order_id: int) -> None:
    """Idempotently start the buyer result callback once an order reaches a final state."""
    order = config.store.get_order(order_id)
    if not order or order["buyer_notify_status"] != "none":
        return
    config.store.update_order(order_id, buyer_notify_status="queued")
    spawn_bg(call_buyer(order_id, attempt=1))
