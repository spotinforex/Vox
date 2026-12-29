"""Standalone Twilio SMS delivery test (does not connect to DB or Backboard).

Usage:
  uv run python scripts/test_sms.py +2348000000 add your phone number
  .venv\\Scripts\\python.exe scripts\\test_sms.py +2348000000
"""
from __future__ import annotations

import os
import sys
import time

from dotenv import load_dotenv
from twilio.rest import Client


def main() -> None:
    load_dotenv(override=True)

    to_number = sys.argv[1] if len(sys.argv) > 1 else "+2348000000"
    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    auth_token = os.environ["TWILIO_AUTH_TOKEN"]
    from_number = os.getenv("VOX_SMS_FROM") or os.environ["TWILIO_NUMBER"]
    public_host = os.getenv("PUBLIC_HOST")

    client = Client(account_sid, auth_token)
    body = "Vox test: Order #0 (5t Maize) CONFIRMED at NGN 450,000/t. SMS delivery check."

    kwargs = {
        "to": to_number,
        "from_": from_number,
        "body": body,
    }
    if public_host:
        kwargs["status_callback"] = f"https://{public_host}/sms-status?order_id=0"

    print(f"Sending SMS from {from_number} to {to_number}...")
    if public_host:
        print(f"Status callback: {kwargs['status_callback']}")

    msg = client.messages.create(**kwargs)
    print(f"SID: {msg.sid}")
    print(f"Initial status: {msg.status} (segments={msg.num_segments})")
    if msg.error_code or msg.error_message:
        print(f"Error: code={msg.error_code} message={msg.error_message}")

    # Poll Twilio briefly so delivery/blocking errors show up even without ngrok running.
    final_statuses = {"delivered", "undelivered", "failed", "canceled"}
    last_status = msg.status
    for _ in range(10):
        time.sleep(3)
        updated = client.messages(msg.sid).fetch()
        if updated.status != last_status or updated.error_code:
            print(
                f"Status update: {updated.status} "
                f"(error_code={updated.error_code}, error_message={updated.error_message})"
            )
            last_status = updated.status
        if updated.status in final_statuses:
            break
    else:
        print(f"Still '{last_status}' after 30s. Check Twilio Console or /sms-status logs.")


if __name__ == "__main__":
    main()
