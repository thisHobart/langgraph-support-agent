"""Chooses the chat model from environment variables.

SUPPORT_MODEL_PROVIDER = offline (default) | openai | azure
  openai: OPENAI_API_KEY, optional OPENAI_MODEL (default gpt-4o-mini)
  azure:  AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY, AZURE_OPENAI_DEPLOYMENT, optional OPENAI_API_VERSION
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from langchain_core.language_models import BaseChatModel

from support_agent.offline_model import OfflineSupportModel

OPENAI_DEFAULT_URL = "https://api.openai.com/v1"


class ModelDependencyMissing(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelSettings:
    provider: str
    model: str = ""
    base_url: str = ""
    api_key: str = field(default="", repr=False)

    @classmethod
    def from_environment(cls, provider: str | None = None) -> ModelSettings:
        provider = (provider or os.getenv("SUPPORT_MODEL_PROVIDER", "offline")).lower()
        if provider == "openai":
            return cls(
                provider,
                os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL") or OPENAI_DEFAULT_URL,
                os.getenv("OPENAI_API_KEY", ""),
            )
        if provider == "azure":
            return cls(provider, os.getenv("AZURE_OPENAI_DEPLOYMENT", ""), os.getenv("AZURE_OPENAI_ENDPOINT", ""))
        return cls(provider)


def get_model(
    provider: str | None = None, *, settings: ModelSettings | None = None, probe: bool = False
) -> BaseChatModel:
    settings = settings or ModelSettings.from_environment(provider)
    provider = settings.provider

    if provider == "offline":
        return OfflineSupportModel()

    try:
        from langchain_openai import AzureChatOpenAI, ChatOpenAI
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise ModelDependencyMissing("Install the OpenAI extra: pip install -e '.[openai]'") from exc

    if provider == "openai":
        options = {"timeout": 10, "max_retries": 0} if probe else {}
        return ChatOpenAI(
            model=settings.model,
            api_key=settings.api_key or None,
            base_url=settings.base_url or None,
            temperature=0,
            **options,
        )
    if provider == "azure":
        return AzureChatOpenAI(
            azure_deployment=os.environ["AZURE_OPENAI_DEPLOYMENT"],
            api_version=os.getenv("OPENAI_API_VERSION", "2024-10-21"),
            temperature=0,
        )
    raise ValueError(f"Unknown SUPPORT_MODEL_PROVIDER '{provider}'")
