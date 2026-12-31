"""Unit tests for dropped-call last-3-rounds context recovery."""
from __future__ import annotations

import os
import tempfile
import unittest

from vox import config
from vox.domain.prompts import call_context
from vox.store import Store


class DropRecapTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self._orig_store = config.store
        self.store = Store(self._tmp.name)
        config.store = self.store
        self.store.upsert_user("+2348000000100", "Emeka", "Lagos", "seller")

    def tearDown(self) -> None:
        config.store = self._orig_store
        self.store.close()
        if os.path.exists(self._tmp.name):
            os.remove(self._tmp.name)

    def test_last_three_rounds_returned_excluding_tools_and_current_call(self) -> None:
        phone = "+2348000000100"
        self.store.start_call_log("CA_OLD", phone, order_id=None, purpose="inbound", direction="inbound")
        # Greeting (turn 0) + 4 full rounds (turns 1..4)
        self.store.append_call_message("CA_OLD", "agent", "Welcome back Emeka!", turn=0)
        for t in range(1, 5):
            self.store.append_call_message("CA_OLD", "caller", f"Caller msg round {t}", turn=t)
            self.store.append_call_message("CA_OLD", "tool", f"internal tool payload {t}", turn=t)
            self.store.append_call_message("CA_OLD", "agent", f"Agent msg round {t}", turn=t)
        self.store.end_call_log("CA_OLD", 42.0)

        # New callback call log already started with its own greeting
        self.store.start_call_log("CA_NEW", phone, order_id=None, purpose="inbound", direction="outbound")
        self.store.append_call_message("CA_NEW", "agent", "Calling you right back!", turn=0)

        recent = self.store.get_recent_call_rounds(
            phone,
            order_id=None,
            exclude_call_sid="CA_NEW",
            max_rounds=3,
        )
        self.assertEqual([m["turn"] for m in recent], [2, 2, 3, 3, 4, 4])
        self.assertTrue(all(m["role"] in ("caller", "agent") for m in recent))

        ctx_retry = call_context(
            {"phone": phone, "order_id": None, "purpose": "inbound", "dropped_retry": True, "call_sid": "CA_NEW"}
        )
        self.assertIn("RECENT DROPPED CALL HISTORY", ctx_retry)
        self.assertNotIn("Caller msg round 1", ctx_retry)
        self.assertIn("Round 2 - Caller: Caller msg round 2", ctx_retry)
        self.assertIn("Round 4 - Agent: Agent msg round 4", ctx_retry)
        self.assertNotIn("internal tool payload", ctx_retry)

        ctx_normal = call_context(
            {"phone": phone, "order_id": None, "purpose": "inbound", "dropped_retry": False, "call_sid": "CA_NEW"}
        )
        self.assertNotIn("RECENT DROPPED CALL HISTORY", ctx_normal)

    def test_outbound_order_drop_matches_order_id(self) -> None:
        phone = "+2348000000100"
        listing = self.store.create_listing(phone, "cassava", "Lagos", 2.0, 80000, 70000)
        order = self.store.create_order(listing["id"], "+2348000000200", 1.0, 75000, 79000)

        self.store.start_call_log("CA_ORD_1", phone, order_id=order["id"], purpose="farmer_offer", direction="outbound")
        self.store.append_call_message("CA_ORD_1", "caller", "Can the buyer do 78,000 naira?", turn=1)
        self.store.append_call_message("CA_ORD_1", "agent", "Let me confirm 78,000 naira per bag.", turn=1)

        ctx = call_context(
            {
                "phone": phone,
                "order_id": order["id"],
                "purpose": "farmer_offer",
                "dropped_retry": True,
                "call_sid": "CA_ORD_2",
            }
        )
        self.assertIn("RECENT DROPPED CALL HISTORY", ctx)
        self.assertIn("Can the buyer do 78,000 naira?", ctx)
        self.assertIn("Let me confirm 78,000 naira per bag.", ctx)


if __name__ == "__main__":
    unittest.main()
