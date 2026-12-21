"""One-time, idempotent migration from local SQLite (vox.db) to Postgres / Supabase.

Usage:
  DATABASE_URL="postgresql://..." uv run python scripts/migrate_sqlite_to_postgres.py [vox.db]
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from psycopg.types.json import Jsonb  # noqa: E402
from vox.postgres_store import PostgresStore  # noqa: E402


def main() -> None:
    load_dotenv(override=True)
    sqlite_path = sys.argv[1] if len(sys.argv) > 1 else os.getenv("VOX_DB_PATH", "vox.db")
    db_url = os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL")
    if not db_url:
        raise SystemExit("Missing DATABASE_URL (or SUPABASE_DB_URL) environment variable.")
    if not Path(sqlite_path).exists():
        raise SystemExit(f"SQLite file not found: {sqlite_path}")

    src = sqlite3.connect(sqlite_path)
    src.row_factory = sqlite3.Row
    dst = PostgresStore(db_url, auto_init=True)

    try:
        users = [dict(r) for r in src.execute("SELECT * FROM users").fetchall()]
        listings = [dict(r) for r in src.execute("SELECT * FROM listings ORDER BY id").fetchall()]
        orders = [dict(r) for r in src.execute("SELECT * FROM orders ORDER BY id").fetchall()]

        def _migrate(conn):
            for u in users:
                conn.execute(
                    """
                    INSERT INTO users (phone, name, location, role, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (phone) DO UPDATE SET
                        name = EXCLUDED.name,
                        location = EXCLUDED.location,
                        role = EXCLUDED.role,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (u["phone"], u["name"], u["location"], u["role"], u["created_at"], u["updated_at"]),
                )

            for l in listings:
                conn.execute(
                    """
                    INSERT INTO listings
                        (id, phone, crop, location, quantity_tonnes, asking_price, min_price, status, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (
                        l["id"],
                        l["phone"],
                        l["crop"],
                        l["location"],
                        l["quantity_tonnes"],
                        l["asking_price"],
                        l["min_price"],
                        l["status"],
                        l["created_at"],
                        l["updated_at"],
                    ),
                )

            for o in orders:
                try:
                    hist = json.loads(o.get("history_json") or "[]")
                except json.JSONDecodeError:
                    hist = []
                conn.execute(
                    """
                    INSERT INTO orders (
                        id, listing_id, buyer_phone, quantity_tonnes, offer, buyer_max, final_price,
                        rounds, status, escalation_reason, escalated_at, history_json,
                        farmer_attempts, farmer_call_sid, farmer_last_status, farmer_answered,
                        buyer_attempts, buyer_call_sid, buyer_last_status, buyer_answered,
                        buyer_notify_status, buyer_sms_body, t_created_mono, created_at, updated_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (
                        o["id"],
                        o["listing_id"],
                        o["buyer_phone"],
                        o["quantity_tonnes"],
                        o["offer"],
                        o["buyer_max"],
                        o["final_price"],
                        o["rounds"],
                        o["status"],
                        o["escalation_reason"],
                        o["escalated_at"],
                        Jsonb(hist),
                        o["farmer_attempts"],
                        o["farmer_call_sid"],
                        o["farmer_last_status"],
                        bool(o["farmer_answered"]),
                        o["buyer_attempts"],
                        o["buyer_call_sid"],
                        o["buyer_last_status"],
                        bool(o["buyer_answered"]),
                        o["buyer_notify_status"],
                        o["buyer_sms_body"],
                        o["t_created_mono"],
                        o["created_at"],
                        o["updated_at"],
                    ),
                )

            # Advance sequences past imported IDs so new inserts never collide.
            conn.execute(
                "SELECT setval(pg_get_serial_sequence('listings', 'id'), COALESCE((SELECT MAX(id) FROM listings), 1), (SELECT COUNT(*) > 0 FROM listings))"
            )
            conn.execute(
                "SELECT setval(pg_get_serial_sequence('orders', 'id'), COALESCE((SELECT MAX(id) FROM orders), 1), (SELECT COUNT(*) > 0 FROM orders))"
            )

        dst._run(_migrate)
        print(f"Migrated {len(users)} users, {len(listings)} listings, {len(orders)} orders to Postgres.")
    finally:
        src.close()
        dst.close()


if __name__ == "__main__":
    main()
