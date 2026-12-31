"""Lightweight SQLite store for Vox users, listings, and orders (stdlib only)."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any


class Store:
    def __init__(self, path: str | None = None):
        self.path = path or os.getenv("VOX_DB_PATH", "vox.db")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    phone TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    location TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('seller', 'buyer', 'both')),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS listings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    phone TEXT NOT NULL,
                    crop TEXT NOT NULL,
                    location TEXT NOT NULL,
                    quantity_tonnes REAL NOT NULL,
                    reserved_tonnes REAL NOT NULL DEFAULT 0,
                    asking_price REAL NOT NULL,
                    min_price REAL NOT NULL,
                    grade TEXT,
                    delivery_terms TEXT,
                    is_perishable INTEGER NOT NULL DEFAULT 0,
                    shelf_life_days INTEGER,
                    expires_at REAL,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (phone) REFERENCES users(phone)
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    listing_id INTEGER NOT NULL,
                    buyer_phone TEXT NOT NULL,
                    quantity_tonnes REAL NOT NULL,
                    offer REAL NOT NULL,
                    buyer_max REAL NOT NULL,
                    final_price REAL,
                    rounds INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    escalation_reason TEXT,
                    escalated_at REAL,
                    history_json TEXT NOT NULL DEFAULT '[]',
                    farmer_attempts INTEGER NOT NULL DEFAULT 0,
                    farmer_call_sid TEXT,
                    farmer_last_status TEXT,
                    farmer_answered INTEGER NOT NULL DEFAULT 0,
                    buyer_attempts INTEGER NOT NULL DEFAULT 0,
                    buyer_call_sid TEXT,
                    buyer_last_status TEXT,
                    buyer_answered INTEGER NOT NULL DEFAULT 0,
                    buyer_notify_status TEXT NOT NULL DEFAULT 'none',
                    buyer_sms_body TEXT,
                    pickup_date TEXT,
                    pickup_time TEXT,
                    pickup_location TEXT,
                    payment_method TEXT,
                    logistics_status TEXT NOT NULL DEFAULT 'none',
                    logistics_rounds INTEGER NOT NULL DEFAULT 0,
                    logistics_history_json TEXT NOT NULL DEFAULT '[]',
                    t_created_mono REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (listing_id) REFERENCES listings(id)
                );

                CREATE TABLE IF NOT EXISTS call_logs (
                    call_sid TEXT PRIMARY KEY,
                    phone TEXT,
                    order_id INTEGER,
                    purpose TEXT NOT NULL DEFAULT 'inbound',
                    direction TEXT NOT NULL DEFAULT 'inbound',
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    duration_s REAL
                );

                CREATE TABLE IF NOT EXISTS call_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    call_sid TEXT NOT NULL,
                    turn INTEGER NOT NULL DEFAULT 0,
                    role TEXT NOT NULL CHECK (role IN ('caller', 'agent', 'tool')),
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (call_sid) REFERENCES call_logs(call_sid) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS market_prices_cache (
                    cache_key TEXT PRIMARY KEY,
                    crop TEXT NOT NULL,
                    location TEXT NOT NULL,
                    source TEXT NOT NULL,
                    price_per_kg REAL,
                    raw_price REAL NOT NULL,
                    raw_unit TEXT NOT NULL,
                    price_type TEXT,
                    currency TEXT NOT NULL DEFAULT 'NGN',
                    reference_date TEXT,
                    market_name TEXT,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    fetched_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_market_prices_crop_loc ON market_prices_cache (crop, location);
                CREATE INDEX IF NOT EXISTS idx_market_prices_expires_at ON market_prices_cache (expires_at);
                """
            )
            # Safe additive migration for existing SQLite databases
            existing_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(orders)").fetchall()}
            migrations = {
                "pickup_date": "TEXT",
                "pickup_time": "TEXT",
                "pickup_location": "TEXT",
                "payment_method": "TEXT",
                "logistics_status": "TEXT NOT NULL DEFAULT 'none'",
                "logistics_rounds": "INTEGER NOT NULL DEFAULT 0",
                "logistics_history_json": "TEXT NOT NULL DEFAULT '[]'",
            }
            for col, ddl in migrations.items():
                if col not in existing_cols:
                    self._conn.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
            listing_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(listings)").fetchall()}
            for col, ddl in {
                "reserved_tonnes": "REAL NOT NULL DEFAULT 0",
                "grade": "TEXT",
                "delivery_terms": "TEXT",
                "is_perishable": "INTEGER NOT NULL DEFAULT 0",
                "shelf_life_days": "INTEGER",
                "expires_at": "REAL",
            }.items():
                if col not in listing_cols:
                    self._conn.execute(f"ALTER TABLE listings ADD COLUMN {col} {ddl}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Users ----------
    def get_user(self, phone: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE phone = ?", (phone,)).fetchone()
            return dict(row) if row else None

    def upsert_user(self, phone: str, name: str, location: str, role: str) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO users (phone, name, location, role, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    name = excluded.name,
                    location = excluded.location,
                    role = excluded.role,
                    updated_at = excluded.updated_at
                """,
                (phone, name.strip(), location.strip(), role, now, now),
            )
        return self.get_user(phone)  # type: ignore[return-value]

    def count_users(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            return int(row["n"]) if row else 0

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
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO listings
                    (phone, crop, location, quantity_tonnes, reserved_tonnes, asking_price, min_price,
                     grade, delivery_terms, is_perishable, shelf_life_days, expires_at, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    1 if is_perishable else 0,
                    shelf_life_days,
                    expires_at,
                    status,
                    now,
                    now,
                ),
            )
            lid = int(cur.lastrowid)
        return self.get_listing(lid)  # type: ignore[return-value]

    def get_listing(self, listing_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                WHERE l.id = ?
                """,
                (listing_id,),
            ).fetchone()
            return dict(row) if row else None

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
        current = self.get_listing(listing_id)
        if not current:
            return None
        new_qty = current["quantity_tonnes"] if quantity_tonnes is None else quantity_tonnes
        new_res = current.get("reserved_tonnes", 0.0) if reserved_tonnes is None else max(0.0, reserved_tonnes)
        new_ask = current["asking_price"] if asking_price is None else asking_price
        new_min = current["min_price"] if min_price is None else min_price
        new_grade = current.get("grade") if grade is None else grade
        new_dt = current.get("delivery_terms") if delivery_terms is None else delivery_terms
        new_perish = current.get("is_perishable", 0) if is_perishable is None else (1 if is_perishable else 0)
        new_shelf = current.get("shelf_life_days") if shelf_life_days is None else shelf_life_days
        new_exp = current.get("expires_at") if expires_at is None else expires_at
        if status is None:
            new_status = "sold_out" if new_qty <= 0 else current.get("status", "active")
            if new_status == "sold_out" and new_qty > 0:
                new_status = "active"
        else:
            new_status = status
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE listings
                SET quantity_tonnes = ?, reserved_tonnes = ?, asking_price = ?, min_price = ?,
                    grade = ?, delivery_terms = ?, is_perishable = ?, shelf_life_days = ?, expires_at = ?,
                    status = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_qty, new_res, new_ask, new_min, new_grade, new_dt, new_perish, new_shelf, new_exp, new_status, now, listing_id),
            )
        return self.get_listing(listing_id)

    def reserve_listing_qty(self, listing_id: int, qty: float) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE listings SET reserved_tonnes = COALESCE(reserved_tonnes, 0) + ?, updated_at = ? WHERE id = ?",
                (qty, time.time(), listing_id),
            )

    def release_listing_qty(self, listing_id: int, qty: float) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE listings SET reserved_tonnes = MAX(0, COALESCE(reserved_tonnes, 0) - ?), updated_at = ? WHERE id = ?",
                (qty, time.time(), listing_id),
            )

    def consume_listing_qty(self, listing_id: int, qty: float) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE listings
                SET quantity_tonnes = MAX(0, quantity_tonnes - ?),
                    reserved_tonnes = MAX(0, COALESCE(reserved_tonnes, 0) - ?),
                    status = CASE WHEN MAX(0, quantity_tonnes - ?) <= 0 THEN 'sold_out' ELSE status END,
                    updated_at = ?
                WHERE id = ?
                """,
                (qty, qty, qty, time.time(), listing_id),
            )

    def get_listings_by_phone(self, phone: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                WHERE l.phone = ?
                ORDER BY l.updated_at DESC, l.id DESC
                """,
                (phone,),
            ).fetchall()
            return [dict(r) for r in rows]

    def search_listings(
        self, crop: str, quantity_tonnes: float | None = None, limit: int = 3
    ) -> tuple[list[dict[str, Any]], int]:
        needle = f"%{crop.strip().lower()}%"
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                WHERE l.status = 'active'
                  AND (l.quantity_tonnes - COALESCE(l.reserved_tonnes, 0)) > 0
                  AND (l.expires_at IS NULL OR l.expires_at > ?)
                  AND LOWER(l.crop) LIKE ?
                ORDER BY l.asking_price ASC, l.id ASC
                """,
                (now, needle),
            ).fetchall()
        all_crop_hits = [dict(r) for r in rows]
        if quantity_tonnes is not None and quantity_tonnes > 0:
            enough = [
                r
                for r in all_crop_hits
                if (float(r["quantity_tonnes"]) - float(r.get("reserved_tonnes") or 0)) >= quantity_tonnes
            ]
            return enough[:limit], len(all_crop_hits)
        return all_crop_hits[:limit], len(all_crop_hits)

    def list_all_listings(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT l.*, u.name AS farmer_name
                FROM listings l
                LEFT JOIN users u ON u.phone = l.phone
                ORDER BY CASE WHEN l.status = 'active' THEN 0 ELSE 1 END, l.updated_at DESC, l.id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Orders ----------
    @staticmethod
    def _decode_order(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if not row:
            return None
        d = dict(row)
        try:
            d["history"] = json.loads(d.pop("history_json", "[]") or "[]")
        except json.JSONDecodeError:
            d["history"] = []
        try:
            d["logistics_history"] = json.loads(d.pop("logistics_history_json", "[]") or "[]")
        except json.JSONDecodeError:
            d["logistics_history"] = []
        d["farmer_answered"] = bool(d.get("farmer_answered"))
        d["buyer_answered"] = bool(d.get("buyer_answered"))
        return d

    def create_order(
        self,
        listing_id: int,
        buyer_phone: str,
        quantity_tonnes: float,
        offer: float,
        buyer_max: float,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO orders
                    (listing_id, buyer_phone, quantity_tonnes, offer, buyer_max, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (listing_id, buyer_phone, quantity_tonnes, offer, buyer_max, now, now),
            )
            oid = int(cur.lastrowid)
        return self.get_order(oid)  # type: ignore[return-value]

    def get_order(self, order_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT o.*,
                       l.crop, l.location AS listing_location, l.phone AS farmer_phone,
                       l.asking_price, l.min_price,
                       fu.name AS farmer_name,
                       bu.name AS buyer_name, bu.location AS buyer_location
                FROM orders o
                JOIN listings l ON l.id = o.listing_id
                LEFT JOIN users fu ON fu.phone = l.phone
                LEFT JOIN users bu ON bu.phone = o.buyer_phone
                WHERE o.id = ?
                """,
                (order_id,),
            ).fetchone()
            return self._decode_order(row)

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

    def update_order(self, order_id: int, **fields: Any) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in self._ORDER_COLUMNS:
                raise ValueError(f"Invalid order field: {k}")
            if k == "history":
                updates["history_json"] = json.dumps(v)
            elif k == "logistics_history":
                updates["logistics_history_json"] = json.dumps(v)
            elif k in ("farmer_answered", "buyer_answered"):
                updates[k] = 1 if v else 0
            else:
                updates[k] = v
        if not updates:
            return self.get_order(order_id)
        updates["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [order_id]
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE orders SET {cols} WHERE id = ?", params)
        return self.get_order(order_id)

    def get_orders_by_buyer(self, buyer_phone: str, limit: int = 5) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT o.*,
                       l.crop, l.location AS listing_location, l.phone AS farmer_phone,
                       l.asking_price, l.min_price,
                       fu.name AS farmer_name,
                       bu.name AS buyer_name, bu.location AS buyer_location
                FROM orders o
                JOIN listings l ON l.id = o.listing_id
                LEFT JOIN users fu ON fu.phone = l.phone
                LEFT JOIN users bu ON bu.phone = o.buyer_phone
                WHERE o.buyer_phone = ?
                ORDER BY o.updated_at DESC, o.id DESC
                LIMIT ?
                """,
                (buyer_phone, limit),
            ).fetchall()
            return [self._decode_order(r) for r in rows if r]  # type: ignore[misc]

    def list_orders_for_phone(self, phone: str, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT o.*,
                       l.crop, l.location AS listing_location, l.phone AS farmer_phone,
                       l.asking_price, l.min_price,
                       fu.name AS farmer_name,
                       bu.name AS buyer_name, bu.location AS buyer_location
                FROM orders o
                JOIN listings l ON l.id = o.listing_id
                LEFT JOIN users fu ON fu.phone = l.phone
                LEFT JOIN users bu ON bu.phone = o.buyer_phone
                WHERE o.buyer_phone = ? OR l.phone = ?
                ORDER BY o.updated_at DESC, o.id DESC
                LIMIT ?
                """,
                (phone, phone, limit),
            ).fetchall()
            out = []
            for r in rows:
                d = self._decode_order(r)
                if d:
                    d["my_role"] = "seller" if d.get("farmer_phone") == phone else "buyer"
                    out.append(d)
            return out

    def get_active_orders_for_phone(self, phone: str, limit: int = 5) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT o.*,
                       l.crop, l.location AS listing_location, l.phone AS farmer_phone,
                       l.asking_price, l.min_price,
                       fu.name AS farmer_name,
                       bu.name AS buyer_name, bu.location AS buyer_location
                FROM orders o
                JOIN listings l ON l.id = o.listing_id
                LEFT JOIN users fu ON fu.phone = l.phone
                LEFT JOIN users bu ON bu.phone = o.buyer_phone
                WHERE (
                    o.status IN ('pending', 'calling', 'calling_farmer', 'awaiting_buyer', 'negotiating')
                    OR o.logistics_status IN ('awaiting_farmer', 'awaiting_buyer')
                    OR (o.status = 'callback_failed' AND l.phone = ?)
                )
                  AND (o.buyer_phone = ? OR l.phone = ?)
                ORDER BY o.updated_at DESC, o.id DESC
                LIMIT ?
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

    def list_all_orders(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT o.*,
                       l.crop, l.location AS listing_location, l.phone AS farmer_phone,
                       l.asking_price, l.min_price,
                       fu.name AS farmer_name,
                       bu.name AS buyer_name, bu.location AS buyer_location
                FROM orders o
                JOIN listings l ON l.id = o.listing_id
                LEFT JOIN users fu ON fu.phone = l.phone
                LEFT JOIN users bu ON bu.phone = o.buyer_phone
                ORDER BY o.updated_at DESC, o.id DESC
                """
            ).fetchall()
            return [self._decode_order(r) for r in rows if r]  # type: ignore[misc]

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
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO call_logs (call_sid, phone, order_id, purpose, direction, started_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(call_sid) DO UPDATE SET
                    phone = COALESCE(excluded.phone, call_logs.phone),
                    order_id = COALESCE(excluded.order_id, call_logs.order_id),
                    purpose = excluded.purpose,
                    direction = excluded.direction
                """,
                (call_sid, phone, order_id, purpose, direction, time.time()),
            )

    def link_call_to_order(self, call_sid: str | None, order_id: int) -> None:
        if not call_sid:
            return
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE call_logs SET order_id = ? WHERE call_sid = ?",
                (order_id, call_sid),
            )

    def end_call_log(self, call_sid: str | None, duration_s: float) -> None:
        if not call_sid:
            return
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE call_logs SET ended_at = ?, duration_s = ? WHERE call_sid = ?",
                (time.time(), duration_s, call_sid),
            )

    def append_call_message(self, call_sid: str | None, role: str, content: str, turn: int = 0) -> None:
        if not call_sid or not content:
            return
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO call_messages (call_sid, turn, role, content, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (call_sid, turn, role, str(content), time.time()),
            )

    def get_call_log(self, call_sid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT c.*, u.name AS caller_name, u.role AS caller_role,
                       (SELECT COUNT(*) FROM call_messages m WHERE m.call_sid = c.call_sid) AS message_count
                FROM call_logs c
                LEFT JOIN users u ON u.phone = c.phone
                WHERE c.call_sid = ?
                """,
                (call_sid,),
            ).fetchone()
            return dict(row) if row else None

    def get_call_messages(self, call_sid: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, call_sid, turn, role, content, created_at FROM call_messages WHERE call_sid = ? ORDER BY id ASC",
                (call_sid,),
            ).fetchall()
            return [dict(r) for r in rows]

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
        with self._lock:
            clauses = ["phone = ?"]
            params: list[Any] = [phone]
            if order_id is not None:
                clauses.append("order_id = ?")
                params.append(order_id)
            if exclude_call_sid:
                clauses.append("call_sid != ?")
                params.append(exclude_call_sid)
            where_sql = " AND ".join(clauses)
            prev = self._conn.execute(
                f"SELECT call_sid FROM call_logs WHERE {where_sql} ORDER BY started_at DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            if not prev:
                return []
            rows = self._conn.execute(
                """
                SELECT turn, role, content, created_at
                FROM call_messages
                WHERE call_sid = ? AND role IN ('caller', 'agent')
                ORDER BY id ASC
                """,
                (prev["call_sid"],),
            ).fetchall()
        msgs = [dict(r) for r in rows if (r["content"] or "").strip()]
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
        with self._lock:
            if order_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT c.*, u.name AS caller_name, u.role AS caller_role,
                           (SELECT COUNT(*) FROM call_messages m WHERE m.call_sid = c.call_sid) AS message_count
                    FROM call_logs c
                    LEFT JOIN users u ON u.phone = c.phone
                    WHERE c.order_id = ?
                    ORDER BY c.started_at DESC
                    LIMIT ?
                    """,
                    (order_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT c.*, u.name AS caller_name, u.role AS caller_role,
                           (SELECT COUNT(*) FROM call_messages m WHERE m.call_sid = c.call_sid) AS message_count
                    FROM call_logs c
                    LEFT JOIN users u ON u.phone = c.phone
                    ORDER BY c.started_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Market price cache ----------
    @staticmethod
    def _decode_price_cache(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        raw_payload = d.pop("payload_json", "{}")
        try:
            d["payload"] = json.loads(raw_payload) if raw_payload else {}
        except (TypeError, json.JSONDecodeError):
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
        with self._lock:
            if allow_expired:
                row = self._conn.execute(
                    "SELECT * FROM market_prices_cache WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM market_prices_cache WHERE cache_key = ? AND expires_at > ?",
                    (cache_key, ts),
                ).fetchone()
            return self._decode_price_cache(row)

    def upsert_cached_market_price(self, entry: dict[str, Any]) -> dict[str, Any]:
        payload_json = json.dumps(entry.get("payload") or {})
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO market_prices_cache (
                    cache_key, crop, location, source, price_per_kg,
                    raw_price, raw_unit, price_type, currency,
                    reference_date, market_name, payload_json, fetched_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    crop = excluded.crop,
                    location = excluded.location,
                    source = excluded.source,
                    price_per_kg = excluded.price_per_kg,
                    raw_price = excluded.raw_price,
                    raw_unit = excluded.raw_unit,
                    price_type = excluded.price_type,
                    currency = excluded.currency,
                    reference_date = excluded.reference_date,
                    market_name = excluded.market_name,
                    payload_json = excluded.payload_json,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at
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
                    payload_json,
                    float(entry["fetched_at"]),
                    float(entry["expires_at"]),
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM market_prices_cache WHERE cache_key = ?",
                (entry["cache_key"],),
            ).fetchone()
            return self._decode_price_cache(row)  # type: ignore[return-value]


def create_store(
    database_url: str | None = None,
    db_path: str | None = None,
    backend: str = "auto",
    ssl_root_cert: str | None = None,
):
    """Create PostgresStore when DATABASE_URL is configured; otherwise fall back to local SQLite."""
    mode = (backend or "auto").strip().lower()
    if mode not in ("auto", "postgres", "sqlite"):
        raise RuntimeError(f"Unsupported VOX_DB_BACKEND: {backend!r} (use auto, postgres, or sqlite)")
    if mode == "postgres" and not database_url:
        raise RuntimeError("VOX_DB_BACKEND=postgres requires DATABASE_URL to be set")
    if mode != "sqlite" and database_url:
        from vox.postgres_store import PostgresStore

        return PostgresStore(database_url, ssl_root_cert=ssl_root_cert)
    return Store(db_path)

