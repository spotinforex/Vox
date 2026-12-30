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


def to_tonnes(
    quantity: float,
    unit: str | None = None,
    bag_weight_kg: float | None = None,
) -> tuple[float, str]:
    """Convert a quantity in a common produce unit to metric tonnes.

    Defaults to 'bags' (100 kg per bag unless bag_weight_kg is provided).
    If unit is 'tonnes', converts as metric tonnes directly.
    Returns (quantity_tonnes, normalized_unit). Raises ValueError for invalid inputs.
    """
    qty = float(quantity)
    key = str(unit).strip().lower().replace("-", "_").replace(" ", "_") if unit else "bags"

    if key in ("bag", "bags"):
        if bag_weight_kg is not None:
            w = float(bag_weight_kg)
            if w <= 0:
                raise ValueError("bag_weight_kg must be greater than zero.")
            factor = w * 0.001
            label = f"bags_{w:g}kg"
        else:
            factor = 0.1  # standard 100kg grain bag in Nigeria
            label = "bags_100kg"
    else:
        factor = _UNIT_TO_TONNES.get(key)
        if factor is None:
            raise ValueError(
                f"Unsupported unit '{unit}'. Use bags, tonnes, kg, bags_100kg, or bags_50kg."
            )
        label = key

    converted = round(qty * factor, 4)
    if converted <= 0:
        raise ValueError(f"Quantity {quantity} {label} is too small (converted to 0 tonnes).")
    return converted, label
