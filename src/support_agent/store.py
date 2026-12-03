"""The shop's data: customers, orders, refunds, cancellations and escalation tickets.

The demo can persist refunds in SQLite; cancellations and tickets remain in memory.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass, field, replace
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
    status: str  # processing | shipped | delivered | cancelled
    ordered: date
    delivered: date | None = None
    tracking: str | None = None
    eta: date | None = None
    refunded: Decimal = Decimal("0")


@dataclass(frozen=True)
class Refund:
    id: str
    order_id: str
    amount: Decimal
    reason: str
    approved_by: str  # "policy" for automatic refunds, otherwise the reviewer


@dataclass
class Store:
    today: date
    customers: dict[str, dict]
    orders: dict[str, Order]
    tickets: list[dict] = field(default_factory=list)
    _refunds: list[Refund] = field(default_factory=list, repr=False)
    _refund_db: str | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def load(cls, path: str | Path, today: date | None = None, *, refund_db: str | None = None) -> Store:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if refund_db == ":memory:":
            refund_db = None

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
                ordered=as_date(o["ordered"]),
                delivered=as_date(o.get("delivered")),
                tracking=o.get("tracking"),
                eta=as_date(o.get("eta")),
            )
            for o in raw["orders"]
        }
        if refund_db is not None:
            with closing(sqlite3.connect(refund_db)) as db, db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS refunds (
                        id INTEGER PRIMARY KEY,
                        order_id TEXT NOT NULL UNIQUE,
                        amount TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        approved_by TEXT NOT NULL
                    )
                """)
        return cls(
            today=today or date.fromisoformat(raw["demo_today"]),
            customers=raw["customers"],
            orders=orders,
            _refund_db=refund_db,
        )

    @property
    def refunds(self) -> list[Refund]:
        if self._refund_db is None:
            with self._lock:
                return list(self._refunds)
        with closing(sqlite3.connect(self._refund_db)) as db:
            return [
                Refund(f"R-{number:04d}", order_id, Decimal(amount), reason, reviewer)
                for number, order_id, amount, reason, reviewer in db.execute(
                    "SELECT id, order_id, amount, reason, approved_by FROM refunds ORDER BY id"
                )
            ]

    def order_for(self, customer_id: str, order_id: str) -> Order | None:
        """Only returns the order if it belongs to this customer. Other customers' orders don't 'exist'."""
        order = self.orders.get(str(order_id).strip().lstrip("#"))
        if order is None or order.customer_id != customer_id:
            return None
        if self._refund_db is None:
            return order
        with closing(sqlite3.connect(self._refund_db)) as db:
            row = db.execute("SELECT amount FROM refunds WHERE order_id = ?", (order.id,)).fetchone()
        return replace(order, refunded=Decimal(row[0])) if row else order

    def orders_for(self, customer_id: str) -> list[Order]:
        return sorted((o for o in self.orders.values() if o.customer_id == customer_id), key=lambda o: o.ordered)

    def record_refund(self, order: Order, amount: Decimal, reason: str, approved_by: str) -> Refund:
        if self._refund_db is not None:
            # The constraint arbitrates across processes even if both already passed policy checks.
            with closing(sqlite3.connect(self._refund_db)) as db, db:
                statement = (
                    "INSERT INTO refunds (order_id, amount, reason, approved_by) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(order_id) DO NOTHING RETURNING id"
                )
                with closing(db.execute(statement, (order.id, str(amount), reason, approved_by))) as cursor:
                    row = cursor.fetchone()
                if row is None:
                    raise ValueError(f"Order {order.id} was already refunded.")
                return Refund(f"R-{row[0]:04d}", order.id, amount, reason, approved_by)
        with self._lock:
            if order.refunded > 0:
                raise ValueError(f"Order {order.id} has already been refunded.")
            refund = Refund(f"R-{len(self._refunds) + 1:04d}", order.id, amount, reason, approved_by)
            order.refunded = amount
            self._refunds.append(refund)
            return refund

    def cancel(self, order: Order) -> None:
        with self._lock:
            order.status = "cancelled"

    def open_ticket(self, customer_id: str, summary: str) -> str:
        with self._lock:
            ticket_id = f"T-{len(self.tickets) + 1:04d}"
            self.tickets.append({"id": ticket_id, "customer_id": customer_id, "summary": summary})
            return ticket_id
