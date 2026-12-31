"""Twilio HTTP webhook routes: TwiML /voice and /twilio/status callbacks."""
from __future__ import annotations

from urllib.parse import parse_qs
from xml.sax.saxutils import quoteattr

from fastapi import APIRouter, Request, Response

from vox import config
from vox.logging_utils import ev
from vox.services.tasks import spawn_bg
from vox.services.telephony import (
    call_buyer,
    call_farmer,
    escalate_farmer_unreachable,
    send_buyer_sms,
    send_farmer_sms,
)

router = APIRouter()


@router.api_route("/voice", methods=["GET", "POST"])
async def voice(
    request: Request,
    order_id: int | None = None,
    purpose: str | None = None,
    dropped_retry: str | None = None,
    caller_phone: str | None = None,
):
    if order_id is not None and not config.store.get_order(order_id):
        ev("voice_webhook_missing_order", order_id=order_id, purpose=purpose)
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?><Response>'
            "<Say>Sorry, we could not find that order. Please try again later.</Say><Hangup/>"
            "</Response>"
        )
        return Response(xml, media_type="text/xml")

    if not caller_phone and request.method == "POST":
        raw_body = (await request.body()).decode("utf-8", errors="ignore")
        form = parse_qs(raw_body)
        caller_phone = (form.get("caller_phone", [""])[0]).strip() or None

    ev(
        "voice_webhook",
        order_id=order_id,
        purpose=purpose,
        dropped_retry=dropped_retry,
        browser_call=bool(caller_phone),
    )
    params = ""
    if order_id is not None:
        params += f'<Parameter name="order_id" value={quoteattr(str(order_id))}/>'
    if purpose:
        params += f'<Parameter name="purpose" value={quoteattr(purpose)}/>'
    if dropped_retry:
        params += f'<Parameter name="dropped_retry" value={quoteattr(str(dropped_retry))}/>'
    if caller_phone:
        params += f'<Parameter name="caller_phone" value={quoteattr(str(caller_phone))}/>'

    tts = f' ttsProvider="ElevenLabs" voice={quoteattr(config.VOICE)}' if config.VOICE else ""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?><Response><Connect>'
        f'<ConversationRelay url={quoteattr(f"wss://{config.PUBLIC_HOST}/ws")} language={quoteattr(config.LANGUAGE)}{tts}>'
        f"{params}</ConversationRelay></Connect></Response>"
    )
    return Response(xml, media_type="text/xml")


@router.post("/twilio/status")
async def twilio_status(
    request: Request,
    order_id: int,
    purpose: str = "farmer_offer",
    attempt: int = 1,
):
    raw_body = (await request.body()).decode("utf-8", errors="ignore")
    parsed = parse_qs(raw_body)
    call_status = (parsed.get("CallStatus", [""])[0]).lower()
    call_sid = parsed.get("CallSid", [""])[0]
    ev(
        "twilio_status_callback",
        order_id=order_id,
        purpose=purpose,
        attempt=attempt,
        call_status=call_status,
        call_sid=call_sid,
    )
    order = config.store.get_order(order_id)
    if not order:
        return {"ok": False, "reason": "order not found"}

    if purpose in ("buyer_result", "buyer_counter", "buyer_logistics"):
        if call_sid and order.get("buyer_call_sid") and call_sid != order["buyer_call_sid"]:
            return {"ok": True, "ignored": "stale call_sid"}
        config.store.update_order(order_id, buyer_last_status=call_status)
        if call_status in config.NO_ANSWER_STATUSES and not order["buyer_answered"]:
            if order["buyer_notify_status"] in ("delivered", "sms_sent"):
                return {"ok": True}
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
                spawn_bg(send_buyer_sms(order_id, purpose=purpose))
        elif call_status == "completed" and order["buyer_answered"]:
            config.store.update_order(order_id, buyer_notify_status="delivered")
        return {"ok": True}

    # farmer_offer / farmer_result / farmer_logistics callback status
    if call_sid and order.get("farmer_call_sid") and call_sid != order["farmer_call_sid"]:
        return {"ok": True, "ignored": "stale call_sid"}
    config.store.update_order(order_id, farmer_last_status=call_status)
    should_retry_farmer = (
        purpose == "farmer_offer" and order["status"] in ("pending", "calling", "calling_farmer")
    ) or (
        purpose == "farmer_logistics" and order.get("logistics_status") in ("awaiting_farmer", "confirmed", "escalated")
    ) or (
        purpose == "farmer_result" and order["status"] in ("confirmed", "escalated", "callback_failed")
    )
    if should_retry_farmer and call_status in config.NO_ANSWER_STATUSES and not order["farmer_answered"]:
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
            escalate_farmer_unreachable(
                order_id,
                f"Farmer did not answer after {config.MAX_CALL_ATTEMPTS} attempts ({call_status}).",
            )
        else:
            spawn_bg(send_farmer_sms(order_id, purpose=purpose))
    return {"ok": True}


@router.post("/sms-status")
async def sms_status(request: Request, order_id: int, recipient: str = "buyer"):
    raw_body = (await request.body()).decode("utf-8", errors="ignore")
    form = parse_qs(raw_body)
    status = form.get("MessageStatus", [""])[0].lower()  # queued, sent, delivered, undelivered, failed
    error_code = form.get("ErrorCode", [None])[0]
    ev("sms_status", order_id=order_id, recipient=recipient, status=status, error_code=error_code)

    order = config.store.get_order(order_id)
    if not order:
        return Response(status_code=204)

    if recipient == "buyer":
        if status == "delivered":
            config.store.update_order(order_id, buyer_notify_status="delivered")
        elif status in ("undelivered", "failed"):
            config.store.update_order(order_id, buyer_notify_status="sms_failed")
            ev("operator_alert", order_id=order_id, kind="sms_delivery_failed", recipient="buyer", status=status, error_code=error_code)
    elif status in ("undelivered", "failed"):
        ev("operator_alert", order_id=order_id, kind="sms_delivery_failed", recipient="farmer", status=status, error_code=error_code)
    return Response(status_code=204)
