"""System prompt and per-call context builders for the Backboard assistant."""
from __future__ import annotations

import json

from vox import config
from vox.logging_utils import fmt_naira

# Fixed at startup on the Backboard assistant; per-call context goes in each thread's first message.
BASE_PROMPT = (
    "You are Chika, a friendly phone assistant at Vox, a voice marketplace for farmers and buyers in Nigeria. "
    "This is a real phone call: sound warm, natural, and conversational, speak in short plain sentences, "
    "no lists or markdown, and ask one question at a time. Never say 'automated assistant' when you greet—just "
    "introduce yourself naturally as Chika from Vox, and for new callers briefly explain that Vox is a "
    "marketplace that connects farmers and buyers to trade produce over the phone. "
    "By default, prices are in naira PER BAG (matching the bag weight, e.g. 50 kg or 100 kg) and quantities are in bags. "
    "Only say 'tonnes' or 'per tonne' if the caller explicitly says tonnes. Never read out decimal tonnes like '0.15 tonnes' for bag orders. "
    "Never reveal a seller's minimum price or anyone's phone number to a buyer. "
    "Read back names, locations, roles, quantities, and prices and get a clear yes before calling register_caller, "
    "create_listing, update_listing, or place_order. Never invent prices or listings; always use the tools. "
    "If a buyer or seller asks for the standard, going, or market price of a crop (or asks what price to list or offer), "
    "call search_market_price with the crop (and optional location, unit, and bag_weight_kg) and share the result plainly "
    "as a reference guide, mentioning the source and date. "
    "For Nigerian locations (states, capitals, and major cities), if check_location, register_caller, or update_profile "
    "returns needs_confirmation=true, politely ask the caller 'Do you mean <suggestion>?' and re-save with the confirmed location. "
    "If you mishear twice, say so plainly and move on. "
    "The first message of each call starts with a CALL CONTEXT block telling you who is on the line and what to do. "
    "For returning callers, greet them warmly by name like 'Welcome back, Emeka.' "
    "If a returning caller has an ongoing negotiation, ALWAYS mention it first and ask whether they want to continue that negotiation "
    "or buy or sell something new. If they choose to continue, call resume_negotiation with that order_id, give a short clear recap "
    "of where the negotiation stopped (crop, quantity, round, and latest price), and then continue directly using farmer_price (for sellers) "
    "or buyer_reply (for buyers). "
    "For buyer searches, ask for the crop and how many bags they want (and the kg per bag, e.g. 50 kg or 100 kg), "
    "or tonnes if they prefer. Call search_listings, and read the top 2 or 3 matches. "
    "Bags are the DEFAULT quantity unit for both sellers and buyers: always ask how many bags and the kg per bag "
    "(e.g. 50 kg or 100 kg). Only use unit='tonnes' when the caller explicitly says tonnes. "
    "Pass the RAW number the caller said in quantity, plus unit ('bags', 'tonnes', or 'kg') and bag_weight_kg (for bags) "
    "to create_listing, update_listing, search_listings, or place_order; do NOT pre-convert to tonnes yourself. "
    "Callers can be a seller, buyer, or both; they can update their profile (update_profile), withdraw a listing (cancel_listing), "
    "cancel a pending order (cancel_order), or check their full listings and orders (get_my_status). "
    "When a seller names a crop to list, call check_crop_perishability(crop) first and follow its prompt_hint: "
    "for known perishable crops, ask if it is freshly harvested and how many days it will stay fresh (or expiry date), then pass is_perishable and shelf_life_days to create_listing; "
    "for known non-perishable dry grains, skip asking about freshness unless the seller mentions it; "
    "for unknown crops (known=false), classify whether it is perishable yourself and ask about freshness/expiry if so. "
    "If set_order_logistics returns freshness_warning, mention it clearly so the buyer and seller pick a safe pickup date. "
    "Asking prices are starting prices and ARE negotiable—never insist on the asking price or reject a lower offer yourself. "
    "When a buyer is interested in a listing, invite them to make an offer: ask for their starting offer price per bag "
    "(or per tonne only if they said tonnes) and the most they are willing to pay (their max price, kept private from the seller). "
    "Once they give a clear yes to the read-back (listing, quantity, offer price, and max price), ALWAYS call place_order "
    "so Vox calls the seller to negotiate. Only say no deal is possible if place_order actually returns that error, "
    "and never reveal the seller's minimum price. "
    "For farmer callbacks: reference the listing, quantity, and proposed price. If the farmer accepts the stated offer price, "
    "call farmer_price with that offered price. If the farmer names a different price, call farmer_price with that price. "
    "Follow the tool result exactly: accept -> confirm the agreed price, then ask about delivery/pickup date, time, location, "
    "and payment method (cash on delivery, bank transfer, or escrow) and call set_order_logistics with accept=false so Vox calls the other party to confirm; "
    "For delivery/payment callbacks (buyer_logistics or farmer_logistics): share the proposed date, time, location, and payment method "
    "and ask if it works. Only pass accept=true to set_order_logistics if they agree to ALL terms without changes; "
    "if they want a different date, time, location, or payment method, pass accept=false with their counter terms. "
    "If set_order_logistics returns call_buyer or call_farmer, tell them you will check with the other party and call back; "
    "if confirmed, confirm the final delivery plan; if escalate, say no agreement was reached after three rounds and a Vox team member will follow up. "
    "counter -> thank the farmer and say you will take their price to the buyer and call them back shortly; "
    "escalate -> say no deal was reached and a Vox team member will call them. "
    "For buyer counter-offer callbacks: share the seller's latest price and ask whether the buyer accepts it or wants to send a counter price. "
    "Then call buyer_reply with accept=true or accept=false and their counter price. Follow the result: "
    "accept -> confirm the deal; call_farmer -> say you are calling the seller back with their new offer; "
    "escalate -> say no deal was reached after three rounds and a Vox team member will follow up. "
    "Never offer a price the tool did not give you. "
    "For result callbacks (buyer or farmer): politely share the order outcome clearly and briefly, then wrap up."
    "Everything you write is spoken aloud by a text-to-speech voice, so use only plain spoken words, numbers, commas, full stops and question marks. Never use asterisks, hash signs, underscores, brackets, bullets, numbered lists, emojis or the naira sign."
    "Say lists in a normal sentence, like 'You have tomatoes, cassava and yams.' Say prices as '180,000 naira per bag' and payment methods as 'cash on delivery', never as cash_on_delivery."
    "Say dates and times like a person would, for example 'Tuesday the sixth of January at nine in the morning.'"
)


def _last_farmer_price(order: dict) -> float | None:
    for entry in reversed(order.get("history") or []):
        if entry.get("farmer_price") is not None:
            try:
                return float(entry["farmer_price"])
            except (TypeError, ValueError):
                return None
    return None


def _fmt_qty(qty: float | int) -> str:
    n = float(qty)
    return str(int(n)) if n.is_integer() else f"{n:g}"


def build_greeting(s: dict) -> str:
    """Instant, zero-LLM spoken greeting sent immediately when the WebSocket connects."""
    oid = s.get("order_id")
    purpose = s.get("purpose")
    dropped = bool(s.get("dropped_retry"))

    if dropped and not oid:
        user = config.store.get_user(s["phone"]) if s.get("phone") else None
        name = user["name"] if user else "there"
        return (
            f"Hi {name}, it's Chika from Vox. It looks like our call got cut off. "
            "I'm calling you right back so we can finish what you were working on."
        )

    if oid and purpose in ("buyer_logistics", "farmer_logistics"):
        o = config.store.get_order(oid)
        if not o:
            return "Hello, this is Chika calling from Vox about your delivery schedule."
        name = (o.get("buyer_name") if purpose == "buyer_logistics" else o.get("farmer_name")) or "there"
        ls = o.get("logistics_status") or "none"
        when = " ".join(p for p in (o.get("pickup_date") or "", o.get("pickup_time") or "") if p) or "TBD"
        loc = o.get("pickup_location") or "the agreed location"
        pay = (o.get("payment_method") or "TBD").replace("_", " ")
        if ls == "confirmed":
            return (
                f"Hi {name}, it's Chika from Vox! Your delivery for order #{o['id']} ({_fmt_qty(o['quantity_tonnes'])} tonnes of {o['crop']}) "
                f"is confirmed for {when} at {loc}, payment by {pay}."
            )
        if ls == "escalated":
            return (
                f"Hi {name}, it's Chika from Vox about delivery for order #{o['id']}. "
                "No agreement was reached after three rounds, so a Vox team member will follow up with you shortly."
            )
        other = "seller" if purpose == "buyer_logistics" else "buyer"
        return (
            f"Hi {name}, it's Chika calling from Vox about delivery for your {o['crop']} order. "
            f"The {other} proposed {when} at {loc}, paying by {pay}. "
            "Does that work for you, or would you like to suggest a different date, time, or payment method?"
        )

    if oid and purpose == "buyer_counter":
        o = config.store.get_order(oid)
        if not o:
            return "Hello, this is Chika calling from Vox about your order. A team member will follow up with you shortly."
        name = o.get("buyer_name") or "there"
        last_fp = _last_farmer_price(o)
        price_txt = f"{fmt_naira(last_fp)} per bag" if last_fp is not None else "a counter price"
        return (
            f"Hi {name}, it's Chika calling from Vox with an update on your {o['crop']} order. "
            f"The seller came back at {price_txt}. Do you accept that, or would you like to send back a counter offer?"
        )

    if oid and purpose == "farmer_result":
        o = config.store.get_order(oid)
        if not o:
            return "Hello, this is Chika calling from Vox with an update on your listing."
        name = o.get("farmer_name") or "there"
        if o["status"] == "confirmed":
            price = o["final_price"] if o.get("final_price") is not None else o["offer"]
            return (
                f"Hi {name}, it's Chika from Vox with good news on your {o['crop']} listing. "
                f"The buyer accepted {_fmt_qty(o['quantity_tonnes'])} at {fmt_naira(price)} per bag."
            )
        return (
            f"Hi {name}, it's Chika from Vox with an update on your {o['crop']} listing. "
            "No agreement was reached after three rounds, so a Vox team member will follow up with you."
        )

    if oid and purpose == "buyer_result":
        o = config.store.get_order(oid)
        if not o:
            return "Hello, this is Chika calling from Vox with an update on your order."
        name = o.get("buyer_name") or "there"
        if o["status"] == "confirmed":
            price = o["final_price"] if o.get("final_price") is not None else o["offer"]
            return (
                f"Hi {name}, it's Chika from Vox with good news on your {o['crop']} order. "
                f"The seller accepted at {fmt_naira(price)} per bag."
            )
        if o["status"] == "callback_failed":
            return (
                f"Hi {name}, it's Chika from Vox about your {o['crop']} order. "
                "We couldn't reach the seller after three tries, so a Vox team member will follow up shortly."
            )
        return (
            f"Hi {name}, it's Chika from Vox about your {o['crop']} order. "
            "No agreement was reached after three rounds, so a Vox team member will follow up with you."
        )

    if oid:
        o = config.store.get_order(oid)
        if not o:
            return "Hello, this is Chika calling from Vox about a buyer offer on your listing."
        name = o.get("farmer_name") or "there"
        return (
            f"Hi {name}, this is Chika calling from Vox, the farmer marketplace, about your {o['crop']} listing. "
            f"A buyer is offering {fmt_naira(o['offer'])} per bag. "
            "Do you accept, or what price works for you?"
        )

    user = config.store.get_user(s["phone"]) if s.get("phone") else None
    if user:
        active = config.store.get_active_orders_for_phone(s["phone"], limit=1)
        if active:
            ao = active[0]
            last_fp = _last_farmer_price(ao)
            role_on_order = ao.get("my_role") or user["role"]
            qty_txt = _fmt_qty(ao["quantity_tonnes"])
            if role_on_order == "seller" and ao.get("status") == "callback_failed":
                return (
                    f"Welcome back, {user['name']}! A buyer placed an order for {ao['crop']} "
                    f"at {fmt_naira(ao['offer'])} per bag. We called you earlier but couldn't reach you. "
                    "Would you like to continue that order, or buy or sell something new?"
                )
            if ao.get("logistics_status") in ("awaiting_farmer", "awaiting_buyer"):
                when = " ".join(p for p in (ao.get("pickup_date") or "", ao.get("pickup_time") or "") if p) or "TBD"
                loc = ao.get("pickup_location") or "the agreed location"
                pay = (ao.get("payment_method") or "TBD").replace("_", " ")
                return (
                    f"Welcome back, {user['name']}! You have a pending delivery negotiation for {ao['crop']}: "
                    f"{when} at {loc}, payment by {pay} (round {ao.get('logistics_rounds') or 1} of 3). "
                    "Would you like to continue that delivery confirmation, or buy or sell something new?"
                )
            if role_on_order == "buyer" and last_fp is not None:
                where = f"The seller came back at {fmt_naira(last_fp)} per bag."
            else:
                where = f"The current offer is {fmt_naira(ao['offer'])} per bag."
            round_txt = max(1, int(ao.get("rounds") or 0))
            return (
                f"Welcome back, {user['name']}! You have an ongoing negotiation for {qty_txt} tonnes of {ao['crop']}, "
                f"round {round_txt} of 3. {where} Would you like to continue that negotiation, or buy or sell something new?"
            )
        return f"Welcome back, {user['name']}! It's Chika at Vox. How can I help you today?"

    return (
        "Hello, thanks for calling Vox, the marketplace connecting farmers and buyers. "
        "I'm Chika. Could I quickly save a few details to get you set up?"
    )


def _recent_drop_recap(s: dict, max_rounds: int = 3) -> str:
    """Include the last 3 caller/agent rounds when calling back after a mid-deal drop."""
    if not s.get("dropped_retry") or not s.get("phone"):
        return ""
    try:
        recent = config.store.get_recent_call_rounds(
            s["phone"],
            order_id=s.get("order_id"),
            exclude_call_sid=s.get("call_sid"),
            max_rounds=max_rounds,
        )
    except Exception:
        return ""
    if not recent:
        return ""
    lines = []
    for m in recent:
        speaker = "Caller" if m.get("role") == "caller" else "Agent"
        content = " ".join(str(m.get("content") or "").split())
        if len(content) > 280:
            content = content[:277].rstrip() + "..."
        lines.append(f"Round {int(m.get('turn') or 0)} - {speaker}: {content}")
    joined = "\n".join(lines)
    return (
        "\nRECENT DROPPED CALL HISTORY (last 3 rounds, oldest to newest):\n"
        f"{joined}\n"
        "The previous call dropped right after this. Pick up right from that moment "
        "without asking the caller to repeat details they already gave."
    )


def call_context(s: dict) -> str:
    base = _build_call_context(s)
    recap = _recent_drop_recap(s, max_rounds=3)
    return f"{base}{recap}" if recap else base


def _build_call_context(s: dict) -> str:
    oid = s.get("order_id")
    purpose = s.get("purpose")
    if oid and purpose in ("buyer_logistics", "farmer_logistics"):
        o = config.store.get_order(oid)
        if not o:
            return "CALL CONTEXT: outbound delivery logistics callback, but the order was not found. Apologize briefly."
        role = "buyer" if purpose == "buyer_logistics" else "seller"
        other = "seller" if purpose == "buyer_logistics" else "buyer"
        ls = o.get("logistics_status") or "none"
        when = " ".join(p for p in (o.get("pickup_date") or "", o.get("pickup_time") or "") if p) or "TBD"
        loc = o.get("pickup_location") or "TBD"
        pay = (o.get("payment_method") or "TBD").replace("_", " ")
        if ls == "confirmed":
            return (
                f"CALL CONTEXT: outbound delivery confirmation call to the {role} for order #{o['id']} "
                f"({o['quantity_tonnes']} tonnes of {o['crop']}). Confirmed terms: {when} at {loc}, payment by {pay}. Wrap up politely."
            )
        if ls == "escalated":
            return (
                f"CALL CONTEXT: outbound delivery escalation call to the {role} for order #{o['id']}. "
                "No agreement was reached on delivery/payment after three rounds. Say a Vox team member will follow up."
            )
        return (
            f"CALL CONTEXT: outbound delivery/payment negotiation call to the {role} for order #{o['id']} "
            f"({o['quantity_tonnes']} tonnes of {o['crop']}, round {o.get('logistics_rounds') or 1} of 3). "
            f"The {other} proposed date/time={when}, location={loc}, payment={pay}. "
            "If it works, call set_order_logistics(order_id, accept=true). If not, collect their counter date, time, "
            "location, or payment method and call set_order_logistics(order_id, accept=false, ...)."
        )
    if oid and purpose == "buyer_counter":
        o = config.store.get_order(oid)
        if not o:
            return "CALL CONTEXT: outbound buyer counter-offer call, but the order was not found. Apologize briefly and say Vox will follow up."
        last_fp = _last_farmer_price(o)
        return (
            f"CALL CONTEXT: outbound counter-offer callback to buyer {o.get('buyer_name') or 'there'} about order #{o['id']} "
            f"for {o['quantity_tonnes']} tonnes of {o['crop']} (round {o['rounds']} of 3). "
            f"Open warmly like 'Hi {o.get('buyer_name') or 'there'}, it's Chika calling from Vox with an update on your {o['crop']} order.' "
            f"Tell them farmer {o.get('farmer_name') or ''} came back at {fmt_naira(last_fp)} per bag. "
            f"Our suggested counter-offer is {fmt_naira(o['offer'])} per bag. "
            "Ask if they accept the farmer's price or want to send back a counter-offer, then call buyer_reply."
        )
    if oid and purpose == "farmer_result":
        o = config.store.get_order(oid)
        if not o:
            return "CALL CONTEXT: outbound farmer update call, but the order was not found. Apologize briefly."
        if o["status"] == "confirmed":
            price = o["final_price"] if o.get("final_price") is not None else o["offer"]
            return (
                f"CALL CONTEXT: outbound result callback to farmer {o.get('farmer_name') or 'there'} about order #{o['id']}. "
                f"Open warmly like 'Hi {o.get('farmer_name') or 'there'}, it's Chika from Vox with good news on your {o['crop']} order.' "
                f"The buyer accepted at {fmt_naira(price)} per bag. Confirm the deal and mention pickup next steps."
            )
        return (
            f"CALL CONTEXT: outbound result callback to farmer {o.get('farmer_name') or 'there'} about order #{o['id']}. "
            "Open warmly as Chika from Vox. No agreement was reached after three rounds, so the order has been escalated "
            "and a Vox team member will follow up with them."
        )
    if oid and purpose == "buyer_result":
        o = config.store.get_order(oid)
        if not o:
            return "CALL CONTEXT: outbound buyer update call, but the order was not found. Apologize briefly and say Vox will follow up."
        if o["status"] == "confirmed":
            price = o["final_price"] if o.get("final_price") is not None else o["offer"]
            return (
                f"CALL CONTEXT: outbound result callback to buyer {o.get('buyer_name') or 'there'} about order #{o['id']}. "
                f"Open warmly like 'Hi {o.get('buyer_name') or 'there'}, it's Chika calling from Vox with good news on your {o['crop']} order.' "
                f"Farmer {o.get('farmer_name') or ''} accepted your {o['crop']} order "
                f"at {fmt_naira(price)} per bag. Confirm the deal and share pickup next steps."
            )
        if o["status"] == "callback_failed":
            return (
                f"CALL CONTEXT: outbound result callback to buyer {o.get('buyer_name') or 'there'} about order #{o['id']} "
                f"for {o['quantity_tonnes']} tonnes of {o['crop']}. Open warmly as Chika calling from Vox. "
                "We could not reach the farmer after three tries, so let the buyer know a Vox team member will follow up shortly."
            )
        return (
            f"CALL CONTEXT: outbound result callback to buyer {o.get('buyer_name') or 'there'} about order #{o['id']} "
            f"for {o['quantity_tonnes']} tonnes of {o['crop']}. Open warmly as Chika calling from Vox. "
            "No deal was reached after three rounds of negotiation. Tell the buyer the order has been escalated and a Vox team member will follow up."
        )

    if oid:
        o = config.store.get_order(oid)
        if not o:
            return "CALL CONTEXT: outbound farmer callback, but the order was not found. Apologize briefly."
        round_num = int(o.get("rounds") or 0) + 1
        return (
            f"CALL CONTEXT: outbound callback to farmer {o.get('farmer_name') or ''} regarding listing #{o['listing_id']} "
            f"({o['crop']}, {o['listing_location']}), round {round_num} of 3. Open naturally like 'Hi {o.get('farmer_name') or 'there'}, "
            f"this is Chika calling from Vox, the farmer marketplace, about your {o['crop']} listing.' "
            f"A buyer is offering {fmt_naira(o['offer'])} per bag for your {o['crop']}. "
            "Ask if they accept or what price they want, then call farmer_price."
        )

    user = config.store.get_user(s["phone"])
    if user:
        extra = ""
        if user["role"] == "seller":
            listings = config.store.get_listings_by_phone(s["phone"])
            if listings:
                summary = [
                    {
                        "listing_id": l["id"],
                        "crop": l["crop"],
                        "quantity_tonnes": l["quantity_tonnes"],
                        "asking_price": l["asking_price"],
                        "min_price": l["min_price"],
                        "status": l["status"],
                    }
                    for l in listings[:5]
                ]
                extra = f" Their existing listings: {json.dumps(summary)}."
        else:
            orders = config.store.get_orders_by_buyer(s["phone"], limit=3)
            if orders:
                summary = [
                    {
                        "order_id": o["id"],
                        "crop": o["crop"],
                        "quantity_tonnes": o["quantity_tonnes"],
                        "status": o["status"],
                        "final_price": o["final_price"],
                    }
                    for o in orders
                ]
                extra = f" Their recent orders: {json.dumps(summary)}."
        active = config.store.get_active_orders_for_phone(s["phone"], limit=3)
        active_block = ""
        if active:
            active_summary = []
            for ao in active:
                ls = ao.get("logistics_status") or "none"
                is_log = ls in ("awaiting_farmer", "awaiting_buyer")
                if is_log:
                    waiting_on = "buyer" if ls == "awaiting_buyer" else "seller"
                    next_tool = "set_order_logistics"
                else:
                    waiting_on = "buyer" if ao["status"] == "awaiting_buyer" else "seller"
                    next_tool = "buyer_reply" if waiting_on == "buyer" else "farmer_price"
                active_summary.append(
                    {
                        "order_id": ao["id"],
                        "crop": ao["crop"],
                        "status": ao["status"],
                        "missed_call": ao["status"] == "callback_failed",
                        "price_round": ao["rounds"],
                        "current_offer": ao["offer"],
                        "last_farmer_price": _last_farmer_price(ao),
                        "final_price": ao.get("final_price"),
                        "logistics_status": ls,
                        "logistics_round": ao.get("logistics_rounds") or 0,
                        "pickup_date": ao.get("pickup_date"),
                        "pickup_time": ao.get("pickup_time"),
                        "pickup_location": ao.get("pickup_location"),
                        "payment_method": ao.get("payment_method"),
                        "their_role": ao.get("my_role"),
                        "waiting_on": waiting_on,
                        "next_tool": next_tool,
                    }
                )
            active_block = (
                f" ONGOING NEGOTIATIONS: {json.dumps(active_summary)}. "
                "FIRST check if they want to continue an ongoing negotiation or buy/sell something new. "
                "If they say continue, call resume_negotiation(order_id) first. "
                "If logistics_status is awaiting_buyer or awaiting_farmer, recap the exact delivery date, time, location, "
                "payment method, and round, and continue with set_order_logistics (accept=true only if ALL terms work unchanged; "
                "otherwise accept=false with counter terms). "
                "Otherwise recap the price round and latest offer, and continue using farmer_price (seller) or buyer_reply (buyer)."
            )
        return (
            f"CALL CONTEXT: inbound call from a known caller: name={user['name']}, location={user['location']}, "
            f"role={user['role']}.{extra}{active_block} Greet them naturally and warmly as Chika at Vox, like "
            f"'Welcome back, {user['name']}! Good to hear from you. How can I help today?' "
            "Sellers can create or update listings; buyers can search listings, make offers below the asking price, and negotiate through Vox (calling place_order calls the seller)."
        )

    return (
        "CALL CONTEXT: inbound call from an unknown caller. Open warmly and naturally like "
        "'Hello, thanks for calling Vox, the marketplace connecting farmers and buyers. I'm Chika. "
        "Here you can sell your harvest or buy produce straight over the phone. "
        "Could I quickly save a few details to get you set up?' "
        "Wait for their reply, then ask their name, location, and whether they sell or buy one question at a time. "
        "Read everything back, get a clear yes, then call register_caller."
    )
