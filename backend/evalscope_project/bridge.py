"""Bridge-backed LLM construction for project evaluation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable


class BridgeConfigurationError(RuntimeError):
    """Project evaluation bridge environment is incomplete."""


@dataclass(frozen=True)
class BridgeLLMConfig:
    base_url: str
    api_key: str
    model: str

    @classmethod
    def from_env(cls) -> "BridgeLLMConfig":
        if os.getenv("PROJECT_EVAL_MODE") != "1":
            raise BridgeConfigurationError(
                "PROJECT_EVAL_MODE must be 1 for project evaluation")
        base_url = os.getenv("OPENAI_BASE_URL", "").strip().rstrip("/")
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        model = os.getenv("OPENAI_MODEL", "").strip()
        missing = [
            name for name, value in (
                ("OPENAI_BASE_URL", base_url),
                ("OPENAI_API_KEY", api_key),
                ("OPENAI_MODEL", model),
            )
            if not value
        ]
        if missing:
            raise BridgeConfigurationError(
                f"missing bridge environment: {missing}")
        if not base_url.endswith("/openai/v1"):
            raise BridgeConfigurationError(
                "OPENAI_BASE_URL must point to EvalScope "
                f"<bridge>/openai/v1, got {base_url!r}")
        return cls(base_url=base_url, api_key=api_key, model=model)


def build_bridge_llm(
    config: BridgeLLMConfig | None = None,
    *,
    async_openai_factory: Callable[..., Any] | None = None,
    compat_client_factory: Callable[..., Any] | None = None,
) -> Any:
    """Build the project LLM client without reading production secrets."""
    cfg = config or BridgeLLMConfig.from_env()
    if async_openai_factory is None:
        from openai import AsyncOpenAI
        async_openai_factory = AsyncOpenAI
    if compat_client_factory is None:
        from agent_framework.llm_openai import OpenAICompatClient
        compat_client_factory = OpenAICompatClient
    client = async_openai_factory(
        api_key=cfg.api_key,
        base_url=cfg.base_url,
    )
    return compat_client_factory(
        model=cfg.model,
        base_url=cfg.base_url,
        api_key=cfg.api_key,
        client=client,
    )
