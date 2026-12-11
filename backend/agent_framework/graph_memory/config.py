"""Memory v2 configuration.

All cloud and graph settings live here so the rest of the application never
needs to know Graphiti's provider-specific constructor details.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

MODES = ("off", "shadow", "read", "primary")


def _env(name: str, default: str = "") -> str:
    return str(os.environ.get(name, default) or "").strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    return int(raw) if raw else default


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    return float(raw) if raw else default


@dataclass(frozen=True)
class GraphMemoryConfig:
    mode: str = "off"

    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_temperature: float = 0.0
    llm_timeout: float = 120.0
    llm_api_style: str = "chat"
    llm_structured_output: str = "json_schema"

    embed_base_url: str = ""
    embed_api_key: str = ""
    embed_model: str = ""
    embed_dim: int = 1024

    sync_interval_seconds: float = 15.0
    sync_batch_size: int = 20
    retry_delay_seconds: float = 60.0
    processing_timeout_seconds: float = 300.0

    falkor_host: str = "memory-graph"
    falkor_port: int = 6379
    falkor_password: str = ""
    falkor_database: str = "default_db"
    max_coroutines: int = 4
    context_bytes: int = 1536
    recall_bytes: int = 12000

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"GRAPH_MEMORY_MODE={self.mode!r}，仅支持 {MODES}")
        if self.llm_api_style not in ("chat", "responses"):
            raise ValueError(
                f"GRAPH_MEMORY_LLM_API_STYLE={self.llm_api_style!r}，"
                "仅支持 ('chat', 'responses')")
        if self.llm_structured_output not in ("json_schema", "json_object"):
            raise ValueError(
                f"GRAPH_MEMORY_LLM_STRUCTURED_OUTPUT={self.llm_structured_output!r}，"
                "仅支持 ('json_schema', 'json_object')")

    @classmethod
    def from_env(cls) -> "GraphMemoryConfig":
        mode = _env("GRAPH_MEMORY_MODE", "off").lower() or "off"
        return cls(
            mode=mode,
            llm_base_url=_env("GRAPH_MEMORY_LLM_BASE_URL"),
            llm_api_key=_env("GRAPH_MEMORY_LLM_API_KEY"),
            llm_model=_env("GRAPH_MEMORY_LLM_MODEL"),
            llm_temperature=_env_float("GRAPH_MEMORY_LLM_TEMPERATURE", 0.0),
            llm_timeout=_env_float("GRAPH_MEMORY_LLM_TIMEOUT", 120.0),
            llm_api_style=_env("GRAPH_MEMORY_LLM_API_STYLE", "chat").lower(),
            llm_structured_output=_env(
                "GRAPH_MEMORY_LLM_STRUCTURED_OUTPUT", "json_schema").lower(),
            embed_base_url=_env("GRAPH_MEMORY_EMBED_BASE_URL"),
            embed_api_key=_env("GRAPH_MEMORY_EMBED_API_KEY"),
            embed_model=_env("GRAPH_MEMORY_EMBED_MODEL"),
            embed_dim=_env_int("GRAPH_MEMORY_EMBED_DIM", 1024),
            sync_interval_seconds=max(
                0.0, _env_float("GRAPH_MEMORY_SYNC_INTERVAL_SECONDS", 15.0)),
            sync_batch_size=max(1, _env_int("GRAPH_MEMORY_SYNC_BATCH_SIZE", 20)),
            retry_delay_seconds=max(
                0.0, _env_float("GRAPH_MEMORY_RETRY_DELAY_SECONDS", 60.0)),
            processing_timeout_seconds=max(
                1.0, _env_float("GRAPH_MEMORY_PROCESSING_TIMEOUT_SECONDS", 300.0)),
            falkor_host=_env("GRAPH_MEMORY_FALKOR_HOST", "memory-graph"),
            falkor_port=_env_int("GRAPH_MEMORY_FALKOR_PORT", 6379),
            falkor_password=_env("GRAPH_MEMORY_FALKOR_PASSWORD"),
            falkor_database=_env("GRAPH_MEMORY_FALKOR_DATABASE", "default_db"),
            max_coroutines=max(1, _env_int("GRAPH_MEMORY_MAX_COROUTINES", 4)),
            context_bytes=max(256, _env_int("GRAPH_MEMORY_CONTEXT_BYTES", 1536)),
            recall_bytes=max(1024, _env_int("GRAPH_MEMORY_RECALL_BYTES", 12000)),
        )

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    @property
    def injects_context(self) -> bool:
        return self.mode in ("read", "primary")

    @property
    def uses_legacy_memory(self) -> bool:
        return self.mode != "primary"

    @property
    def cloud_ready(self) -> bool:
        return bool(
            self.llm_base_url
            and self.llm_api_key
            and self.llm_model
            and self.embed_base_url
            and self.embed_api_key
            and self.embed_model
            and self.embed_dim > 0
        )

    @property
    def graphiti_ready(self) -> bool:
        return self.enabled and self.cloud_ready and bool(self.falkor_host)

    def public_status(self) -> dict[str, Any]:
        """Safe status for diagnostics; never returns API keys."""
        return {
            "mode": self.mode,
            "enabled": self.enabled,
            "injects_context": self.injects_context,
            "uses_legacy_memory": self.uses_legacy_memory,
            "cloud_ready": self.cloud_ready,
            "graphiti_ready": self.graphiti_ready,
            "llm_model": self.llm_model,
            "llm_api_style": self.llm_api_style,
            "llm_structured_output": self.llm_structured_output,
            "llm_timeout": self.llm_timeout,
            "embed_model": self.embed_model,
            "embed_dim": self.embed_dim,
            "falkor_host": self.falkor_host,
            "falkor_port": self.falkor_port,
            "falkor_database": self.falkor_database,
            "sync_interval_seconds": self.sync_interval_seconds,
            "sync_batch_size": self.sync_batch_size,
            "retry_delay_seconds": self.retry_delay_seconds,
            "processing_timeout_seconds": self.processing_timeout_seconds,
            "context_bytes": self.context_bytes,
            "recall_bytes": self.recall_bytes,
        }
