"""Structured JSON-line latency/event logging and formatting helpers."""
from __future__ import annotations

import json
import logging
import time

from vox import config

log = logging.getLogger("vox")
log.setLevel(logging.INFO)
log.propagate = False
if not log.handlers:
    for _h in (logging.StreamHandler(), logging.FileHandler(config.LOG_FILE, encoding="utf-8")):
        _h.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(_h)


def ev(event: str, **fields) -> None:
    """One JSON line per event. 'ts' is wall-clock time, so events line up with Twilio's call logs."""
    log.info(json.dumps({"ts": round(time.time(), 3), "event": event, **fields}, default=str))


def ms(t0: float) -> int:
    """Milliseconds since t0 (a time.perf_counter() value)."""
    return round((time.perf_counter() - t0) * 1000)


def mask(phone: str | None) -> str:
    return "***" + phone[-4:] if phone else "?"


def fmt_naira(amount: float | int | None) -> str:
    if amount is None:
        return "N/A"
    return f"{round(amount):,} naira"
