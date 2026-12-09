"""SQLite order store for the bridge.

One row per sub2 payment order. Status flow:

    pending -> notifying -> notified -> consumed     (happy path)
    pending -> notifying -> pending                  (callback rejected; no credit)
    pending -> unmatched                             (sub2 order cannot be credited)
    pending -> expired                               (polling window exceeded)

``notifying`` is written *before* the EasyPay callback is sent so that
sub2api's synchronous upstream confirmation (``api.php?act=order``) already
reports the order as paid while the callback is in flight. If the callback
fails, the row moves back to ``pending``. Once the callback succeeds, the row
becomes ``notified`` and is never expired until WatchaPay ``consume`` returns
HTTP 200 (moving the row to ``consumed``).
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from dataclasses import dataclass

STATUS_PENDING = "pending"
STATUS_NOTIFYING = "notifying"
STATUS_NOTIFIED = "notified"
STATUS_CONSUMED = "consumed"
STATUS_UNMATCHED = "unmatched"
STATUS_EXPIRED = "expired"

PAID_QUERY_STATUSES = (STATUS_NOTIFYING, STATUS_NOTIFIED, STATUS_CONSUMED)


@dataclass
class Order:
    out_trade_no: str
    mode: str
    user_id: str
    amount_cents: int
    status: str
    trade_no: str
    pay_url: str
    qr_code: str
    pay_type: str
    subject: str
    notify_url: str
    created_at: float
    updated_at: float
    attempts: int
    note: str
    entitlement_id: str = ""
    quota_units: int = 0


SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    out_trade_no   TEXT PRIMARY KEY,
    mode           TEXT NOT NULL,
    user_id        TEXT NOT NULL,
    amount_cents   INTEGER NOT NULL,
    status         TEXT NOT NULL,
    trade_no       TEXT NOT NULL DEFAULT '',
    pay_url        TEXT NOT NULL DEFAULT '',
    qr_code        TEXT NOT NULL DEFAULT '',
    pay_type       TEXT NOT NULL DEFAULT '',
    subject        TEXT NOT NULL DEFAULT '',
    notify_url     TEXT NOT NULL DEFAULT '',
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL,
    attempts       INTEGER NOT NULL DEFAULT 0,
    note           TEXT NOT NULL DEFAULT '',
    entitlement_id TEXT NOT NULL DEFAULT '',
    quota_units    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(mode, user_id, status);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, created_at);
CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""

_COLUMNS = (
    "out_trade_no, mode, user_id, amount_cents, status, trade_no, pay_url, "
    "qr_code, pay_type, subject, notify_url, created_at, updated_at, attempts, note, "
    "entitlement_id, quota_units"
)


class Store:
    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        if path and path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=15)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(orders)").fetchall()}
        if "entitlement_id" not in cols:
            self._conn.execute("ALTER TABLE orders ADD COLUMN entitlement_id TEXT NOT NULL DEFAULT ''")
        if "quota_units" not in cols:
            self._conn.execute("ALTER TABLE orders ADD COLUMN quota_units INTEGER NOT NULL DEFAULT 0")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_orders_entitlement ON orders(mode, user_id, entitlement_id, status)"
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- queries -----------------------------------------------------------

    def get(self, out_trade_no: str) -> Order | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_COLUMNS} FROM orders WHERE out_trade_no = ?", (out_trade_no,)
            ).fetchone()
        return _row_to_order(row) if row else None

    def insert(self, order: Order) -> None:
        with self._lock:
            self._conn.execute(
                f"INSERT OR IGNORE INTO orders ({_COLUMNS}) VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    order.out_trade_no,
                    order.mode,
                    order.user_id,
                    order.amount_cents,
                    order.status,
                    order.trade_no,
                    order.pay_url,
                    order.qr_code,
                    order.pay_type,
                    order.subject,
                    order.notify_url,
                    order.created_at,
                    order.updated_at,
                    order.attempts,
                    order.note,
                    order.entitlement_id,
                    order.quota_units,
                ),
            )
            self._conn.commit()

    def open_orders(
        self,
        mode: str,
        user_id: str,
        since: float,
        entitlement_id: str | None = None,
    ) -> list[Order]:
        """Return orders that still need reconciliation for a user/entitlement.

        ``notifying`` and ``notified`` orders are NEVER dropped by the polling
        window cutoff because they represent payments already in flight or
        credited to sub2api that must finish WatchaPay quota consumption.
        """
        with self._lock:
            if entitlement_id is None:
                rows = self._conn.execute(
                    f"SELECT {_COLUMNS} FROM orders WHERE mode = ? AND user_id = ? "
                    "AND (status IN (?, ?) OR (status = ? AND created_at >= ?)) "
                    "ORDER BY created_at ASC",
                    (mode, user_id, STATUS_NOTIFYING, STATUS_NOTIFIED, STATUS_PENDING, since),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT {_COLUMNS} FROM orders WHERE mode = ? AND user_id = ? "
                    "AND entitlement_id = ? "
                    "AND (status IN (?, ?) OR (status = ? AND created_at >= ?)) "
                    "ORDER BY created_at ASC",
                    (mode, user_id, entitlement_id, STATUS_NOTIFYING, STATUS_NOTIFIED, STATUS_PENDING, since),
                ).fetchall()
        return [_row_to_order(r) for r in rows]

    def active_targets(self, mode: str, since: float) -> list[tuple[str, str]]:
        """Return distinct (user_id, entitlement_id) targets needing reconciliation."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT user_id, entitlement_id FROM orders "
                "WHERE mode = ? AND (status IN (?, ?) OR (status = ? AND created_at >= ?))",
                (mode, STATUS_NOTIFYING, STATUS_NOTIFIED, STATUS_PENDING, since),
            ).fetchall()
        return [(r["user_id"], r["entitlement_id"]) for r in rows]

    def pending_users(self, mode: str, since: float) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT user_id FROM orders "
                "WHERE mode = ? AND (status IN (?, ?) OR (status = ? AND created_at >= ?))",
                (mode, STATUS_NOTIFYING, STATUS_NOTIFIED, STATUS_PENDING, since),
            ).fetchall()
        return [r["user_id"] for r in rows]

    def set_status(
        self,
        out_trade_no: str,
        status: str,
        *,
        note: str | None = None,
        bump_attempts: bool = False,
    ) -> None:
        now = time.time()
        sets = ["status = ?", "updated_at = ?"]
        args: list[object] = [status, now]
        if note is not None:
            sets.append("note = ?")
            args.append(note)
        if bump_attempts:
            sets.append("attempts = attempts + 1")
        args.append(out_trade_no)
        with self._lock:
            self._conn.execute(f"UPDATE orders SET {', '.join(sets)} WHERE out_trade_no = ?", args)
            self._conn.commit()

    def set_payment_details(self, out_trade_no: str, trade_no: str, pay_url: str, qr_code: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE orders SET trade_no = ?, pay_url = ?, qr_code = ?, updated_at = ? "
                "WHERE out_trade_no = ?",
                (trade_no, pay_url, qr_code, time.time(), out_trade_no),
            )
            self._conn.commit()

    def expire_old(self, before: float) -> int:
        """Expire stale ``pending`` orders only.

        ``notifying`` and ``notified`` orders are NEVER expired here so that
        already-credited orders keep retrying WatchaPay ``consume``.
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE orders SET status = ?, updated_at = ?, note = 'polling window elapsed' "
                "WHERE status = ? AND created_at < ?",
                (STATUS_EXPIRED, time.time(), STATUS_PENDING, before),
            )
            self._conn.commit()
            return cur.rowcount

    def recent(self, limit: int = 50) -> list[Order]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_COLUMNS} FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_row_to_order(r) for r in rows]

    def status_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS cnt FROM orders GROUP BY status").fetchall()
        return {str(r["status"]): int(r["cnt"]) for r in rows}

    # --- kv ---------------------------------------------------------------

    def kv_get(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, time.time()),
            )
            self._conn.commit()

    def kv_delete(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM kv WHERE key = ?", (key,))
            self._conn.commit()

    def kv_prefix(self, prefix: str) -> dict[str, tuple[str, float]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value, updated_at FROM kv WHERE key LIKE ? ORDER BY updated_at DESC",
                (f"{prefix}%",),
            ).fetchall()
        return {str(r["key"]): (str(r["value"]), float(r["updated_at"])) for r in rows}


def _row_to_order(row: sqlite3.Row) -> Order:
    return Order(
        out_trade_no=row["out_trade_no"],
        mode=row["mode"],
        user_id=row["user_id"],
        amount_cents=int(row["amount_cents"]),
        status=row["status"],
        trade_no=row["trade_no"],
        pay_url=row["pay_url"],
        qr_code=row["qr_code"],
        pay_type=row["pay_type"],
        subject=row["subject"],
        notify_url=row["notify_url"],
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        attempts=int(row["attempts"]),
        note=row["note"],
        entitlement_id=row["entitlement_id"],
        quota_units=int(row["quota_units"]),
    )
