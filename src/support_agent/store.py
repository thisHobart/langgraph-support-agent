"""Demo order data and the SQLite transaction shared by the business and conversation stores."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path


@dataclass
class Order:
    id: str
    customer_id: str
    item: str
    total: Decimal
    currency: str
    status: str
    ordered: date
    delivered: date | None = None
    tracking: str | None = None
    eta: date | None = None
    refunded: Decimal = Decimal("0")
    item_zh: str | None = None


@dataclass(frozen=True)
class Refund:
    id: str
    order_id: str
    amount: Decimal
    reason: str
    approved_by: str


class Store:
    def __init__(self, today: date, customers: dict[str, dict], orders: dict[str, Order], db_path: str | None = None):
        self.today = today
        self.customers = customers
        self._orders = orders
        self.db_path = str(db_path) if db_path and db_path != ":memory:" else None
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.db_path or ":memory:", check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        legacy = self._db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('conversations', 'checkpoints')"
        ).fetchone()
        if legacy:
            self._db.close()
            raise ValueError("LangGraph database detected. Set SUPPORT_DB to a new SQLite file for the custom agent.")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS refunds (
                id INTEGER PRIMARY KEY,
                order_id TEXT NOT NULL UNIQUE,
                amount TEXT NOT NULL,
                reason TEXT NOT NULL,
                approved_by TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cancellations (order_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY,
                customer_id TEXT NOT NULL,
                summary TEXT NOT NULL
            );
        """)

    @classmethod
    def load(cls, path: str | Path, today: date | None = None, *, refund_db: str | None = None) -> Store:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))

        def as_date(value: str | None) -> date | None:
            return date.fromisoformat(value) if value else None

        orders = {
            o["id"]: Order(
                id=o["id"],
                customer_id=o["customer_id"],
                item=o["item"],
                total=Decimal(o["total"]),
                currency=o["currency"],
                status=o["status"],
                ordered=date.fromisoformat(o["ordered"]),
                delivered=as_date(o.get("delivered")),
                tracking=o.get("tracking"),
                eta=as_date(o.get("eta")),
                item_zh=o.get("item_zh"),
            )
            for o in raw["orders"]
        }
        return cls(today or date.fromisoformat(raw["demo_today"]), raw["customers"], orders, refund_db)

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._db

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            yield self._db

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @property
    def refunds(self) -> list[Refund]:
        with self.read() as db:
            return [
                Refund(f"R-{number:04d}", order_id, Decimal(amount), reason, reviewer)
                for number, order_id, amount, reason, reviewer in db.execute(
                    "SELECT id, order_id, amount, reason, approved_by FROM refunds ORDER BY id"
                )
            ]

    @property
    def tickets(self) -> list[dict]:
        with self.read() as db:
            return [
                {"id": f"T-{number:04d}", "customer_id": customer_id, "summary": summary}
                for number, customer_id, summary in db.execute(
                    "SELECT id, customer_id, summary FROM tickets ORDER BY id"
                )
            ]

    @property
    def orders(self) -> dict[str, Order]:
        with self.read() as db:
            refunded = dict(db.execute("SELECT order_id, amount FROM refunds").fetchall())
            cancelled = {row[0] for row in db.execute("SELECT order_id FROM cancellations")}
            return {
                key: replace(
                    order,
                    refunded=Decimal(refunded.get(key, order.refunded)),
                    status="cancelled" if key in cancelled else order.status,
                )
                for key, order in self._orders.items()
            }

    def order_for(self, customer_id: str, order_id: str) -> Order | None:
        order = self._orders.get(str(order_id).strip().lstrip("#"))
        if order is None or order.customer_id != customer_id:
            return None
        with self.read() as db:
            row = db.execute(
                "SELECT (SELECT amount FROM refunds WHERE order_id = ?), "
                "EXISTS (SELECT 1 FROM cancellations WHERE order_id = ?)",
                (order.id, order.id),
            ).fetchone()
        return replace(
            order,
            refunded=Decimal(row[0]) if row[0] is not None else order.refunded,
            status="cancelled" if row[1] else order.status,
        )

    def orders_for(self, customer_id: str) -> list[Order]:
        return sorted((o for o in self.orders.values() if o.customer_id == customer_id), key=lambda o: o.ordered)

    def record_refund(self, order: Order, amount: Decimal, reason: str, approved_by: str) -> Refund:
        sql = (
            "INSERT INTO refunds (order_id, amount, reason, approved_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(order_id) DO NOTHING RETURNING id"
        )
        with self.read() as db, closing(db.execute(sql, (order.id, str(amount), reason, approved_by))) as cursor:
            row = cursor.fetchone()
        if row is None:
            raise ValueError(f"Order {order.id} was already refunded.")
        return Refund(f"R-{row[0]:04d}", order.id, amount, reason, approved_by)

    def cancel(self, order: Order) -> None:
        with self.read() as db:
            db.execute("INSERT OR IGNORE INTO cancellations VALUES (?)", (order.id,))

    def open_ticket(self, customer_id: str, summary: str) -> str:
        with self.read() as db:
            cursor = db.execute("INSERT INTO tickets (customer_id, summary) VALUES (?, ?)", (customer_id, summary))
            return f"T-{cursor.lastrowid:04d}"
