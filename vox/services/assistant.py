"""Backboard assistant bootstrap with retries so transient LLM outages don't crash startup."""
from __future__ import annotations

import asyncio
import time

from vox import config
from vox.domain.prompts import BASE_PROMPT
from vox.domain.tools import BB_TOOLS
from vox.logging_utils import ev, ms

_lock = asyncio.Lock()


async def ensure_assistant(*, max_attempts: int | None = None, base_s: float | None = None) -> bool:
    """Create or update the Vox Backboard assistant with exponential backoff.

    Returns True when config.ASSISTANT_ID is ready, or False if all attempts failed
    (leaving the app running so a later call can retry).
    """
    if config.ASSISTANT_ID:
        return True
    retries = max(1, max_attempts if max_attempts is not None else config.STARTUP_RETRIES)
    delay_base = base_s if base_s is not None else config.STARTUP_RETRY_BASE_S

    async with _lock:
        if config.ASSISTANT_ID:
            return True
        for attempt in range(1, retries + 1):
            t0 = time.perf_counter()
            try:
                existing = await config.bb.list_assistants(name="Vox", limit=1)
                if existing:
                    a = await config.bb.update_assistant(
                        existing[0].assistant_id,
                        system_prompt=BASE_PROMPT,
                        tools=BB_TOOLS,
                    )
                else:
                    a = await config.bb.create_assistant(
                        name="Vox",
                        system_prompt=BASE_PROMPT,
                        tools=BB_TOOLS,
                    )
                config.ASSISTANT_ID = str(a.assistant_id)
                ev(
                    "assistant_ready",
                    assistant_id=config.ASSISTANT_ID,
                    reused=bool(existing),
                    attempt=attempt,
                    ms=ms(t0),
                )
                return True
            except Exception as err:
                delay = min(10.0, delay_base * (2 ** (attempt - 1)))
                ev(
                    "assistant_startup_retry" if attempt < retries else "assistant_startup_deferred",
                    attempt=attempt,
                    max_attempts=retries,
                    delay_s=delay if attempt < retries else 0,
                    ms=ms(t0),
                    error=repr(err)[:300],
                )
                if attempt < retries:
                    await asyncio.sleep(delay)
        return False
