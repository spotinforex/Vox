"""Unit tests for market price lookup, DB caching with TTL, and Opaindex fallback."""
from __future__ import annotations

import os
import tempfile
import unittest

from vox.services.market_prices import (
    build_cache_key,
    lookup_market_price,
    parse_unit_kg,
)
from vox.store import Store


class MarketPriceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self.store = Store(self._tmp.name)

    def tearDown(self) -> None:
        self.store.close()
        if os.path.exists(self._tmp.name):
            os.remove(self._tmp.name)

    def test_parse_unit_kg(self) -> None:
        self.assertEqual(parse_unit_kg("KG"), 1.0)
        self.assertEqual(parse_unit_kg("50kg bag"), 50.0)
        self.assertEqual(parse_unit_kg("100 KG"), 100.0)
        self.assertEqual(parse_unit_kg("500g"), 0.5)
        self.assertEqual(parse_unit_kg("per tonne"), 1000.0)
        self.assertIsNone(parse_unit_kg("bundle"))

    def test_build_cache_key_normalizes(self) -> None:
        key1, crop1, loc1 = build_cache_key("  Rice  ", "Lagos")
        key2, crop2, loc2 = build_cache_key("rice", "lagos state")
        self.assertEqual(crop1, "rice")
        self.assertEqual(crop2, "rice")
        self.assertEqual(loc1, "lagos")
        self.assertEqual(loc2, "lagos")
        self.assertEqual(key1, key2)

    def test_cache_hit_and_ttl_expiry(self) -> None:
        calls = {"hdx": 0, "opaindex": 0}

        def fake_hdx(crop: str, loc: str | None) -> dict:
            calls["hdx"] += 1
            return {
                "source": "hdx_wfp",
                "price_per_kg": 1800.0 if calls["hdx"] == 1 else 2100.0,
                "raw_price": 1800.0 if calls["hdx"] == 1 else 2100.0,
                "raw_unit": "KG",
                "price_type": "wholesale",
                "currency": "NGN",
                "reference_date": "2026-06-01",
                "market_name": "Lagos",
                "payload": {"matched_commodity": "Rice (local)", "provider_label": "WFP Nigeria market data via HDX"},
            }

        def fake_opaindex(crop: str) -> dict | None:
            calls["opaindex"] += 1
            return None

        t0 = 1_700_000_000.0
        # 1st call: cache miss -> fetches HDX and stores with 24h TTL
        r1 = lookup_market_price(
            "rice",
            "Lagos",
            unit="bags",
            bag_weight_kg=50,
            store=self.store,
            now=t0,
            ttl_hours=24,
            hdx_fetcher=fake_hdx,
            opaindex_fetcher=fake_opaindex,
        )
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["cached"])
        self.assertFalse(r1["stale"])
        self.assertEqual(r1["source"], "hdx_wfp")
        self.assertEqual(r1["standard_price"], 90000)
        self.assertEqual(r1["unit"], "50 kg bag")
        self.assertEqual(calls["hdx"], 1)
        self.assertEqual(calls["opaindex"], 0)

        # 2nd call within TTL (2h later): cache hit -> no API call, converts to 100 kg bag
        r2 = lookup_market_price(
            "rice",
            "Lagos",
            unit="bags",
            bag_weight_kg=100,
            store=self.store,
            now=t0 + 7200,
            ttl_hours=24,
            hdx_fetcher=fake_hdx,
            opaindex_fetcher=fake_opaindex,
        )
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["cached"])
        self.assertFalse(r2["stale"])
        self.assertEqual(r2["standard_price"], 180000)
        self.assertEqual(r2["unit"], "100 kg bag")
        self.assertEqual(calls["hdx"], 1)

        # 3rd call after TTL expired (25h later): refreshes from HDX
        r3 = lookup_market_price(
            "rice",
            "Lagos",
            unit="bags",
            bag_weight_kg=50,
            store=self.store,
            now=t0 + 25 * 3600,
            ttl_hours=24,
            hdx_fetcher=fake_hdx,
            opaindex_fetcher=fake_opaindex,
        )
        self.assertTrue(r3["ok"])
        self.assertFalse(r3["cached"])
        self.assertEqual(r3["standard_price"], 105000)
        self.assertEqual(calls["hdx"], 2)

    def test_opaindex_fallback_when_hdx_fails(self) -> None:
        def failing_hdx(crop: str, loc: str | None) -> dict | None:
            raise TimeoutError("HDX timed out")

        def fake_opaindex(crop: str) -> dict:
            return {
                "source": "opaindex",
                "price_per_kg": 950.0,
                "raw_price": 47500.0,
                "raw_unit": "50kg bag",
                "price_type": "retail",
                "currency": "NGN",
                "reference_date": "2026-06-23",
                "market_name": "Nigeria (national average)",
                "payload": {"matched_commodity": "Garri", "provider_label": "Opaindex Nigeria market data"},
            }

        res = lookup_market_price(
            "garri",
            None,
            unit="bags",
            bag_weight_kg=50,
            store=self.store,
            now=1_700_000_000.0,
            ttl_hours=24,
            hdx_fetcher=failing_hdx,
            opaindex_fetcher=fake_opaindex,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["cached"])
        self.assertEqual(res["source"], "opaindex")
        self.assertEqual(res["standard_price"], 47500)

    def test_stale_cache_used_when_both_apis_fail(self) -> None:
        t0 = 1_700_000_000.0
        self.store.upsert_cached_market_price(
            {
                "cache_key": "maize|kano",
                "crop": "maize",
                "location": "kano",
                "source": "hdx_wfp",
                "price_per_kg": 800.0,
                "raw_price": 800.0,
                "raw_unit": "KG",
                "price_type": "wholesale",
                "currency": "NGN",
                "reference_date": "2026-05-01",
                "market_name": "Kano",
                "payload": {"matched_commodity": "Maize"},
                "fetched_at": t0,
                "expires_at": t0 + 3600,
            }
        )

        def fail_hdx(crop: str, loc: str | None) -> dict | None:
            raise TimeoutError("down")

        def fail_opaindex(crop: str) -> dict | None:
            raise TimeoutError("down")

        res = lookup_market_price(
            "maize",
            "Kano",
            unit="bags",
            bag_weight_kg=100,
            store=self.store,
            now=t0 + 7200,
            ttl_hours=24,
            hdx_fetcher=fail_hdx,
            opaindex_fetcher=fail_opaindex,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["cached"])
        self.assertTrue(res["stale"])
        self.assertEqual(res["standard_price"], 80000)


if __name__ == "__main__":
    unittest.main()
