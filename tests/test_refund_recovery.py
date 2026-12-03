from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

from support_agent.service import SupportService
from support_agent.store import Store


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

    record = Store.record_refund

    def record_after_both_pass_eligibility(self, *args, **kwargs):
        ready.wait(timeout=5)
        return record(self, *args, **kwargs)

    monkeypatch.setattr(Store, "record_refund", record_after_both_pass_eligibility)

    def attempt(service):
        return service.chat("C100", "Refund order 1005, it arrived broken").reply

    with ThreadPoolExecutor(max_workers=2) as executor:
        replies = list(executor.map(attempt, services))

    assert sum("refunded 18.00" in reply for reply in replies) == 1
    assert sum("already refunded" in reply for reply in replies) == 1
    persisted = SupportService(db_path=db)
    assert len(persisted.store.refunds) == 1
