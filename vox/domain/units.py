"""Unit conversion helpers for common Nigerian agricultural produce measures."""
from __future__ import annotations

_UNIT_TO_TONNES = {
    "tonne": 1.0,
    "tonnes": 1.0,
    "ton": 1.0,
    "tons": 1.0,
    "t": 1.0,
    "mt": 1.0,
    "kg": 0.001,
    "kilogram": 0.001,
    "kilograms": 0.001,
    "bag": 0.1,  # standard 100kg grain bag in Nigeria
    "bags": 0.1,
    "bag_100kg": 0.1,
    "bags_100kg": 0.1,
    "100kg_bag": 0.1,
    "bag_50kg": 0.05,
    "bags_50kg": 0.05,
    "50kg_bag": 0.05,
}


def to_tonnes(quantity: float, unit: str | None = None) -> tuple[float, str]:
    """Convert a quantity in a common produce unit to metric tonnes.

    Returns (quantity_tonnes, normalized_unit). Raises ValueError for unsupported units.
    """
    qty = float(quantity)
    if not unit:
        return qty, "tonnes"
    key = str(unit).strip().lower().replace("-", "_").replace(" ", "_")
    factor = _UNIT_TO_TONNES.get(key)
    if factor is None:
        raise ValueError(
            f"Unsupported unit '{unit}'. Use tonnes, kg, bags_100kg, or bags_50kg."
        )
    converted = round(qty * factor, 4)
    if converted <= 0:
        raise ValueError(f"Quantity {quantity} {unit} is too small (converted to 0 tonnes).")
    return converted, key
