"""HTTP API.

Customers:  POST /chat, GET /chat/{thread_id}         identified by the X-Customer-Id header
Staff:      GET /approvals, POST /approvals/{thread_id}  require the X-Staff-Key header

The headers stand in for real authentication (a session or JWT for customers, SSO for staff). What
matters is that the customer id comes from the verified identity and is passed to the tools through
the run's config, never through the conversation.

Run: uvicorn support_agent.api:app --reload
"""

# No "from __future__ import annotations" here: FastAPI must resolve the Depends() inside create_app at runtime.
import hmac
import json
import logging
import os
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr

from support_agent.agent_loop import AgentLoop
from support_agent.models import (
    DEEPSEEK_DEFAULT_MODEL,
    DEEPSEEK_DEFAULT_URL,
    OPENAI_DEFAULT_URL,
    ModelDependencyMissing,
    ModelSettings,
    fetch_models,
    get_model,
)
from support_agent.service import ConversationError, SupportService, default_data_dir

WEB_DIR = Path(__file__).with_name("web")
MODEL_SETTINGS_FILE = default_data_dir().parent / ".model-settings.local.json"
logger = logging.getLogger(__name__)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    thread_id: str | None = Field(default=None, max_length=64)


class ApprovalDecision(BaseModel):
    approved: bool
    reviewer: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)


class ModelSettingsRequest(BaseModel):
    provider: Literal["offline", "openai", "deepseek"]
    model: str = Field(default="", max_length=200)
    base_url: str = Field(default="", max_length=2000)
    api_key: SecretStr = Field(default=SecretStr(""), max_length=1000)

    def resolve(self, current: ModelSettings, *, require_model: bool = True) -> ModelSettings:
        if self.provider == "offline":
            return ModelSettings("offline")
        model = self.model.strip()
        if self.provider == "deepseek":
            model = model or DEEPSEEK_DEFAULT_MODEL
        if require_model and not model:
            raise HTTPException(400, "请输入模型 ID。")
        base_url = self.base_url.strip().rstrip("/") or OPENAI_DEFAULT_URL
        if self.provider == "deepseek":
            base_url = DEEPSEEK_DEFAULT_URL
        try:
            url = urlsplit(base_url)
            valid = url.scheme in {"http", "https"} and url.hostname and not (
                url.username is not None or url.query or url.fragment or any(char.isspace() for char in base_url)
            )
            _ = url.port
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(400, "请输入有效的 HTTP 或 HTTPS 接口地址。")
        api_key = self.api_key.get_secret_value().strip()
        if not api_key and self.provider == current.provider and base_url == current.base_url.rstrip("/"):
            api_key = current.api_key
        if not api_key:
            raise HTTPException(400, "请输入该接口地址的 API 密钥。")
        return ModelSettings(self.provider, model, base_url, api_key)


def load_model_settings(path: Path) -> ModelSettings:
    startup = ModelSettings.from_environment()
    try:
        return ModelSettingsRequest.model_validate_json(path.read_text(encoding="utf-8")).resolve(startup)
    except FileNotFoundError:
        return startup
    except (OSError, ValueError, HTTPException):
        logger.warning("Could not load model settings from %s. Using the startup environment.", path)
        return startup


def write_model_settings(path: Path, settings: ModelSettings) -> None:
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f"{path.name}.", suffix=".tmp", delete=False,
        ) as output:
            temporary_path = Path(output.name)
            json.dump(asdict(settings), output, ensure_ascii=False, indent=2)
            output.write("\n")
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def public_model_settings(settings: ModelSettings) -> dict:
    return {
        "provider": settings.provider,
        "model": settings.model,
        "base_url": settings.base_url,
        "has_api_key": bool(settings.api_key),
    }


def model_upstream_error(exc: Exception, *, missing: str, fallback: str) -> HTTPException:
    messages = {
        401: "服务商拒绝了 API 密钥，请核对后重试。",
        403: "服务商拒绝访问，请核对 API 密钥和账号权限。",
        404: missing,
        429: "服务商限制了请求，请检查账号额度或稍后重试。",
    }
    return HTTPException(502, messages.get(getattr(exc, "status_code", None), fallback))


def create_app(
    service: SupportService | None = None, staff_key: str | None = None, *, settings_path: Path | None = None,
) -> FastAPI:
    settings_path = settings_path or MODEL_SETTINGS_FILE
    model_settings = load_model_settings(settings_path)
    service = service or SupportService(model=get_model(settings=model_settings), db_path=os.getenv("SUPPORT_DB"))
    staff_key = staff_key or os.getenv("STAFF_API_KEY", "dev-staff-key")
    model_settings_lock = Lock()
    app = FastAPI(title="Support agent API", version="0.1.0")
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        if request.url.path in {"/model-settings", "/model-settings/test", "/model-settings/models"}:
            return JSONResponse({"detail": "配置格式有误，请检查填写内容。"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    def customer(x_customer_id: Annotated[str, Header()]) -> str:
        return x_customer_id

    def staff(x_staff_key: Annotated[str, Header()]) -> None:
        if not hmac.compare_digest(x_staff_key, staff_key):
            raise HTTPException(status_code=401, detail="Invalid staff key.")

    def run(action):
        try:
            return asdict(action())
        except ConversationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    @app.get("/", include_in_schema=False)
    def workbench() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(WEB_DIR / "favicon.ico", media_type="image/vnd.microsoft.icon")

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.post("/chat")
    def chat(request: ChatRequest, customer_id: Annotated[str, Depends(customer)]) -> dict:
        return run(lambda: service.chat(customer_id, request.message, request.thread_id))

    @app.get("/chat/{thread_id}")
    def history(thread_id: str, customer_id: Annotated[str, Depends(customer)]) -> list[dict]:
        try:
            return service.history(customer_id, thread_id)
        except ConversationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    @app.get("/chat/{thread_id}/state")
    def conversation_state(thread_id: str, customer_id: Annotated[str, Depends(customer)]) -> dict:
        try:
            return service.conversation_state(customer_id, thread_id)
        except ConversationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    @app.get("/approvals", dependencies=[Depends(staff)])
    def approvals() -> list[dict]:
        return service.pending_approvals()

    @app.post("/approvals/{thread_id}", dependencies=[Depends(staff)])
    def decide(thread_id: str, decision: ApprovalDecision) -> dict:
        return run(lambda: service.resolve_approval(thread_id, decision.approved, decision.reviewer, decision.note))

    @app.get("/model-settings")
    def read_model_settings() -> dict:
        with model_settings_lock:
            return public_model_settings(model_settings)

    @app.post("/model-settings/models")
    def list_model_options(request: ModelSettingsRequest) -> dict[str, list[str]]:
        if request.provider == "offline":
            raise HTTPException(400, "请选择第三方接口或 DeepSeek 官方接口。")
        if request.provider == "openai" and not request.base_url.strip():
            raise HTTPException(400, "请输入第三方接口地址。")
        with model_settings_lock:
            settings = request.resolve(model_settings, require_model=False)
        try:
            return {"models": fetch_models(settings)}
        except ModelDependencyMissing as exc:
            raise HTTPException(503, "请先安装 OpenAI 接入依赖，再重启后端。") from exc
        except Exception as exc:
            raise model_upstream_error(
                exc,
                missing="服务商的模型列表接口返回 404。请核对 Base URL，或手动输入模型 ID。",
                fallback="获取模型失败，请核对接口地址和 API 密钥，或手动输入模型 ID。",
            ) from None

    @app.post("/model-settings")
    def save_model_settings(request: ModelSettingsRequest) -> dict:
        nonlocal model_settings
        with model_settings_lock:
            settings = request.resolve(model_settings)
            try:
                agent = AgentLoop(get_model(settings=settings), service.tools)
            except ModelDependencyMissing as exc:
                raise HTTPException(503, "请先安装 OpenAI 接入依赖，再重启后端。") from exc
            except ValueError as exc:
                raise HTTPException(400, "无法加载模型配置，请核对接口地址和模型 ID。") from exc
            try:
                write_model_settings(settings_path, settings)
            except OSError as exc:
                logger.warning("Could not save model settings to %s.", settings_path)
                raise HTTPException(500, "无法写入本地模型配置文件，请检查文件权限后重试。") from exc
            service.agent = agent
            model_settings = settings
            return public_model_settings(settings)

    @app.post("/model-settings/test")
    def test_model_settings(request: ModelSettingsRequest) -> dict:
        with model_settings_lock:
            settings = request.resolve(model_settings)
        if settings.provider == "offline":
            return {"message": "本地离线模式可用。"}
        try:
            model = get_model(settings=settings, probe=True)
            reply = model.invoke("Reply with OK.")
        except ModelDependencyMissing as exc:
            raise HTTPException(503, "请先安装 OpenAI 接入依赖，再重启后端。") from exc
        except Exception as exc:
            raise model_upstream_error(
                exc,
                missing="服务商返回 404。请核对 Base URL 和模型 ID。",
                fallback="连接测试失败，请核对接口地址、API 密钥和模型 ID。",
            ) from None
        if not reply.text.strip():
            raise HTTPException(502, "接口已响应，但模型没有返回文本。请核对模型 ID 或换一个模型测试。")
        return {"message": "连接成功，模型已响应。"}

    return app


app = create_app()
