"""Twilio Voice JavaScript SDK access token & TwiML App helpers for dashboard test calls."""
from __future__ import annotations

import re
from typing import Any

from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant

from vox import config
from vox.logging_utils import ev

TWIML_APP_NAME = "Vox Dashboard Voice"
_cached_app_sid: str | None = None


def _sanitize_identity(raw: str | None) -> str:
    """Twilio Voice JS SDK client identity allows only alphanumeric characters and underscores."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", (raw or "").strip()).strip("_")
    if not cleaned:
        return "vox_tester"
    if not cleaned[0].isalpha():
        cleaned = f"vox_{cleaned}"
    return cleaned[:64]


def ensure_twiml_app_sid(*, client: Any | None = None, voice_url: str | None = None) -> str:
    """Return TWILIO_TWIML_APP_SID (if valid AP... SID), or find/create a TwiML App pointing to Vox's /voice webhook."""
    global _cached_app_sid
    configured = config.TWILIO_TWIML_APP_SID
    if configured:
        if configured.startswith("AP"):
            return configured
        ev("twiml_app_sid_invalid_ignored", configured_prefix=configured[:4], expected_prefix="AP")
    if _cached_app_sid and _cached_app_sid.startswith("AP"):
        return _cached_app_sid

    target_url = voice_url or f"https://{config.PUBLIC_HOST}/voice"
    tw = client or config.twilio

    existing = tw.applications.list(friendly_name=TWIML_APP_NAME, limit=5)
    if existing:
        app = existing[0]
        if getattr(app, "voice_url", None) != target_url or getattr(app, "voice_method", None) != "POST":
            tw.applications(app.sid).update(voice_url=target_url, voice_method="POST")
        _cached_app_sid = app.sid
        ev("twiml_app_reused", sid=app.sid, voice_url=target_url)
        return app.sid

    created = tw.applications.create(
        friendly_name=TWIML_APP_NAME,
        voice_url=target_url,
        voice_method="POST",
    )
    _cached_app_sid = created.sid
    ev("twiml_app_created", sid=created.sid, voice_url=target_url)
    return created.sid


def create_browser_voice_token(
    identity: str | None = None,
    *,
    ttl_s: int = 3600,
    client: Any | None = None,
) -> dict[str, Any]:
    """Mint a short-lived Twilio AccessToken with a VoiceGrant for browser WebRTC calls."""
    if not config.TWILIO_API_KEY or not config.TWILIO_API_SECRET:
        raise RuntimeError(
            "TWILIO_API_KEY and TWILIO_API_SECRET must be set to enable browser test calls."
        )

    ident = _sanitize_identity(identity)
    voice_url = f"https://{config.PUBLIC_HOST}/voice"
    app_sid = ensure_twiml_app_sid(client=client, voice_url=voice_url)

    token = AccessToken(
        config.TWILIO_ACCOUNT_SID,
        config.TWILIO_API_KEY,
        config.TWILIO_API_SECRET,
        identity=ident,
        ttl=ttl_s,
    )
    token.add_grant(
        VoiceGrant(
            outgoing_application_sid=app_sid,
            incoming_allow=True,
        )
    )
    return {
        "ok": True,
        "token": token.to_jwt(),
        "identity": ident,
        "twiml_app_sid": app_sid,
        "voice_url": voice_url,
        "expires_in": ttl_s,
    }
