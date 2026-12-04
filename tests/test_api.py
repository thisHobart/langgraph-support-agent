import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from support_agent.api import create_app
from support_agent.models import ModelSettings
from support_agent.offline_model import OfflineSupportModel
from support_agent.service import SupportService

STAFF = {"X-Staff-Key": "test-key"}
CUSTOMER = {"X-Customer-Id": "C100"}


def client() -> TestClient:
    return TestClient(create_app(SupportService(model=OfflineSupportModel()), staff_key="test-key"))


def test_web_workbench_serves_views_and_assets():
    c = client()
    page = c.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert 'id="customer-panel"' in page.text
    assert 'id="staff-panel"' in page.text
    assert 'id="model-panel"' in page.text
    assert "莉娜·菲舍尔 · C100" in page.text
    assert "汤姆·贝格 · C200" in page.text
    for path, content_type in (
        ("/favicon.ico", "image/vnd.microsoft.icon"),
        ("/static/styles.css", "text/css"),
        ("/static/app.js?v=6", "javascript"),
    ):
        assert f'"{path}"' in page.text
        asset = c.get(path)
        assert asset.status_code == 200
        assert content_type in asset.headers["content-type"]


def test_model_settings_apply_to_chats_and_never_return_the_key(monkeypatch):
    monkeypatch.setenv("SUPPORT_MODEL_PROVIDER", "offline")
    calls = []

    class ConfiguredModel(OfflineSupportModel):
        def invoke(self, *args, **kwargs):
            return AIMessage(content="Response from the configured model.")

    def build_model(*, settings, probe=False):
        calls.append((settings, probe))
        return OfflineSupportModel() if settings.provider == "offline" else ConfiguredModel()

    monkeypatch.setattr("support_agent.api.get_model", build_model)
    c = client()
    config = {
        "provider": "openai", "base_url": "https://model.example/v1", "model": "tool-model", "api_key": "test-secret",
    }
    path = "/model-settings"
    assert c.get(path).status_code == 422
    assert c.post(path, headers={"X-Staff-Key": "wrong"}, json=config).status_code == 401
    assert "test-secret" not in c.post(path, headers=STAFF, json={"api_key": "test-secret"}).text
    assert c.post(path + "/test", headers=STAFF, json=config).status_code == 200
    assert calls[-1] == (ModelSettings("openai", "tool-model", "https://model.example/v1", "test-secret"), True)
    assert c.get(path, headers=STAFF).json()["provider"] == "offline"

    saved = c.post(path, headers=STAFF, json=config)
    assert saved.status_code == 200
    assert saved.json() == {
        "provider": "openai", "base_url": config["base_url"], "model": "tool-model", "has_api_key": True,
    }
    assert c.get(path, headers=STAFF).json() == saved.json()

    assert c.post(path, headers=STAFF, json={**config, "api_key": "", "model": "another-model"}).status_code == 200
    assert calls[-1][0].api_key == "test-secret"
    assert c.post(
        path, headers=STAFF, json={**config, "base_url": "https://other.example/v1", "api_key": ""}
    ).status_code == 400
    reply = c.post("/chat", headers=CUSTOMER, json={"message": "Hello"}).json()
    assert reply["reply"] == "Response from the configured model."

    assert c.post(path, headers=STAFF, json={"provider": "offline"}).status_code == 200
    assert c.get(f"/chat/{reply['thread_id']}", headers=CUSTOMER).json()[1]["text"] == reply["reply"]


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
    assert queue[0]["item_zh"] == "通勤骑行头盔"

    done = c.post(f"/approvals/{waiting['thread_id']}", json={"approved": True, "reviewer": "maria"}, headers=STAFF)
    assert "refunded 89.00 EUR" in done.json()["reply"]
    assert done.json()["review_outcome"] == "refunded"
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
    reviewed = c.post(f"/approvals/{thread}", json=decision, headers=STAFF)
    assert reviewed.status_code == 200
    assert reviewed.json()["review_outcome"] == "denied"
    result = c.get(f"/chat/{thread}/state", headers=CUSTOMER).json()
    assert result["status"] == "answered"
    assert result["approval"] is None
    assert "Photo needed first." in result["messages"][-1]["text"]


@pytest.mark.parametrize(
    ("question", "tool", "expected"),
    [
        ("请问订单 1002 的物流进度怎么样了？", "track_shipment", "物流单号为 TRK-88213"),
        ("请问电动自行车的保修期有多长？", "search_policies", "保修期为 2 年"),
    ],
)
def test_chinese_web_examples_return_chinese_answers(question, tool, expected):
    result = client().post("/chat", json={"message": question}, headers=CUSTOMER).json()

    assert result["tools_used"] == [tool]
    assert expected in result["reply"]


@pytest.mark.parametrize("approved", [True, False])
def test_chinese_refund_and_review_reply_survive_restart(tmp_path, approved):
    db_path = str(tmp_path / "support.db")
    service = SupportService(model=OfflineSupportModel(), db_path=db_path)
    c = TestClient(create_app(service, staff_key="test-key"))
    question = "订单 1001 收到时商品已损坏，请帮我申请退款。"
    result = c.post("/chat", json={"message": question}, headers=CUSTOMER).json()
    assert result["status"] == "awaiting_approval"
    assert "89.00 欧元" in result["reply"]
    service.store.close()

    restarted = SupportService(model=OfflineSupportModel(), db_path=db_path)
    c = TestClient(create_app(restarted, staff_key="test-key"))
    thread = result["thread_id"]
    assert c.get("/approvals", headers=STAFF).json()[0]["item_zh"] == "通勤骑行头盔"
    decision = {"approved": approved, "reviewer": "审核员", "note": "请先提供商品照片。"}
    reviewed = c.post(f"/approvals/{thread}", json=decision, headers=STAFF).json()
    expected = "已退款 89.00 欧元" if approved else "退款申请未通过。请先提供商品照片。"
    assert expected in reviewed["reply"]
    assert c.get(f"/chat/{thread}/state", headers=CUSTOMER).json()["messages"][-1]["text"] == reviewed["reply"]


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
