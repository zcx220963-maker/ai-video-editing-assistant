"""Memory v2 service facade."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from .config import GraphMemoryConfig
from .events import MemoryEvent, film_group_id, user_group_id
from .graphiti_client import GraphitiEpisodeWriter
from .ledger import MemoryEventLedger

logger = logging.getLogger(__name__)


class GraphMemoryService:
    def __init__(self, config: GraphMemoryConfig, ledger: MemoryEventLedger,
                 writer: Any | None = None) -> None:
        self.config = config
        self.ledger = ledger
        self.writer = writer
        self._worker_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._drain_lock = asyncio.Lock()
        self._last_drain: dict[str, Any] | None = None
        self._last_error = ""

    @classmethod
    def from_env(cls, storage: Any) -> "GraphMemoryService":
        config = GraphMemoryConfig.from_env()
        writer = GraphitiEpisodeWriter(config) if config.graphiti_ready else None
        return cls(config, MemoryEventLedger(storage), writer)

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    async def start(self) -> None:
        """Start the single-process Graphiti drain loop.

        Connections stay lazy. A missing cloud/graph configuration leaves the
        ledger usable while the worker remains stopped.
        """
        if (not self.config.enabled or self.writer is None
                or self.config.sync_interval_seconds <= 0):
            return
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._stop_event = asyncio.Event()
        self._worker_task = asyncio.create_task(
            self._sync_loop(), name="graph-memory-sync")
        logger.info(
            "Graph memory sync started: interval=%ss batch=%s",
            self.config.sync_interval_seconds, self.config.sync_batch_size)

    async def close(self) -> None:
        task = self._worker_task
        if task is not None:
            if self._stop_event is not None:
                self._stop_event.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - shutdown must not block exit
                logger.exception("Graph memory sync stopped with an error")
            self._worker_task = None
            self._stop_event = None
        if self.writer is not None:
            await self.writer.close()

    async def record(self, event: MemoryEvent) -> tuple[dict[str, Any], bool] | None:
        if not self.config.enabled:
            return None
        return await self.ledger.record(event)

    async def drain_pending(self, *, limit: int = 20) -> dict[str, int]:
        """Push claimed events into Graphiti once.

        Event recording remains useful when the writer is absent: rows stay
        pending until cloud/graph configuration is fixed.
        """
        if not self.config.enabled or self.writer is None:
            return {"claimed": 0, "done": 0, "error": 0}

        async with self._drain_lock:
            await self.ledger.release_stale(
                older_than_seconds=self.config.processing_timeout_seconds)
            rows = await self.ledger.claim_pending(
                limit=min(max(1, int(limit)), self.config.sync_batch_size),
                retry_delay_seconds=self.config.retry_delay_seconds,
            )
            out = {"claimed": len(rows), "done": 0, "error": 0}
            for row in rows:
                event = MemoryEvent(
                    id=str(row["id"]),
                    user_id=str(row["user_id"]),
                    conversation_id=str(row["conversation_id"]),
                    film_id=str(row["film_id"]),
                    event_type=str(row["event_type"]),
                    graph_group_id=str(row["graph_group_id"]),
                    dedupe_key=str(row["dedupe_key"]),
                    artifact_id=str(row.get("artifact_id") or ""),
                    version_id=str(row.get("version_id") or ""),
                    render_job_id=str(row.get("render_job_id") or ""),
                    run_id=str(row.get("run_id") or ""),
                    agent_role=str(row.get("agent_role") or ""),
                    payload=dict(row.get("payload") or {}),
                    evidence=dict(row.get("evidence") or {}),
                    reference_time=row.get("reference_time"),
                )
                try:
                    episode_uuid = await self.writer.write(event)
                    await self.ledger.mark_done(event.id, episode_uuid)
                    out["done"] += 1
                except Exception as exc:  # noqa: BLE001 - ledger remains the source of truth
                    error = f"{type(exc).__name__}: {exc}"
                    await self.ledger.mark_error(event.id, error)
                    out["error"] += 1
            return out

    async def _sync_loop(self) -> None:
        """Drain events without letting one outage stop later retries."""
        stop = self._stop_event
        if stop is None:
            return
        while not stop.is_set():
            try:
                report = await self.drain_pending(limit=self.config.sync_batch_size)
                self._last_drain = {
                    **report,
                    "at": datetime.now(timezone.utc).isoformat(),
                }
                self._last_error = ""
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - retry after the next interval
                self._last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("Graph memory drain failed: %s", self._last_error)
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=self.config.sync_interval_seconds)
            except TimeoutError:
                continue

    async def check_connectivity(self) -> dict[str, Any]:
        """Probe extraction LLM, embedding model and FalkorDB independently."""
        if not self.config.enabled:
            return {"ok": False, "reason": "graph_memory_disabled"}
        if self.writer is None:
            return {"ok": False, "reason": "graphiti_not_configured"}
        check = getattr(self.writer, "check_connectivity", None)
        if not callable(check):
            return {"ok": False, "reason": "writer_has_no_connectivity_check"}
        try:
            result = await check()
        except Exception as exc:  # noqa: BLE001 - diagnostics only
            return {
                "ok": False,
                "reason": "probe_failed",
                "error": self._safe_error(exc),
            }
        return dict(result) if isinstance(result, dict) else {
            "ok": False, "reason": "invalid_probe_result"}

    def _safe_error(self, exc: Exception) -> str:
        text = f"{type(exc).__name__}: {exc}"
        for secret in (self.config.llm_api_key, self.config.embed_api_key,
                       self.config.falkor_password):
            if secret:
                text = text.replace(secret, "***")
        return text[:800]

    async def recall_facts(self, query: str, *, user_id: str,
                           conversation_id: str, limit: int = 12,
                           scope: str = "user_film",
                           include_expired: bool = False) -> list[dict[str, Any]]:
        """Search only the current user's and current film's Graphiti scopes."""
        if (not self.config.injects_context or self.writer is None
                or not user_id or not conversation_id or not str(query or "").strip()):
            return []
        search = getattr(self.writer, "search", None)
        if not callable(search):
            return []
        groups: list[str] = []
        if scope in ("user", "user_film"):
            groups.append(user_group_id(user_id))
        if scope in ("film", "user_film"):
            groups.append(film_group_id(user_id, conversation_id))
        if not groups:
            groups = [film_group_id(user_id, conversation_id)]
        wanted = max(1, min(int(limit), 20))
        try:
            edges = await search(
                str(query or "")[:4000], group_ids=groups,
                num_results=max(4, min(wanted * 3, 60)))
        except Exception:
            return []

        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        used_bytes = 0
        for edge in edges or []:
            fact = str(getattr(edge, "fact", "") or "").strip()
            if not fact or fact in seen:
                continue
            valid = str(getattr(edge, "valid_at", "") or "").strip()
            invalid = str(getattr(edge, "invalid_at", "") or "").strip()
            if invalid and not include_expired:
                continue
            row = {
                "fact": fact,
                "valid_at": valid,
                "invalid_at": invalid,
                "score": getattr(edge, "score", None),
                "uuid": str(getattr(edge, "uuid", "") or ""),
            }
            cost = len(fact.encode("utf-8")) + 80
            if found and used_bytes + cost > self.config.recall_bytes:
                break
            seen.add(fact)
            found.append(row)
            used_bytes += cost
            if len(found) >= wanted:
                break
        return found

    async def render_context(self, query: str, *, user_id: str,
                             conversation_id: str, limit: int = 8) -> str | None:
        """Search local Graphiti state and format a bounded context block."""
        facts = await self.recall_facts(
            query, user_id=user_id, conversation_id=conversation_id,
            limit=limit, scope="user_film", include_expired=False)
        if not facts:
            return None

        lines: list[str] = []
        for row in facts:
            fact = row["fact"]
            valid = row["valid_at"]
            suffix = ""
            if valid:
                suffix += f"（起始 {valid[:10]}"
                suffix += "）"
            lines.append(f"- {fact}{suffix}")
            if len("\n".join(lines).encode("utf-8")) >= self.config.context_bytes:
                break
        if not lines:
            return None

        body = "\n".join(lines)
        raw = body.encode("utf-8")
        if len(raw) > self.config.context_bytes:
            body = raw[:max(0, self.config.context_bytes - 3)].decode("utf-8", "ignore") + "..."
        return (f"<!-- scope=user+film mode={self.config.mode} -->\n{body}")

    def status(self) -> dict[str, Any]:
        out = self.config.public_status()
        out["sync"] = {
            "worker_running": bool(
                self._worker_task is not None and not self._worker_task.done()),
            "last_drain": self._last_drain,
            "last_error": self._last_error,
        }
        return out
