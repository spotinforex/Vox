"""PostgreSQL / Supabase store implementing the same interface as vox.store.Store."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "supabase" / "schema.sql"

_ORDER_COLUMNS = {
    "offer",
    "buyer_max",
    "final_price",
    "rounds",
    "status",
    "escalation_reason",
    "escalated_at",
    "history",
    "farmer_attempts",
    "farmer_call_sid",
    "farmer_last_status",
    "farmer_answered",
    "buyer_attempts",
    "buyer_call_sid",
    "buyer_last_status",
    "buyer_answered",
    "buyer_notify_status",
    "buyer_sms_body",
    "t_created_mono",
}


class PostgresStore:
    """Thread-safe Postgres/Supabase persistence compatible with Supavisor pooler (port 6543)."""

    def __init__(self, database_url: str, *, auto_init: bool = True, ssl_root_cert: str | None = None):
        if not database_url:
            raise ValueError("DATABASE_URL is required for PostgresStore")
        self.database_url = database_url
        self.ssl_root_cert = ssl_root_cert
        self._lock = threading.RLock()
        self._conn = self._connect()
        if auto_init:
            self._init_schema()

    def _connect_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "row_factory": dict_row,
            # Required for Supabase Transaction Pooler (PgBouncer port 6543) to avoid prepared statement clashes.
            "prepare_threshold": None,
            "connect_timeout": 10,
        }
        lower = self.database_url.lower()
        if self.ssl_root_cert:
            kwargs["sslrootcert"] = self.ssl_root_cert
            if "sslmode=" not in lower:
                kwargs["sslmode"] = "verify-full"
        elif "sslmode=" not in lower and ("supabase.co" in lower or "supabase.com" in lower):
            kwargs["sslmode"] = "require"
        return kwargs

    def _connect(self) -> psycopg.Connection[Any]:
        return psycopg.connect(self.database_url, **self._connect_kwargs())

    def _ensure_conn(self) -> psycopg.Connection[Any]:
        if self._conn.closed or self._conn.broken:
            self._conn = self._connect()
        return self._conn

    def _run(self, fn):
        """Run a DB callback inside a transaction, reconnecting once if an idle Supabase conn dropped."""
        with self._lock:
            last_err: Exception | None = None
            for attempt in range(2):
                try:
                    conn = self._ensure_conn()
                    with conn.transaction():
                        return fn(conn)
                except (psycopg.OperationalError, psycopg.InterfaceError) as err:
                    last_err = err
                    try:
                        self._conn.close()
                    except Exception:
                        pass
                    if attempt == 0:
                        self._conn = self._connect()
                        continue
                    raise
            assert last_err is not None
            raise last_err

    def _init_schema(self) -> None:
        sql = SCHEMA_PATH.read_text(encoding="utf-8")
        self._run(lambda conn: conn.execute(sql))

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # ---------- Users ----------
    def get_user(self, phone: str) -> dict[str, Any] | None:
        def _op(conn):
            return conn.execute("SELECT * FROM users WHERE phone = %s", (phone,)).fetchone()

        return self._run(_op)

    def upsert_user(self, phone: str, name: str, location: str, role: str) -> dict[str, Any]:
        now = time.time()

        def _op(conn):
            return conn.execute(
                """
                INSERT INTO users (phone, name, location, role, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (phone) DO UPDATE SET
                    name = EXCLUDED.name,
                    location = EXCLUDED.location,
                    role = EXCLUDED.role,
                    updated_at = EXCLUDED.updated_at
                RETURNING *
                """,
                (phone, name.strip(), location.strip(), role, now, now),
            ).fetchone()

        return self._run(_op)  # type: ignore[return-value]

    def count_users(self) -> int:
        def _op(conn):
            row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            return int(row["n"]) if row else 0

        return self._run(_op)

    # ---------- Listings ----------
    def create_listing(
        self,
        phone: str,
        crop: str,
        location: str,
        quantity_tonnes: float,
        asking_price: float,
        min_price: float,
    ) -> dict[str, Any]:
        now = time.time()
        status = "active" if quantity_tonnes > 0 else "sold_out"

        def _op(conn):
            row = conn.execute(
                """
                INSERT INTO listings
                    (phone, crop, location, quantity_tonnes, asking_price, min_price, status, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (phone, crop.strip(), location.strip(), quantity_tonnes, asking_price, min_price, status, now, now),
            ).fetchone()
            lid = int(row["id"])
            return conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                WHERE l.id = %s
                """,
                (lid,),
            ).fetchone()

        return self._run(_op)  # type: ignore[return-value]

    def get_listing(self, listing_id: int) -> dict[str, Any] | None:
        def _op(conn):
            return conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                WHERE l.id = %s
                """,
                (listing_id,),
            ).fetchone()

        return self._run(_op)

    def update_listing(
        self,
        listing_id: int,
        *,
        quantity_tonnes: float | None = None,
        asking_price: float | None = None,
        min_price: float | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()

        def _op(conn):
            current = conn.execute("SELECT * FROM listings WHERE id = %s", (listing_id,)).fetchone()
            if not current:
                return None
            new_qty = current["quantity_tonnes"] if quantity_tonnes is None else quantity_tonnes
            new_ask = current["asking_price"] if asking_price is None else asking_price
            new_min = current["min_price"] if min_price is None else min_price
            new_status = ("sold_out" if new_qty <= 0 else "active") if status is None else status
            conn.execute(
                """
                UPDATE listings
                SET quantity_tonnes = %s, asking_price = %s, min_price = %s, status = %s, updated_at = %s
                WHERE id = %s
                """,
                (new_qty, new_ask, new_min, new_status, now, listing_id),
            )
            return conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                WHERE l.id = %s
                """,
                (listing_id,),
            ).fetchone()

        return self._run(_op)

    def get_listings_by_phone(self, phone: str) -> list[dict[str, Any]]:
        def _op(conn):
            return conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                WHERE l.phone = %s
                ORDER BY l.updated_at DESC, l.id DESC
                """,
                (phone,),
            ).fetchall()

        return self._run(_op)

    def search_listings(
        self, crop: str, quantity_tonnes: float | None = None, limit: int = 3
    ) -> tuple[list[dict[str, Any]], int]:
        needle = f"%{crop.strip().lower()}%"

        def _op(conn):
            return conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                WHERE l.status = 'active' AND l.quantity_tonnes > 0 AND LOWER(l.crop) LIKE %s
                ORDER BY l.asking_price ASC, l.id ASC
                """,
                (needle,),
            ).fetchall()

        all_crop_hits = self._run(_op)
        if quantity_tonnes is not None and quantity_tonnes > 0:
            enough = [r for r in all_crop_hits if r["quantity_tonnes"] >= quantity_tonnes]
            return enough[:limit], len(all_crop_hits)
        return all_crop_hits[:limit], len(all_crop_hits)

    def list_all_listings(self) -> list[dict[str, Any]]:
        def _op(conn):
            return conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                ORDER BY CASE WHEN l.status = 'active' THEN 0 ELSE 1 END, l.updated_at DESC, l.id DESC
                """
            ).fetchall()

        return self._run(_op)

    # ---------- Orders ----------
    @staticmethod
    def _decode_order(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        d = dict(row)
        raw_hist = d.pop("history_json", [])
        if isinstance(raw_hist, str):
            try:
                d["history"] = json.loads(raw_hist or "[]")
            except json.JSONDecodeError:
                d["history"] = []
        elif isinstance(raw_hist, list):
            d["history"] = raw_hist
        else:
            d["history"] = []
        d["farmer_answered"] = bool(d.get("farmer_answered"))
        d["buyer_answered"] = bool(d.get("buyer_answered"))
        return d

    _ORDER_SELECT = """
        SELECT o.*,
               l.crop, l.location AS listing_location, l.phone AS farmer_phone,
               l.asking_price, l.min_price,
               fu.name AS farmer_name,
               bu.name AS buyer_name, bu.location AS buyer_location
        FROM orders o
        JOIN listings l ON l.id = o.listing_id
        LEFT JOIN users fu ON fu.phone = l.phone
        LEFT JOIN users bu ON bu.phone = o.buyer_phone
    """

    def create_order(
        self,
        listing_id: int,
        buyer_phone: str,
        quantity_tonnes: float,
        offer: float,
        buyer_max: float,
    ) -> dict[str, Any]:
        now = time.time()

        def _op(conn):
            row = conn.execute(
                """
                INSERT INTO orders
                    (listing_id, buyer_phone, quantity_tonnes, offer, buyer_max, status, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, 'pending', %s, %s)
                RETURNING id
                """,
                (listing_id, buyer_phone, quantity_tonnes, offer, buyer_max, now, now),
            ).fetchone()
            oid = int(row["id"])
            full = conn.execute(f"{self._ORDER_SELECT} WHERE o.id = %s", (oid,)).fetchone()
            return self._decode_order(full)

        return self._run(_op)  # type: ignore[return-value]

    def get_order(self, order_id: int) -> dict[str, Any] | None:
        def _op(conn):
            row = conn.execute(f"{self._ORDER_SELECT} WHERE o.id = %s", (order_id,)).fetchone()
            return self._decode_order(row)

        return self._run(_op)

    def update_order(self, order_id: int, **fields: Any) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in _ORDER_COLUMNS:
                raise ValueError(f"Invalid order field: {k}")
            if k == "history":
                updates["history_json"] = Jsonb(v)
            elif k in ("farmer_answered", "buyer_answered"):
                updates[k] = bool(v)
            else:
                updates[k] = v
        if not updates:
            return self.get_order(order_id)
        updates["updated_at"] = time.time()
        cols = ", ".join(f"{k} = %s" for k in updates)
        params = list(updates.values()) + [order_id]

        def _op(conn):
            conn.execute(f"UPDATE orders SET {cols} WHERE id = %s", params)
            row = conn.execute(f"{self._ORDER_SELECT} WHERE o.id = %s", (order_id,)).fetchone()
            return self._decode_order(row)

        return self._run(_op)

    def get_orders_by_buyer(self, buyer_phone: str, limit: int = 5) -> list[dict[str, Any]]:
        def _op(conn):
            rows = conn.execute(
                f"{self._ORDER_SELECT} WHERE o.buyer_phone = %s ORDER BY o.updated_at DESC, o.id DESC LIMIT %s",
                (buyer_phone, limit),
            ).fetchall()
            return [self._decode_order(r) for r in rows if r]

        return self._run(_op)  # type: ignore[return-value]

    def list_all_orders(self) -> list[dict[str, Any]]:
        def _op(conn):
            rows = conn.execute(f"{self._ORDER_SELECT} ORDER BY o.updated_at DESC, o.id DESC").fetchall()
            return [self._decode_order(r) for r in rows if r]

        return self._run(_op)  # type: ignore[return-value]
