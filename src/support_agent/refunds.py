"""Rules for issuing a refund, opening a review, and applying a review decision."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from support_agent.policy import PolicyConfig, needs_approval
from support_agent.store import Order, Store
from support_agent.tools import RefundRequest, refund_rejection


@dataclass(frozen=True)
class Outcome:
    reply: str
    receipt: dict


@dataclass(frozen=True)
class ReviewRequired:
    details: dict


class RefundWorkflow:
    def __init__(self, store: Store, policy: PolicyConfig):
        self.store = store
        self.policy = policy

    def start(self, customer_id: str, request: RefundRequest) -> Outcome | ReviewRequired:
        """Called inside the same transaction that records the turn and any pending review."""
        order = self.store.order_for(customer_id, request.order_id)
        rejection = self._rejection(order, request)
        if rejection:
            return self._rejected(rejection)
        if needs_approval(request.amount, self.policy):
            return ReviewRequired(
                {
                    "type": "refund_approval",
                    "customer_id": customer_id,
                    "order_id": order.id,
                    "item": order.item,
                    "amount": str(request.amount),
                    "currency": order.currency,
                    "reason": request.reason,
                }
            )
        return self._refund(order, request, "policy")

    def decide(self, customer_id: str, details: dict, approved: bool, reviewer: str, note: str | None) -> Outcome:
        if not approved:
            reason = note or "A colleague declined this refund."
            return Outcome(f"I'm sorry, the refund wasn't approved: {reason}", {"status": "denied", "note": reason})
        request = RefundRequest(details["order_id"], Decimal(details["amount"]), details["reason"])
        order = self.store.order_for(customer_id, request.order_id)
        rejection = self._rejection(order, request)
        if rejection:
            return self._rejected(rejection)
        return self._refund(order, request, reviewer)

    def _rejection(self, order: Order | None, request: RefundRequest) -> str | None:
        if order is None:
            return f"No order {request.order_id} was found on this customer's account."
        return refund_rejection(order, request.amount, self.store, self.policy)

    def _refund(self, order: Order, request: RefundRequest, approved_by: str) -> Outcome:
        refund = self.store.record_refund(order, request.amount, request.reason, approved_by)
        return Outcome(
            f"Done: I've refunded {refund.amount} {order.currency} for order {order.id} "
            f"(refund {refund.id}). It will arrive within 5 working days.",
            {
                "status": "refunded",
                "refund_id": refund.id,
                "order_id": order.id,
                "amount": str(refund.amount),
                "currency": order.currency,
                "approved_by": approved_by,
                "arrives": "within 5 working days",
            },
        )

    @staticmethod
    def _rejected(reason: str) -> Outcome:
        return Outcome(f"I couldn't process that refund: {reason}", {"status": "rejected", "reason": reason})
