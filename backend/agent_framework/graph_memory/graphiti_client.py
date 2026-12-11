"""Lazy Graphiti writer.

No Graphiti import happens at module import time. Existing installations can run
without requirements-memory.txt installed while GRAPH_MEMORY_MODE=off.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from .config import GraphMemoryConfig
from .events import MemoryEvent
from .ontology import (
    CUSTOM_EXTRACTION_INSTRUCTIONS,
    ENTITY_TYPES,
    IDENTITY_PROPERTIES,
)

logger = logging.getLogger(__name__)


def _first_json_document(text: str) -> str:
    """Return one complete JSON object/array and discard provider trailing text."""
    cleaned = str(text or "").lstrip("\ufeff").strip()
    try:
        json.loads(cleaned)
        return cleaned
    except json.JSONDecodeError:
        pass
    starts = [i for i in (cleaned.find("{"), cleaned.find("[")) if i >= 0]
    decoder = json.JSONDecoder()
    for start in sorted(starts):
        try:
            parsed, _end = decoder.raw_decode(cleaned[start:])
        except json.JSONDecodeError:
            continue
        return json.dumps(parsed, ensure_ascii=False)
    return cleaned


def _compatible_reranker(client: Any, model: str, *, max_concurrency: int = 4) -> Any:
    """Build a Graphiti-compatible reranker without importing Graphiti eagerly."""
    from graphiti_core.cross_encoder.client import CrossEncoderClient

    class CompatibleReranker(CrossEncoderClient):
        """Chat-completions reranker for providers without token log-probabilities."""

        def __init__(self) -> None:
            self.client = client
            self.model = model
            self._sem = asyncio.Semaphore(max(1, int(max_concurrency)))

        async def _one(self, query: str, passage: str) -> tuple[str, float]:
            async with self._sem:
                try:
                    response = await self.client.chat.completions.create(
                        model=self.model,
                        messages=[
                            {"role": "system",
                             "content": "Return only TRUE or FALSE."},
                            {"role": "user",
                             "content": (
                                 "Is the passage relevant to the query?\n"
                                 f"QUERY:\n{query}\nPASSAGE:\n{passage}\n"
                                 "Answer TRUE or FALSE only."
                             )},
                        ],
                        temperature=0,
                        max_tokens=8,
                    )
                    text = str(
                        response.choices[0].message.content or "").strip().lower()
                    return passage, 1.0 if text.startswith("true") else 0.0
                except Exception as exc:  # noqa: BLE001 - retrieval must degrade gracefully
                    logger.warning(
                        "Graph memory reranker failed: %s", type(exc).__name__)
                    return passage, 0.0

        async def rank(
            self, query: str, passages: list[str],
        ) -> list[tuple[str, float]]:
            ranked = await asyncio.gather(
                *(self._one(query, passage) for passage in passages))
            return sorted(ranked, key=lambda item: item[1], reverse=True)

    return CompatibleReranker()


class GraphitiEpisodeWriter:
    def __init__(self, config: GraphMemoryConfig, *, graphiti: Any | None = None) -> None:
        self.config = config
        self._graphiti = graphiti
        self._llm_client: Any | None = None
        self._embedder: Any | None = None
        self._reranker: Any | None = None

    def _build(self) -> Any:
        from graphiti_core import Graphiti
        from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
        from graphiti_core.driver.falkordb_driver import FalkorDriver
        from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
        from graphiti_core.llm_client.config import LLMConfig
        from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient
        from graphiti_core.llm_client.openai_client import OpenAIClient
        from openai import AsyncOpenAI

        llm_config = LLMConfig(
            api_key=self.config.llm_api_key,
            model=self.config.llm_model,
            base_url=self.config.llm_base_url,
            temperature=self.config.llm_temperature,
        )
        llm_http = AsyncOpenAI(
            api_key=self.config.llm_api_key,
            base_url=self.config.llm_base_url,
            timeout=self.config.llm_timeout,
        )
        if self.config.llm_api_style == "responses":
            llm_client = OpenAIClient(config=llm_config, client=llm_http)
            cross_encoder = OpenAIRerankerClient(
                config=llm_config, client=llm_client)
        else:
            class RobustOpenAIGenericClient(OpenAIGenericClient):
                """Accept one valid JSON document when a provider appends extra text."""

                @staticmethod
                def _strip_code_fences(text: str) -> str:
                    cleaned = OpenAIGenericClient._strip_code_fences(text)
                    return _first_json_document(cleaned)

                async def _generate_response(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                    result = await super()._generate_response(*args, **kwargs)
                    if isinstance(result, dict) and isinstance(result.get("properties"), dict):
                        nested = dict(result.pop("properties"))
                        result = {**nested, **result}
                    return result

            llm_client = RobustOpenAIGenericClient(
                config=llm_config,
                client=llm_http,
                structured_output_mode=self.config.llm_structured_output,
            )
            cross_encoder = _compatible_reranker(
                llm_http,
                self.config.llm_model,
                max_concurrency=self.config.max_coroutines,
            )
        embed_config = OpenAIEmbedderConfig(
            api_key=self.config.embed_api_key,
            base_url=self.config.embed_base_url,
            embedding_model=self.config.embed_model,
            embedding_dim=self.config.embed_dim,
        )
        embed_http = AsyncOpenAI(
            api_key=self.config.embed_api_key,
            base_url=self.config.embed_base_url,
            timeout=self.config.llm_timeout,
        )
        driver = FalkorDriver(
            host=self.config.falkor_host,
            port=self.config.falkor_port,
            password=self.config.falkor_password or None,
            database=self.config.falkor_database,
        )
        self._llm_client = llm_client
        self._embedder = OpenAIEmbedder(config=embed_config, client=embed_http)
        self._reranker = cross_encoder
        return Graphiti(
            graph_driver=driver,
            llm_client=llm_client,
            embedder=self._embedder,
            cross_encoder=cross_encoder,
            store_raw_episode_content=True,
            max_coroutines=self.config.max_coroutines,
        )

    def _client(self) -> Any:
        if self._graphiti is None:
            self._graphiti = self._build()
        return self._graphiti

    async def write(self, event: MemoryEvent) -> str:
        from graphiti_core.nodes import EpisodeType

        result = await self._client().add_episode(
            name=event.episode_name(),
            episode_body=event.episode_body(),
            source_description=f"memory_event:{event.event_type}",
            reference_time=event.reference_time,
            source=EpisodeType.json,
            group_id=event.graph_group_id,
            entity_types=ENTITY_TYPES,
            identity_properties=IDENTITY_PROPERTIES,
            custom_extraction_instructions=CUSTOM_EXTRACTION_INSTRUCTIONS,
        )
        episode = getattr(result, "episode", None)
        return str(getattr(episode, "uuid", "") or "")

    async def search(self, query: str, *, group_ids: list[str],
                     num_results: int = 8) -> list[Any]:
        return await self._client().search(
            query=query, group_ids=group_ids, num_results=max(1, int(num_results)))

    async def check_connectivity(self) -> dict[str, Any]:
        """Exercise the same cloud protocols used by ingestion and search."""
        from pydantic import BaseModel
        from graphiti_core.prompts.models import Message

        class ConnectivityProbe(BaseModel):
            ok: bool
            message: str

        client = self._client()
        checks: dict[str, dict[str, Any]] = {}

        started = time.monotonic()
        try:
            result = await client.llm_client.generate_response(
                [
                    Message(role="system",
                            content="Return a JSON object with ok=true and a short message."),
                    Message(role="user",
                            content="Confirm that structured memory extraction is available."),
                ],
                response_model=ConnectivityProbe,
                max_tokens=128,
            )
            ok = bool(isinstance(result, dict) and result.get("ok"))
            checks["llm"] = {
                "ok": ok,
                "latency_ms": self._elapsed_ms(started),
                "model": self.config.llm_model,
            }
        except Exception as exc:  # noqa: BLE001 - report each dependency separately
            checks["llm"] = {
                "ok": False,
                "latency_ms": self._elapsed_ms(started),
                "model": self.config.llm_model,
                "error": self._safe_error(exc),
            }

        started = time.monotonic()
        try:
            vector = await client.embedder.create("Graphiti memory connectivity probe")
            size = len(vector or [])
            checks["embedding"] = {
                "ok": size == self.config.embed_dim,
                "latency_ms": self._elapsed_ms(started),
                "model": self.config.embed_model,
                "dim": size,
                "expected_dim": self.config.embed_dim,
            }
        except Exception as exc:  # noqa: BLE001
            checks["embedding"] = {
                "ok": False,
                "latency_ms": self._elapsed_ms(started),
                "model": self.config.embed_model,
                "expected_dim": self.config.embed_dim,
                "error": self._safe_error(exc),
            }

        started = time.monotonic()
        try:
            await client.driver.execute_query("RETURN 1 AS ok")
            checks["graph"] = {
                "ok": True,
                "latency_ms": self._elapsed_ms(started),
                "backend": "falkordb",
                "host": self.config.falkor_host,
                "port": self.config.falkor_port,
                "database": self.config.falkor_database,
            }
        except Exception as exc:  # noqa: BLE001
            checks["graph"] = {
                "ok": False,
                "latency_ms": self._elapsed_ms(started),
                "backend": "falkordb",
                "host": self.config.falkor_host,
                "port": self.config.falkor_port,
                "database": self.config.falkor_database,
                "error": self._safe_error(exc),
            }

        return {"ok": all(item.get("ok") for item in checks.values()),
                "checks": checks}

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return int((time.monotonic() - started) * 1000)

    def _safe_error(self, exc: Exception) -> str:
        text = f"{type(exc).__name__}: {exc}"
        for secret in (self.config.llm_api_key, self.config.embed_api_key,
                       self.config.falkor_password):
            if secret:
                text = text.replace(secret, "***")
        return text[:800]

    async def close(self) -> None:
        if self._graphiti is None:
            return
        close = getattr(self._graphiti, "close", None)
        if callable(close):
            result = close()
            if hasattr(result, "__await__"):
                await result
        seen: set[int] = set()
        for client in (self._llm_client, self._embedder, self._reranker):
            http = getattr(client, "client", None)
            if http is None or id(http) in seen:
                continue
            seen.add(id(http))
            http_close = getattr(http, "close", None)
            if callable(http_close):
                try:
                    result = http_close()
                    if hasattr(result, "__await__"):
                        await result
                except Exception:  # noqa: BLE001 - best-effort shutdown
                    pass
        self._graphiti = None
        self._llm_client = None
        self._embedder = None
        self._reranker = None
