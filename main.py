"""ASGI entry point for Vox.

Run:
  uv sync
  .env: PUBLIC_HOST, TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_NUMBER, BACKBOARD_API_KEY
  uvicorn main:app --port 8000

Point your Twilio number's Voice webhook at https://$PUBLIC_HOST/voice
Operator dashboard (read-only): https://$PUBLIC_HOST/dashboard
Summarize latency logs with:  python latency_report.py
"""
from vox.app import app

__all__ = ["app"]

