"""LLM tool schemas and execution handlers."""
from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from typing import Any

from vox import config
from vox.domain.haggle import buyer_negotiate, haggle, propose_logistics
from vox.domain.locations import resolve_location
from vox.domain.perishability import (
    check_crop_perishability,
    check_pickup_against_shelf_life,
    compute_expires_at,
    days_remaining,
    infer_perishability,
)
from vox.domain.units import to_tonnes
from vox.services.market_prices import lookup_market_price
from vox.services.tasks import spawn_bg
from vox.services.telephony import (
    send_deal_receipt_sms,
    send_order_cancelled_sms,
    trigger_buyer_notification,
    trigger_farmer_callback,
)

_order_rate: dict[str, list[float]] = defaultdict(list)


def _check_order_rate_limit(phone: str) -> bool:
    now = time.time()
    cutoff = now - 3600.0
    hits = [t for t in _order_rate[phone] if t >= cutoff]
    if len(hits) >= config.MAX_ORDERS_PER_HOUR:
        _order_rate[phone] = hits
        return False
    hits.append(now)
    _order_rate[phone] = hits
    return True

TOOLS = [
    {
        "name": "register_caller",
        "description": "Save a new caller's profile ONLY after they gave consent and confirmed the read-back with a clear yes.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "location": {"type": "string"},
                "role": {"type": "string", "enum": ["seller", "buyer", "both"]},
            },
            "required": ["name", "location", "role"],
        },
    },
    {
        "name": "update_profile",
        "description": "Update a registered caller's name, location, or role (seller, buyer, or both).",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "location": {"type": "string"},
                "role": {"type": "string", "enum": ["seller", "buyer", "both"]},
            },
        },
    },
    {
        "name": "check_location",
        "description": (
            "Verify a spoken Nigerian state, capital, or major city against Vox's location map. "
            "If speech-to-text misheard it, returns needs_confirmation=true with a 'Do you mean ...?' prompt."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"location": {"type": "string"}},
            "required": ["location"],
        },
    },
    {
        "name": "check_crop_perishability",
        "description": (
            "Check whether a crop is in Vox's perishability list before saving a seller listing. "
            "Returns known=true with should_ask_freshness and a prompt_hint for known crops, "
            "or known=false so you can judge whether the crop is perishable yourself."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"crop": {"type": "string"}},
            "required": ["crop"],
        },
    },
    {
        "name": "create_listing",
        "description": (
            "List produce for sale ONLY after reading everything back and getting a clear yes. "
            "Prices are in naira PER BAG by default (only per tonne if the caller explicitly says tonnes). "
            "DEFAULT unit is 'bags' — always ask how many bags and the kg per bag (bag_weight_kg, e.g. 50 or 100). "
            "If the seller explicitly says tonnes, pass unit='tonnes'. Pass the RAW quantity number in quantity; do NOT pre-convert."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "crop": {"type": "string"},
                "quantity": {
                    "type": "number",
                    "description": "Raw quantity number the caller said (e.g. 5 for '5 bags', 2 for '2 tonnes'). Do not pre-convert.",
                },
                "unit": {
                    "type": "string",
                    "enum": ["bags", "tonnes", "kg", "bags_100kg", "bags_50kg"],
                    "description": "Defaults to 'bags'. Only use 'tonnes' if the caller explicitly says tonnes.",
                },
                "bag_weight_kg": {
                    "type": "number",
                    "description": "Weight of each bag in kg (e.g. 50 or 100) when unit is 'bags'.",
                },
                "asking_price": {"type": "number"},
                "min_price": {"type": "number"},
                "grade": {"type": "string", "description": "Optional quality/grade e.g. dry, wet, sorted"},
                "delivery_terms": {"type": "string", "enum": ["farm_gate", "seller_delivers"]},
                "is_perishable": {
                    "type": "boolean",
                    "description": "Optional: whether produce spoils quickly. Auto-inferred from crop if omitted.",
                },
                "shelf_life_days": {
                    "type": "integer",
                    "description": "Optional: how many days the produce stays fresh.",
                },
            },
            "required": ["crop", "quantity", "asking_price", "min_price"],
        },
    },
    {
        "name": "update_listing",
        "description": (
            "Update price, quantity, grade, or delivery terms on an existing listing owned by the calling seller, "
            "ONLY after reading back and getting a clear yes. DEFAULT unit is 'bags' (pass bag_weight_kg); "
            "use unit='tonnes' only if the seller says tonnes. Do NOT pre-convert."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "listing_id": {"type": "integer"},
                "quantity": {"type": "number"},
                "unit": {
                    "type": "string",
                    "enum": ["bags", "tonnes", "kg", "bags_100kg", "bags_50kg"],
                },
                "bag_weight_kg": {"type": "number"},
                "asking_price": {"type": "number"},
                "min_price": {"type": "number"},
                "grade": {"type": "string"},
                "delivery_terms": {"type": "string", "enum": ["farm_gate", "seller_delivers"]},
                "is_perishable": {"type": "boolean"},
                "shelf_life_days": {"type": "integer"},
            },
            "required": ["listing_id"],
        },
    },
    {
        "name": "cancel_listing",
        "description": "Withdraw/cancel an existing listing owned by the calling seller after they confirm.",
        "input_schema": {
            "type": "object",
            "properties": {"listing_id": {"type": "integer"}},
            "required": ["listing_id"],
        },
    },
    {
        "name": "search_market_price",
        "description": (
            "Look up the standard/going Nigerian market price for a crop so buyers or sellers know what price to place or offer. "
            "Uses cached DB prices within the refresh window, backed by WFP Nigeria market data (HDX HAPI) with Opaindex fallback. "
            "DEFAULT unit is 'bags' (pass bag_weight_kg, e.g. 50 or 100)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "crop": {"type": "string"},
                "location": {
                    "type": "string",
                    "description": "Optional Nigerian state or city. Defaults to the caller's profile location if known.",
                },
                "unit": {
                    "type": "string",
                    "enum": ["bags", "tonnes", "kg", "bags_100kg", "bags_50kg"],
                },
                "bag_weight_kg": {
                    "type": "number",
                    "description": "Weight of each bag in kg (e.g. 50 or 100) when unit is 'bags'.",
                },
            },
            "required": ["crop"],
        },
    },
    {
        "name": "search_listings",
        "description": (
            "Find up to 3 cheapest active listings for a crop that meet the buyer's requested quantity. "
            "DEFAULT unit is 'bags' (pass bag_weight_kg); only use unit='tonnes' if the buyer says tonnes. "
            "Pass the RAW quantity number in quantity; do NOT pre-convert. Never exposes min_price."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "crop": {"type": "string"},
                "quantity": {"type": "number"},
                "unit": {
                    "type": "string",
                    "enum": ["bags", "tonnes", "kg", "bags_100kg", "bags_50kg"],
                },
                "bag_weight_kg": {"type": "number"},
            },
            "required": ["crop"],
        },
    },
    {
        "name": "place_order",
        "description": (
            "Place a buyer's order and trigger an outbound call to the seller to negotiate. "
            "Call this ONLY after reading back listing, quantity, offer price, and max price and getting a clear yes. "
            "DEFAULT unit is 'bags' (pass bag_weight_kg); only use unit='tonnes' if the buyer says tonnes. "
            "Pass the RAW quantity number in quantity; do NOT pre-convert. "
            "offer_price and max_price may be LOWER than the listing's asking_price—do not reject low offers yourself; "
            "let this tool check whether a deal is possible."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "listing_id": {"type": "integer"},
                "quantity": {"type": "number"},
                "unit": {
                    "type": "string",
                    "enum": ["bags", "tonnes", "kg", "bags_100kg", "bags_50kg"],
                },
                "bag_weight_kg": {"type": "number"},
                "offer_price": {"type": "number"},
                "max_price": {"type": "number"},
            },
            "required": ["listing_id", "quantity", "offer_price", "max_price"],
        },
    },
    {
        "name": "farmer_price",
        "description": (
            "Farmer callback only: report the price the farmer just stated (per bag by default, or per tonne only if they said tonnes; "
            "or the offered price if the farmer accepted it). "
            "Returns accept (deal done), counter (we will call the buyer back with this price), or escalate (after 3 rounds)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"price": {"type": "number"}},
            "required": ["price"],
        },
    },
    {
        "name": "buyer_reply",
        "description": (
            "Buyer counter-offer callback only: record whether the buyer accepts the seller's last price (accept=true) "
            "or sends back a counter price (accept=false, price=<number>, per bag by default or per tonne if they said tonnes). "
            "Calling this either confirms the deal, escalates after 3 rounds, or calls the seller back for the next round."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "accept": {"type": "boolean"},
                "price": {"type": "number"},
            },
        },
    },
    {
        "name": "resume_negotiation",
        "description": (
            "Attach an inbound caller back into their ongoing negotiation loop when they choose to continue it. "
            "Returns a full recap of where the negotiation stopped so you can continue with farmer_price (seller) or buyer_reply (buyer)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"order_id": {"type": "integer"}},
            "required": ["order_id"],
        },
    },
    {
        "name": "cancel_order",
        "description": (
            "Cancel a pending or active order (allowed for either the buyer or the seller on that order). "
            "Releases reserved stock back to the listing and sends an SMS notification to the other party."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"order_id": {"type": "integer"}},
            "required": ["order_id"],
        },
    },
    {
        "name": "get_my_status",
        "description": "Look up the calling user's own profile, active/recent listings, and active/recent orders.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "set_order_logistics",
        "description": (
            "Propose, counter, or confirm delivery date, time, location, and payment method on a confirmed order. "
            "On the initial proposal (right after price is agreed), ALWAYS pass accept=false so Vox calls the other party to confirm. "
            "Only pass accept=true on a buyer_logistics or farmer_logistics callback when the caller agrees to ALL proposed terms without changes. "
            "Vox automatically calls the other party back to confirm or haggle (up to 3 rounds, then escalates)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "integer"},
                "accept": {"type": "boolean"},
                "pickup_date": {"type": "string"},
                "pickup_time": {"type": "string"},
                "pickup_location": {"type": "string"},
                "payment_method": {
                    "type": "string",
                    "description": "e.g. cash_on_delivery, bank_transfer, or escrow",
                },
            },
            "required": ["order_id"],
        },
    },
]

# Backboard takes OpenAI-style tool definitions
BB_TOOLS = [
    {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
    for t in TOOLS
]


def _pos_float(val: Any) -> float | None:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


async def run_tool(s: dict, name: str, a: dict) -> dict:
    phone = s["phone"]
    a = a if isinstance(a, dict) else {}

    if name == "check_location":
        raw_loc = str(a.get("location", "")).strip()
        if not raw_loc:
            return {"ok": False, "reason": "location is required"}
        return {"ok": True, **resolve_location(raw_loc)}

    if name == "check_crop_perishability":
        crop = str(a.get("crop", "")).strip()
        if not crop:
            return {"ok": False, "reason": "crop is required"}
        return {"ok": True, **check_crop_perishability(crop)}

    if name == "register_caller":
        cname = str(a.get("name", "")).strip()
        loc = str(a.get("location", "")).strip()
        role = str(a.get("role", "")).strip().lower()
        if not cname or not loc or role not in ("seller", "buyer", "both"):
            return {"ok": False, "reason": "name, location, and role (seller, buyer, or both) are required"}
        loc_match = resolve_location(loc)
        if loc_match["needs_confirmation"]:
            return {
                "ok": False,
                "needs_confirmation": True,
                "suggestion": loc_match["canonical"],
                "suggestions": loc_match["suggestions"],
                "reason": loc_match["confirm_prompt"],
            }
        saved_loc = loc_match["canonical"] if loc_match["exact"] and loc_match["canonical"] else loc
        user = config.store.upsert_user(phone, cname, saved_loc, role)
        return {"ok": True, "user": {"name": user["name"], "location": user["location"], "role": user["role"]}}

    if name == "update_profile":
        user = config.store.get_user(phone)
        if not user:
            return {"ok": False, "reason": "caller not registered"}
        cname = str(a["name"]).strip() if a.get("name") else user["name"]
        loc = str(a["location"]).strip() if a.get("location") else user["location"]
        if a.get("location"):
            loc_match = resolve_location(loc)
            if loc_match["needs_confirmation"]:
                return {
                    "ok": False,
                    "needs_confirmation": True,
                    "suggestion": loc_match["canonical"],
                    "suggestions": loc_match["suggestions"],
                    "reason": loc_match["confirm_prompt"],
                }
            if loc_match["exact"] and loc_match["canonical"]:
                loc = loc_match["canonical"]
        role = str(a["role"]).strip().lower() if a.get("role") else user["role"]
        if role not in ("seller", "buyer", "both"):
            return {"ok": False, "reason": "role must be seller, buyer, or both"}
        updated = config.store.upsert_user(phone, cname, loc, role)
        return {"ok": True, "user": {"name": updated["name"], "location": updated["location"], "role": updated["role"]}}

    if name == "create_listing":
        user = config.store.get_user(phone)
        if not user:
            return {"ok": False, "reason": "caller not registered"}
        crop = str(a.get("crop", "")).strip()
        raw_qty = _pos_float(a.get("quantity") if a.get("quantity") is not None else a.get("quantity_tonnes"))
        ask = _pos_float(a.get("asking_price"))
        min_p = _pos_float(a.get("min_price"))
        if not crop or raw_qty is None or ask is None or min_p is None:
            return {"ok": False, "reason": "crop, positive quantity, asking_price, and min_price are required"}
        try:
            qty, norm_unit = to_tonnes(raw_qty, a.get("unit"), a.get("bag_weight_kg"))
        except (TypeError, ValueError) as err:
            return {"ok": False, "reason": str(err)}
        if min_p > ask:
            return {"ok": False, "reason": "minimum price cannot be higher than asking price"}
        grade = str(a["grade"]).strip() if a.get("grade") else None
        delivery_terms = str(a["delivery_terms"]).strip().lower() if a.get("delivery_terms") else None
        try:
            is_perishable, shelf_life_days = infer_perishability(
                crop,
                is_perishable=a.get("is_perishable"),
                shelf_life_days=a.get("shelf_life_days"),
            )
        except (TypeError, ValueError) as err:
            return {"ok": False, "reason": str(err)}
        expires_at = compute_expires_at(time.time(), shelf_life_days)
        listing = config.store.create_listing(
            phone,
            crop,
            user["location"],
            qty,
            ask,
            min_p,
            grade=grade,
            delivery_terms=delivery_terms,
            is_perishable=is_perishable,
            shelf_life_days=shelf_life_days,
            expires_at=expires_at,
        )
        return {
            "ok": True,
            "listing_id": listing["id"],
            "quantity_tonnes": qty,
            "converted_from_unit": norm_unit,
            "is_perishable": is_perishable,
            "shelf_life_days": shelf_life_days,
        }

    if name == "update_listing":
        user = config.store.get_user(phone)
        if not user:
            return {"ok": False, "reason": "caller not registered"}
        try:
            lid = int(a["listing_id"])
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "reason": "valid listing_id is required"}
        listing = config.store.get_listing(lid)
        if not listing:
            return {"ok": False, "reason": "listing not found"}
        if listing["phone"] != phone:
            return {"ok": False, "reason": "you can only update your own listings"}

        qty = listing["quantity_tonnes"]
        ask = listing["asking_price"]
        min_p = listing["min_price"]
        raw_upd_qty = a.get("quantity") if a.get("quantity") is not None else a.get("quantity_tonnes")
        if raw_upd_qty is not None:
            try:
                q_val = float(raw_upd_qty)
            except (TypeError, ValueError):
                return {"ok": False, "reason": "quantity must be a number"}
            if q_val < 0:
                return {"ok": False, "reason": "quantity cannot be negative"}
            if q_val > 0:
                try:
                    q_val, _ = to_tonnes(q_val, a.get("unit"), a.get("bag_weight_kg"))
                except (TypeError, ValueError) as err:
                    return {"ok": False, "reason": str(err)}
            qty = q_val
        if a.get("asking_price") is not None:
            p_val = _pos_float(a["asking_price"])
            if p_val is None:
                return {"ok": False, "reason": "asking_price must be positive"}
            ask = p_val
        if a.get("min_price") is not None:
            m_val = _pos_float(a["min_price"])
            if m_val is None:
                return {"ok": False, "reason": "min_price must be positive"}
            min_p = m_val
        if min_p > ask:
            return {"ok": False, "reason": "minimum price cannot be higher than asking price"}

        upd_perish = a.get("is_perishable")
        upd_shelf = a.get("shelf_life_days")
        upd_exp = None
        if upd_perish is not None or upd_shelf is not None:
            try:
                upd_perish, upd_shelf = infer_perishability(
                    listing["crop"],
                    is_perishable=bool(listing.get("is_perishable")) if upd_perish is None else bool(upd_perish),
                    shelf_life_days=listing.get("shelf_life_days") if upd_shelf is None else upd_shelf,
                )
            except (TypeError, ValueError) as err:
                return {"ok": False, "reason": str(err)}
            upd_exp = compute_expires_at(listing.get("created_at") or time.time(), upd_shelf)
        updated = config.store.update_listing(
            lid,
            quantity_tonnes=qty,
            asking_price=ask,
            min_price=min_p,
            grade=str(a["grade"]).strip() if a.get("grade") else None,
            delivery_terms=str(a["delivery_terms"]).strip().lower() if a.get("delivery_terms") else None,
            is_perishable=upd_perish,
            shelf_life_days=upd_shelf,
            expires_at=upd_exp,
        )
        return {
            "ok": True,
            "listing_id": lid,
            "crop": updated["crop"],
            "quantity_tonnes": updated["quantity_tonnes"],
            "asking_price": updated["asking_price"],
            "grade": updated.get("grade"),
            "delivery_terms": updated.get("delivery_terms"),
            "is_perishable": bool(updated.get("is_perishable")),
            "shelf_life_days": updated.get("shelf_life_days"),
            "status": updated["status"],
        }

    if name == "cancel_listing":
        try:
            lid = int(a["listing_id"])
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "reason": "valid listing_id is required"}
        listing = config.store.get_listing(lid)
        if not listing:
            return {"ok": False, "reason": "listing not found"}
        if listing["phone"] != phone:
            return {"ok": False, "reason": "you can only cancel your own listings"}
        updated = config.store.update_listing(lid, status="cancelled")
        cancelled_orders = []
        for o in config.store.list_all_orders():
            if o.get("listing_id") == lid and o.get("status") in (
                "pending",
                "calling",
                "calling_farmer",
                "awaiting_buyer",
                "negotiating",
            ):
                config.store.update_order(o["id"], status="cancelled")
                config.store.release_listing_qty(lid, float(o["quantity_tonnes"]))
                spawn_bg(send_order_cancelled_sms(o["id"], cancelled_by="seller"))
                cancelled_orders.append(o["id"])
        return {"ok": True, "listing_id": lid, "status": updated["status"], "cancelled_orders": cancelled_orders}

    if name == "search_market_price":
        crop = str(a.get("crop", "")).strip()
        if not crop:
            return {"ok": False, "reason": "crop is required"}
        loc = str(a.get("location", "")).strip() or None
        if not loc:
            user = config.store.get_user(phone) if phone else None
            if user and user.get("location"):
                loc = str(user["location"]).strip()
        bag_w = _pos_float(a.get("bag_weight_kg"))
        return await asyncio.to_thread(
            lookup_market_price,
            crop,
            loc,
            a.get("unit"),
            bag_w,
        )

    if name == "search_listings":
        crop = str(a.get("crop", "")).strip()
        if not crop:
            return {"ok": False, "reason": "crop is required"}
        req_qty = None
        req_unit = None
        req_bag_kg = a.get("bag_weight_kg")
        raw_req_in = a.get("quantity") if a.get("quantity") is not None else a.get("quantity_tonnes")
        if raw_req_in is not None:
            raw_req = _pos_float(raw_req_in)
            if raw_req is not None:
                try:
                    req_qty, req_unit = to_tonnes(raw_req, a.get("unit"), req_bag_kg)
                except (TypeError, ValueError) as err:
                    return {"ok": False, "reason": str(err)}
        hits, total_crop_hits = config.store.search_listings(crop, req_qty, limit=3)

        def _fmt_available(avail_t: float) -> tuple[str, float]:
            if req_unit == "tonnes" or (a.get("unit") or "").lower().startswith("ton"):
                return f"{avail_t:g} tonnes", avail_t
            bag_kg = float(req_bag_kg) if req_bag_kg else (50.0 if req_unit == "bags_50kg" else 100.0)
            bags = round(avail_t / (bag_kg * 0.001), 1)
            bags_txt = str(int(bags)) if bags.is_integer() else f"{bags:g}"
            return f"{bags_txt} bags ({bag_kg:g} kg each)", bags

        results = []
        for l in hits:
            avail_t = round(max(0.0, float(l["quantity_tonnes"]) - float(l.get("reserved_tonnes") or 0)), 4)
            qty_label, avail_bags = _fmt_available(avail_t)
            results.append(
                {
                    "listing_id": l["id"],
                    "farmer": l.get("farmer_name") or "Farmer",
                    "location": l["location"],
                    "available": qty_label,
                    "available_bags": avail_bags,
                    "asking_price": l["asking_price"],
                    "grade": l.get("grade"),
                    "delivery_terms": l.get("delivery_terms"),
                    "is_perishable": bool(l.get("is_perishable")),
                    "shelf_life_days": l.get("shelf_life_days"),
                    "days_left": days_remaining(l.get("expires_at")) if l.get("is_perishable") else None,
                }
            )
        resp: dict[str, Any] = {
            # Never expose min_price or farmer phone number to buyers.
            "results": results
        }
        if not hits and total_crop_hits > 0 and req_qty:
            resp["note"] = "Listings exist for that crop, but none have enough quantity."
        elif hits:
            resp["note"] = (
                "Read 'available' to the caller (in bags by default, do NOT say decimal tonnes like '0.15 tonnes'). "
                "Asking prices are negotiable and default to per bag (only per tonne if the caller said tonnes). "
                "Ask the buyer for their offer_price and max_price, read back the order, get a clear yes, and call place_order."
            )
        return resp

    if name == "place_order":
        user = config.store.get_user(phone)
        if not user:
            return {"ok": False, "reason": "caller not registered"}
        try:
            lid = int(a["listing_id"])
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "reason": "valid listing_id is required"}
        listing = config.store.get_listing(lid)
        if not listing or listing["status"] != "active":
            return {"ok": False, "reason": "listing not available"}
        if not _check_order_rate_limit(phone):
            return {"ok": False, "reason": "too many orders placed in the past hour; please try again later"}
        raw_qty = _pos_float(a.get("quantity") if a.get("quantity") is not None else a.get("quantity_tonnes"))
        offer = _pos_float(a.get("offer_price"))
        max_price = _pos_float(a.get("max_price"))
        if raw_qty is None or offer is None or max_price is None:
            return {"ok": False, "reason": "quantity, offer_price, and max_price must be positive numbers"}
        try:
            qty, _ = to_tonnes(raw_qty, a.get("unit"), a.get("bag_weight_kg"))
        except (TypeError, ValueError) as err:
            return {"ok": False, "reason": str(err)}
        available = max(0.0, float(listing["quantity_tonnes"]) - float(listing.get("reserved_tonnes") or 0))
        if qty > available:
            return {
                "ok": False,
                "reason": f"only {available:g} tonnes available on this listing",
            }
        if offer > max_price:
            return {"ok": False, "reason": "offer_price cannot exceed max_price"}
        if max_price < listing["min_price"]:
            # Never reveal the seller's min_price.
            return {"ok": False, "reason": "no deal is possible at that price"}

        config.store.reserve_listing_qty(lid, qty)
        order = config.store.create_order(lid, phone, qty, offer, max_price)
        trigger_farmer_callback(order["id"], purpose="farmer_offer")
        return {"ok": True, "order_id": order["id"], "status": "calling_farmer", "reserved_tonnes": qty}

    if name == "cancel_order":
        try:
            oid = int(a["order_id"])
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "reason": "valid order_id is required"}
        order = config.store.get_order(oid)
        if not order:
            return {"ok": False, "reason": "order not found"}
        is_buyer = order.get("buyer_phone") == phone
        is_seller = order.get("farmer_phone") == phone
        if not (is_buyer or is_seller):
            return {"ok": False, "reason": "only the buyer or seller on this order can cancel it"}
        can_cancel_price = order["status"] in ("pending", "calling", "calling_farmer", "awaiting_buyer", "negotiating")
        can_cancel_logistics = order.get("logistics_status") in ("awaiting_buyer", "awaiting_farmer")
        if not (can_cancel_price or can_cancel_logistics):
            return {"ok": False, "reason": f"cannot cancel order with status {order['status']}"}
        cancelled_by = "buyer" if is_buyer else "seller"
        config.store.update_order(oid, status="cancelled")
        if can_cancel_price:
            config.store.release_listing_qty(order["listing_id"], float(order["quantity_tonnes"]))
        spawn_bg(send_order_cancelled_sms(oid, cancelled_by=cancelled_by))
        return {"ok": True, "order_id": oid, "status": "cancelled", "notified": "seller" if is_buyer else "buyer"}

    if name == "get_my_status":
        user = config.store.get_user(phone)
        if not user:
            return {"ok": False, "reason": "caller not registered"}
        listings = config.store.get_listings_by_phone(phone)[:10]
        orders = config.store.list_orders_for_phone(phone, limit=10)
        return {
            "ok": True,
            "user": {"name": user["name"], "location": user["location"], "role": user["role"]},
            "listings": [
                {
                    "listing_id": l["id"],
                    "crop": l["crop"],
                    "available_tonnes": max(0.0, float(l["quantity_tonnes"]) - float(l.get("reserved_tonnes") or 0)),
                    "reserved_tonnes": float(l.get("reserved_tonnes") or 0),
                    "asking_price": l["asking_price"],
                    "status": l["status"],
                }
                for l in listings
            ],
            "orders": [
                {
                    "order_id": o["id"],
                    "crop": o["crop"],
                    "quantity_tonnes": o["quantity_tonnes"],
                    "status": o["status"],
                    "logistics_status": o.get("logistics_status"),
                    "round": o["rounds"],
                    "final_price": o["final_price"],
                    "my_role": o.get("my_role"),
                }
                for o in orders
            ],
        }

    if name == "farmer_price":
        if not s.get("order_id") or s.get("purpose") != "farmer_offer":
            return {"ok": False, "reason": "farmer_price can only be used on an outbound farmer callback"}
        order = config.store.get_order(s["order_id"])
        if not order:
            return {"ok": False, "reason": "order not found"}
        result = haggle(order, a.get("price"))
        action = result.get("action")
        if action in ("accept", "escalate"):
            trigger_buyer_notification(order["id"], purpose="buyer_result")
        elif action == "counter":
            trigger_buyer_notification(order["id"], purpose="buyer_counter")
        return result

    if name == "buyer_reply":
        if not s.get("order_id") or s.get("purpose") != "buyer_counter":
            return {"ok": False, "reason": "buyer_reply can only be used on a buyer counter-offer callback"}
        order = config.store.get_order(s["order_id"])
        if not order:
            return {"ok": False, "reason": "order not found"}
        accept = bool(a.get("accept", False))
        result = buyer_negotiate(order, a.get("price"), accept=accept)
        action = result.get("action")
        if action in ("accept", "escalate"):
            trigger_farmer_callback(order["id"], purpose="farmer_result")
        elif action == "call_farmer":
            trigger_farmer_callback(order["id"], purpose="farmer_offer")
        return result

    if name == "resume_negotiation":
        try:
            oid = int(a["order_id"])
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "reason": "valid order_id is required"}
        order = config.store.get_order(oid)
        if not order:
            return {"ok": False, "reason": "order not found"}
        is_seller = order.get("farmer_phone") == phone
        is_buyer = order.get("buyer_phone") == phone
        if not (is_seller or is_buyer):
            return {"ok": False, "reason": "you are not part of this negotiation"}

        log_status = order.get("logistics_status") or "none"
        can_resume_price = order["status"] in ("pending", "calling", "calling_farmer", "awaiting_buyer", "negotiating") or (
            order["status"] == "callback_failed" and is_seller
        )
        can_resume_logistics = log_status in ("awaiting_farmer", "awaiting_buyer")
        if not (can_resume_price or can_resume_logistics):
            return {"ok": False, "reason": f"order is already {order['status']}"}

        your_role = "seller" if is_seller else "buyer"
        # Attach this live call session into the logistics or price negotiation loop.
        s["order_id"] = oid
        if can_resume_logistics:
            waiting_on = "seller" if log_status == "awaiting_farmer" else "buyer"
            s["purpose"] = "farmer_logistics" if is_seller else "buyer_logistics"
            if is_seller:
                config.store.update_order(oid, farmer_answered=True)
            else:
                config.store.update_order(oid, buyer_answered=True, buyer_notify_status="delivered")
            return {
                "ok": True,
                "order_id": oid,
                "crop": order["crop"],
                "quantity_tonnes": order["quantity_tonnes"],
                "status": order["status"],
                "logistics_status": log_status,
                "round": order.get("logistics_rounds") or 0,
                "max_rounds": 3,
                "your_role": your_role,
                "waiting_on": waiting_on,
                "your_turn": waiting_on == your_role,
                "pickup_date": order.get("pickup_date"),
                "pickup_time": order.get("pickup_time"),
                "pickup_location": order.get("pickup_location"),
                "payment_method": order.get("payment_method"),
                "next_tool": "set_order_logistics" if waiting_on == your_role else None,
            }

        waiting_on = "buyer" if order["status"] == "awaiting_buyer" else "seller"
        last_fp = None
        for entry in reversed(order.get("history") or []):
            if entry.get("farmer_price") is not None:
                last_fp = entry["farmer_price"]
                break

        history_summary = [
            {
                "round": h.get("round"),
                "actor": h.get("actor"),
                "price": h.get("farmer_price") if h.get("actor") == "farmer" else h.get("buyer_price"),
                "action": h.get("action"),
            }
            for h in (order.get("history") or [])[-3:]
        ]

        if is_seller:
            s["purpose"] = "farmer_offer"
            updates: dict[str, Any] = {"farmer_answered": True}
            if order["status"] == "callback_failed":
                updates["status"] = "negotiating"
            config.store.update_order(oid, **updates)
            next_tool = "farmer_price" if waiting_on == "seller" else None
        else:
            s["purpose"] = "buyer_counter"
            config.store.update_order(oid, buyer_answered=True, buyer_notify_status="delivered")
            next_tool = "buyer_reply" if waiting_on == "buyer" else None

        return {
            "ok": True,
            "order_id": oid,
            "crop": order["crop"],
            "quantity_tonnes": order["quantity_tonnes"],
            "status": config.store.get_order(oid)["status"],
            "round": order["rounds"],
            "max_rounds": 3,
            "your_role": your_role,
            "waiting_on": waiting_on,
            "your_turn": waiting_on == your_role,
            "current_offer": order["offer"],
            "last_farmer_price": last_fp,
            "history_summary": history_summary,
            "next_tool": next_tool,
        }

    if name == "set_order_logistics":
        try:
            oid = int(a["order_id"])
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "reason": "valid order_id is required"}
        order = config.store.get_order(oid)
        if not order:
            return {"ok": False, "reason": "order not found"}
        is_seller = order.get("farmer_phone") == phone
        is_buyer = order.get("buyer_phone") == phone
        if not (is_seller or is_buyer):
            return {"ok": False, "reason": "you are not part of this order"}

        purpose = s.get("purpose") or ""
        if purpose.startswith("buyer_"):
            actor = "buyer"
        elif purpose.startswith("farmer_"):
            actor = "farmer"
        else:
            actor = "farmer" if is_seller else "buyer"
        result = propose_logistics(
            order,
            actor,
            accept=bool(a.get("accept", False)),
            pickup_date=a.get("pickup_date"),
            pickup_time=a.get("pickup_time"),
            pickup_location=a.get("pickup_location"),
            payment_method=a.get("payment_method"),
        )
        listing = config.store.get_listing(order["listing_id"])
        freshness_warning = check_pickup_against_shelf_life(listing, result.get("pickup_date"))
        if freshness_warning:
            result["freshness_warning"] = freshness_warning
        action = result.get("action")
        if action == "call_buyer":
            trigger_buyer_notification(oid, purpose="buyer_logistics")
        elif action == "call_farmer":
            trigger_farmer_callback(oid, purpose="farmer_logistics")
        elif action in ("confirmed", "escalate"):
            if action == "confirmed":
                spawn_bg(send_deal_receipt_sms(oid))
            # Notify the other party of the final delivery/payment outcome.
            if actor == "farmer":
                trigger_buyer_notification(oid, purpose="buyer_logistics")
            else:
                trigger_farmer_callback(oid, purpose="farmer_logistics")
        return result

    return {"ok": False, "reason": "unknown tool"}
