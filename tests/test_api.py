import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from support_agent.api import create_app
from support_agent.models import DEEPSEEK_DEFAULT_MODEL, DEEPSEEK_DEFAULT_URL, ModelSettings
from support_agent.offline_model import OfflineSupportModel
from support_agent.service import SupportService

STAFF = {"X-Staff-Key": "test-key"}
CUSTOMER = {"X-Customer-Id": "C100"}


def client() -> TestClient:
    return TestClient(create_app(SupportService(model=OfflineSupportModel()), staff_key="test-key"))


@pytest.fixture(autouse=True)
def local_model_settings_file(tmp_path, monkeypatch):
    path = tmp_path / ".model-settings.local.json"
    monkeypatch.setattr("support_agent.api.MODEL_SETTINGS_FILE", path)
    return path


def test_web_workbench_serves_views_and_assets():
    c = client()
    page = c.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert 'id="customer-panel"' in page.text
    assert 'id="staff-panel"' in page.text
    assert 'id="model-panel"' in page.text
    assert 'id="model-staff-key"' not in page.text
    assert 'id="load-model-settings"' not in page.text
    assert '<option value="offline">' not in page.text
    assert '第三方接口' in page.text
    assert 'DeepSeek 官方接口' in page.text
    assert 'id="fetch-models"' in page.text
    assert 'id="available-models"' in page.text
    assert "莉娜·菲舍尔 · C100" in page.text
    assert "汤姆·贝格 · C200" in page.text
    for path, content_type in (
        ("/favicon.ico", "image/vnd.microsoft.icon"),
        ("/static/styles.css?v=2", "text/css"),
        ("/static/app.js?v=10", "javascript"),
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
    current = c.get(path)
    assert current.status_code == 200
    assert current.json()["provider"] == "offline"
    assert "test-secret" not in c.post(path, json={"api_key": "test-secret"}).text
    assert c.post(path + "/test", json=config).status_code == 200
    assert calls[-1] == (ModelSettings("openai", "tool-model", "https://model.example/v1", "test-secret"), True)
    assert c.get(path).json()["provider"] == "offline"

    saved = c.post(path, json=config)
    assert saved.status_code == 200
    assert saved.json() == {
        "provider": "openai", "base_url": config["base_url"], "model": "tool-model", "has_api_key": True,
    }
    assert c.get(path).json() == saved.json()

    assert c.post(path, json={**config, "api_key": "", "model": "another-model"}).status_code == 200
    assert calls[-1][0].api_key == "test-secret"
    assert c.post(
        path, json={**config, "base_url": "https://other.example/v1", "api_key": ""}
    ).status_code == 400
    reply = c.post("/chat", headers=CUSTOMER, json={"message": "Hello"}).json()
    assert reply["reply"] == "Response from the configured model."

    assert c.post(path, json={"provider": "offline"}).status_code == 200
    assert c.get(f"/chat/{reply['thread_id']}", headers=CUSTOMER).json()[1]["text"] == reply["reply"]


def test_saved_model_and_key_are_reloaded_on_startup(local_model_settings_file, monkeypatch):
    monkeypatch.setenv("SUPPORT_MODEL_PROVIDER", "offline")
    monkeypatch.delenv("SUPPORT_DB", raising=False)
    built = []

    class SavedModel(OfflineSupportModel):
        def invoke(self, *args, **kwargs):
            return AIMessage(content="Reply from the saved model.")

    def build_model(*, settings, probe=False):
        built.append(settings)
        return OfflineSupportModel() if settings.provider == "offline" else SavedModel()

    monkeypatch.setattr("support_agent.api.get_model", build_model)
    path = "/model-settings"
    config = {
        "provider": "openai", "model": "saved-model", "base_url": "https://model.example/v1", "api_key": "local-key",
    }
    assert not local_model_settings_file.exists()
    with TestClient(create_app()) as first:
        assert first.post(path + "/test", json=config).status_code == 200
        assert not local_model_settings_file.exists()
        assert first.post(path, json=config).status_code == 200

    assert local_model_settings_file.is_file()
    with TestClient(create_app()) as restarted:
        active = restarted.get(path).json()
        assert active == {
            "provider": "openai", "model": "saved-model", "base_url": config["base_url"], "has_api_key": True,
        }
        assert built[-1] == ModelSettings(**config)
        response = restarted.post("/chat", headers=CUSTOMER, json={"message": "Hello"})
        assert response.json()["reply"] == "Reply from the saved model."
        assert restarted.post(path + "/test", json={**config, "api_key": ""}).status_code == 200
        assert built[-1].api_key == "local-key"


def test_failed_config_replace_keeps_the_previous_model_and_file(local_model_settings_file, monkeypatch):
    monkeypatch.setenv("SUPPORT_MODEL_PROVIDER", "offline")
    monkeypatch.setattr("support_agent.api.get_model", lambda **kwargs: OfflineSupportModel())
    c = client()
    path = "/model-settings"
    config = {"provider": "deepseek", "model": "first-model", "api_key": "local-key"}
    saved = c.post(path, json=config)
    assert saved.status_code == 200
    original = local_model_settings_file.read_bytes()

    def fail_replace(source, target):
        raise PermissionError("fixture cannot replace the configuration")

    monkeypatch.setattr(type(local_model_settings_file), "replace", fail_replace)
    result = c.post(path, json={**config, "model": "second-model"})
    assert result.status_code == 500
    assert c.get(path).json() == saved.json()
    assert local_model_settings_file.read_bytes() == original
    assert list(local_model_settings_file.parent.iterdir()) == [local_model_settings_file]


def test_deepseek_settings_use_the_official_endpoint_and_a_separate_key(monkeypatch):
    monkeypatch.setenv("SUPPORT_MODEL_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_BASE", DEEPSEEK_DEFAULT_URL)
    monkeypatch.setenv("OPENAI_API_KEY", "third-party-key")
    calls = []

    def build_model(*, settings, probe=False):
        calls.append((settings, probe))
        return OfflineSupportModel()

    monkeypatch.setattr("support_agent.api.get_model", build_model)
    c = client()
    path = "/model-settings"
    config = {"provider": "deepseek", "base_url": "https://other.example/v1"}
    assert c.post(path, json=config).status_code == 400

    config["api_key"] = "deepseek-test-key"
    settings = ModelSettings("deepseek", DEEPSEEK_DEFAULT_MODEL, DEEPSEEK_DEFAULT_URL, "deepseek-test-key")
    assert c.post(path + "/test", json=config).status_code == 200
    assert calls[-1] == (settings, True)
    saved = c.post(path, json=config)
    assert saved.status_code == 200
    assert saved.json() == {
        "provider": "deepseek", "model": DEEPSEEK_DEFAULT_MODEL, "base_url": DEEPSEEK_DEFAULT_URL, "has_api_key": True,
    }
    assert calls[-1] == (settings, False)
    third_party = {"provider": "openai", "base_url": DEEPSEEK_DEFAULT_URL, "model": "other"}
    assert c.post(path, json=third_party).status_code == 400


def test_fetch_models_uses_draft_settings_without_changing_the_active_model(monkeypatch):
    monkeypatch.setenv("SUPPORT_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "configured-key")
    calls = []

    def fetch_models(settings):
        calls.append(settings)
        if settings.api_key == "bad-key":
            raise ValueError("upstream returned bad-key")
        return ["support-model-a", "support-model-b"]

    monkeypatch.setattr("support_agent.api.fetch_models", fetch_models)
    c = client()
    path = "/model-settings/models"
    active_config = c.get("/model-settings").json()
    payload = {"provider": "openai", "base_url": "https://model.example/v1", "api_key": "draft-key"}
    result = c.post(path, json=payload)
    assert result.status_code == 200
    assert result.json() == {"models": ["support-model-a", "support-model-b"]}
    assert calls[-1] == ModelSettings("openai", "", "https://model.example/v1", "draft-key")
    assert c.get("/model-settings").json() == active_config

    result = c.post(path, json={"provider": "deepseek", "base_url": "https://other.example/v1"})
    assert result.status_code == 200
    assert calls[-1] == ModelSettings("deepseek", DEEPSEEK_DEFAULT_MODEL, DEEPSEEK_DEFAULT_URL, "configured-key")

    failed = c.post(path, json={**payload, "api_key": "bad-key"})
    assert failed.status_code == 502
    assert "手动输入模型 ID" in failed.json()["detail"]
    assert "bad-key" not in failed.text


@pytest.mark.parametrize(
    ("upstream_status", "expected"),
    [(None, "没有返回文本"), (401, "拒绝了 API 密钥"), (404, "请核对 Base URL 和模型 ID")],
)
def test_connection_probe_reports_empty_replies_and_provider_errors(monkeypatch, upstream_status, expected):
    monkeypatch.setenv("SUPPORT_MODEL_PROVIDER", "offline")

    class ProviderError(RuntimeError):
        status_code = upstream_status

    class ProbeModel(OfflineSupportModel):
        def invoke(self, *args, **kwargs):
            if upstream_status:
                raise ProviderError("upstream diagnostic containing test-secret")
            return AIMessage(content="  ")

    monkeypatch.setattr("support_agent.api.get_model", lambda **kwargs: ProbeModel())
    c = client()
    result = c.post(
        "/model-settings/test",
        json={"provider": "openai", "base_url": "https://model.example/v1", "api_key": "test-secret", "model": "demo"},
    )
    assert result.status_code == 502
    assert expected in result.json()["detail"]
    assert "test-secret" not in result.text
    assert c.get("/model-settings").json()["provider"] == "offline"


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
    decision = {"approved": True, "reviewer": "maria"}
    assert c.post("/approvals/example", headers={"X-Staff-Key": "wrong"}, json=decision).status_code == 401
    assert c.post("/approvals/example", json=decision).status_code == 422


def test_unknown_customers_are_rejected():
    assert client().post("/chat", json={"message": "hi"}, headers={"X-Customer-Id": "C999"}).status_code == 401


def test_all_offline_scenarios_pass():
    from support_agent.evaluate import run_scenarios

    failed = [r["name"] for r in run_scenarios("offline") if not r["passed"]]
    assert not failed
