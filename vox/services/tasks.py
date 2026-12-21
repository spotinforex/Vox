"""Background task tracking and in-memory monotonic call timing."""
from __future__ import annotations

import asyncio

_bg: set[asyncio.Task] = set()
t_created_mono: dict[int, float] = {}  # order_id -> perf_counter when Twilio accepted outbound call


def spawn_bg(coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    _bg.add(t)
    t.add_done_callback(_bg.discard)
    return t
