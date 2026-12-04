"""Rules for issuing a refund, opening a review, and applying a review decision."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from support_agent.language import chinese_amount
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

    def start(self, customer_id: str, request: RefundRequest, *, chinese: bool = False) -> Outcome | ReviewRequired:
        """Called inside the same transaction that records the turn and any pending review."""
        order = self.store.order_for(customer_id, request.order_id)
        rejection = self._rejection(order, request, chinese=chinese)
        if rejection:
            return self._rejected(rejection, chinese=chinese)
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
        return self._refund(order, request, "policy", chinese=chinese)

    def decide(
        self, customer_id: str, details: dict, approved: bool, reviewer: str, note: str | None, *, chinese: bool = False
    ) -> Outcome:
        if not approved:
            reason = note or ("审核员拒绝了这笔退款。" if chinese else "A colleague declined this refund.")
            reply = f"退款申请未通过。{reason}" if chinese else f"I'm sorry, the refund wasn't approved: {reason}"
            return Outcome(reply, {"status": "denied", "note": reason})
        request = RefundRequest(details["order_id"], Decimal(details["amount"]), details["reason"])
        order = self.store.order_for(customer_id, request.order_id)
        rejection = self._rejection(order, request, chinese=chinese)
        if rejection:
            return self._rejected(rejection, chinese=chinese)
        return self._refund(order, request, reviewer, chinese=chinese)

    def _rejection(self, order: Order | None, request: RefundRequest, *, chinese: bool) -> str | None:
        if order is None:
            if chinese:
                return f"没有在你的账户中找到订单 {request.order_id}。"
            return f"No order {request.order_id} was found on this customer's account."
        return refund_rejection(order, request.amount, self.store, self.policy, chinese=chinese)

    def _refund(self, order: Order, request: RefundRequest, approved_by: str, *, chinese: bool) -> Outcome:
        refund = self.store.record_refund(order, request.amount, request.reason, approved_by)
        reply = (
            f"Done: I've refunded {refund.amount} {order.currency} for order {order.id} "
            f"(refund {refund.id}). It will arrive within 5 working days."
        )
        if chinese:
            amount = chinese_amount(refund.amount, order.currency)
            reply = f"订单 {order.id} 已退款 {amount}，退款编号为 {refund.id}。预计 5 个工作日内到账。"
        return Outcome(
            reply,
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
    def _rejected(reason: str, *, chinese: bool) -> Outcome:
        reply = f"无法处理退款。{reason}" if chinese else f"I couldn't process that refund: {reason}"
        return Outcome(reply, {"status": "rejected", "reason": reason})
