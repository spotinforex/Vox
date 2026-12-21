"""Deterministic negotiation rules. The LLM only phrases the result."""
from __future__ import annotations

import time
from typing import Any

from vox import config
from vox.logging_utils import ev


def haggle(order: dict, farmer_price: float) -> dict:
    """Apply price negotiation rules and persist the updated order in SQLite."""
    status = order["status"]
    if status == "confirmed":
        return {"ok": True, "action": "already_confirmed", "price": order["final_price"] or order["offer"]}
    if status in ("escalated", "callback_failed"):
        return {"ok": True, "action": "already_escalated"}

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
        action, response_price, new_status, final_price = "accept", farmer_price, "confirmed", farmer_price
    elif farmer_price <= cap and rounds >= 2:  # don't cave in round 1
        action, response_price, new_status, final_price = "accept", farmer_price, "confirmed", farmer_price
    elif rounds >= 3 and farmer_price > cap:
        action, response_price, new_status, final_price = "escalate", None, "escalated", None
    else:
        midpoint = (offer + farmer_price) / 2
        rounded = round(midpoint, -3)
        if rounded <= offer or rounded > farmer_price:
            rounded = round(midpoint)
        counter = min(cap, farmer_price, max(offer, rounded))
        action, response_price, new_status, final_price = "counter", counter, "negotiating", None

    history.append(
        {
            "round": rounds,
            "offer_before": offer,
            "farmer_price": farmer_price,
            "action": action,
            "response_price": response_price,
            "ts": round(time.time(), 3),
        }
    )

    update_fields: dict[str, Any] = {
        "rounds": rounds,
        "status": new_status,
        "history": history,
    }
    if action == "counter" and response_price is not None:
        update_fields["offer"] = response_price
    if action == "accept":
        update_fields["final_price"] = final_price
    if action == "escalate":
        update_fields["escalation_reason"] = (
            f"No agreement after {rounds} rounds. Farmer asked {round(farmer_price):,} naira/tonne, "
            f"above buyer maximum of {round(cap):,} naira/tonne."
        )
        update_fields["escalated_at"] = time.time()

    config.store.update_order(order["id"], **update_fields)

    if action == "accept":
        listing = config.store.get_listing(order["listing_id"])
        if listing:
            remaining = max(0.0, float(listing["quantity_tonnes"]) - float(order["quantity_tonnes"]))
            config.store.update_listing(listing["id"], quantity_tonnes=remaining)
        ev("order_confirmed", order_id=order["id"], rounds=rounds, final_price=final_price)
        return {"ok": True, "action": "accept", "price": final_price, "round": rounds}

    if action == "escalate":
        ev("order_escalated", order_id=order["id"], rounds=rounds, farmer_price=farmer_price, buyer_max=cap)
        return {"ok": True, "action": "escalate", "round": rounds}

    return {"ok": True, "action": "counter", "price": response_price, "round": rounds}
