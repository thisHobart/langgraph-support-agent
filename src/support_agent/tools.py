"""Tool schemas and business-action proposals for the support agent."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

from support_agent.language import chinese_amount
from support_agent.policies_kb import PolicyBase
from support_agent.policy import PolicyConfig, can_cancel, needs_approval, refund_eligibility
from support_agent.store import Order, Store


@dataclass(frozen=True)
class RefundRequest:
    order_id: str
    amount: Decimal
    reason: str


@dataclass(frozen=True)
class CancelRequest:
    order_id: str


@dataclass(frozen=True)
class EscalationRequest:
    summary: str


def refund_rejection(
    order: Order, amount: Decimal, store: Store, policy: PolicyConfig, *, chinese: bool = False
) -> str | None:
    if not amount.is_finite() or amount <= 0:
        return "退款金额必须是大于零的有效金额。" if chinese else "The refund amount must be a positive, finite amount."
    eligibility = refund_eligibility(order, store.today, policy, chinese=chinese)
    if not eligibility.eligible:
        return eligibility.reason
    if amount > eligibility.max_amount:
        if chinese:
            return f"最多可退款 {chinese_amount(eligibility.max_amount, order.currency)}。"
        return f"The most that can be refunded is {eligibility.max_amount}."
    return None


def _customer(config: RunnableConfig) -> str:
    customer_id = (config.get("configurable") or {}).get("customer_id")
    if not customer_id:
        raise PermissionError("No authenticated customer for this conversation.")
    return customer_id


def _json(**fields) -> str:
    return json.dumps(fields, default=str)


def _not_found(order_id: str) -> str:
    return _json(error=f"No order {order_id} was found on this customer's account.")


def _summary(order: Order) -> dict:
    return {
        "order_id": order.id,
        "item": order.item,
        "total": str(order.total),
        "currency": order.currency,
        "status": order.status,
        "ordered": order.ordered,
        "delivered": order.delivered,
    }


def make_tools(store: Store, policies: PolicyBase, policy: PolicyConfig) -> list[BaseTool]:
    @tool
    def list_my_orders(config: RunnableConfig) -> str:
        """List the current customer's orders, oldest first."""
        return _json(orders=[_summary(o) for o in store.orders_for(_customer(config))])

    @tool
    def get_order(order_id: str, config: RunnableConfig) -> str:
        """Get the details of one of the customer's orders."""
        order = store.order_for(_customer(config), order_id)
        return (
            _json(**_summary(order), tracking=order.tracking, refunded=str(order.refunded))
            if order
            else _not_found(order_id)
        )

    @tool
    def track_shipment(order_id: str, config: RunnableConfig) -> str:
        """Get the shipping status, tracking number and expected delivery date of an order."""
        order = store.order_for(_customer(config), order_id)
        if not order:
            return _not_found(order_id)
        return _json(
            order_id=order.id,
            item=order.item,
            status=order.status,
            tracking=order.tracking,
            eta=order.eta,
            delivered=order.delivered,
        )

    @tool
    def check_refund_eligibility(order_id: str, config: RunnableConfig) -> str:
        """Check whether an order can be refunded, and the maximum amount. Call this before request_refund."""
        order = store.order_for(_customer(config), order_id)
        if not order:
            return _not_found(order_id)
        chinese = (config.get("configurable") or {}).get("chinese", False)
        result = refund_eligibility(order, store.today, policy, chinese=chinese)
        return _json(
            order_id=order.id,
            item=order.item,
            eligible=result.eligible,
            reason=result.reason,
            max_amount=str(result.max_amount),
            currency=order.currency,
            needs_human_approval=result.eligible and needs_approval(result.max_amount, policy),
        )

    @tool(response_format="content_and_artifact")
    def request_refund(
        order_id: str, amount: float, reason: str, config: RunnableConfig
    ) -> tuple[str, RefundRequest | None]:
        """Request a refund to the original payment method. Only use when check_refund_eligibility allows it."""
        order = store.order_for(_customer(config), order_id)
        if not order:
            return _not_found(order_id), None
        chinese = (config.get("configurable") or {}).get("chinese", False)
        try:
            value = Decimal(str(amount)).quantize(Decimal("0.01"))
        except InvalidOperation:
            reason = "请输入有效的退款金额。" if chinese else f"'{amount}' is not a valid amount."
            return _json(status="rejected", reason=reason), None
        rejection = refund_rejection(order, value, store, policy, chinese=chinese)
        if rejection:
            return _json(status="rejected", reason=rejection), None
        return "", RefundRequest(order.id, value, reason[:500])

    @tool(response_format="content_and_artifact")
    def cancel_order(order_id: str, config: RunnableConfig) -> tuple[str, CancelRequest | None]:
        """Cancel an order that hasn't shipped yet."""
        order = store.order_for(_customer(config), order_id)
        if not order:
            return _not_found(order_id), None
        allowed, reason = can_cancel(order)
        if not allowed:
            return _json(status="rejected", order_id=order.id, reason=reason), None
        return "", CancelRequest(order.id)

    @tool
    def search_policies(query: str) -> str:
        """Search the shop's policies on returns, refunds, cancellations, shipping and warranty."""
        return _json(results=[{"section": h, "text": b} for h, b in policies.search(query)])

    @tool(response_format="content_and_artifact")
    def escalate_to_human(summary: str) -> tuple[str, EscalationRequest]:
        """Hand the conversation to a human colleague when the customer asks or you cannot help."""
        return "", EscalationRequest(summary[:1000])

    return [
        list_my_orders,
        get_order,
        track_shipment,
        check_refund_eligibility,
        request_refund,
        cancel_order,
        search_policies,
        escalate_to_human,
    ]
