"""Environment configuration, constants, and shared service clients."""
from __future__ import annotations

import os
from pathlib import Path

from backboard import BackboardClient
from dotenv import load_dotenv
from twilio.rest import Client

from vox.store import create_store

load_dotenv(override=True)  # the .env file wins over stale shell variables


def need(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing environment variable: {name}")
    return value


PUBLIC_HOST = need("PUBLIC_HOST")  # e.g. abc123.ngrok.app, no https://
TWILIO_NUMBER = need("TWILIO_NUMBER")
SMS_FROM = os.getenv("VOX_SMS_FROM") or TWILIO_NUMBER
TWILIO_ACCOUNT_SID = need("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = need("TWILIO_AUTH_TOKEN")
TWILIO_API_KEY = os.getenv("TWILIO_API_KEY", "").strip()
TWILIO_API_SECRET = os.getenv("TWILIO_API_SECRET", "").strip()
TWILIO_TWIML_APP_SID = os.getenv("TWILIO_TWIML_APP_SID", "").strip()
BACKBOARD_API_KEY = need("BACKBOARD_API_KEY")
DASHBOARD_USER = os.getenv("VOX_DASHBOARD_USER", "VOX123")
DASHBOARD_PASSWORD = os.getenv("VOX_DASHBOARD_PASSWORD", "Voice-based-vox")

PROVIDER = os.getenv("VOX_LLM_PROVIDER", "openai")
MODEL = os.getenv("VOX_MODEL", "gpt-4o-mini")
LANGUAGE = os.getenv("VOX_LANGUAGE", "en-US")  # try en-NG; see ConversationRelay voice docs
LOG_FILE = os.getenv("VOX_LOG_FILE", "vox_events.jsonl")
DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL")
DB_BACKEND = os.getenv("VOX_DB_BACKEND", "auto")  # auto | postgres | sqlite
DB_SSL_ROOT_CERT = os.getenv("VOX_DB_SSL_ROOT_CERT") or os.getenv("PGSSLROOTCERT")
DB_PATH = os.getenv("VOX_DB_PATH", "vox.db")
STREAM = os.getenv("VOX_STREAM", "1") == "1"
VOICE = os.getenv("Eleven_labs_voice_id")

MAX_TOOL_ROUNDS = 4
MAX_CALL_ATTEMPTS = 3  # 1 initial call + 2 retries
RETRY_BACKOFF_BASE_S = float(os.getenv("VOX_RETRY_BACKOFF_S", "2.0"))
MAX_ORDERS_PER_HOUR = max(1, int(os.getenv("VOX_MAX_ORDERS_PER_HOUR", "10")))
STARTUP_RETRIES = max(1, int(os.getenv("VOX_STARTUP_RETRIES", "5")))
STARTUP_RETRY_BASE_S = float(os.getenv("VOX_STARTUP_RETRY_BASE_S", "1.5"))
PRICE_CACHE_TTL_HOURS = max(1.0, float(os.getenv("VOX_PRICE_CACHE_TTL_HOURS", "24")))
PRICE_API_TIMEOUT_S = max(1.0, float(os.getenv("VOX_PRICE_API_TIMEOUT_S", "8.0")))
HDX_APP_IDENTIFIER = os.getenv("HDX_APP_IDENTIFIER", "").strip()
HDX_APP_NAME = os.getenv("VOX_HDX_APP_NAME", "vox-marketplace").strip()
HDX_APP_EMAIL = os.getenv("VOX_HDX_APP_EMAIL", "contact@voxmarketplace.ng").strip()
NO_ANSWER_STATUSES = {"no-answer", "busy", "failed", "canceled"}

STATIC_DIR = Path(__file__).with_name("static")
DASHBOARD_HTML = STATIC_DIR / "dashboard.html"

twilio = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
bb = BackboardClient(api_key=BACKBOARD_API_KEY, timeout=20)
store = create_store(
    database_url=DATABASE_URL,
    db_path=DB_PATH,
    backend=DB_BACKEND,
    ssl_root_cert=DB_SSL_ROOT_CERT,
)
ASSISTANT_ID: str | None = None
