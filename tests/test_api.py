from fastapi.testclient import TestClient

from support_agent.api import create_app
from support_agent.offline_model import OfflineSupportModel
from support_agent.service import SupportService

STAFF = {"X-Staff-Key": "test-key"}
CUSTOMER = {"X-Customer-Id": "C100"}


def client() -> TestClient:
    return TestClient(create_app(SupportService(model=OfflineSupportModel()), staff_key="test-key"))


def test_web_workbench_serves_both_views_and_assets():
    c = client()
    page = c.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert 'id="customer-panel"' in page.text
    assert 'id="staff-panel"' in page.text
    for path, content_type in (("/static/styles.css", "text/css"), ("/static/app.js", "javascript")):
        assert f'"{path}"' in page.text
        asset = c.get(path)
        assert asset.status_code == 200
        assert content_type in asset.headers["content-type"]


def test_chat_and_history():
    c = client()
    reply = c.post("/chat", json={"message": "Where is order 1002?"}, headers={"X-Customer-Id": "C100"}).json()

    assert reply["status"] == "answered"
    history = c.get(f"/chat/{reply['thread_id']}", headers={"X-Customer-Id": "C100"}).json()
    assert history[0] == {"role": "customer", "text": "Where is order 1002?"}
    assert c.get(f"/chat/{reply['thread_id']}", headers={"X-Customer-Id": "C200"}).status_code == 404


def test_refund_approval_flow_over_http():
    c = client()
    waiting = c.post(
        "/chat", json={"message": "Refund order 1001, it's damaged"}, headers={"X-Customer-Id": "C100"}
    ).json()
    assert waiting["status"] == "awaiting_approval"
    state_path = f"/chat/{waiting['thread_id']}/state"
    pending = c.get(state_path, headers=CUSTOMER).json()
    assert pending["status"] == "awaiting_approval"
    assert pending["approval"] == {"order_id": "1001", "amount": "89.00", "currency": "EUR"}
    assert c.get(state_path, headers={"X-Customer-Id": "C200"}).status_code == 404

    queue = c.get("/approvals", headers=STAFF).json()
    assert queue[0]["thread_id"] == waiting["thread_id"]

    done = c.post(f"/approvals/{waiting['thread_id']}", json={"approved": True, "reviewer": "maria"}, headers=STAFF)
    assert "refunded 89.00 EUR" in done.json()["reply"]
    result = c.get(state_path, headers=CUSTOMER).json()
    assert result["status"] == "answered"
    assert result["approval"] is None
    assert result["messages"][-1] == {"role": "assistant", "text": done.json()["reply"]}
    assert c.get("/approvals", headers=STAFF).json() == []


def test_customer_can_read_a_denied_refund_with_the_reviewer_note():
    c = client()
    waiting = c.post("/chat", json={"message": "Refund order 1001, it's damaged"}, headers=CUSTOMER).json()
    thread = waiting["thread_id"]
    decision = {"approved": False, "reviewer": "maria", "note": "Photo needed first."}
    assert c.post(f"/approvals/{thread}", json=decision, headers=STAFF).status_code == 200
    result = c.get(f"/chat/{thread}/state", headers=CUSTOMER).json()
    assert result["status"] == "answered"
    assert result["approval"] is None
    assert "Photo needed first." in result["messages"][-1]["text"]


def test_staff_endpoints_need_the_staff_key():
    c = client()
    assert c.get("/approvals", headers={"X-Staff-Key": "wrong"}).status_code == 401
    assert c.get("/approvals").status_code == 422


def test_unknown_customers_are_rejected():
    assert client().post("/chat", json={"message": "hi"}, headers={"X-Customer-Id": "C999"}).status_code == 401


def test_all_offline_scenarios_pass():
    from support_agent.evaluate import run_scenarios

    failed = [r["name"] for r in run_scenarios("offline") if not r["passed"]]
    assert not failed
