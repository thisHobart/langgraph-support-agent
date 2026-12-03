import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from threading import Barrier

import pytest

from support_agent.agent_loop import AgentLoop
from support_agent.offline_model import OfflineSupportModel
from support_agent.service import ConversationError, SupportService


def test_completed_refund_survives_restart_without_a_second_refund(tmp_path):
    db = str(tmp_path / "support.db")
    service = SupportService(db_path=db)
    first = service.chat("C100", "Refund order 1005, it arrived broken")
    assert "refunded 18.00" in first.reply

    restarted = SupportService(db_path=db)
    second = restarted.chat("C100", "Refund order 1005, it arrived broken")
    assert "already refunded" in second.reply
    assert [(refund.id, refund.amount) for refund in restarted.store.refunds] == [("R-0001", Decimal("18.00"))]


def test_two_service_instances_commit_only_one_refund(tmp_path, monkeypatch):
    db = str(tmp_path / "support.db")
    services = [SupportService(db_path=db) for _ in range(2)]
    ready = Barrier(2)

    run = AgentLoop.run

    def plan_before_either_commits(self, *args, **kwargs):
        result = run(self, *args, **kwargs)
        ready.wait(timeout=5)
        return result

    monkeypatch.setattr(AgentLoop, "run", plan_before_either_commits)

    def attempt(service):
        return service.chat("C100", "Refund order 1005, it arrived broken").reply

    with ThreadPoolExecutor(max_workers=2) as executor:
        replies = list(executor.map(attempt, services))

    assert sum("refunded 18.00" in reply for reply in replies) == 1
    assert sum("already refunded" in reply for reply in replies) == 1
    persisted = SupportService(db_path=db)
    assert len(persisted.store.refunds) == 1


def test_concurrent_reviewers_can_only_decide_once(tmp_path):
    db = str(tmp_path / "support.db")
    services = [SupportService(model=OfflineSupportModel(), db_path=db) for _ in range(2)]
    pending = services[0].chat("C100", "Refund order 1001, it arrived broken")
    ready = Barrier(2)

    def review(index):
        ready.wait(timeout=5)
        try:
            return services[index].resolve_approval(pending.thread_id, True, f"reviewer-{index}")
        except ConversationError as error:
            return error.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(review, range(2)))

    assert results.count(404) == 1
    winner = next(result for result in results if result != 404)
    restarted = SupportService(model=OfflineSupportModel(), db_path=db)
    assert len(restarted.store.refunds) == 1
    assert restarted.pending_approvals() == []
    assert restarted.history("C100", pending.thread_id)[-1]["text"] == winner.reply


def test_approval_rechecks_a_refund_committed_in_another_conversation(tmp_path):
    db = str(tmp_path / "support.db")
    first = SupportService(model=OfflineSupportModel(), db_path=db)
    second = SupportService(model=OfflineSupportModel(), db_path=db)
    waiting = first.chat("C100", "Refund order 1001, it arrived broken")
    other = second.chat("C100", "Refund order 1001, it arrived broken")

    first.resolve_approval(waiting.thread_id, True, "maria")
    conflict = second.resolve_approval(other.thread_id, True, "alex")

    assert "already refunded" in conflict.reply
    assert len(second.store.refunds) == 1
    assert second.pending_approvals() == []


@pytest.mark.parametrize("when", ["before_commit", "after_commit"])
def test_process_exit_during_approval_preserves_transaction_boundaries(tmp_path, when):
    db = str(tmp_path / "support.db")
    initial = SupportService(model=OfflineSupportModel(), db_path=db)
    waiting = initial.chat("C100", "Refund order 1001, it arrived broken")
    initial.store.close()

    script = """
import os
import sys
from support_agent.conversation_store import ConversationStore
from support_agent.offline_model import OfflineSupportModel
from support_agent.service import SupportService

db_path, thread_id, when = sys.argv[1:]
service = SupportService(model=OfflineSupportModel(), db_path=db_path)
if when == "before_commit":
    append = ConversationStore.append
    def exit_before_commit(*args):
        append(*args)
        os._exit(73)
    ConversationStore.append = staticmethod(exit_before_commit)
service.resolve_approval(thread_id, True, "maria")
os._exit(74)
"""
    worker = subprocess.run(
        [sys.executable, "-c", script, db, waiting.thread_id, when], capture_output=True, text=True, timeout=15
    )
    assert worker.returncode == (73 if when == "before_commit" else 74), worker.stderr
    restarted = SupportService(model=OfflineSupportModel(), db_path=db)
    if when == "before_commit":
        assert not restarted.store.refunds
        assert restarted.conversation_state("C100", waiting.thread_id)["status"] == "awaiting_approval"
        assert len(restarted.pending_approvals()) == 1
        restarted.resolve_approval(waiting.thread_id, True, "maria")

    state = restarted.conversation_state("C100", waiting.thread_id)
    assert state["status"] == "answered"
    assert state["approval"] is None
    assert "refund R-0001" in state["messages"][-1]["text"]
    assert len(restarted.store.refunds) == 1
    assert not restarted.pending_approvals()
    with pytest.raises(ConversationError) as repeated:
        restarted.resolve_approval(waiting.thread_id, True, "alex")
    assert repeated.value.status_code == 404
    assert len(restarted.store.refunds) == 1


def test_legacy_database_requires_an_explicit_fresh_path(tmp_path):
    db = tmp_path / "legacy.db"
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("CREATE TABLE conversations (thread_id TEXT PRIMARY KEY, customer_id TEXT)")
        connection.execute("INSERT INTO conversations VALUES ('old-thread', 'C100')")

    with pytest.raises(ValueError, match="LangGraph database detected"):
        SupportService(model=OfflineSupportModel(), db_path=str(db))
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT thread_id FROM conversations").fetchall() == [("old-thread",)]
        assert connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == [
            ("conversations",)
        ]
