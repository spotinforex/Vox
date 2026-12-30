"""Perishability and shelf-life helpers for Nigerian agricultural produce."""
from __future__ import annotations

import re
import time
from typing import Any

# crop keyword -> (is_perishable, default_shelf_life_days)
_CROP_DEFAULTS: dict[str, tuple[bool, int]] = {
    # Highly perishable produce
    "tomato": (True, 5),
    "tomatoes": (True, 5),
    "pepper": (True, 7),
    "peppers": (True, 7),
    "atarodo": (True, 7),
    "rodo": (True, 7),
    "tatase": (True, 7),
    "tatashe": (True, 7),
    "shombo": (True, 7),
    "scotch bonnet": (True, 7),
    "cassava": (True, 3),
    "okra": (True, 4),
    "okro": (True, 4),
    "spinach": (True, 3),
    "ugwu": (True, 3),
    "efo": (True, 3),
    "ewedu": (True, 3),
    "waterleaf": (True, 3),
    "plantain": (True, 7),
    "plantains": (True, 7),
    "banana": (True, 6),
    "bananas": (True, 6),
    "mango": (True, 7),
    "mangoes": (True, 7),
    "agbalumo": (True, 5),
    "star apple": (True, 5),
    "avocado": (True, 7),
    "pear": (True, 7),
    "pawpaw": (True, 6),
    "papaya": (True, 6),
    "guava": (True, 6),
    "orange": (True, 14),
    "oranges": (True, 14),
    "watermelon": (True, 10),
    "pineapple": (True, 7),
    "cucumber": (True, 7),
    "carrot": (True, 14),
    "carrots": (True, 14),
    "cabbage": (True, 14),
    "garden egg": (True, 7),
    "eggplant": (True, 7),
    "fish": (True, 2),
    "meat": (True, 2),
    "chicken": (True, 2),
    "milk": (True, 2),
    "egg": (True, 21),
    "eggs": (True, 21),
    "onion": (True, 30),
    "onions": (True, 30),
    "sweet potato": (True, 21),
    "sweet potatoes": (True, 21),
    "potato": (True, 30),
    "potatoes": (True, 30),
    "ginger": (True, 30),
    "turmeric": (True, 30),
    "cocoyam": (True, 30),
    "yam": (True, 60),
    "yams": (True, 60),
    # Non-perishable / dry staples
    "rice": (False, 365),
    "ofada": (False, 365),
    "maize": (False, 180),
    "corn": (False, 180),
    "bean": (False, 180),
    "beans": (False, 180),
    "cowpea": (False, 180),
    "bambara": (False, 180),
    "sorghum": (False, 180),
    "guinea corn": (False, 180),
    "millet": (False, 180),
    "wheat": (False, 180),
    "soybean": (False, 180),
    "soya bean": (False, 180),
    "groundnut": (False, 180),
    "peanut": (False, 180),
    "tigernut": (False, 180),
    "sesame": (False, 180),
    "egusi": (False, 180),
    "melon": (False, 180),
    "ogbono": (False, 180),
    "cocoa": (False, 365),
    "cashew": (False, 365),
    "garri": (False, 180),
    "palm oil": (False, 365),
    "garlic": (False, 90),
}

SECONDS_PER_DAY = 86400.0


def check_crop_perishability(crop: str) -> dict[str, Any]:
    """Hybrid lookup: return deterministic status for known crops, or flag unknown for LLM judgment."""
    crop_l = (crop or "").strip().lower()
    for key, (perish, days) in _CROP_DEFAULTS.items():
        if key in crop_l:
            if perish:
                return {
                    "known": True,
                    "crop": crop,
                    "is_perishable": True,
                    "default_shelf_life_days": days,
                    "should_ask_freshness": True,
                    "prompt_hint": (
                        f"'{crop}' is perishable (typical shelf life ~{days} days). "
                        "Ask if it is freshly harvested and roughly how many days it will stay fresh (or expiry date), "
                        "then pass is_perishable=true and shelf_life_days to create_listing."
                    ),
                }
            return {
                "known": True,
                "crop": crop,
                "is_perishable": False,
                "default_shelf_life_days": days,
                "should_ask_freshness": False,
                "prompt_hint": (
                    f"'{crop}' is non-perishable (typical shelf life ~{days} days). "
                    "Skip asking about freshness unless the seller brings it up."
                ),
            }
    return {
        "known": False,
        "crop": crop,
        "is_perishable": None,
        "default_shelf_life_days": None,
        "should_ask_freshness": True,
        "prompt_hint": (
            f"'{crop}' is not in Vox's built-in crop list. Decide whether it is perishable. "
            "If it spoils quickly, ask if it is freshly harvested and how many days it will stay fresh, "
            "then pass is_perishable and shelf_life_days to create_listing."
        ),
    }


def infer_perishability(
    crop: str,
    *,
    is_perishable: bool | None = None,
    shelf_life_days: int | float | None = None,
) -> tuple[bool, int | None]:
    """Resolve (is_perishable, shelf_life_days) using explicit inputs or crop defaults."""
    crop_l = (crop or "").strip().lower()
    default_perishable: bool | None = None
    default_days: int | None = None
    for key, (perish, days) in _CROP_DEFAULTS.items():
        if key in crop_l:
            default_perishable, default_days = perish, days
            break

    parsed_days: int | None = None
    if shelf_life_days is not None:
        d = int(round(float(shelf_life_days)))
        if d <= 0:
            raise ValueError("shelf_life_days must be greater than zero")
        parsed_days = d

    if is_perishable is None:
        if default_perishable is not None:
            resolved_perishable = default_perishable
        elif parsed_days is not None:
            resolved_perishable = parsed_days <= 30
        else:
            resolved_perishable = False
    else:
        resolved_perishable = bool(is_perishable)

    resolved_days = parsed_days if parsed_days is not None else default_days
    return resolved_perishable, resolved_days


def compute_expires_at(created_at: float, shelf_life_days: int | None) -> float | None:
    if not shelf_life_days or shelf_life_days <= 0:
        return None
    return round(created_at + shelf_life_days * SECONDS_PER_DAY, 3)


def days_remaining(expires_at: float | None, now: float | None = None) -> float | None:
    if expires_at is None:
        return None
    ref = time.time() if now is None else now
    return round((float(expires_at) - ref) / SECONDS_PER_DAY, 1)


def estimate_pickup_offset_days(pickup_date: str | None) -> int | None:
    """Best-effort offset in days for common spoken pickup phrases like 'in 10 days' or 'next week'."""
    if not pickup_date:
        return None
    text = pickup_date.strip().lower()
    if "today" in text:
        return 0
    if "tomorrow" in text:
        return 1
    m = re.search(r"\bin\s+(\d+)\s+day", text)
    if m:
        return int(m.group(1))
    m = re.search(r"\bin\s+(\d+)\s+week", text)
    if m:
        return int(m.group(1)) * 7
    if "next week" in text:
        return 7
    if "two weeks" in text or "2 weeks" in text or "fortnight" in text:
        return 14
    if "next month" in text:
        return 30
    return None


def check_pickup_against_shelf_life(listing: dict[str, Any] | None, pickup_date: str | None) -> str | None:
    """Return a plain warning string if the proposed pickup window may exceed remaining shelf life."""
    if not listing or not listing.get("is_perishable"):
        return None
    left = days_remaining(listing.get("expires_at"))
    if left is None:
        return None
    if left <= 0:
        return f"Warning: this perishable {listing.get('crop', 'produce')} listing has already passed its shelf life."
    offset = estimate_pickup_offset_days(pickup_date)
    if offset is not None and offset > left:
        return (
            f"Warning: {pickup_date} is about {offset} days away, which exceeds the estimated "
            f"{left:g} days remaining shelf life for this {listing.get('crop', 'produce')}."
        )
    if left <= 2:
        return f"Heads up: only about {left:g} days of shelf life remain for this {listing.get('crop', 'produce')}."
    return None
