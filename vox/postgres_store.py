"""PostgreSQL / Supabase store implementing the same interface as vox.store.Store."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "supabase" / "schema.sql"
_log = logging.getLogger("vox.db")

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
    "pickup_date",
    "pickup_time",
    "pickup_location",
    "payment_method",
    "logistics_status",
    "logistics_rounds",
    "logistics_history",
    "t_created_mono",
}


class PostgresStore:
    """Thread-safe Postgres/Supabase persistence compatible with Supavisor pooler (port 6543)."""

    def __init__(
        self,
        database_url: str,
        *,
        auto_init: bool = True,
        ssl_root_cert: str | None = None,
        startup_retries: int | None = None,
        retry_base_s: float | None = None,
    ):
        if not database_url:
            raise ValueError("DATABASE_URL is required for PostgresStore")
        self.database_url = database_url
        self.ssl_root_cert = ssl_root_cert
        self.auto_init = auto_init
        self._lock = threading.RLock()
        self._conn: psycopg.Connection[Any] | None = None
        self._schema_ready = not auto_init

        retries = max(1, startup_retries if startup_retries is not None else int(os.getenv("VOX_STARTUP_RETRIES", "5")))
        base_s = retry_base_s if retry_base_s is not None else float(os.getenv("VOX_STARTUP_RETRY_BASE_S", "1.5"))

        for attempt in range(1, retries + 1):
            t0 = time.perf_counter()
            try:
                conn = self._connect()
                if auto_init:
                    sql = SCHEMA_PATH.read_text(encoding="utf-8")
                    with conn.transaction():
                        conn.execute(sql)
                    self._schema_ready = True
                self._conn = conn
                _log.warning(
                    json.dumps(
                        {
                            "ts": round(time.time(), 3),
                            "event": "db_ready",
                            "attempt": attempt,
                            "ms": round((time.perf_counter() - t0) * 1000),
                        }
                    )
                )
                return
            except Exception as err:
                delay = min(10.0, base_s * (2 ** (attempt - 1)))
                _log.warning(
                    json.dumps(
                        {
                            "ts": round(time.time(), 3),
                            "event": "db_startup_retry" if attempt < retries else "db_startup_deferred",
                            "attempt": attempt,
                            "max_attempts": retries,
                            "delay_s": delay if attempt < retries else 0,
                            "error": repr(err)[:300],
                        }
                    )
                )
                if attempt < retries:
                    time.sleep(delay)
        # Do not crash startup; queries will reconnect and initialize schema lazily once DB is reachable.

    def _resolve_ssl_root_cert(self) -> str | None:
        if not self.ssl_root_cert:
            return None
        normalized = self.ssl_root_cert.strip().replace("\\", "/")
        candidate = Path(normalized)
        if candidate.is_file():
            return candidate.as_posix()
        repo_relative = Path(__file__).resolve().parent.parent / normalized
        if repo_relative.is_file():
            return repo_relative.as_posix()
        _log.warning(
            json.dumps(
                {
                    "ts": round(time.time(), 3),
                    "event": "db_ssl_cert_missing",
                    "configured_path": self.ssl_root_cert,
                }
            )
        )
        return None

    def _connect_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "row_factory": dict_row,
            # Required for Supabase Transaction Pooler (PgBouncer port 6543) to avoid prepared statement clashes.
            "prepare_threshold": None,
            "connect_timeout": 10,
        }
        lower = self.database_url.lower()
        cert_path = self._resolve_ssl_root_cert()
        if cert_path:
            kwargs["sslrootcert"] = cert_path
            if "sslmode=" not in lower:
                kwargs["sslmode"] = "verify-full"
        elif "sslmode=" not in lower and ("supabase.co" in lower or "supabase.com" in lower):
            kwargs["sslmode"] = "require"
        return kwargs

    def _connect(self) -> psycopg.Connection[Any]:
        return psycopg.connect(self.database_url, **self._connect_kwargs())

    def _ensure_conn(self) -> psycopg.Connection[Any]:
        if self._conn is None or self._conn.closed or self._conn.broken:
            self._conn = self._connect()
        if not self._schema_ready:
            sql = SCHEMA_PATH.read_text(encoding="utf-8")
            with self._conn.transaction():
                self._conn.execute(sql)
            self._schema_ready = True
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
                    if self._conn is not None:
                        try:
                            self._conn.close()
                        except Exception:
                            pass
                        self._conn = None
                    if attempt == 0:
                        continue
                    raise
            assert last_err is not None
            raise last_err

    def _init_schema(self) -> None:
        sql = SCHEMA_PATH.read_text(encoding="utf-8")
        self._run(lambda conn: conn.execute(sql))
        self._schema_ready = True

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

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
        *,
        grade: str | None = None,
        delivery_terms: str | None = None,
        is_perishable: bool = False,
        shelf_life_days: int | None = None,
        expires_at: float | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        status = "active" if quantity_tonnes > 0 else "sold_out"

        def _op(conn):
            row = conn.execute(
                """
                INSERT INTO listings
                    (phone, crop, location, quantity_tonnes, reserved_tonnes, asking_price, min_price,
                     grade, delivery_terms, is_perishable, shelf_life_days, expires_at, status, created_at, updated_at)
                VALUES (%s, %s, %s, %s, 0, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    phone,
                    crop.strip(),
                    location.strip(),
                    quantity_tonnes,
                    asking_price,
                    min_price,
                    grade.strip() if grade else None,
                    delivery_terms.strip() if delivery_terms else None,
                    bool(is_perishable),
                    shelf_life_days,
                    expires_at,
                    status,
                    now,
                    now,
                ),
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
        reserved_tonnes: float | None = None,
        asking_price: float | None = None,
        min_price: float | None = None,
        grade: str | None = None,
        delivery_terms: str | None = None,
        is_perishable: bool | None = None,
        shelf_life_days: int | None = None,
        expires_at: float | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()

        def _op(conn):
            current = conn.execute("SELECT * FROM listings WHERE id = %s", (listing_id,)).fetchone()
            if not current:
                return None
            new_qty = current["quantity_tonnes"] if quantity_tonnes is None else quantity_tonnes
            new_res = current.get("reserved_tonnes", 0.0) if reserved_tonnes is None else max(0.0, reserved_tonnes)
            new_ask = current["asking_price"] if asking_price is None else asking_price
            new_min = current["min_price"] if min_price is None else min_price
            new_grade = current.get("grade") if grade is None else grade
            new_dt = current.get("delivery_terms") if delivery_terms is None else delivery_terms
            new_perish = bool(current.get("is_perishable")) if is_perishable is None else bool(is_perishable)
            new_shelf = current.get("shelf_life_days") if shelf_life_days is None else shelf_life_days
            new_exp = current.get("expires_at") if expires_at is None else expires_at
            if status is None:
                new_status = "sold_out" if new_qty <= 0 else current.get("status", "active")
                if new_status == "sold_out" and new_qty > 0:
                    new_status = "active"
            else:
                new_status = status
            conn.execute(
                """
                UPDATE listings
                SET quantity_tonnes = %s, reserved_tonnes = %s, asking_price = %s, min_price = %s,
                    grade = %s, delivery_terms = %s, is_perishable = %s, shelf_life_days = %s, expires_at = %s,
                    status = %s, updated_at = %s
                WHERE id = %s
                """,
                (new_qty, new_res, new_ask, new_min, new_grade, new_dt, new_perish, new_shelf, new_exp, new_status, now, listing_id),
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

    def reserve_listing_qty(self, listing_id: int, qty: float) -> None:
        self._run(
            lambda conn: conn.execute(
                "UPDATE listings SET reserved_tonnes = COALESCE(reserved_tonnes, 0) + %s, updated_at = %s WHERE id = %s",
                (qty, time.time(), listing_id),
            )
        )

    def release_listing_qty(self, listing_id: int, qty: float) -> None:
        self._run(
            lambda conn: conn.execute(
                "UPDATE listings SET reserved_tonnes = GREATEST(0, COALESCE(reserved_tonnes, 0) - %s), updated_at = %s WHERE id = %s",
                (qty, time.time(), listing_id),
            )
        )

    def consume_listing_qty(self, listing_id: int, qty: float) -> None:
        self._run(
            lambda conn: conn.execute(
                """
                UPDATE listings
                SET quantity_tonnes = GREATEST(0, quantity_tonnes - %s),
                    reserved_tonnes = GREATEST(0, COALESCE(reserved_tonnes, 0) - %s),
                    status = CASE WHEN GREATEST(0, quantity_tonnes - %s) <= 0 THEN 'sold_out' ELSE status END,
                    updated_at = %s
                WHERE id = %s
                """,
                (qty, qty, qty, time.time(), listing_id),
            )
        )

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
        now = time.time()

        def _op(conn):
            return conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                WHERE l.status = 'active'
                  AND (l.quantity_tonnes - COALESCE(l.reserved_tonnes, 0)) > 0
                  AND (l.expires_at IS NULL OR l.expires_at > %s)
                  AND LOWER(l.crop) LIKE %s
                ORDER BY l.asking_price ASC, l.id ASC
                """,
                (now, needle),
            ).fetchall()

        all_crop_hits = self._run(_op)
        if quantity_tonnes is not None and quantity_tonnes > 0:
            enough = [
                r
                for r in all_crop_hits
                if (float(r["quantity_tonnes"]) - float(r.get("reserved_tonnes") or 0)) >= quantity_tonnes
            ]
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
        raw_log_hist = d.pop("logistics_history_json", [])
        if isinstance(raw_log_hist, str):
            try:
                d["logistics_history"] = json.loads(raw_log_hist or "[]")
            except json.JSONDecodeError:
                d["logistics_history"] = []
        elif isinstance(raw_log_hist, list):
            d["logistics_history"] = raw_log_hist
        else:
            d["logistics_history"] = []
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
            elif k == "logistics_history":
                updates["logistics_history_json"] = Jsonb(v)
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

    def list_orders_for_phone(self, phone: str, limit: int = 10) -> list[dict[str, Any]]:
        def _op(conn):
            rows = conn.execute(
                f"{self._ORDER_SELECT} WHERE o.buyer_phone = %s OR l.phone = %s ORDER BY o.updated_at DESC, o.id DESC LIMIT %s",
                (phone, phone, limit),
            ).fetchall()
            out = []
            for r in rows:
                d = self._decode_order(r)
                if d:
                    d["my_role"] = "seller" if d.get("farmer_phone") == phone else "buyer"
                    out.append(d)
            return out

        return self._run(_op)  # type: ignore[return-value]

    def get_active_orders_for_phone(self, phone: str, limit: int = 5) -> list[dict[str, Any]]:
        def _op(conn):
            rows = conn.execute(
                f"""
                {self._ORDER_SELECT}
                WHERE (
                    o.status IN ('pending', 'calling', 'calling_farmer', 'awaiting_buyer', 'negotiating')
                    OR o.logistics_status IN ('awaiting_farmer', 'awaiting_buyer')
                    OR (o.status = 'callback_failed' AND l.phone = %s)
                )
                  AND (o.buyer_phone = %s OR l.phone = %s)
                ORDER BY o.updated_at DESC, o.id DESC
                LIMIT %s
                """,
                (phone, phone, phone, limit),
            ).fetchall()
            out = []
            for r in rows:
                d = self._decode_order(r)
                if d:
                    d["my_role"] = "seller" if d.get("farmer_phone") == phone else "buyer"
                    out.append(d)
            return out

        return self._run(_op)  # type: ignore[return-value]

    def list_all_orders(self) -> list[dict[str, Any]]:
        def _op(conn):
            rows = conn.execute(f"{self._ORDER_SELECT} ORDER BY o.updated_at DESC, o.id DESC").fetchall()
            return [self._decode_order(r) for r in rows if r]

        return self._run(_op)  # type: ignore[return-value]

    # ---------- Call Transcripts ----------
    def start_call_log(
        self,
        call_sid: str,
        phone: str | None,
        *,
        order_id: int | None = None,
        purpose: str = "inbound",
        direction: str = "inbound",
    ) -> None:
        if not call_sid:
            return
        self._run(
            lambda conn: conn.execute(
                """
                INSERT INTO call_logs (call_sid, phone, order_id, purpose, direction, started_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (call_sid) DO UPDATE SET
                    phone = COALESCE(EXCLUDED.phone, call_logs.phone),
                    order_id = COALESCE(EXCLUDED.order_id, call_logs.order_id),
                    purpose = EXCLUDED.purpose,
                    direction = EXCLUDED.direction
                """,
                (call_sid, phone, order_id, purpose, direction, time.time()),
            )
        )

    def link_call_to_order(self, call_sid: str | None, order_id: int) -> None:
        if not call_sid:
            return
        self._run(
            lambda conn: conn.execute(
                "UPDATE call_logs SET order_id = %s WHERE call_sid = %s",
                (order_id, call_sid),
            )
        )

    def end_call_log(self, call_sid: str | None, duration_s: float) -> None:
        if not call_sid:
            return
        self._run(
            lambda conn: conn.execute(
                "UPDATE call_logs SET ended_at = %s, duration_s = %s WHERE call_sid = %s",
                (time.time(), duration_s, call_sid),
            )
        )

    def append_call_message(self, call_sid: str | None, role: str, content: str, turn: int = 0) -> None:
        if not call_sid or not content:
            return
        self._run(
            lambda conn: conn.execute(
                """
                INSERT INTO call_messages (call_sid, turn, role, content, created_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (call_sid, turn, role, str(content), time.time()),
            )
        )

    def get_call_log(self, call_sid: str) -> dict[str, Any] | None:
        def _op(conn):
            return conn.execute(
                """
                SELECT c.*, u.name AS caller_name, u.role AS caller_role,
                       (SELECT COUNT(*) FROM call_messages m WHERE m.call_sid = c.call_sid) AS message_count
                FROM call_logs c
                LEFT JOIN users u ON u.phone = c.phone
                WHERE c.call_sid = %s
                """,
                (call_sid,),
            ).fetchone()

        return self._run(_op)

    def get_call_messages(self, call_sid: str) -> list[dict[str, Any]]:
        def _op(conn):
            return conn.execute(
                "SELECT id, call_sid, turn, role, content, created_at FROM call_messages WHERE call_sid = %s ORDER BY id ASC",
                (call_sid,),
            ).fetchall()

        return self._run(_op)

    def get_recent_call_rounds(
        self,
        phone: str,
        *,
        order_id: int | None = None,
        exclude_call_sid: str | None = None,
        max_rounds: int = 3,
    ) -> list[dict[str, Any]]:
        """Return caller/agent messages from the last `max_rounds` turns of the latest prior call."""
        if not phone or max_rounds <= 0:
            return []

        def _op(conn):
            clauses = ["phone = %s"]
            params: list[Any] = [phone]
            if order_id is not None:
                clauses.append("order_id = %s")
                params.append(order_id)
            if exclude_call_sid:
                clauses.append("call_sid != %s")
                params.append(exclude_call_sid)
            where_sql = " AND ".join(clauses)
            prev = conn.execute(
                f"SELECT call_sid FROM call_logs WHERE {where_sql} ORDER BY started_at DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            if not prev:
                return []
            return conn.execute(
                """
                SELECT turn, role, content, created_at
                FROM call_messages
                WHERE call_sid = %s AND role IN ('caller', 'agent')
                ORDER BY id ASC
                """,
                (prev["call_sid"],),
            ).fetchall()

        rows = self._run(_op)
        msgs = [dict(r) for r in rows if (r.get("content") or "").strip()]
        if not msgs:
            return []
        turns_in_order: list[int] = []
        seen: set[int] = set()
        for m in msgs:
            t = int(m.get("turn") or 0)
            if t not in seen:
                seen.add(t)
                turns_in_order.append(t)
        keep_turns = set(turns_in_order[-max_rounds:])
        return [m for m in msgs if int(m.get("turn") or 0) in keep_turns]

    def list_call_logs(self, limit: int = 40, order_id: int | None = None) -> list[dict[str, Any]]:
        def _op(conn):
            if order_id is not None:
                return conn.execute(
                    """
                    SELECT c.*, u.name AS caller_name, u.role AS caller_role,
                           (SELECT COUNT(*) FROM call_messages m WHERE m.call_sid = c.call_sid) AS message_count
                    FROM call_logs c
                    LEFT JOIN users u ON u.phone = c.phone
                    WHERE c.order_id = %s
                    ORDER BY c.started_at DESC
                    LIMIT %s
                    """,
                    (order_id, limit),
                ).fetchall()
            return conn.execute(
                """
                SELECT c.*, u.name AS caller_name, u.role AS caller_role,
                       (SELECT COUNT(*) FROM call_messages m WHERE m.call_sid = c.call_sid) AS message_count
                FROM call_logs c
                LEFT JOIN users u ON u.phone = c.phone
                ORDER BY c.started_at DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()

        return self._run(_op)

    # ---------- Market price cache ----------
    @staticmethod
    def _decode_price_cache(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        raw_payload = d.pop("payload_json", None)
        if isinstance(raw_payload, str):
            try:
                d["payload"] = json.loads(raw_payload)
            except json.JSONDecodeError:
                d["payload"] = {}
        elif isinstance(raw_payload, dict):
            d["payload"] = raw_payload
        else:
            d["payload"] = {}
        return d

    def get_cached_market_price(
        self,
        cache_key: str,
        *,
        now: float | None = None,
        allow_expired: bool = False,
    ) -> dict[str, Any] | None:
        ts = time.time() if now is None else now

        def _op(conn):
            if allow_expired:
                row = conn.execute(
                    "SELECT * FROM market_prices_cache WHERE cache_key = %s",
                    (cache_key,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM market_prices_cache WHERE cache_key = %s AND expires_at > %s",
                    (cache_key, ts),
                ).fetchone()
            return self._decode_price_cache(row)

        return self._run(_op)

    def upsert_cached_market_price(self, entry: dict[str, Any]) -> dict[str, Any]:
        payload = entry.get("payload") or {}

        def _op(conn):
            row = conn.execute(
                """
                INSERT INTO market_prices_cache (
                    cache_key, crop, location, source, price_per_kg,
                    raw_price, raw_unit, price_type, currency,
                    reference_date, market_name, payload_json, fetched_at, expires_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(cache_key) DO UPDATE SET
                    crop = EXCLUDED.crop,
                    location = EXCLUDED.location,
                    source = EXCLUDED.source,
                    price_per_kg = EXCLUDED.price_per_kg,
                    raw_price = EXCLUDED.raw_price,
                    raw_unit = EXCLUDED.raw_unit,
                    price_type = EXCLUDED.price_type,
                    currency = EXCLUDED.currency,
                    reference_date = EXCLUDED.reference_date,
                    market_name = EXCLUDED.market_name,
                    payload_json = EXCLUDED.payload_json,
                    fetched_at = EXCLUDED.fetched_at,
                    expires_at = EXCLUDED.expires_at
                RETURNING *
                """,
                (
                    entry["cache_key"],
                    entry["crop"],
                    entry["location"],
                    entry["source"],
                    entry.get("price_per_kg"),
                    float(entry["raw_price"]),
                    entry["raw_unit"],
                    entry.get("price_type"),
                    entry.get("currency") or "NGN",
                    entry.get("reference_date"),
                    entry.get("market_name"),
                    Jsonb(payload),
                    float(entry["fetched_at"]),
                    float(entry["expires_at"]),
                ),
            ).fetchone()
            return self._decode_price_cache(row)

        return self._run(_op)
