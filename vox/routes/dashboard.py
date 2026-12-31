"""Read-only operator dashboard and health check routes."""
from __future__ import annotations

import asyncio
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from vox import config
from vox.domain.perishability import days_remaining
from vox.logging_utils import ev, mask
from vox.services.browser_voice import create_browser_voice_token

router = APIRouter()
_basic_auth = HTTPBasic()


def require_dashboard_auth(credentials: HTTPBasicCredentials = Depends(_basic_auth)) -> str:
    user_ok = secrets.compare_digest(credentials.username.encode("utf-8"), config.DASHBOARD_USER.encode("utf-8"))
    pass_ok = secrets.compare_digest(credentials.password.encode("utf-8"), config.DASHBOARD_PASSWORD.encode("utf-8"))
    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid dashboard credentials",
            headers={"WWW-Authenticate": 'Basic realm="Vox Dashboard"'},
        )
    return credentials.username


def _serialize_listing(l: dict) -> dict:
    qty = float(l["quantity_tonnes"])
    reserved = float(l.get("reserved_tonnes") or 0.0)
    perishable = bool(l.get("is_perishable"))
    left = days_remaining(l.get("expires_at"))
    expired = bool(perishable and left is not None and left <= 0)
    expiring_soon = bool(perishable and left is not None and 0 < left <= 3)
    return {
        "id": l["id"],
        "crop": l["crop"],
        "farmer_name": l.get("farmer_name") or "Unknown",
        "farmer_phone": mask(l.get("phone")),
        "location": l["location"],
        "quantity_tonnes": qty,
        "reserved_tonnes": reserved,
        "available_tonnes": max(0.0, round(qty - reserved, 4)),
        "asking_price": l["asking_price"],
        "min_price": l["min_price"],
        "grade": l.get("grade"),
        "delivery_terms": l.get("delivery_terms"),
        "is_perishable": perishable,
        "shelf_life_days": l.get("shelf_life_days"),
        "expires_at": l.get("expires_at"),
        "days_left": left,
        "expiring_soon": expiring_soon,
        "expired": expired,
        "status": l["status"],
        "updated_at": l["updated_at"],
    }


def _serialize_order(o: dict) -> dict:
    return {
        "id": o["id"],
        "listing_id": o["listing_id"],
        "crop": o["crop"],
        "location": o.get("listing_location") or "",
        "farmer_name": o.get("farmer_name") or "Unknown",
        "farmer_phone": mask(o.get("farmer_phone")),
        "buyer_name": o.get("buyer_name") or "Unknown",
        "buyer_phone": mask(o.get("buyer_phone")),
        "quantity_tonnes": o["quantity_tonnes"],
        "offer": o["offer"],
        "buyer_max": o["buyer_max"],
        "final_price": o["final_price"],
        "rounds": o["rounds"],
        "status": o["status"],
        "escalation_reason": o["escalation_reason"],
        "escalated_at": o["escalated_at"],
        "history": o.get("history") or [],
        "farmer_attempts": o["farmer_attempts"],
        "farmer_last_status": o["farmer_last_status"],
        "buyer_attempts": o["buyer_attempts"],
        "buyer_last_status": o["buyer_last_status"],
        "buyer_notify_status": o["buyer_notify_status"],
        "buyer_sms_body": o["buyer_sms_body"],
        "pickup_date": o.get("pickup_date"),
        "pickup_time": o.get("pickup_time"),
        "pickup_location": o.get("pickup_location"),
        "payment_method": o.get("payment_method"),
        "logistics_status": o.get("logistics_status") or "none",
        "logistics_rounds": o.get("logistics_rounds") or 0,
        "logistics_history": o.get("logistics_history") or [],
        "created_at": o["created_at"],
        "updated_at": o["updated_at"],
    }


def _serialize_call(c: dict) -> dict:
    return {
        "call_sid": c["call_sid"],
        "caller_name": c.get("caller_name") or "Unknown",
        "caller_role": c.get("caller_role") or "",
        "caller_phone": mask(c.get("phone")),
        "order_id": c.get("order_id"),
        "purpose": c.get("purpose") or "inbound",
        "direction": c.get("direction") or "inbound",
        "started_at": c.get("started_at"),
        "ended_at": c.get("ended_at"),
        "duration_s": c.get("duration_s"),
        "message_count": int(c.get("message_count") or 0),
    }


@router.get("/api/dashboard", dependencies=[Depends(require_dashboard_auth)])
async def api_dashboard():
    listings = [_serialize_listing(l) for l in config.store.list_all_listings()]
    orders = [_serialize_order(o) for o in config.store.list_all_orders()]
    calls = [_serialize_call(c) for c in config.store.list_call_logs(limit=40)]
    calls_by_order: dict[int, list[dict]] = {}
    for c in calls:
        if c["order_id"] is not None:
            calls_by_order.setdefault(int(c["order_id"]), []).append(c)
    for o in orders:
        o_calls = calls_by_order.get(int(o["id"]), [])
        o["calls_count"] = len(o_calls)
        o["latest_call_sid"] = o_calls[0]["call_sid"] if o_calls else None
    escalations = [
        o
        for o in orders
        if o["status"] in ("escalated", "callback_failed")
        or o.get("logistics_status") == "escalated"
        or o.get("buyer_notify_status") == "sms_failed"
    ]
    summary = {
        "registered_users": config.store.count_users(),
        "total_listings": len(listings),
        "active_listings": sum(1 for l in listings if l["status"] == "active"),
        "total_orders": len(orders),
        "confirmed_orders": sum(1 for o in orders if o["status"] == "confirmed"),
        "active_orders": sum(
            1 for o in orders if o["status"] in ("pending", "calling", "calling_farmer", "awaiting_buyer", "negotiating")
        ),
        "escalated_orders": len(escalations),
        "total_calls": len(calls),
        "updated_at": round(time.time(), 3),
    }
    return JSONResponse(
        {"summary": summary, "escalations": escalations, "orders": orders, "listings": listings, "calls": calls}
    )


@router.get("/api/calls/{call_sid}", dependencies=[Depends(require_dashboard_auth)])
async def api_call_transcript(call_sid: str):
    log_row = config.store.get_call_log(call_sid)
    if not log_row:
        return JSONResponse({"ok": False, "reason": "call not found"}, status_code=404)
    messages = config.store.get_call_messages(call_sid)
    return JSONResponse({"ok": True, "call": _serialize_call(log_row), "messages": messages})


@router.get("/api/orders/{order_id}/calls", dependencies=[Depends(require_dashboard_auth)])
async def api_order_calls(order_id: int):
    calls = [_serialize_call(c) for c in config.store.list_call_logs(limit=40, order_id=order_id)]
    return JSONResponse({"ok": True, "order_id": order_id, "calls": calls})


@router.get("/api/voice/token", dependencies=[Depends(require_dashboard_auth)])
async def api_voice_token(identity: str = "vox_tester"):
    try:
        payload = await asyncio.to_thread(create_browser_voice_token, identity)
        return JSONResponse(payload)
    except RuntimeError as err:
        return JSONResponse({"ok": False, "reason": str(err)}, status_code=400)
    except Exception as err:
        ev("browser_voice_token_error", error=repr(err)[:300])
        return JSONResponse(
            {"ok": False, "reason": f"Could not create Twilio voice token: {err}"},
            status_code=500,
        )


@router.get("/dashboard", dependencies=[Depends(require_dashboard_auth)])
async def dashboard():
    return FileResponse(config.DASHBOARD_HTML, media_type="text/html; charset=utf-8")


@router.get("/")
async def root():
    return {"message": "Server working", "dashboard": "/dashboard"}
