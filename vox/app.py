"""FastAPI application assembly and lifespan startup/shutdown hooks."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from vox import config
from vox.routes import dashboard, relay, voice
from vox.services.assistant import ensure_assistant


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Ensure the Backboard assistant is ready with retries; never abort app startup on transient errors."""
    await ensure_assistant()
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
