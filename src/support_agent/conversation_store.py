"""Persist conversation revisions and refund review transitions in SQLite."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from langchain_core.messages import BaseMessage, messages_from_dict, messages_to_dict

from support_agent.store import Store


@dataclass(frozen=True)
class PendingApproval:
    id: int
    call_id: str
    details: dict


@dataclass(frozen=True)
class Conversation:
    thread_id: str
    customer_id: str
    revision: int
    messages: list[BaseMessage]
    approval: PendingApproval | None


class ConversationStore:
    def __init__(self, store: Store):
        self.store = store
        with store.read() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS support_threads (
                    thread_id TEXT PRIMARY KEY,
                    customer_id TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    messages TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS refund_reviews (
                    id INTEGER PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES support_threads (thread_id),
                    call_id TEXT NOT NULL,
                    details TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'refunded', 'denied', 'rejected')),
                    decision TEXT,
                    receipt TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_pending_review_per_thread
                    ON refund_reviews (thread_id) WHERE status = 'pending';
            """)

    def open(self, thread_id: str, customer_id: str) -> Conversation | None:
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO support_threads (thread_id, customer_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
                (thread_id, customer_id),
            )
            return self.read(thread_id)

    def read(self, thread_id: str) -> Conversation | None:
        with self.store.read() as db:
            row = db.execute(
                """
                SELECT t.customer_id, t.revision, t.messages, r.id, r.call_id, r.details
                FROM support_threads t
                LEFT JOIN refund_reviews r ON r.thread_id = t.thread_id AND r.status = 'pending'
                WHERE t.thread_id = ?
                """,
                (thread_id,),
            ).fetchone()
        if row is None:
            return None
        approval = PendingApproval(row["id"], row["call_id"], json.loads(row["details"])) if row["id"] else None
        return Conversation(
            thread_id, row["customer_id"], row["revision"], messages_from_dict(json.loads(row["messages"])), approval
        )

    @staticmethod
    def append(db: sqlite3.Connection, conversation: Conversation, messages: list[BaseMessage]) -> None:
        db.execute(
            "UPDATE support_threads SET messages = ?, revision = revision + 1 WHERE thread_id = ?",
            (json.dumps(messages_to_dict(conversation.messages + messages)), conversation.thread_id),
        )

    @staticmethod
    def add_review(db: sqlite3.Connection, thread_id: str, call_id: str, details: dict) -> None:
        db.execute(
            "INSERT INTO refund_reviews (thread_id, call_id, details, status) VALUES (?, ?, ?, 'pending')",
            (thread_id, call_id, json.dumps(details)),
        )

    def pending_reviews(self) -> list[dict]:
        with self.store.read() as db:
            return [
                {"thread_id": thread_id, **json.loads(details)}
                for thread_id, details in db.execute(
                    "SELECT thread_id, details FROM refund_reviews WHERE status = 'pending' ORDER BY id"
                )
            ]

    @staticmethod
    def finish_review(db: sqlite3.Connection, approval: PendingApproval, decision: dict, receipt: dict) -> bool:
        updated = db.execute(
            "UPDATE refund_reviews SET status = ?, decision = ?, receipt = ? WHERE id = ? AND status = 'pending'",
            (receipt["status"], json.dumps(decision), json.dumps(receipt), approval.id),
        )
        return updated.rowcount == 1
