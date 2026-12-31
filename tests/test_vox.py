"""Consolidated end-to-end and unit tests for Vox (stdlib unittest, isolated from live DB/Twilio/LLM).

Run:
  .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import dotenv

# Prevent tests from reading live credentials in .env or touching Supabase/Twilio/Backboard.
dotenv.load_dotenv = lambda *args, **kwargs: False

_TMP = tempfile.TemporaryDirectory()
os.environ.update(
    {
        "PUBLIC_HOST": "demo.example.ngrok.app",
        "TWILIO_NUMBER": "+15550009999",
        "TWILIO_ACCOUNT_SID": "AC_TEST",
        "TWILIO_AUTH_TOKEN": "AUTH_TEST",
        "BACKBOARD_API_KEY": "BB_TEST",
        "VOX_DB_BACKEND": "sqlite",
        "VOX_DB_PATH": str(Path(_TMP.name) / "test.db"),
        "VOX_LOG_FILE": str(Path(_TMP.name) / "events.jsonl"),
        "VOX_RETRY_BACKOFF_S": "0",
    }
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from backboard import BackboardAPIError  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from vox import config, logging_utils  # noqa: E402
from vox.domain.prompts import build_greeting, call_context  # noqa: E402
from vox.domain.tools import run_tool  # noqa: E402
from vox.postgres_store import PostgresStore, SCHEMA_PATH  # noqa: E402
from vox.routes import relay  # noqa: E402
from vox.services.assistant import ensure_assistant  # noqa: E402
from vox.store import Store, create_store  # noqa: E402


def tearDownModule():
    for h in list(logging_utils.log.handlers):
        h.close()
        logging_utils.log.removeHandler(h)
    config.store.close()
    _TMP.cleanup()


class FakeWS:
    def __init__(self):
        self.sent: list[str] = []

    async def send_text(self, s: str):
        self.sent.append(s)


class VoxIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Reset tables and rate limiter between test methods using a fresh SQLite file.
        from vox.domain import tools as _tools
        _tools._order_rate.clear()
        self._db_tmp = tempfile.TemporaryDirectory()
        self._old_store = config.store
        config.store = Store(str(Path(self._db_tmp.name) / "case.db"))
        self.calls: list[dict] = []
        self.sms: list[dict] = []

        def fake_call(**kwargs):
            sid = f"CA_{len(self.calls) + 1}"
            self.calls.append({"sid": sid, **kwargs})
            return SimpleNamespace(sid=sid)

        def fake_sms(**kwargs):
            sid = f"SM_{len(self.sms) + 1}"
            self.sms.append({"sid": sid, **kwargs})
            return SimpleNamespace(sid=sid)

        config.twilio = SimpleNamespace(
            calls=SimpleNamespace(create=fake_call),
            messages=SimpleNamespace(create=fake_sms),
        )
        self.client = TestClient(main.app)
        self.client.auth = (config.DASHBOARD_USER, config.DASHBOARD_PASSWORD)

    def tearDown(self):
        config.store.close()
        config.store = self._old_store
        self._db_tmp.cleanup()

    async def _seed_market(self):
        seller = {"phone": "+2348011111111", "order_id": None, "purpose": "inbound"}
        buyer = {"phone": "+2348022222222", "order_id": None, "purpose": "inbound"}
        await run_tool(seller, "register_caller", {"name": "Emeka", "location": "Kaduna", "role": "seller"})
        await run_tool(buyer, "register_caller", {"name": "Amina", "location": "Lagos", "role": "buyer"})
        lid = (
            await run_tool(
                seller,
                "create_listing",
                {"crop": "Maize", "quantity": 20, "unit": "tonnes", "asking_price": 500000, "min_price": 400000},
            )
        )["listing_id"]
        return seller, buyer, lid

    async def test_core_marketplace_privacy_and_dashboard(self):
        unknown = {"phone": "+2348099999999", "order_id": None, "purpose": "inbound"}
        self.assertIn("marketplace connecting farmers and buyers", build_greeting(unknown))
        self.assertNotIn("automated assistant", call_context(unknown).lower())

        seller, buyer, lid = await self._seed_market()
        self.assertIn("Welcome back, Emeka!", call_context(seller))

        # Listing validation & ownership
        bad_min = await run_tool(
            seller, "create_listing", {"crop": "Rice", "quantity": 5, "unit": "tonnes", "asking_price": 300000, "min_price": 350000}
        )
        self.assertFalse(bad_min["ok"])
        unauth_upd = await run_tool(buyer, "update_listing", {"listing_id": lid, "asking_price": 100000})
        self.assertFalse(unauth_upd["ok"])
        upd = await run_tool(seller, "update_listing", {"listing_id": lid, "asking_price": 490000, "quantity": 12, "unit": "tonnes"})
        self.assertTrue(upd["ok"])

        # Search filters by crop + qty and never reveals min_price or phone
        hits = await run_tool(buyer, "search_listings", {"crop": "maize", "quantity": 5, "unit": "tonnes"})
        self.assertEqual(len(hits["results"]), 1)
        self.assertNotIn("min_price", hits["results"][0])
        self.assertNotIn("phone", hits["results"][0])
        self.assertIn("negotiable", hits["note"].lower())

        too_big = await run_tool(buyer, "search_listings", {"crop": "maize", "quantity": 50, "unit": "tonnes"})
        self.assertEqual(too_big["results"], [])

        # Low offer rejected without leaking min_price
        low = await run_tool(
            buyer, "place_order", {"listing_id": lid, "quantity": 5, "unit": "tonnes", "offer_price": 350000, "max_price": 390000}
        )
        self.assertFalse(low["ok"])
        self.assertIn("no deal is possible", low["reason"])
        self.assertNotIn("400000", low["reason"])

        # Dashboard HTML + JSON + /voice missing order handling
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        self.assertIn("<Hangup/>", self.client.post("/voice?order_id=9999").text)

    async def test_three_round_back_and_forth_and_sms_status(self):
        seller, buyer, lid = await self._seed_market()
        ord1 = (
            await run_tool(
                buyer, "place_order", {"listing_id": lid, "quantity": 5, "unit": "tonnes", "offer_price": 400000, "max_price": 430000}
            )
        )["order_id"]
        await asyncio.sleep(0.05)
        f1 = {"phone": seller["phone"], "order_id": ord1, "purpose": "farmer_offer"}
        b1 = {"phone": buyer["phone"], "order_id": ord1, "purpose": "buyer_counter"}

        # Round 1 -> counter -> buyer_counter callback
        r1 = await run_tool(f1, "farmer_price", {"price": 480000})
        await asyncio.sleep(0.05)
        self.assertEqual(r1["action"], "counter")
        self.assertIn("purpose=buyer_counter", self.calls[-1]["url"])

        # Duplicate guard during awaiting_buyer
        n_before = len(self.calls)
        dup = await run_tool(f1, "farmer_price", {"price": 470000})
        self.assertEqual(dup["action"], "waiting_for_buyer")
        self.assertEqual(len(self.calls), n_before)

        # Buyer counters -> round 2 -> farmer_offer
        br1 = await run_tool(b1, "buyer_reply", {"accept": False, "price": 425000})
        await asyncio.sleep(0.05)
        self.assertEqual(br1["action"], "call_farmer")
        self.assertIn("purpose=farmer_offer", self.calls[-1]["url"])

        # Round 2 -> counter -> buyer_counter
        self.assertEqual((await run_tool(f1, "farmer_price", {"price": 460000}))["action"], "counter")
        await asyncio.sleep(0.05)
        self.assertIn("purpose=buyer_counter", self.calls[-1]["url"])

        # Round 3 -> farmer asks above cap -> escalate -> buyer_result
        self.assertEqual((await run_tool(b1, "buyer_reply", {"accept": False, "price": 435000}))["action"], "call_farmer")
        await asyncio.sleep(0.05)
        r3 = await run_tool(f1, "farmer_price", {"price": 455000})
        await asyncio.sleep(0.05)
        self.assertEqual(r3["action"], "escalate")
        self.assertIn("purpose=buyer_result", self.calls[-1]["url"])

        # 3x no-answer -> NGN SMS -> /sms-status undelivered surfaces in escalation queue
        ord2 = (
            await run_tool(
                buyer, "place_order", {"listing_id": lid, "quantity": 2, "unit": "tonnes", "offer_price": 400000, "max_price": 450000}
            )
        )["order_id"]
        await asyncio.sleep(0.05)
        f2 = {"phone": seller["phone"], "order_id": ord2, "purpose": "farmer_offer"}
        self.assertEqual((await run_tool(f2, "farmer_price", {"price": 465000}))["action"], "counter")
        await asyncio.sleep(0.05)
        for attempt in (1, 2, 3):
            res = self.client.post(
                f"/twilio/status?order_id={ord2}&purpose=buyer_counter&attempt={attempt}",
                data={"CallStatus": "no-answer", "CallSid": self.calls[-1]["sid"]},
            )
            self.assertEqual(res.status_code, 200)
            await asyncio.sleep(0.05)
        self.assertEqual(len(self.sms), 1)
        self.assertIn("NGN 465,000/bag", self.sms[0]["body"])
        self.assertIn("20 bags", self.sms[0]["body"])
        self.assertIn(f"/sms-status?order_id={ord2}", self.sms[0]["status_callback"])

        self.assertEqual(
            self.client.post(f"/sms-status?order_id={ord2}", data={"MessageStatus": "delivered"}).status_code, 204
        )
        self.assertEqual(config.store.get_order(ord2)["buyer_notify_status"], "delivered")
        self.assertEqual(
            self.client.post(
                f"/sms-status?order_id={ord2}", data={"MessageStatus": "undelivered", "ErrorCode": "30006"}
            ).status_code,
            204,
        )
        self.assertEqual(config.store.get_order(ord2)["buyer_notify_status"], "sms_failed")
        dash = self.client.get("/api/dashboard").json()
        self.assertTrue(any(o["id"] == ord2 for o in dash["escalations"]))

    async def test_resume_negotiation_and_order_logistics(self):
        seller, buyer, lid = await self._seed_market()
        stranger = {"phone": "+2348033333333", "order_id": None, "purpose": "inbound"}
        await run_tool(stranger, "register_caller", {"name": "Tunde", "location": "Kano", "role": "buyer"})
        oid = (
            await run_tool(
                buyer, "place_order", {"listing_id": lid, "quantity": 5, "unit": "tonnes", "offer_price": 400000, "max_price": 450000}
            )
        )["order_id"]
        await asyncio.sleep(0.05)

        s_in = {"phone": seller["phone"], "order_id": None, "purpose": "inbound"}
        self.assertIn("ongoing negotiation", build_greeting(s_in).lower())
        self.assertFalse((await run_tool(stranger, "resume_negotiation", {"order_id": oid}))["ok"])
        rs = await run_tool(s_in, "resume_negotiation", {"order_id": oid})
        self.assertTrue(rs["ok"] and rs["your_turn"] and rs["next_tool"] == "farmer_price")

        await run_tool(s_in, "farmer_price", {"price": 480000})
        await asyncio.sleep(0.05)
        b_in = {"phone": buyer["phone"], "order_id": None, "purpose": "inbound"}
        self.assertIn("480,000 naira", build_greeting(b_in))
        rb = await run_tool(b_in, "resume_negotiation", {"order_id": oid})
        self.assertTrue(rb["ok"] and rb["next_tool"] == "buyer_reply")
        acc = await run_tool(b_in, "buyer_reply", {"accept": True})
        self.assertEqual(acc["action"], "accept")

        # Pickup & payment confirmation (stranger blocked; triggers back-and-forth callback)
        self.assertFalse((await run_tool(stranger, "set_order_logistics", {"order_id": oid, "pickup_date": "Fri"}))["ok"])
        lg = await run_tool(
            b_in,
            "set_order_logistics",
            {
                "order_id": oid,
                "pickup_date": "Friday morning",
                "pickup_time": "10am",
                "pickup_location": "Kaduna Market",
                "payment_method": "bank transfer",
            },
        )
        await asyncio.sleep(0.05)
        self.assertTrue(lg["ok"])
        self.assertEqual(lg["action"], "call_farmer")
        self.assertEqual(lg["payment_method"], "bank_transfer")
        self.assertIn("purpose=farmer_logistics", self.calls[-1]["url"])

        # Farmer accepts proposed delivery/payment terms -> confirmed
        fl_acc = await run_tool(s_in, "set_order_logistics", {"order_id": oid, "accept": True})
        await asyncio.sleep(0.05)
        self.assertEqual(fl_acc["action"], "confirmed")
        self.assertIn("purpose=buyer_logistics", self.calls[-1]["url"])

        dash = self.client.get("/api/dashboard").json()
        order_row = next(o for o in dash["orders"] if o["id"] == oid)
        self.assertEqual(order_row["pickup_date"], "Friday morning")
        self.assertEqual(order_row["pickup_time"], "10am")
        self.assertEqual(order_row["pickup_location"], "Kaduna Market")
        self.assertEqual(order_row["payment_method"], "bank_transfer")
        self.assertEqual(order_row["logistics_status"], "confirmed")

    async def test_delivery_logistics_three_round_escalation(self):
        seller, buyer, lid = await self._seed_market()
        oid = (
            await run_tool(
                buyer, "place_order", {"listing_id": lid, "quantity": 5, "unit": "tonnes", "offer_price": 450000, "max_price": 450000}
            )
        )["order_id"]
        await asyncio.sleep(0.05)
        f_sess = {"phone": seller["phone"], "order_id": oid, "purpose": "farmer_offer"}
        b_sess = {"phone": buyer["phone"], "order_id": oid, "purpose": "buyer_logistics"}
        self.assertEqual((await run_tool(f_sess, "farmer_price", {"price": 450000}))["action"], "accept")
        await asyncio.sleep(0.05)

        # Round 1: Farmer proposes (even if LLM mistakenly passes accept=True on initial proposal, must call buyer!)
        l1 = await run_tool(
            f_sess,
            "set_order_logistics",
            {
                "order_id": oid,
                "accept": True,
                "pickup_date": "Friday",
                "pickup_time": "10am",
                "pickup_location": "Kaduna",
                "payment_method": "bank_transfer",
            },
        )
        await asyncio.sleep(0.05)
        self.assertEqual(l1["action"], "call_buyer")
        self.assertEqual(l1["round"], 1)
        self.assertIn("purpose=buyer_logistics", self.calls[-1]["url"])
        self.assertIn("Friday 10am", build_greeting(b_sess))

        # Inbound callback during delivery haggle remembers full delivery context
        b_in_del = {"phone": buyer["phone"], "order_id": None, "purpose": "inbound"}
        del_greeting = build_greeting(b_in_del)
        self.assertIn("delivery negotiation", del_greeting.lower())
        self.assertIn("Friday 10am", del_greeting)
        self.assertIn("Kaduna", del_greeting)
        self.assertIn("bank transfer", del_greeting)
        del_ctx = call_context(b_in_del)
        self.assertIn('"next_tool": "set_order_logistics"', del_ctx)
        self.assertIn('"pickup_location": "Kaduna"', del_ctx)
        self.assertIn('"logistics_round": 1', del_ctx)

        # Duplicate guard while awaiting buyer
        n_calls = len(self.calls)
        dup = await run_tool(f_sess, "set_order_logistics", {"order_id": oid, "pickup_time": "11am"})
        self.assertEqual(dup["action"], "waiting_for_buyer")
        self.assertEqual(len(self.calls), n_calls)

        # Round 2: Buyer counters (even if LLM passes accept=True alongside changed terms, must call farmer_logistics!)
        l2 = await run_tool(
            b_sess,
            "set_order_logistics",
            {"order_id": oid, "accept": True, "pickup_date": "Saturday", "pickup_time": "2pm", "payment_method": "cash on delivery"},
        )
        await asyncio.sleep(0.05)
        self.assertEqual(l2["action"], "call_farmer")
        self.assertEqual(l2["round"], 2)
        self.assertIn("purpose=farmer_logistics", self.calls[-1]["url"])

        # Round 3: Farmer counters -> calls buyer_logistics
        l3 = await run_tool(
            f_sess,
            "set_order_logistics",
            {"order_id": oid, "pickup_date": "Sunday", "pickup_time": "9am", "payment_method": "bank_transfer"},
        )
        await asyncio.sleep(0.05)
        self.assertEqual(l3["action"], "call_buyer")
        self.assertEqual(l3["round"], 3)
        self.assertIn("purpose=buyer_logistics", self.calls[-1]["url"])

        # Buyer still does not accept after 3 rounds -> escalate & notify farmer
        l4 = await run_tool(
            b_sess,
            "set_order_logistics",
            {"order_id": oid, "pickup_date": "Monday", "pickup_time": "11am"},
        )
        await asyncio.sleep(0.05)
        self.assertEqual(l4["action"], "escalate")
        self.assertIn("purpose=farmer_logistics", self.calls[-1]["url"])
        dash = self.client.get("/api/dashboard").json()
        self.assertTrue(any(o["id"] == oid and o["logistics_status"] == "escalated" for o in dash["escalations"]))

    async def test_duplicate_tool_replay_regression(self):
        async def echoed_run_ended():
            yield {"type": "content_streaming", "content": "Saved."}
            yield {
                "type": "run_ended",
                "status": "completed",
                "tool_calls": [
                    {
                        "id": "tc_dup",
                        "type": "function",
                        "function": {"name": "register_caller", "arguments": json.dumps({"name": "E", "location": "L", "role": "seller"})},
                    }
                ],
            }

        async def real_submit():
            yield {
                "type": "tool_submit_required",
                "tool_calls": [
                    {
                        "id": "tc_real",
                        "type": "function",
                        "function": {"name": "register_caller", "arguments": json.dumps({"name": "E", "location": "L", "role": "seller"})},
                    }
                ],
            }

        s = {"call_sid": "CA_R", "pending_run": None, "first_token_ms": []}
        st = {"first_sent": False, "chars": 0}
        c1, _, _ = await relay.consume_stream(FakeWS(), s, echoed_run_ended(), st, 0.0, 1, 0.0)
        self.assertEqual(c1, [])
        c2, _, _ = await relay.consume_stream(FakeWS(), s, real_submit(), st, 0.0, 1, 0.0)
        self.assertEqual([c.id for c in c2], ["tc_real"])

    async def test_auto_greeting_and_thread_prewarm(self):
        created = {"n": 0}

        async def fake_create_thread(_asst_id):
            created["n"] += 1
            return SimpleNamespace(thread_id="thr_prewarm")

        old_bb = config.bb
        old_asst = config.ASSISTANT_ID
        config.ASSISTANT_ID = "asst_1"
        config.bb = SimpleNamespace(create_thread=fake_create_thread)
        try:
            config.store.upsert_user("+2348011111111", "Emeka", "Kaduna", "seller")
            with self.client.websocket_connect("/ws") as ws:
                ws.send_text(json.dumps({"type": "setup", "from": "+2348011111111", "callSid": "CA_PW"}))
                msg = json.loads(ws.receive_text())
                self.assertEqual(msg["type"], "text")
                self.assertTrue(msg["last"])
                self.assertIn("Welcome back, Emeka!", msg["token"])
            await asyncio.sleep(0.05)
            self.assertEqual(created["n"], 1)
        finally:
            config.bb = old_bb
            config.ASSISTANT_ID = old_asst

    async def test_startup_and_midcall_retries(self):
        # 1. Mid-call 3-attempt retry
        old_base = relay.LLM_RETRY_BASE_S
        relay.LLM_RETRY_BASE_S = 0.0
        try:
            n = {"c": 0}

            async def flaky():
                n["c"] += 1
                if n["c"] < 3:
                    raise BackboardAPIError("Connection error")
                return "ok"

            self.assertEqual(await relay._retry_llm("add_message", "CA1", 1, flaky), "ok")
            self.assertEqual(n["c"], 3)

            n["c"] = 0

            async def pay_err():
                n["c"] += 1
                raise RuntimeError("402 Payment Required")

            with self.assertRaises(RuntimeError):
                await relay._retry_llm("add_message", "CA1", 1, pay_err)
            self.assertEqual(n["c"], 1)
        finally:
            relay.LLM_RETRY_BASE_S = old_base

        # 2. Assistant startup retry
        old_bb, old_asst = config.bb, config.ASSISTANT_ID
        try:
            calls = {"n": 0}

            async def flaky_list(**_k):
                calls["n"] += 1
                if calls["n"] < 2:
                    raise RuntimeError("bb timeout")
                return []

            async def fake_create(**_k):
                return SimpleNamespace(assistant_id="asst_ok")

            config.ASSISTANT_ID = None
            config.bb = SimpleNamespace(list_assistants=flaky_list, create_assistant=fake_create)
            self.assertTrue(await ensure_assistant(max_attempts=3, base_s=0))
            self.assertEqual(config.ASSISTANT_ID, "asst_ok")
        finally:
            config.bb, config.ASSISTANT_ID = old_bb, old_asst

    def test_postgres_store_pooler_cert_and_retry(self):
        self.assertTrue(SCHEMA_PATH.exists())
        captured = {}
        attempts = {"n": 0}

        class FakeTx:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class FakeConn:
            closed = False
            broken = False

            def transaction(self):
                return FakeTx()

            def execute(self, sql, params=None):
                return SimpleNamespace(fetchone=lambda: {"n": 2})

            def close(self):
                self.closed = True

        def fake_connect(url, **kwargs):
            attempts["n"] += 1
            captured["kwargs"] = kwargs
            if attempts["n"] < 2:
                raise RuntimeError("transient db error")
            return FakeConn()

        with patch("vox.postgres_store.psycopg.connect", side_effect=fake_connect):
            pg = PostgresStore(
                "postgresql://postgres.ref:pw@aws-0-eu-west-1.pooler.supabase.com:6543/postgres",
                ssl_root_cert="certs/prod-ca-2021.crt",
                startup_retries=3,
                retry_base_s=0,
            )
            self.assertEqual(attempts["n"], 2)
            self.assertIsNone(captured["kwargs"]["prepare_threshold"])
            self.assertEqual(captured["kwargs"]["sslmode"], "verify-full")
            self.assertEqual(captured["kwargs"]["sslrootcert"], "certs/prod-ca-2021.crt")
            self.assertEqual(pg.count_users(), 2)
            pg.close()

        with self.assertRaises(RuntimeError):
            create_store(database_url=None, backend="postgres")

    async def test_seller_sms_fallback_and_missed_order_resume(self):
        seller, buyer, lid = await self._seed_market()
        oid = (
            await run_tool(
                buyer, "place_order", {"listing_id": lid, "quantity": 5, "unit": "tonnes", "offer_price": 420000, "max_price": 460000}
            )
        )["order_id"]
        await asyncio.sleep(0.05)

        # Simulate seller missing farmer_offer 3 times -> callback_failed + seller SMS + buyer notification
        for attempt in (1, 2, 3):
            last_farmer_call = [c for c in self.calls if "purpose=farmer_offer" in c["url"]][-1]
            res = self.client.post(
                f"/twilio/status?order_id={oid}&purpose=farmer_offer&attempt={attempt}",
                data={"CallStatus": "no-answer", "CallSid": last_farmer_call["sid"]},
            )
            self.assertEqual(res.status_code, 200)
            await asyncio.sleep(0.05)

        self.assertEqual(config.store.get_order(oid)["status"], "callback_failed")
        seller_sms = [m for m in self.sms if m["to"] == seller["phone"]]
        self.assertEqual(len(seller_sms), 1)
        self.assertIn("buyer placed order", seller_sms[0]["body"].lower())
        self.assertIn("recipient=farmer", seller_sms[0]["status_callback"])
        self.assertTrue(any("purpose=buyer_result" in c["url"] for c in self.calls))

        # /sms-status for farmer does not clobber buyer_notify_status
        before_buyer_status = config.store.get_order(oid)["buyer_notify_status"]
        self.assertEqual(
            self.client.post(
                f"/sms-status?order_id={oid}&recipient=farmer",
                data={"MessageStatus": "undelivered", "ErrorCode": "30006"},
            ).status_code,
            204,
        )
        self.assertEqual(config.store.get_order(oid)["buyer_notify_status"], before_buyer_status)

        # Seller calls back inbound -> told buyer placed an order & was unreachable, asked to continue
        s_in = {"phone": seller["phone"], "order_id": None, "purpose": "inbound"}
        greeting = build_greeting(s_in)
        self.assertIn("buyer placed an order", greeting.lower())
        self.assertIn("couldn't reach you", greeting.lower())
        self.assertIn("continue that order", greeting.lower())
        self.assertIn('"missed_call": true', call_context(s_in).lower())

        # Resuming transitions callback_failed -> negotiating and lets farmer_price run
        rs = await run_tool(s_in, "resume_negotiation", {"order_id": oid})
        self.assertTrue(rs["ok"])
        self.assertEqual(rs["status"], "negotiating")
        self.assertEqual(rs["next_tool"], "farmer_price")
        acc = await run_tool(s_in, "farmer_price", {"price": 420000})
        self.assertEqual(acc["action"], "accept")

        # Seller misses farmer_logistics 3 times -> SMS sent with delivery proposal
        await run_tool(
            buyer,
            "set_order_logistics",
            {"order_id": oid, "pickup_date": "Friday", "pickup_time": "10am", "payment_method": "bank_transfer"},
        )
        await asyncio.sleep(0.05)
        for attempt in (1, 2, 3):
            last_fl = [c for c in self.calls if "purpose=farmer_logistics" in c["url"]][-1]
            self.assertEqual(
                self.client.post(
                    f"/twilio/status?order_id={oid}&purpose=farmer_logistics&attempt={attempt}",
                    data={"CallStatus": "no-answer", "CallSid": last_fl["sid"]},
                ).status_code,
                200,
            )
            await asyncio.sleep(0.05)
        self.assertEqual(len([m for m in self.sms if m["to"] == seller["phone"]]), 2)
        self.assertIn("delivery proposal", [m for m in self.sms if m["to"] == seller["phone"]][-1]["body"].lower())

    async def test_units_dual_role_reservation_cancellations_receipt_and_rate_limit(self):
        from vox.domain.units import to_tonnes

        self.assertEqual(to_tonnes(20, "bags_100kg")[0], 2.0)
        self.assertEqual(to_tonnes(40, "bags_50kg")[0], 2.0)
        self.assertEqual(to_tonnes(500, "kg")[0], 0.5)
        # Default unit is bags (100 kg if bag_weight_kg omitted)
        self.assertEqual(to_tonnes(10), (1.0, "bags_100kg"))
        self.assertEqual(to_tonnes(10, "bags", 50), (0.5, "bags_50kg"))
        self.assertEqual(to_tonnes(2, "tonnes"), (2.0, "tonnes"))
        with self.assertRaises(ValueError):
            to_tonnes(10, "bags", -5)
        with self.assertRaises(ValueError):
            to_tonnes(5, "buckets")

        trader = {"phone": "+2348044444444", "order_id": None, "purpose": "inbound"}
        buyer2 = {"phone": "+2348055555555", "order_id": None, "purpose": "inbound"}
        await run_tool(trader, "register_caller", {"name": "Bola", "location": "Ibadan", "role": "seller"})
        upd_p = await run_tool(trader, "update_profile", {"role": "both", "location": "Abeokuta"})
        self.assertTrue(upd_p["ok"] and upd_p["user"]["role"] == "both" and upd_p["user"]["location"] == "Abeokuta, Ogun")
        await run_tool(buyer2, "register_caller", {"name": "Sadiq", "location": "Kano", "role": "buyer"})

        # Create listing using 100kg bags (50 bags = 5 tonnes) + grade + delivery_terms
        l_res = await run_tool(
            trader,
            "create_listing",
            {
                "crop": "Beans",
                "quantity_tonnes": 50,
                "unit": "bags_100kg",
                "asking_price": 600000,
                "min_price": 500000,
                "grade": "dry",
                "delivery_terms": "farm_gate",
            },
        )
        self.assertTrue(l_res["ok"] and l_res["quantity_tonnes"] == 5.0)
        lid = l_res["listing_id"]

        # Searching in bags (e.g. 20 bags_100kg = 2t) must find the 5t listing
        bag_hits = await run_tool(buyer2, "search_listings", {"crop": "Beans", "quantity_tonnes": 20, "unit": "bags_100kg"})
        self.assertEqual(len(bag_hits["results"]), 1)
        # Updating in bags converts cleanly too
        upd_bags = await run_tool(trader, "update_listing", {"listing_id": lid, "quantity_tonnes": 50, "unit": "bags_100kg"})
        self.assertTrue(upd_bags["ok"] and upd_bags["quantity_tonnes"] == 5.0)
        # Tiny value that rounds to 0.0 tonnes is rejected
        with self.assertRaises(ValueError):
            to_tonnes(0.0001, "bags_50kg")

        # Place order for 4 tonnes -> reserves 4t, leaving only 1t available
        o1 = await run_tool(
            buyer2, "place_order", {"listing_id": lid, "quantity": 4, "unit": "tonnes", "offer_price": 550000, "max_price": 580000}
        )
        await asyncio.sleep(0.05)
        self.assertTrue(o1["ok"] and o1["reserved_tonnes"] == 4.0)
        # Double-sell blocked because only 1t is unreserved
        blocked = await run_tool(
            trader, "place_order", {"listing_id": lid, "quantity": 2, "unit": "tonnes", "offer_price": 550000, "max_price": 580000}
        )
        self.assertFalse(blocked["ok"])
        self.assertIn("only 1 tonnes available", blocked["reason"])

        # Cancelling order releases reserved 4t back to listing and sends SMS to seller
        c_ord = await run_tool(buyer2, "cancel_order", {"order_id": o1["order_id"]})
        await asyncio.sleep(0.05)
        self.assertTrue(c_ord["ok"] and c_ord["status"] == "cancelled" and c_ord["notified"] == "seller")
        self.assertEqual(config.store.get_listing(lid)["reserved_tonnes"], 0.0)
        cancel_sms = [m for m in self.sms if "CANCELLED by the buyer" in m["body"]]
        self.assertEqual(len(cancel_sms), 1)
        self.assertEqual(cancel_sms[0]["to"], trader["phone"])
        self.assertIn("40 bags", cancel_sms[0]["body"])

        # Status lookup returns listings and orders
        st = await run_tool(trader, "get_my_status", {})
        self.assertTrue(st["ok"] and len(st["listings"]) == 1)

        # Deal confirmation receipt SMS sent to both buyer and seller
        o2 = await run_tool(
            buyer2, "place_order", {"listing_id": lid, "quantity": 2, "unit": "tonnes", "offer_price": 550000, "max_price": 580000}
        )
        await asyncio.sleep(0.05)
        f_s = {"phone": trader["phone"], "order_id": o2["order_id"], "purpose": "farmer_offer"}
        b_s = {"phone": buyer2["phone"], "order_id": o2["order_id"], "purpose": "buyer_logistics"}
        self.assertEqual((await run_tool(f_s, "farmer_price", {"price": 550000}))["action"], "accept")
        await asyncio.sleep(0.05)
        await run_tool(
            f_s, "set_order_logistics", {"order_id": o2["order_id"], "pickup_date": "Tuesday", "pickup_time": "9am", "payment_method": "bank_transfer"}
        )
        await asyncio.sleep(0.05)
        self.assertEqual((await run_tool(b_s, "set_order_logistics", {"order_id": o2["order_id"], "accept": True}))["action"], "confirmed")
        await asyncio.sleep(0.05)
        receipts = [m for m in self.sms if "Vox Receipt #" in m["body"]]
        self.assertEqual(len(receipts), 2)
        self.assertEqual({m["to"] for m in receipts}, {trader["phone"], buyer2["phone"]})

        # Cancel listing blocks non-owner, works for owner
        self.assertFalse((await run_tool(buyer2, "cancel_listing", {"listing_id": lid}))["ok"])
        self.assertTrue((await run_tool(trader, "cancel_listing", {"listing_id": lid}))["status"] == "cancelled")

        # Rate limiter blocks excess orders per hour
        old_limit = config.MAX_ORDERS_PER_HOUR
        config.MAX_ORDERS_PER_HOUR = 2
        try:
            l2 = (
                await run_tool(
                    trader, "create_listing", {"crop": "Yam", "quantity": 10, "unit": "tonnes", "asking_price": 400000, "min_price": 300000}
                )
            )["listing_id"]
            # buyer2 already placed 2 orders this hour (o1 and o2)
            rate_hit = await run_tool(
                buyer2, "place_order", {"listing_id": l2, "quantity": 1, "unit": "tonnes", "offer_price": 350000, "max_price": 380000}
            )
            self.assertFalse(rate_hit["ok"])
            self.assertIn("too many orders", rate_hit["reason"])
        finally:
            config.MAX_ORDERS_PER_HOUR = old_limit

    async def test_dropped_call_callback_only_on_serious_talk(self):
        from vox.services import telephony

        telephony._drop_callback_last.clear()
        seller, buyer, lid = await self._seed_market()
        oid = (
            await run_tool(
                buyer, "place_order", {"listing_id": lid, "quantity": 5, "unit": "tonnes", "offer_price": 450000, "max_price": 450000}
            )
        )["order_id"]
        await asyncio.sleep(0.05)

        # 1. Casual hello/hi hangup -> NO callback
        casual = {
            "phone": buyer["phone"],
            "order_id": None,
            "purpose": "inbound",
            "dropped_retry": False,
            "serious_active": False,
            "serious_completed": False,
            "ended_cleanly": False,
            "turn": 1,
        }
        self.assertFalse(relay._should_call_back_on_drop(casual))

        # 2. Abrupt drop mid search/order -> YES callback
        mid_order = {**casual, "serious_active": True}
        self.assertTrue(relay._should_call_back_on_drop(mid_order))

        # 3. Finished cleanly -> NO callback
        done = {**mid_order, "serious_completed": True}
        self.assertFalse(relay._should_call_back_on_drop(done))

        # 4. Already a reconnect call -> NO infinite loop
        retry_call = {**mid_order, "dropped_retry": True}
        self.assertFalse(relay._should_call_back_on_drop(retry_call))

        # 5. Active outbound farmer_offer dropped mid-call -> YES callback
        farmer_drop = {
            "phone": seller["phone"],
            "order_id": oid,
            "purpose": "farmer_offer",
            "dropped_retry": False,
            "serious_active": True,
            "serious_completed": False,
            "ended_cleanly": False,
            "turn": 1,
        }
        self.assertTrue(relay._should_call_back_on_drop(farmer_drop))

        ok = await telephony.call_back_dropped(seller["phone"], order_id=oid, purpose="farmer_offer", delay_s=0)
        self.assertTrue(ok)
        self.assertIn("dropped_retry=1", self.calls[-1]["url"])
        # Cooldown blocks immediate second callback
        ok2 = await telephony.call_back_dropped(seller["phone"], order_id=oid, purpose="farmer_offer", delay_s=0)
        self.assertFalse(ok2)

        # Greeting mentions dropped call & /voice passes dropped_retry param
        self.assertIn("cut off", build_greeting({"phone": buyer["phone"], "order_id": None, "purpose": "inbound", "dropped_retry": True}).lower())
        v_resp = self.client.post(f"/voice?order_id={oid}&purpose=farmer_offer&dropped_retry=1")
        self.assertIn('name="dropped_retry" value="1"', v_resp.text)

        # Outbound dropped_retry WITHOUT order_id must use msg["to"] (not TWILIO_NUMBER) so caller is recognized
        with self.client.websocket_connect("/ws") as ws:
            ws.send_text(
                json.dumps(
                    {
                        "type": "setup",
                        "from": config.TWILIO_NUMBER,
                        "to": buyer["phone"],
                        "callSid": "CA_DROP_CB",
                        "customParameters": {"purpose": "inbound", "dropped_retry": "1"},
                    }
                )
            )
            msg = json.loads(ws.receive_text())
            self.assertIn("Hi Amina", msg["token"])
            self.assertIn("cut off", msg["token"].lower())

    async def test_call_transcripts_and_dashboard_review(self):
        seller, buyer, lid = await self._seed_market()
        oid = (
            await run_tool(
                buyer, "place_order", {"listing_id": lid, "quantity": 2, "unit": "tonnes", "offer_price": 450000, "max_price": 450000}
            )
        )["order_id"]
        await asyncio.sleep(0.05)

        # Simulate an outbound call connecting -> greeting is saved to call_logs + call_messages
        with self.client.websocket_connect("/ws") as ws:
            ws.send_text(
                json.dumps(
                    {
                        "type": "setup",
                        "from": config.TWILIO_NUMBER,
                        "to": seller["phone"],
                        "callSid": "CA_TRANSCRIPT_1",
                        "customParameters": {"order_id": str(oid), "purpose": "farmer_offer"},
                    }
                )
            )
            _ = json.loads(ws.receive_text())
        config.store.append_call_message("CA_TRANSCRIPT_1", "caller", "Yes, 450 thousand works for me.", 1)
        config.store.append_call_message("CA_TRANSCRIPT_1", "agent", "Great, I have confirmed the order.", 1)

        # /api/dashboard includes call list and order calls_count
        dash = self.client.get("/api/dashboard").json()
        self.assertTrue(any(c["call_sid"] == "CA_TRANSCRIPT_1" and c["message_count"] == 3 for c in dash["calls"]))
        ord_row = next(o for o in dash["orders"] if o["id"] == oid)
        self.assertEqual(ord_row["calls_count"], 1)

        # /api/calls/{call_sid} returns masked phone and ordered transcript
        tr = self.client.get("/api/calls/CA_TRANSCRIPT_1").json()
        self.assertTrue(tr["ok"])
        self.assertEqual(tr["call"]["caller_name"], "Emeka")
        self.assertTrue(tr["call"]["caller_phone"].startswith("***"))
        self.assertEqual([m["role"] for m in tr["messages"]], ["agent", "caller", "agent"])

        # /api/orders/{order_id}/calls returns linked calls
        oc = self.client.get(f"/api/orders/{oid}/calls").json()
        self.assertTrue(oc["ok"] and len(oc["calls"]) == 1)

        # Unknown call_sid returns 404
        self.assertEqual(self.client.get("/api/calls/CA_MISSING").status_code, 404)

    async def test_nigeria_location_mapping_and_stt_confirmation(self):
        from vox.domain.locations import NIGERIA_LOCATIONS, resolve_location

        # All 36 states + FCT
        self.assertEqual(len(NIGERIA_LOCATIONS), 37)

        # Exact & alias matches
        self.assertEqual(resolve_location("Abuja")["canonical"], "Abuja, FCT")
        self.assertTrue(resolve_location("Abuja")["exact"])
        self.assertEqual(resolve_location("PH")["canonical"], "Port Harcourt, Rivers")
        self.assertEqual(resolve_location("Ibadan")["canonical"], "Ibadan, Oyo")
        self.assertEqual(resolve_location("Kaduna")["canonical"], "Kaduna State")

        # Fuzzy STT typos trigger "Do you mean ...?" confirmation
        fuzzy = resolve_location("Kanduna")
        self.assertTrue(fuzzy["needs_confirmation"])
        self.assertEqual(fuzzy["canonical"], "Kaduna State")
        self.assertEqual(fuzzy["confirm_prompt"], "Do you mean Kaduna State?")

        fuzzy_city = resolve_location("Port Hacort")
        self.assertTrue(fuzzy_city["needs_confirmation"])
        self.assertEqual(fuzzy_city["canonical"], "Port Harcourt, Rivers")

        # check_location tool works
        chk = await run_tool({"phone": "+2348099999999"}, "check_location", {"location": "Ibandan"})
        self.assertTrue(chk["ok"] and chk["needs_confirmation"])
        self.assertEqual(chk["canonical"], "Ibadan, Oyo")

        # register_caller asks to confirm fuzzy STT match, then saves canonical string
        s = {"phone": "+2348077777777", "order_id": None, "purpose": "inbound"}
        ask = await run_tool(s, "register_caller", {"name": "Musa", "location": "Kanduna", "role": "seller"})
        self.assertFalse(ask["ok"])
        self.assertTrue(ask["needs_confirmation"])
        self.assertEqual(ask["reason"], "Do you mean Kaduna State?")

        saved = await run_tool(s, "register_caller", {"name": "Musa", "location": ask["suggestion"], "role": "seller"})
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["user"]["location"], "Kaduna State")

    async def test_perishability_shelf_life_expiry_and_pickup_warning(self):
        import time as _time
        from vox.domain.perishability import check_crop_perishability, infer_perishability

        self.assertEqual(infer_perishability("Tomatoes"), (True, 5))
        self.assertEqual(infer_perishability("Dry Rice"), (False, 365))
        self.assertEqual(infer_perishability("Custom Leaf", shelf_life_days=3), (True, 3))

        # Hybrid tool: known perishable -> ask, known dry -> skip, unknown -> LLM classifies
        p_okro = await run_tool({"phone": "+2348011111111"}, "check_crop_perishability", {"crop": "okro"})
        self.assertTrue(p_okro["ok"] and p_okro["known"] and p_okro["is_perishable"] and p_okro["should_ask_freshness"])
        p_garri = check_crop_perishability("garri")
        self.assertTrue(p_garri["known"] and not p_garri["is_perishable"] and not p_garri["should_ask_freshness"])
        p_unk = check_crop_perishability("rare jungle berry")
        self.assertFalse(p_unk["known"])
        self.assertIsNone(p_unk["is_perishable"])
        self.assertTrue(p_unk["should_ask_freshness"])

        seller, buyer, _ = await self._seed_market()
        # Perishable tomato listing auto-inferred as 5 days
        t_res = await run_tool(
            seller,
            "create_listing",
            {"crop": "Tomatoes", "quantity": 10, "unit": "bags", "bag_weight_kg": 50, "asking_price": 25000, "min_price": 20000},
        )
        self.assertTrue(t_res["ok"] and t_res["is_perishable"] is True and t_res["shelf_life_days"] == 5)
        tid = t_res["listing_id"]

        # Search exposes is_perishable, shelf_life_days, and days_left
        hits = await run_tool(buyer, "search_listings", {"crop": "tomatoes", "quantity": 5, "unit": "bags", "bag_weight_kg": 50})
        self.assertEqual(len(hits["results"]), 1)
        self.assertTrue(hits["results"][0]["is_perishable"])
        self.assertEqual(hits["results"][0]["shelf_life_days"], 5)
        self.assertIsNotNone(hits["results"][0]["days_left"])

        # Place order & accept -> propose pickup "in 10 days" -> freshness_warning returned
        oid = (
            await run_tool(
                buyer,
                "place_order",
                {"listing_id": tid, "quantity": 5, "unit": "bags", "bag_weight_kg": 50, "offer_price": 22000, "max_price": 24000},
            )
        )["order_id"]
        await asyncio.sleep(0.05)
        f_s = {"phone": seller["phone"], "order_id": oid, "purpose": "farmer_offer"}
        self.assertEqual((await run_tool(f_s, "farmer_price", {"price": 22000}))["action"], "accept")
        await asyncio.sleep(0.05)
        lg = await run_tool(
            f_s,
            "set_order_logistics",
            {"order_id": oid, "pickup_date": "in 10 days", "pickup_time": "9am", "payment_method": "bank_transfer"},
        )
        await asyncio.sleep(0.05)
        self.assertIn("freshness_warning", lg)
        self.assertIn("exceeds", lg["freshness_warning"])

        # Expired listing is hidden from buyer search and flagged on dashboard
        config.store.update_listing(tid, expires_at=_time.time() - 3600)
        exp_hits = await run_tool(buyer, "search_listings", {"crop": "tomatoes", "quantity": 1, "unit": "bags", "bag_weight_kg": 50})
        self.assertEqual(exp_hits["results"], [])
        dash = self.client.get("/api/dashboard").json()
        t_row = next(l for l in dash["listings"] if l["id"] == tid)
        self.assertTrue(t_row["expired"])


if __name__ == "__main__":
    unittest.main()
