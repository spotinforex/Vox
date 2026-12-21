"""FastAPI application assembly and lifespan startup/shutdown hooks."""
from __future__ import annotations

import time
from contextlib import asynccontextmanager

from fastapi import FastAPI

from vox import config
from vox.domain.prompts import BASE_PROMPT
from vox.domain.tools import BB_TOOLS
from vox.logging_utils import ev, ms
from vox.routes import dashboard, relay, voice


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Create (or update) the Backboard assistant once at startup; each call gets its own thread."""
    t0 = time.perf_counter()
    existing = await config.bb.list_assistants(name="Vox", limit=1)
    if existing:
        a = await config.bb.update_assistant(existing[0].assistant_id, system_prompt=BASE_PROMPT, tools=BB_TOOLS)
    else:
        a = await config.bb.create_assistant(name="Vox", system_prompt=BASE_PROMPT, tools=BB_TOOLS)
    config.ASSISTANT_ID = str(a.assistant_id)
    ev("assistant_ready", assistant_id=config.ASSISTANT_ID, reused=bool(existing), ms=ms(t0))
    yield
    await config.bb.aclose()
    config.store.close()


def create_app() -> FastAPI:
    application = FastAPI(title="Vox Voice Marketplace", lifespan=lifespan)
    application.include_router(voice.router)
    application.include_router(relay.router)
    application.include_router(dashboard.router)
    return application


app = create_app()
