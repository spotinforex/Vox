"""Deterministic negotiation rules. The LLM only phrases the result."""
from __future__ import annotations

import time
from typing import Any

from vox import config
from vox.logging_utils import ev

MAX_NEGOTIATION_ROUNDS = 3


def _last_farmer_price(order: dict) -> float | None:
    for entry in reversed(order.get("history") or []):
        if entry.get("farmer_price") is not None:
            try:
                return float(entry["farmer_price"])
            except (TypeError, ValueError):
                return None
    return None


def _confirm_order(order: dict, rounds: int, final_price: float, history: list[dict]) -> dict:
    config.store.update_order(
        order["id"],
        rounds=rounds,
        status="confirmed",
        final_price=final_price,
        history=history,
    )
    listing = config.store.get_listing(order["listing_id"])
    if listing:
        remaining = max(0.0, float(listing["quantity_tonnes"]) - float(order["quantity_tonnes"]))
        config.store.update_listing(listing["id"], quantity_tonnes=remaining)
    ev("order_confirmed", order_id=order["id"], rounds=rounds, final_price=final_price)
    return {"ok": True, "action": "accept", "price": final_price, "round": rounds}


def _escalate_order(order: dict, rounds: int, reason: str, history: list[dict], **log_fields: Any) -> dict:
    config.store.update_order(
        order["id"],
        rounds=rounds,
        status="escalated",
        escalation_reason=reason,
        escalated_at=time.time(),
        history=history,
    )
    ev("order_escalated", order_id=order["id"], rounds=rounds, **log_fields)
    return {"ok": True, "action": "escalate", "round": rounds}


def haggle(order: dict, farmer_price: float) -> dict:
    """Apply farmer-turn negotiation rules and persist the updated order."""
    status = order["status"]
    if status == "confirmed":
        return {"ok": True, "action": "already_confirmed", "price": order["final_price"] or order["offer"]}
    if status in ("escalated", "callback_failed"):
        return {"ok": True, "action": "already_escalated"}
    if status == "awaiting_buyer":
        return {
            "ok": True,
            "action": "waiting_for_buyer",
            "message": "Your counter price is already being sent to the buyer. We will call you back shortly.",
        }

    try:
        farmer_price = float(farmer_price)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "price must be a number"}
    if farmer_price <= 0:
        return {"ok": False, "reason": "price must be greater than zero"}

    rounds = int(order["rounds"]) + 1
    offer = float(order["offer"])
    cap = float(order["buyer_max"])
    history = list(order.get("history") or [])

    if farmer_price <= offer:
        action, response_price = "accept", farmer_price
    elif farmer_price <= cap and rounds >= 2:  # don't cave in round 1
        action, response_price = "accept", farmer_price
    elif rounds >= MAX_NEGOTIATION_ROUNDS and farmer_price > cap:
        action, response_price = "escalate", None
    else:
        midpoint = (offer + farmer_price) / 2
        rounded = round(midpoint, -3)
        if rounded <= offer or rounded > farmer_price:
            rounded = round(midpoint)
        counter = min(cap, farmer_price, max(offer, rounded))
        action, response_price = "counter", counter

    history.append(
        {
            "round": rounds,
            "actor": "farmer",
            "offer_before": offer,
            "farmer_price": farmer_price,
            "action": action,
            "response_price": response_price,
            "ts": round(time.time(), 3),
        }
    )

    if action == "accept":
        return _confirm_order(order, rounds, farmer_price, history)

    if action == "escalate":
        reason = (
            f"No agreement after {rounds} rounds. Farmer asked {round(farmer_price):,} naira/tonne, "
            f"above buyer maximum of {round(cap):,} naira/tonne."
        )
        return _escalate_order(order, rounds, reason, history, farmer_price=farmer_price, buyer_max=cap)

    # Counter: pause here and call the buyer back with the farmer's price & suggested counter.
    config.store.update_order(
        order["id"],
        rounds=rounds,
        status="awaiting_buyer",
        offer=response_price,
        history=history,
    )
    return {
        "ok": True,
        "action": "counter",
        "farmer_price": farmer_price,
        "price": response_price,
        "round": rounds,
    }


def buyer_negotiate(order: dict, price: float | None = None, *, accept: bool = False) -> dict:
    """Apply buyer-turn response during a buyer_counter callback."""
    status = order["status"]
    if status == "confirmed":
        return {"ok": True, "action": "already_confirmed", "price": order["final_price"] or order["offer"]}
    if status in ("escalated", "callback_failed"):
        return {"ok": True, "action": "already_escalated"}
    if status == "calling_farmer":
        return {
            "ok": True,
            "action": "calling_farmer",
            "message": "Your offer is already being taken back to the seller.",
        }

    rounds = int(order["rounds"])
    last_farmer = _last_farmer_price(order)
    current_offer = float(order["offer"])
    cap = float(order["buyer_max"])
    history = list(order.get("history") or [])

    if accept:
        agreed = last_farmer if last_farmer is not None else current_offer
        history.append(
            {
                "round": rounds,
                "actor": "buyer",
                "buyer_price": agreed,
                "action": "accept",
                "response_price": agreed,
                "ts": round(time.time(), 3),
            }
        )
        return _confirm_order(order, rounds, agreed, history)

    try:
        buyer_price = float(price)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {"ok": False, "reason": "price must be a number or set accept=true"}
    if buyer_price <= 0:
        return {"ok": False, "reason": "price must be greater than zero"}

    # If the buyer meets or beats the farmer's last stated price, close the deal immediately.
    if last_farmer is not None and buyer_price >= last_farmer:
        history.append(
            {
                "round": rounds,
                "actor": "buyer",
                "buyer_price": buyer_price,
                "action": "accept",
                "response_price": last_farmer,
                "ts": round(time.time(), 3),
            }
        )
        return _confirm_order(order, rounds, last_farmer, history)

    # No agreement and max rounds reached -> escalate.
    if rounds >= MAX_NEGOTIATION_ROUNDS:
        history.append(
            {
                "round": rounds,
                "actor": "buyer",
                "buyer_price": buyer_price,
                "action": "escalate",
                "response_price": None,
                "ts": round(time.time(), 3),
            }
        )
        reason = (
            f"No agreement after {rounds} rounds. Buyer countered {round(buyer_price):,} naira/tonne; "
            f"farmer last asked {round(last_farmer):,} naira/tonne."
            if last_farmer is not None
            else f"No agreement after {rounds} rounds."
        )
        return _escalate_order(order, rounds, reason, history, buyer_price=buyer_price, farmer_price=last_farmer)

    new_cap = max(cap, buyer_price)
    history.append(
        {
            "round": rounds,
            "actor": "buyer",
            "buyer_price": buyer_price,
            "action": "counter",
            "response_price": buyer_price,
            "ts": round(time.time(), 3),
        }
    )
    config.store.update_order(
        order["id"],
        status="calling_farmer",
        offer=buyer_price,
        buyer_max=new_cap,
        history=history,
    )
    return {
        "ok": True,
        "action": "call_farmer",
        "price": buyer_price,
        "round": rounds,
        "next_round": rounds + 1,
    }


def _norm_payment(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip().lower().replace(" ", "_")
    return s or None


def propose_logistics(
    order: dict,
    actor: str,
    *,
    accept: bool = False,
    pickup_date: str | None = None,
    pickup_time: str | None = None,
    pickup_location: str | None = None,
    payment_method: str | None = None,
) -> dict:
    """Negotiate delivery date, time, location, and payment method up to 3 rounds, then escalate."""
    if actor not in ("farmer", "buyer"):
        return {"ok": False, "reason": "actor must be farmer or buyer"}

    log_status = order.get("logistics_status") or "none"
    if log_status == "confirmed":
        return {
            "ok": True,
            "action": "already_confirmed",
            "pickup_date": order.get("pickup_date"),
            "pickup_time": order.get("pickup_time"),
            "pickup_location": order.get("pickup_location"),
            "payment_method": order.get("payment_method"),
        }
    if log_status == "escalated":
        return {"ok": True, "action": "already_escalated"}
    if actor == "farmer" and log_status == "awaiting_buyer":
        return {
            "ok": True,
            "action": "waiting_for_buyer",
            "message": "Your delivery proposal has already been sent to the buyer. We will call you back shortly.",
        }
    if actor == "buyer" and log_status == "awaiting_farmer":
        return {
            "ok": True,
            "action": "waiting_for_farmer",
            "message": "Your delivery counter-proposal has already been sent to the seller. We will call you back shortly.",
        }

    new_date = str(pickup_date).strip() if pickup_date else order.get("pickup_date")
    new_time = str(pickup_time).strip() if pickup_time else order.get("pickup_time")
    new_loc = str(pickup_location).strip() if pickup_location else order.get("pickup_location")
    new_pay = _norm_payment(payment_method) or order.get("payment_method")
    rounds = int(order.get("logistics_rounds") or 0)
    history = list(order.get("logistics_history") or [])

    # Detect if the caller actually changed any proposed term (a counter-proposal, not an acceptance).
    terms_changed = any(
        [
            pickup_date is not None and str(pickup_date).strip() != (order.get("pickup_date") or ""),
            pickup_time is not None and str(pickup_time).strip() != (order.get("pickup_time") or ""),
            pickup_location is not None and str(pickup_location).strip() != (order.get("pickup_location") or ""),
            payment_method is not None and _norm_payment(payment_method) != order.get("payment_method"),
        ]
    )

    # You can only accept an existing proposal when it is your turn AND you did not change the terms.
    expected_turn = "awaiting_buyer" if actor == "buyer" else "awaiting_farmer"
    can_accept = log_status == expected_turn and not terms_changed

    if accept and can_accept:
        history.append(
            {
                "round": max(1, rounds),
                "actor": actor,
                "pickup_date": new_date,
                "pickup_time": new_time,
                "pickup_location": new_loc,
                "payment_method": new_pay,
                "action": "accept",
                "ts": round(time.time(), 3),
            }
        )
        config.store.update_order(
            order["id"],
            pickup_date=new_date,
            pickup_time=new_time,
            pickup_location=new_loc,
            payment_method=new_pay,
            logistics_status="confirmed",
            logistics_rounds=max(1, rounds),
            logistics_history=history,
        )
        ev(
            "logistics_confirmed",
            order_id=order["id"],
            actor=actor,
            rounds=max(1, rounds),
            pickup_date=new_date,
            pickup_time=new_time,
            payment_method=new_pay,
        )
        return {
            "ok": True,
            "action": "confirmed",
            "round": max(1, rounds),
            "pickup_date": new_date,
            "pickup_time": new_time,
            "pickup_location": new_loc,
            "payment_method": new_pay,
        }

    if not any([pickup_date, pickup_time, pickup_location, payment_method]):
        return {
            "ok": False,
            "reason": "provide accept=true or at least one of pickup_date, pickup_time, pickup_location, payment_method",
        }

    if rounds >= MAX_NEGOTIATION_ROUNDS:
        history.append(
            {
                "round": rounds,
                "actor": actor,
                "pickup_date": new_date,
                "pickup_time": new_time,
                "pickup_location": new_loc,
                "payment_method": new_pay,
                "action": "escalate",
                "ts": round(time.time(), 3),
            }
        )
        reason = (
            f"No agreement on delivery date, time, or payment method after {MAX_NEGOTIATION_ROUNDS} rounds."
        )
        config.store.update_order(
            order["id"],
            pickup_date=new_date,
            pickup_time=new_time,
            pickup_location=new_loc,
            payment_method=new_pay,
            logistics_status="escalated",
            logistics_history=history,
            escalation_reason=reason,
            escalated_at=time.time(),
        )
        ev("logistics_escalated", order_id=order["id"], actor=actor, rounds=rounds)
        return {"ok": True, "action": "escalate", "round": rounds}

    next_round = rounds + 1
    next_status = "awaiting_buyer" if actor == "farmer" else "awaiting_farmer"
    next_action = "call_buyer" if actor == "farmer" else "call_farmer"
    history.append(
        {
            "round": next_round,
            "actor": actor,
            "pickup_date": new_date,
            "pickup_time": new_time,
            "pickup_location": new_loc,
            "payment_method": new_pay,
            "action": "propose",
            "ts": round(time.time(), 3),
        }
    )
    config.store.update_order(
        order["id"],
        pickup_date=new_date,
        pickup_time=new_time,
        pickup_location=new_loc,
        payment_method=new_pay,
        logistics_status=next_status,
        logistics_rounds=next_round,
        logistics_history=history,
    )
    return {
        "ok": True,
        "action": next_action,
        "round": next_round,
        "pickup_date": new_date,
        "pickup_time": new_time,
        "pickup_location": new_loc,
        "payment_method": new_pay,
    }
