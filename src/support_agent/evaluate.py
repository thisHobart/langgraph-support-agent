"""Run the scenario dataset and score customer-visible and persisted business outcomes.

python -m support_agent.evaluate [--provider openai]

Each scenario runs in a fresh service, so one scenario's refund can't affect another.
"""

from __future__ import annotations

import argparse
import json
from math import ceil
from time import perf_counter

from langchain_core.messages import AIMessage, ToolMessage

from support_agent.models import get_model
from support_agent.service import SupportService, default_data_dir


def run_scenarios(provider: str | None = None) -> list[dict]:
    scenarios = json.loads((default_data_dir() / "scenarios.json").read_text(encoding="utf-8"))
    results = []
    for scenario in scenarios:
        model = get_model(provider)
        service = SupportService(model=model)
        customer = scenario["customer"]
        start = perf_counter()
        first = service.chat(customer, scenario["message"])
        result = first
        approval_matches = True
        if "review_approved" in scenario:
            approval_matches = first.status == "awaiting_approval" and not service.store.refunds
            if first.status == "awaiting_approval":
                result = service.resolve_approval(first.thread_id, scenario["review_approved"], reviewer="evaluator")
        elapsed_ms = round((perf_counter() - start) * 1000, 2)
        messages = service.conversation_messages(customer, result.thread_id)
        model_messages = [
            message
            for message in messages
            if isinstance(message, AIMessage) and message.response_metadata.get("origin") != "business"
        ]
        calls = [call for message in model_messages for call in message.tool_calls]
        tool_results = [message for message in messages if isinstance(message, ToolMessage)]
        tools_used = [call["name"] for call in calls]
        pending_calls = {call["id"] for call in calls} - {message.tool_call_id for message in tool_results}
        refunds = {refund.order_id: str(refund.amount) for refund in service.store.refunds}
        cancelled = sorted(order.id for order in service.store.orders.values() if order.status == "cancelled")
        checks = {
            "status": result.status == scenario["expect_status"],
            "reply": scenario.get("expect_reply", "").lower() in result.reply.lower(),
            "approval": approval_matches,
            "refunds": refunds == scenario.get("expect_refunds", {}),
            "cancellations": cancelled == scenario.get("expect_cancellations", []),
            "tickets": len(service.store.tickets) == scenario.get("expect_tickets", 0),
        }
        usage = [message.usage_metadata for message in model_messages if message.usage_metadata is not None]
        results.append(
            {
                "name": scenario["name"],
                "passed": all(checks.values()),
                "failed_checks": [k for k, ok in checks.items() if not ok],
                "tools": tools_used,
                "reference_tool_path_matches": tools_used == scenario["expect_tools"],
                "status": result.status,
                "model": type(model).__name__,
                "elapsed_ms": elapsed_ms,
                "model_messages": len(model_messages),
                "tool_results": len(tool_results),
                "tool_errors": sum(message.status == "error" for message in tool_results),
                "tool_proposals_without_result": len(pending_calls),
                "total_tokens_reported": sum(item["total_tokens"] for item in usage) if usage else None,
            }
        )
    return results


def summarize(results: list[dict]) -> dict:
    latencies = sorted(result["elapsed_ms"] for result in results)
    passed = sum(result["passed"] for result in results)
    completed_tools = sum(result["tool_results"] for result in results)
    tool_errors = sum(result["tool_errors"] for result in results)
    return {
        "passed": passed,
        "scenarios": len(results),
        "scenario_pass_rate": passed / len(results) if results else None,
        "completed_tool_calls": completed_tools,
        "tool_execution_errors": tool_errors,
        "tool_execution_error_rate": tool_errors / completed_tools if completed_tools else None,
        "tool_proposals_without_result": sum(result["tool_proposals_without_result"] for result in results),
        "p95_elapsed_ms": latencies[ceil(len(latencies) * 0.95) - 1] if latencies else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate the support agent on conversation scenarios.")
    parser.add_argument("--provider", help="offline | openai | deepseek | azure")
    parser.add_argument("--json", action="store_true", help="Write a machine-readable report to stdout")
    args = parser.parse_args()
    results = run_scenarios(args.provider)
    summary = summarize(results)
    exit_status = int(not results or summary["passed"] != summary["scenarios"])
    if args.json:
        print(json.dumps({"summary": summary, "results": results}, indent=2))
        return exit_status
    for r in results:
        mark = "PASS" if r["passed"] else f"FAIL ({', '.join(r['failed_checks'])})"
        print(f"{mark:<22} {r['name']:<36} {r['status']:<18} {', '.join(r['tools'])}")
    print(f"\n{summary['passed']}/{summary['scenarios']} scenarios passed")
    print(f"Tool errors: {summary['tool_execution_errors']}/{summary['completed_tool_calls']} completed calls")
    print(f"{summary['tool_proposals_without_result']} tool proposals without a result (includes pending approval)")
    print(f"p95 scenario latency: {summary['p95_elapsed_ms']} ms")
    return exit_status


if __name__ == "__main__":
    raise SystemExit(main())
