"""Unit tests for Twilio Voice JS SDK token generation and browser test call webhook."""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from vox import config
from vox.app import create_app
from vox.services import browser_voice


class BrowserVoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_key = config.TWILIO_API_KEY
        self._orig_secret = config.TWILIO_API_SECRET
        self._orig_app_sid = config.TWILIO_TWIML_APP_SID
        self._orig_cached = browser_voice._cached_app_sid
        browser_voice._cached_app_sid = None

    def tearDown(self) -> None:
        config.TWILIO_API_KEY = self._orig_key
        config.TWILIO_API_SECRET = self._orig_secret
        config.TWILIO_TWIML_APP_SID = self._orig_app_sid
        browser_voice._cached_app_sid = self._orig_cached

    def test_missing_api_key_or_secret_raises(self) -> None:
        config.TWILIO_API_KEY = ""
        config.TWILIO_API_SECRET = ""
        with self.assertRaises(RuntimeError):
            browser_voice.create_browser_voice_token("tester")

    def test_auto_creates_twiml_app_and_mints_jwt(self) -> None:
        config.TWILIO_API_KEY = "SK_test_key"
        config.TWILIO_API_SECRET = "test_secret_1234567890"
        config.TWILIO_TWIML_APP_SID = ""

        fake_client = MagicMock()
        fake_client.applications.list.return_value = []
        fake_client.applications.create.return_value = SimpleNamespace(sid="AP_created_123")

        res = browser_voice.create_browser_voice_token("Emeka Test!", client=fake_client)
        self.assertTrue(res["ok"])
        self.assertEqual(res["twiml_app_sid"], "AP_created_123")
        self.assertEqual(res["identity"], "Emeka_Test")
        self.assertIsInstance(res["token"], str)
        self.assertEqual(len(res["token"].split(".")), 3)
        fake_client.applications.create.assert_called_once()

    def test_reuses_existing_twiml_app(self) -> None:
        config.TWILIO_API_KEY = "SK_test_key"
        config.TWILIO_API_SECRET = "test_secret_1234567890"
        config.TWILIO_TWIML_APP_SID = ""

        fake_client = MagicMock()
        fake_client.applications.list.return_value = [
            SimpleNamespace(
                sid="AP_existing_456",
                voice_url=f"https://{config.PUBLIC_HOST}/voice",
                voice_method="POST",
            )
        ]

        res = browser_voice.create_browser_voice_token("+2348000000001", client=fake_client)
        self.assertEqual(res["twiml_app_sid"], "AP_existing_456")
        self.assertEqual(res["identity"], "vox_2348000000001")
        fake_client.applications.create.assert_not_called()

    def test_ignores_invalid_ac_sid_and_auto_creates_ap_app(self) -> None:
        config.TWILIO_API_KEY = "SK_test_key"
        config.TWILIO_API_SECRET = "test_secret_1234567890"
        config.TWILIO_TWIML_APP_SID = "AC0000000000000000000000"

        fake_client = MagicMock()
        fake_client.applications.list.return_value = []
        fake_client.applications.create.return_value = SimpleNamespace(sid="AP_valid_789")

        res = browser_voice.create_browser_voice_token("vox_tester", client=fake_client)
        self.assertEqual(res["twiml_app_sid"], "AP_valid_789")
        fake_client.applications.create.assert_called_once()

    def test_dashboard_requires_basic_auth(self) -> None:
        app = create_app()
        client = TestClient(app)
        self.assertEqual(client.get("/dashboard").status_code, 401)
        self.assertEqual(client.get("/api/dashboard").status_code, 401)
        self.assertEqual(client.get("/api/voice/token").status_code, 401)
        self.assertEqual(client.get("/dashboard", auth=("wrong", "creds")).status_code, 401)
        self.assertEqual(client.get("/dashboard", auth=("VOX123", "Voice-based-vox")).status_code, 200)

    def test_voice_webhook_forwards_browser_caller_phone(self) -> None:
        app = create_app()
        client = TestClient(app)
        resp = client.post("/voice", data={"caller_phone": "+2348000000999"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn('<Parameter name="caller_phone" value="+2348000000999"/>', resp.text)


if __name__ == "__main__":
    unittest.main()
