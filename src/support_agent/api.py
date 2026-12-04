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
import os
from dataclasses import asdict
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr

from support_agent.models import OPENAI_DEFAULT_URL, ModelDependencyMissing, ModelSettings, get_model
from support_agent.service import ConversationError, SupportService

WEB_DIR = Path(__file__).with_name("web")


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    thread_id: str | None = Field(default=None, max_length=64)


class ApprovalDecision(BaseModel):
    approved: bool
    reviewer: str = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)


class ModelSettingsRequest(BaseModel):
    provider: Literal["offline", "openai"]
    model: str = Field(default="", max_length=200)
    base_url: str = Field(default="", max_length=2000)
    api_key: SecretStr = Field(default=SecretStr(""), max_length=1000)

    def resolve(self, current: ModelSettings) -> ModelSettings:
        if self.provider == "offline":
            return ModelSettings("offline")
        model = self.model.strip()
        if not model:
            raise HTTPException(400, "请输入模型 ID。")
        base_url = self.base_url.strip().rstrip("/") or OPENAI_DEFAULT_URL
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
        if not api_key and current.provider == "openai" and base_url == current.base_url.rstrip("/"):
            api_key = current.api_key
        if not api_key:
            raise HTTPException(400, "请输入该接口地址的 API 密钥。")
        return ModelSettings("openai", model, base_url, api_key)


def public_model_settings(settings: ModelSettings) -> dict:
    return {
        "provider": settings.provider,
        "model": settings.model,
        "base_url": settings.base_url,
        "has_api_key": bool(settings.api_key),
    }


def create_app(service: SupportService | None = None, staff_key: str | None = None) -> FastAPI:
    service = service or SupportService(db_path=os.getenv("SUPPORT_DB"))
    staff_key = staff_key or os.getenv("STAFF_API_KEY", "dev-staff-key")
    model_settings = ModelSettings.from_environment()
    model_settings_lock = Lock()
    app = FastAPI(title="Support agent API", version="0.1.0")
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        if request.url.path in {"/model-settings", "/model-settings/test"}:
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

    @app.get("/model-settings", dependencies=[Depends(staff)])
    def read_model_settings() -> dict:
        with model_settings_lock:
            return public_model_settings(model_settings)

    @app.post("/model-settings", dependencies=[Depends(staff)])
    def save_model_settings(request: ModelSettingsRequest) -> dict:
        nonlocal model_settings
        with model_settings_lock:
            settings = request.resolve(model_settings)
            try:
                service.set_model(get_model(settings=settings))
            except ModelDependencyMissing as exc:
                raise HTTPException(503, "请先安装 OpenAI 接入依赖，再重启后端。") from exc
            except ValueError as exc:
                raise HTTPException(400, "无法加载模型配置，请核对接口地址和模型 ID。") from exc
            model_settings = settings
            return public_model_settings(settings)

    @app.post("/model-settings/test", dependencies=[Depends(staff)])
    def test_model_settings(request: ModelSettingsRequest) -> dict:
        with model_settings_lock:
            settings = request.resolve(model_settings)
        if settings.provider == "offline":
            return {"message": "本地离线模式可用。"}
        try:
            model = get_model(settings=settings, probe=True)
            model.invoke("Reply with OK.", max_tokens=16)
        except ModelDependencyMissing as exc:
            raise HTTPException(503, "请先安装 OpenAI 接入依赖，再重启后端。") from exc
        except Exception:
            raise HTTPException(502, "连接测试失败，请核对接口地址、API 密钥和模型 ID。") from None
        return {"message": "连接成功，模型已响应。"}

    return app


app = create_app()
