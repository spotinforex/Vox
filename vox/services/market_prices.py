"""Market reference price lookup with DB caching (HDX HAPI / WFP Nigeria + Opaindex fallback)."""
from __future__ import annotations

import base64
import json
import re
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from vox import config
from vox.domain.locations import resolve_location

HDX_BASE_URL = (
    "https://hapi.humdata.org/api/v2/food-security-nutrition-poverty/"
    "food-prices-market-monitor"
)
OPAINDEX_BASE_URL = "https://api.opaindex.com/prices"

_USER_AGENT = "VoxMarketplace/1.0 (+https://github.com/vox)"


def _norm_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def _canonical_location(location: str | None) -> str:
    raw = (location or "").strip()
    if not raw:
        return "national"
    resolved = resolve_location(raw)
    name = str(resolved["canonical"]) if resolved.get("canonical") else raw
    name = _norm_text(name)
    if name.endswith(" state"):
        name = name[:-6].strip()
    return name or "national"


def build_cache_key(crop: str, location: str | None = None) -> tuple[str, str, str]:
    crop_norm = _norm_text(crop)
    loc_norm = _canonical_location(location)
    return f"{crop_norm}|{loc_norm}", crop_norm, loc_norm


def _hdx_app_identifier() -> str:
    if config.HDX_APP_IDENTIFIER:
        return config.HDX_APP_IDENTIFIER
    raw = f"{config.HDX_APP_NAME}:{config.HDX_APP_EMAIL}".encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def parse_unit_kg(unit_str: str | None) -> float | None:
    """Parse common market price unit strings into kilograms. Returns None if non-weight (e.g. bottle/piece)."""
    if not unit_str:
        return None
    u = _norm_text(unit_str).replace(",", "")
    if u in ("kg", "1 kg", "1kg", "per kg", "kilogram", "kilograms"):
        return 1.0
    if u in ("t", "mt", "ton", "tonne", "tonnes", "per tonne", "per ton", "1000 kg", "1000kg"):
        return 1000.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*(kg|kilograms?|g|grams?|mt|tonnes?|tons?)\b", u)
    if m:
        qty = float(m.group(1))
        unit = m.group(2)
        if unit.startswith("g"):
            return qty / 1000.0
        if unit in ("mt", "tonne", "tonnes", "ton", "tons"):
            return qty * 1000.0
        return qty
    return None


def _target_unit_info(unit: str | None, bag_weight_kg: float | None) -> tuple[float, str]:
    """Return (weight_in_kg, spoken_unit_label) matching Vox's default bag convention."""
    key = _norm_text(unit).replace("-", "_").replace(" ", "_") if unit else "bags"
    if key in ("tonne", "tonnes", "ton", "tons", "t", "mt"):
        return 1000.0, "tonne"
    if key in ("kg", "kilogram", "kilograms"):
        return 1.0, "kg"
    if key in ("bag_50kg", "bags_50kg", "50kg_bag"):
        return 50.0, "50 kg bag"
    if key in ("bag_100kg", "bags_100kg", "100kg_bag"):
        return 100.0, "100 kg bag"
    w = float(bag_weight_kg) if bag_weight_kg and float(bag_weight_kg) > 0 else 100.0
    w_txt = str(int(w)) if w.is_integer() else f"{w:g}"
    return w, f"{w_txt} kg bag"


def _http_get_json(url: str, *, headers: dict[str, str] | None = None, timeout_s: float = 8.0) -> Any:
    req_headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _matches_crop(query: str, candidate: str) -> int:
    """Return match score (higher is better; 0 means no match)."""
    q = _norm_text(query)
    c = _norm_text(candidate)
    if not q or not c:
        return 0
    if q == c:
        return 100
    if re.search(rf"\b{re.escape(q)}\b", c):
        return 80
    if q in c:
        return 60
    q_tokens = [t for t in q.split() if len(t) > 2]
    if q_tokens and all(t in c for t in q_tokens):
        return 50
    return 0


def fetch_hdx_nigeria_price(
    crop: str,
    location: str | None = None,
    *,
    timeout_s: float | None = None,
    app_identifier: str | None = None,
) -> dict[str, Any] | None:
    """Fetch latest WFP Nigeria market price for a crop from HDX HAPI v2."""
    timeout = timeout_s if timeout_s is not None else config.PRICE_API_TIMEOUT_S
    identifier = app_identifier or _hdx_app_identifier()
    params = urllib.parse.urlencode(
        {
            "location_code": "NGA",
            "limit": "1000",
            "output_format": "json",
            "app_identifier": identifier,
        }
    )
    url = f"{HDX_BASE_URL}?{params}"
    body = _http_get_json(url, headers={"X-HDX-HAPI-APP-IDENTIFIER": identifier}, timeout_s=timeout)
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list) or not rows:
        return None

    loc_norm = _canonical_location(location)
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        commodity = str(row.get("commodity_name") or "")
        score = _matches_crop(crop, commodity)
        if score <= 0:
            continue
        try:
            price = float(row["price"])
        except (KeyError, TypeError, ValueError):
            continue
        if price <= 0:
            continue
        ref_date = str(row.get("reference_period_start") or "")
        scored.append((score, ref_date, row))

    if not scored:
        return None

    # Prefer location-specific matches when the caller named a state/city
    loc_matches = []
    if loc_norm != "national":
        for item in scored:
            r = item[2]
            hay = " ".join(
                str(r.get(k) or "") for k in ("admin1_name", "admin2_name", "market_name")
            ).lower()
            if loc_norm in hay:
                loc_matches.append(item)

    pool = loc_matches if loc_matches else scored
    latest_date = max(item[1] for item in pool)
    latest_rows = [item for item in pool if item[1] == latest_date] if latest_date else pool

    # Prefer highest crop match score inside the latest reporting period
    best_score = max(item[0] for item in latest_rows)
    best_rows = [item[2] for item in latest_rows if item[0] == best_score]

    # Prefer wholesale if available; otherwise use whatever price_type is present
    wholesale = [r for r in best_rows if _norm_text(r.get("price_type")) == "wholesale"]
    if wholesale:
        best_rows = wholesale

    per_kg_values: list[float] = []
    raw_values: list[float] = []
    for r in best_rows:
        p = float(r["price"])
        raw_values.append(p)
        u_kg = parse_unit_kg(str(r.get("unit") or ""))
        if u_kg:
            per_kg_values.append(p / u_kg)

    sample = best_rows[0]
    median_raw = round(statistics.median(raw_values), 2)
    median_per_kg = round(statistics.median(per_kg_values), 4) if per_kg_values else None
    market_label = (
        str(sample.get("admin1_name") or sample.get("market_name") or "Nigeria")
        if loc_matches
        else "Nigeria (national average)"
    )

    return {
        "source": "hdx_wfp",
        "price_per_kg": median_per_kg,
        "raw_price": median_raw,
        "raw_unit": str(sample.get("unit") or "KG"),
        "price_type": str(sample.get("price_type") or "").lower() or None,
        "currency": str(sample.get("currency_code") or "NGN").upper(),
        "reference_date": str(sample.get("reference_period_start") or "") or None,
        "market_name": market_label,
        "payload": {
            "matched_commodity": str(sample.get("commodity_name") or ""),
            "sample_count": len(best_rows),
            "min_price_per_kg": round(min(per_kg_values), 4) if per_kg_values else None,
            "max_price_per_kg": round(max(per_kg_values), 4) if per_kg_values else None,
            "location_matched": bool(loc_matches),
            "provider_label": "WFP Nigeria market data via HDX",
        },
    }


def fetch_opaindex_price(
    crop: str,
    *,
    timeout_s: float | None = None,
) -> dict[str, Any] | None:
    """Fallback: fetch Nigerian food/agriculture price from Opaindex public REST API."""
    timeout = timeout_s if timeout_s is not None else config.PRICE_API_TIMEOUT_S
    body = _http_get_json(OPAINDEX_BASE_URL, timeout_s=timeout)
    items = body.get("prices") if isinstance(body, dict) else (body if isinstance(body, list) else None)
    if not isinstance(items, list) or not items:
        return None

    best: tuple[int, dict[str, Any]] | None = None
    for row in items:
        if not isinstance(row, dict):
            continue
        category = _norm_text(str(row.get("category") or ""))
        if category and category not in ("food-staples", "food", "agriculture", "agri", "commodities"):
            continue
        name = str(row.get("item") or row.get("name") or "")
        score = _matches_crop(crop, name)
        if score <= 0:
            continue
        try:
            price = float(row["price"])
        except (KeyError, TypeError, ValueError):
            continue
        if price <= 0:
            continue
        if best is None or score > best[0]:
            best = (score, row)

    if best is None:
        return None

    sample = best[1]
    raw_price = float(sample["price"])
    raw_unit = str(sample.get("unit") or "unit")
    unit_kg = parse_unit_kg(raw_unit)
    per_kg = round(raw_price / unit_kg, 4) if unit_kg else None

    return {
        "source": "opaindex",
        "price_per_kg": per_kg,
        "raw_price": round(raw_price, 2),
        "raw_unit": raw_unit,
        "price_type": "retail",
        "currency": "NGN",
        "reference_date": str(sample.get("as_of") or "") or None,
        "market_name": "Nigeria (national average)",
        "payload": {
            "matched_commodity": str(sample.get("item") or sample.get("name") or ""),
            "confidence": sample.get("confidence"),
            "upstream_source": sample.get("source"),
            "location_matched": False,
            "provider_label": "Opaindex Nigeria market data",
        },
    }


def _format_result(
    record: dict[str, Any],
    *,
    unit: str | None,
    bag_weight_kg: float | None,
    cached: bool,
    stale: bool,
) -> dict[str, Any]:
    payload = record.get("payload") or {}
    target_kg, unit_label = _target_unit_info(unit, bag_weight_kg)
    price_per_kg = record.get("price_per_kg")

    standard_price: float | None
    price_range: dict[str, float] | None = None
    if price_per_kg is not None:
        standard_price = round(float(price_per_kg) * target_kg)
        min_kg = payload.get("min_price_per_kg")
        max_kg = payload.get("max_price_per_kg")
        if min_kg is not None and max_kg is not None and float(max_kg) > float(min_kg):
            price_range = {
                "low": round(float(min_kg) * target_kg),
                "high": round(float(max_kg) * target_kg),
            }
        effective_unit = unit_label
    else:
        standard_price = round(float(record["raw_price"]))
        effective_unit = str(record["raw_unit"])

    source_label = payload.get("provider_label") or (
        "WFP Nigeria market data via HDX" if record["source"] == "hdx_wfp" else "Opaindex Nigeria market data"
    )
    stale_note = " Note: this cached price is older than the refresh window because live APIs could not be reached." if stale else ""

    return {
        "ok": True,
        "crop": record["crop"],
        "matched_commodity": payload.get("matched_commodity") or record["crop"],
        "location": record.get("market_name") or record["location"],
        "standard_price": standard_price,
        "price_range": price_range,
        "currency": record.get("currency") or "NGN",
        "unit": effective_unit,
        "price_type": record.get("price_type"),
        "source": record["source"],
        "source_label": source_label,
        "reference_date": record.get("reference_date"),
        "cached": cached,
        "stale": stale,
        "cache_expires_at": record.get("expires_at"),
        "note": (
            f"Reference price only (not a fixed Vox price). Say it in plain spoken words with source "
            f"({source_label}) and date ({record.get('reference_date') or 'recent'}) in naira per {effective_unit}."
            f"{stale_note}"
        ),
    }


def lookup_market_price(
    crop: str,
    location: str | None = None,
    unit: str | None = None,
    bag_weight_kg: float | None = None,
    *,
    store: Any | None = None,
    now: float | None = None,
    ttl_hours: float | None = None,
    hdx_fetcher: Callable[[str, str | None], dict[str, Any] | None] | None = None,
    opaindex_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Look up a standard Nigerian market price with DB cache + timeline TTL.

    Lookup order:
      1. Fresh DB cache entry (expires_at > now)
      2. HDX HAPI (WFP Nigeria food prices)
      3. Opaindex public REST API fallback
      4. Expired DB cache entry (marked stale=True) if both APIs fail
    """
    cache_key, crop_norm, loc_norm = build_cache_key(crop, location)
    if not crop_norm:
        return {"ok": False, "reason": "crop is required"}

    db = store if store is not None else config.store
    ts = time.time() if now is None else now
    ttl_s = (ttl_hours if ttl_hours is not None else config.PRICE_CACHE_TTL_HOURS) * 3600.0

    # 1. Fresh DB cache hit
    cached_row = db.get_cached_market_price(cache_key, now=ts, allow_expired=False)
    if cached_row is not None:
        return _format_result(
            cached_row,
            unit=unit,
            bag_weight_kg=bag_weight_kg,
            cached=True,
            stale=False,
        )

    # 2. Primary: HDX HAPI (WFP Nigeria)
    fetched: dict[str, Any] | None = None
    hdx_fn = hdx_fetcher or fetch_hdx_nigeria_price
    opaindex_fn = opaindex_fetcher or fetch_opaindex_price
    errors: list[str] = []

    try:
        fetched = hdx_fn(crop_norm, None if loc_norm == "national" else loc_norm)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as err:
        errors.append(f"hdx:{type(err).__name__}")

    # 3. Fallback: Opaindex
    if fetched is None:
        try:
            fetched = opaindex_fn(crop_norm)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as err:
            errors.append(f"opaindex:{type(err).__name__}")

    if fetched is not None:
        entry = {
            "cache_key": cache_key,
            "crop": crop_norm,
            "location": loc_norm,
            "source": fetched["source"],
            "price_per_kg": fetched.get("price_per_kg"),
            "raw_price": fetched["raw_price"],
            "raw_unit": fetched["raw_unit"],
            "price_type": fetched.get("price_type"),
            "currency": fetched.get("currency") or "NGN",
            "reference_date": fetched.get("reference_date"),
            "market_name": fetched.get("market_name"),
            "payload": fetched.get("payload") or {},
            "fetched_at": ts,
            "expires_at": ts + ttl_s,
        }
        saved = db.upsert_cached_market_price(entry)
        return _format_result(
            saved,
            unit=unit,
            bag_weight_kg=bag_weight_kg,
            cached=False,
            stale=False,
        )

    # 4. Graceful stale cache fallback if upstream APIs failed or had no match
    stale_row = db.get_cached_market_price(cache_key, now=ts, allow_expired=True)
    if stale_row is not None:
        return _format_result(
            stale_row,
            unit=unit,
            bag_weight_kg=bag_weight_kg,
            cached=True,
            stale=True,
        )

    return {
        "ok": False,
        "reason": f"No standard market price found for {crop_norm}.",
        "errors": errors or None,
    }
