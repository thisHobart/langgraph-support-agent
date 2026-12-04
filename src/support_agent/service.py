"""Customer conversations and staff decisions for the support application."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from support_agent.agent_loop import AgentLoop, ProposedAction
from support_agent.conversation_store import Conversation, ConversationStore
from support_agent.language import chinese_amount, uses_chinese
from support_agent.models import get_model
from support_agent.policies_kb import PolicyBase
from support_agent.policy import PolicyConfig, can_cancel
from support_agent.refunds import Outcome, RefundWorkflow, ReviewRequired
from support_agent.store import Store
from support_agent.tools import CancelRequest, RefundRequest, make_tools


def default_data_dir() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "data" / "store.json").is_file():
            return parent / "data"
    raise FileNotFoundError("data/store.json not found")


class ConversationError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class ChatResult:
    thread_id: str
    status: str
    reply: str
    tools_used: list[str] = field(default_factory=list)
    approval: dict | None = None


@dataclass(kw_only=True)
class ApprovalResult(ChatResult):
    review_outcome: str


class SupportService:
    def __init__(
        self,
        model: BaseChatModel | None = None,
        store: Store | None = None,
        policy: PolicyConfig | None = None,
        data_dir: Path | None = None,
        db_path: str | None = None,
    ) -> None:
        data_dir = data_dir or default_data_dir()
        if store is not None and db_path not in {None, store.db_path}:
            raise ValueError("The supplied store must use the same database as the support service.")
        self.store = store or Store.load(data_dir / "store.json", refund_db=db_path)
        self.policy = policy or PolicyConfig()
        self.conversations = ConversationStore(self.store)
        self.refunds = RefundWorkflow(self.store, self.policy)
        self.tools = make_tools(self.store, PolicyBase(data_dir / "policies.md"), self.policy)
        self.set_model(model or get_model())

    def set_model(self, model: BaseChatModel) -> None:
        self.agent = AgentLoop(model, self.tools)

    def chat(self, customer_id: str, message: str, thread_id: str | None = None) -> ChatResult:
        customer = self.store.customers.get(customer_id)
        if customer is None:
            raise ConversationError("Unknown customer.", 401)
        thread_id = thread_id or uuid.uuid4().hex
        conversation = self._owned(self.conversations.open(thread_id, customer_id), customer_id)
        if conversation.approval is not None:
            raise ConversationError("A refund in this conversation is waiting for approval.", 409)

        turn = self.agent.run(conversation.messages, message, customer_id, customer["name"])
        chinese = uses_chinese(message)
        with self.store.transaction() as db:
            current = self._owned(self.conversations.read(thread_id), customer_id)
            if current.revision != conversation.revision:
                raise ConversationError("The conversation changed. Refresh it and try again.", 409)

            if turn.action is None:
                result = ChatResult(thread_id, "answered", turn.reply, turn.tools_used)
            else:
                outcome = self._execute(customer_id, turn.action, thread_id, chinese=chinese)
                if isinstance(outcome, ReviewRequired):
                    details = outcome.details
                    self.conversations.add_review(db, thread_id, turn.action.call_id, details)
                    reply = (
                        f"I've asked a colleague to approve a refund of {details['amount']} {details['currency']} "
                        f"for order {details['order_id']}. You'll get an answer here shortly."
                    )
                    if chinese:
                        amount = chinese_amount(details["amount"], details["currency"])
                        reply = f"订单 {details['order_id']} 的 {amount} 退款申请已提交，正在等待人工审批。"
                    result = ChatResult(thread_id, "awaiting_approval", reply, turn.tools_used, details)
                else:
                    turn.messages.extend(self._outcome_messages(turn.action.name, turn.action.call_id, outcome))
                    result = ChatResult(thread_id, "answered", outcome.reply, turn.tools_used)
            self.conversations.append(db, current, turn.messages)
        return result

    def conversation_messages(self, customer_id: str, thread_id: str) -> list[BaseMessage]:
        return self._owned(self.conversations.read(thread_id), customer_id).messages

    def history(self, customer_id: str, thread_id: str) -> list[dict]:
        return self.conversation_state(customer_id, thread_id)["messages"]

    def conversation_state(self, customer_id: str, thread_id: str) -> dict:
        conversation = self._owned(self.conversations.read(thread_id), customer_id)
        messages = [
            {"role": "customer" if isinstance(m, HumanMessage) else "assistant", "text": m.text}
            for m in conversation.messages
            if isinstance(m, HumanMessage | AIMessage) and m.text
        ]
        approval = None
        if conversation.approval is not None:
            details = conversation.approval.details
            approval = {key: details[key] for key in ("order_id", "amount", "currency")}
        return {
            "messages": messages,
            "status": "awaiting_approval" if approval else "answered",
            "approval": approval,
        }

    def pending_approvals(self) -> list[dict]:
        reviews = self.conversations.pending_reviews()
        for review in reviews:
            order = self.store.order_for(review["customer_id"], review["order_id"])
            if order is not None and order.item_zh:
                review["item_zh"] = order.item_zh
        return reviews

    def resolve_approval(
        self, thread_id: str, approved: bool, reviewer: str, note: str | None = None
    ) -> ApprovalResult:
        original = self.conversations.read(thread_id)
        if original is None or original.approval is None:
            raise self._review_missing()
        with self.store.transaction() as db:
            current = self.conversations.read(thread_id)
            if current is None or current.approval is None or current.approval.id != original.approval.id:
                raise self._review_missing()
            approval = current.approval
            decision = {"approved": approved, "reviewer": reviewer.strip() or "reviewer", "note": note}
            request_text = next((m.text for m in reversed(current.messages) if isinstance(m, HumanMessage)), "")
            outcome = self.refunds.decide(
                current.customer_id, approval.details, **decision, chinese=uses_chinese(request_text)
            )
            if not self.conversations.finish_review(db, approval, decision, outcome.receipt):
                raise self._review_missing()
            self.conversations.append(db, current, self._outcome_messages("request_refund", approval.call_id, outcome))
        return ApprovalResult(thread_id, "answered", outcome.reply, review_outcome=outcome.receipt["status"])

    def _execute(
        self, customer_id: str, action: ProposedAction, thread_id: str, *, chinese: bool
    ) -> Outcome | ReviewRequired:
        request = action.request
        if isinstance(request, RefundRequest):
            return self.refunds.start(customer_id, request, chinese=chinese)
        if isinstance(request, CancelRequest):
            order = self.store.order_for(customer_id, request.order_id)
            if order is None:
                reason = f"No order {request.order_id} was found on this customer's account."
                return Outcome(reason, {"status": "rejected", "reason": reason})
            allowed, reason = can_cancel(order)
            if not allowed:
                return Outcome(
                    f"I couldn't cancel order {order.id}: {reason}", {"status": "rejected", "reason": reason}
                )
            self.store.cancel(order)
            note = "Payment will be released within 3 working days."
            reply = (
                f"订单 {order.id} 已取消，款项将在 3 个工作日内解除预授权。"
                if chinese
                else f"Order {order.id} ({order.item}) is cancelled. {note}"
            )
            return Outcome(
                reply,
                {"status": "cancelled", "order_id": order.id, "item": order.item, "note": note},
            )
        summary = request.summary if action.call_id else f"Agent loop limit reached in conversation {thread_id}"
        ticket = self.store.open_ticket(customer_id, summary)
        note = "A colleague will reply by email within one working day."
        reply = f"I've passed this to a colleague (ticket {ticket}). {note}"
        if action.call_id is None:
            reply = f"Sorry, I'm having trouble with this one. I've passed it to a colleague (ticket {ticket})."
        if chinese:
            reply = f"已转交人工客服，工单编号为 {ticket}。客服会在 1 个工作日内通过邮件回复。"
        return Outcome(
            reply,
            {"status": "escalated", "ticket_id": ticket, "note": note},
        )

    @staticmethod
    def _owned(conversation: Conversation | None, customer_id: str) -> Conversation:
        if conversation is None or conversation.customer_id != customer_id:
            raise ConversationError("Conversation not found.", 404)
        return conversation

    @staticmethod
    def _review_missing() -> ConversationError:
        return ConversationError("No refund is waiting for approval in this conversation.", 404)

    @staticmethod
    def _outcome_messages(name: str, call_id: str | None, outcome: Outcome) -> list[BaseMessage]:
        messages: list[BaseMessage] = []
        if call_id is not None:
            messages.append(ToolMessage(name=name, tool_call_id=call_id, content=json.dumps(outcome.receipt)))
        messages.append(AIMessage(outcome.reply, response_metadata={"origin": "business"}))
        return messages
