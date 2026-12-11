"""Read-only observation of normal production Agent runs."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .cost import cost_yuan
from .hooks import AgentHook, AgentHookContext


_SECRET_KEY = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|authorization|password|secret|access[_-]?token|"
    r"bearer[_-]?token)(?:$|[_-])",
    re.I,
)
_SECRET_VALUE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")
_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]+")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clip(value: str, limit: int = 1200) -> str:
    value = _SECRET_VALUE.sub("[REDACTED]", str(value or ""))
    return value if len(value) <= limit else value[:limit] + "…"


def _safe(value: Any, *, depth: int = 0, key: str = "") -> Any:
    if key and _SECRET_KEY.search(key):
        return "[REDACTED]"
    if depth >= 4:
        return _clip(str(value), 300)
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for index, (raw_key, raw_value) in enumerate(value.items()):
            if index >= 40:
                result["_truncated"] = True
                break
            item_key = str(raw_key)
            result[item_key] = _safe(
                raw_value, depth=depth + 1, key=item_key)
        return result
    if isinstance(value, (list, tuple, set)):
        rows = list(value)
        out = [
            _safe(item, depth=depth + 1)
            for item in rows[:40]
        ]
        if len(rows) > 40:
            out.append("…")
        return out
    if isinstance(value, str):
        return _clip(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _clip(str(value), 500)


class RunObservationStore:
    """Append-only JSONL store plus bounded in-memory indexes."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).resolve() if root is not None else None
        if self.root is not None:
            self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._records: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._loaded = False

    def _path(self, run_id: str) -> Path | None:
        if self.root is None:
            return None
        safe = _SAFE_ID.sub("-", run_id).strip("-") or "run"
        return self.root / f"{safe}.jsonl"

    def _load_records(self) -> None:
        if self._loaded or self.root is None:
            self._loaded = True
            return
        self._loaded = True
        candidates = sorted(
            self.root.glob("*.jsonl"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )[:500]
        for path in reversed(candidates):
            record: dict[str, Any] | None = None
            try:
                with path.open("r", encoding="utf-8") as stream:
                    for raw in stream:
                        try:
                            event = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        run_id = str(event.get("run_id") or "")
                        if not run_id:
                            continue
                        if event.get("type") == "run_started":
                            record = {
                                "run_id": run_id,
                                "user_id": str(event.get("user_id") or ""),
                                "conversation_id": str(
                                    event.get("conversation_id") or ""),
                                "message": str(event.get("message") or ""),
                                "route": str(event.get("route") or ""),
                                "intent": str(event.get("intent") or ""),
                                "read_only": event.get("read_only"),
                                "skill": str(event.get("skill") or ""),
                                "workflow": str(event.get("workflow") or ""),
                                "stage": str(event.get("stage") or ""),
                                "status": "running",
                                "started_at": str(
                                    event.get("timestamp") or ""),
                                "finished_at": "",
                                "iteration": 0,
                                "llm_calls": 0,
                                "tool_calls": 0,
                                "total_tokens": 0,
                                "cost_yuan": 0.0,
                                "answer": "",
                                "error": "",
                                "events": 0,
                            }
                        if record is None:
                            continue
                        record["events"] += 1
                        record["last_event_at"] = str(
                            event.get("timestamp") or "")
                        if str(event.get("run_id") or "") == run_id:
                            event_type = str(event.get("type") or "")
                            if event_type == "iteration_started":
                                record["iteration"] = max(
                                    int(record.get("iteration") or 0),
                                    int(event.get("iteration") or 0),
                                )
                            elif event_type == "llm_response":
                                record["llm_calls"] += 1
                            elif event_type == "tool_call_started":
                                record["tool_calls"] += 1
                            elif event_type == "llm_usage":
                                usage = (
                                    event.get("usage")
                                    if isinstance(event.get("usage"), Mapping)
                                    else {}
                                )
                                record["total_tokens"] = int(
                                    record.get("total_tokens") or 0
                                ) + int(usage.get("total_tokens") or 0)
                                record["cost_yuan"] = round(
                                    float(record.get("cost_yuan") or 0)
                                    + float(event.get("cost_yuan") or 0),
                                    6,
                                )
                            elif event_type == "stage_entered":
                                record["stage"] = str(
                                    event.get("stage") or "")
                            elif event_type == "run_resumed":
                                record["status"] = "running"
                            elif event_type in {
                                "run_completed", "run_failed", "run_cancelled",
                                "run_stopped",
                                "run_awaiting_approval",
                            }:
                                status_map = {
                                    "run_completed": "completed",
                                    "run_failed": "failed",
                                    "run_cancelled": "cancelled",
                                    "run_stopped": "stopped",
                                    "run_awaiting_approval": "awaiting_approval",
                                }
                                record["status"] = status_map[event_type]
                                record["finished_at"] = str(
                                    event.get("timestamp") or "")
                                if event_type == "run_completed":
                                    record["answer"] = str(
                                        event.get("answer_preview") or "")
                                elif event_type == "run_failed":
                                    record["error"] = str(
                                        event.get("error") or "")
            except OSError:
                continue
            if record is not None:
                self._records[record["run_id"]] = record
        self._records = OrderedDict(
            sorted(
                self._records.items(),
                key=lambda item: item[1].get("started_at", ""),
                reverse=True,
            )[:500]
        )

    def _write(self, event: dict[str, Any], *, durable: bool = False) -> None:
        path = self._path(str(event["run_id"]))
        if path is None:
            return
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(
                event, ensure_ascii=False, sort_keys=True) + "\n")
            stream.flush()
            if durable:
                os.fsync(stream.fileno())

    def _append(self, run_id: str, event_type: str, **payload: Any) -> dict[str, Any]:
        with self._lock:
            self._load_records()
            events = self._events.setdefault(run_id, [])
            event = {
                "seq": len(events) + 1,
                "timestamp": _utc_now(),
                "run_id": run_id,
                "type": event_type,
                **_safe(payload),
            }
            events.append(event)
            if len(events) > 4000:
                del events[:1000]
                for index, row in enumerate(events, 1):
                    row["seq"] = index
            try:
                self._write(
                    event,
                    durable=event_type in {
                        "run_started", "run_completed", "run_failed",
                        "run_cancelled", "run_stopped",
                        "run_awaiting_approval",
                    },
                )
            except OSError:
                pass
            return event

    def start_or_resume(
        self,
        *,
        run_id: str,
        user_id: str,
        conversation_id: str,
        message: str,
        route: str = "",
        intent: str = "",
        read_only: bool | None = None,
        skill: str = "",
        workflow: str = "",
        stage: str = "",
    ) -> None:
        with self._lock:
            self._load_records()
            record = self._records.get(run_id)
            if record is None:
                record = {
                    "run_id": run_id,
                    "user_id": user_id,
                    "conversation_id": conversation_id,
                    "message": _clip(message, 500),
                    "route": route,
                    "intent": intent,
                    "read_only": read_only,
                    "skill": skill,
                    "workflow": workflow,
                    "stage": stage,
                    "status": "running",
                    "started_at": _utc_now(),
                    "finished_at": "",
                    "iteration": 0,
                    "llm_calls": 0,
                    "tool_calls": 0,
                    "total_tokens": 0,
                    "cost_yuan": 0.0,
                    "answer": "",
                    "error": "",
                    "events": 0,
                }
                self._records[run_id] = record
                self._append(
                    run_id,
                    "run_started",
                    user_id=user_id,
                    conversation_id=conversation_id,
                    message=record["message"],
                    route=route,
                    intent=intent,
                    read_only=read_only,
                    skill=skill,
                    workflow=workflow,
                    stage=stage,
                )
            else:
                previous_status = str(record.get("status") or "")
                record.update({
                    "status": "running",
                    "finished_at": "",
                    "error": "",
                    "route": route or record.get("route", ""),
                    "intent": intent or record.get("intent", ""),
                    "read_only": (
                        read_only if read_only is not None
                        else record.get("read_only")),
                    "skill": skill or record.get("skill", ""),
                    "workflow": workflow or record.get("workflow", ""),
                    "stage": stage or record.get("stage", ""),
                })
                if previous_status != "running":
                    self._append(run_id, "run_resumed")

    def event(self, run_id: str, event_type: str, **payload: Any) -> None:
        with self._lock:
            self._load_records()
            record = self._records.get(run_id)
            if record is not None:
                record["events"] = int(record.get("events") or 0) + 1
                record["last_event_at"] = _utc_now()
                if payload.get("iteration") is not None:
                    record["iteration"] = max(
                        int(record.get("iteration") or 0),
                        int(payload.get("iteration") or 0),
                    )
                if event_type == "llm_response":
                    record["llm_calls"] = int(record.get("llm_calls") or 0) + 1
                elif event_type == "tool_call_started":
                    record["tool_calls"] = int(record.get("tool_calls") or 0) + 1
                elif event_type == "stage_entered":
                    record["stage"] = str(payload.get("stage") or "")
                elif event_type == "llm_usage":
                    usage = (
                        payload.get("usage")
                        if isinstance(payload.get("usage"), Mapping)
                        else {}
                    )
                    record["total_tokens"] = int(
                        record.get("total_tokens") or 0
                    ) + int(
                        payload.get("total_tokens")
                        or usage.get("total_tokens")
                        or 0
                    )
                    record["cost_yuan"] = round(
                        float(record.get("cost_yuan") or 0)
                        + float(payload.get("cost_yuan") or 0),
                        6,
                    )
                elif event_type == "run_awaiting_approval":
                    record["status"] = "awaiting_approval"
            self._append(run_id, event_type, **payload)

    def finish(
        self,
        run_id: str,
        *,
        status: str,
        answer: str = "",
        error: str = "",
    ) -> None:
        with self._lock:
            self._load_records()
            record = self._records.get(run_id)
            if record is None:
                return
            event_type = {
                "completed": "run_completed",
                "cancelled": "run_cancelled",
                "failed": "run_failed",
                "stopped": "run_stopped",
            }.get(status, "run_completed")
            record["status"] = status
            record["finished_at"] = _utc_now()
            record["answer"] = _clip(answer, 1200)
            record["error"] = _clip(error, 1200)
            self._append(
                run_id,
                event_type,
                status=status,
                answer_preview=record["answer"],
                error=record["error"],
            )

    def set_status(self, run_id: str, status: str) -> None:
        with self._lock:
            record = self._records.get(run_id)
            if record is not None:
                record["status"] = status

    def list_runs(self, user_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        self._load_records()
        with self._lock:
            rows = [
                dict(record)
                for record in self._records.values()
                if str(record.get("user_id") or "") == user_id
            ]
        rows.sort(
            key=lambda row: row.get("last_event_at") or row.get("started_at", ""),
            reverse=True,
        )
        return rows[:max(1, min(int(limit), 200))]

    def get_run(
        self,
        user_id: str,
        run_id: str,
        *,
        after_seq: int = 0,
    ) -> dict[str, Any] | None:
        self._load_records()
        with self._lock:
            record = self._records.get(run_id)
            if record is None or str(record.get("user_id") or "") != user_id:
                return None
            if run_id not in self._events and self.root is not None:
                path = self._path(run_id)
                if path is not None and path.is_file():
                    loaded: list[dict[str, Any]] = []
                    for raw in path.read_text(encoding="utf-8").splitlines():
                        try:
                            row = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(row, dict):
                            loaded.append(row)
                    self._events[run_id] = loaded
            events = [
                dict(event)
                for event in self._events.get(run_id, [])
                if int(event.get("seq") or 0) > after_seq
            ]
            return {
                "run": dict(record),
                "events": events,
                "next_seq": (
                    int(events[-1].get("seq") or after_seq)
                    if events else after_seq
                ),
            }


class RunObservationHook(AgentHook):
    """Translate existing Agent lifecycle hooks into a persisted run Trace."""

    def __init__(
        self, store: RunObservationStore, *, model_name: str = "",
    ) -> None:
        self.store = store
        self.model_name = str(model_name or "")

    def _run_id(self, context: AgentHookContext) -> str:
        run_id = str(context.extras.get("run_id") or "")
        if not run_id:
            run_id = f"live-{uuid.uuid4().hex[:12]}"
            context.extras["run_id"] = run_id
        return run_id

    def _ensure_started(self, context: AgentHookContext) -> str:
        run_id = self._run_id(context)
        observation = dict(context.extras.get("observation") or {})
        self.store.start_or_resume(
            run_id=run_id,
            user_id=str(context.session.user_id or ""),
            conversation_id=str(context.session.conversation_id or ""),
            message=str(observation.get("message") or ""),
            route=str(observation.get("route") or ""),
            intent=str(observation.get("intent") or ""),
            read_only=observation.get("read_only"),
            skill=str(observation.get("skill") or ""),
            workflow=str(observation.get("workflow") or ""),
            stage=str(observation.get("stage") or ""),
        )
        self.store.set_status(run_id, "running")
        intent_guard = observation.get("intent_guard")
        if (isinstance(intent_guard, Mapping)
                and not context.extras.get("_intent_guard_traced")):
            self.store.event(run_id, "intent_guard", **dict(intent_guard))
            context.extras["_intent_guard_traced"] = True
        return run_id

    async def before_iteration(self, context: AgentHookContext) -> None:
        run_id = self._ensure_started(context)
        runtime = context.extras.get("stage_runtime")
        stage = str(getattr(runtime, "stage_id", "") or "")
        observation = dict(context.extras.get("observation") or {})
        previous_stage = str(observation.get("stage") or "")
        if stage and stage != previous_stage:
            observation["stage"] = stage
            context.extras["observation"] = observation
            self.store.event(
                run_id, "stage_entered", iteration=context.iteration, stage=stage)
        self.store.event(
            run_id, "iteration_started", iteration=context.iteration)

    async def on_llm_request(
        self, context: AgentHookContext, messages: list, tools: list,
    ) -> None:
        run_id = self._ensure_started(context)
        names = [
            str((tool.get("function") or {}).get("name") or tool.get("name") or "")
            for tool in tools
            if isinstance(tool, Mapping)
        ]
        self.store.event(
            run_id,
            "llm_requested",
            iteration=context.iteration,
            message_count=len(messages),
            tool_count=len(names),
            tool_names=[name for name in names if name][:80],
        )

    async def on_llm_response(
        self, context: AgentHookContext, response: Any, elapsed: float,
    ) -> None:
        run_id = self._ensure_started(context)
        tool_calls = list(getattr(response, "tool_calls", ()) or ())
        usage = dict(getattr(response, "usage", None) or {})
        self.store.event(
            run_id,
            "llm_response",
            iteration=context.iteration,
            elapsed=round(elapsed, 3),
            content_preview=str(getattr(response, "content", "") or ""),
            tool_names=[
                str(getattr(call, "name", "") or "") for call in tool_calls
            ],
            usage=usage,
        )

    async def before_tool_call(
        self, context: AgentHookContext, tool_name: str, arguments: dict, *,
        call_id: str = "",
    ) -> None:
        run_id = self._ensure_started(context)
        self.store.event(
            run_id,
            "tool_call_started",
            iteration=context.iteration,
            tool=tool_name,
            call_id=call_id,
            arguments=arguments,
        )

    async def after_tool_call(
        self, context: AgentHookContext, tool_name: str, arguments: dict,
        result: Any, elapsed: float, *, error: Exception | None = None,
        call_id: str = "",
    ) -> None:
        run_id = self._ensure_started(context)
        self.store.event(
            run_id,
            "tool_call_finished",
            iteration=context.iteration,
            tool=tool_name,
            call_id=call_id,
            elapsed=round(elapsed, 3),
            ok=error is None,
            error=str(error) if error else "",
            result_preview=str(result) if result is not None else "",
        )

    async def on_approval_required(
        self, context: AgentHookContext, calls: list[dict], reason: str = "",
        fallback_options: list[dict] | None = None, ask: dict | None = None,
    ) -> None:
        run_id = self._ensure_started(context)
        self.store.event(
            run_id,
            "run_awaiting_approval",
            calls=calls,
            reason=reason,
            fallback_options=fallback_options or [],
            ask=ask or {},
        )
        self.store.set_status(run_id, "awaiting_approval")

    async def on_llm_usage(
        self, context: AgentHookContext, usage: dict[str, int],
    ) -> None:
        run_id = self._ensure_started(context)
        self.store.event(
            run_id,
            "llm_usage",
            usage=usage,
            cost_yuan=cost_yuan(
                usage,
                model=str(usage.get("model") or self.model_name),
            ),
        )

    async def on_video_progress(
        self, context: AgentHookContext, *, stage: str, done: int = 0,
        total: int = 0, message: str = "",
    ) -> None:
        run_id = self._ensure_started(context)
        self.store.event(
            run_id,
            "video_progress",
            stage=stage,
            done=done,
            total=total,
            message=message,
        )

    async def on_run_end(
        self, context: AgentHookContext, status: str, answer: str,
    ) -> None:
        run_id = self._ensure_started(context)
        self.store.finish(run_id, status=status, answer=answer)

    async def on_run_error(
        self, context: AgentHookContext, error: BaseException,
    ) -> None:
        run_id = self._ensure_started(context)
        self.store.finish(
            run_id,
            status="failed",
            error=f"{type(error).__name__}: {error}",
        )


__all__ = ["RunObservationHook", "RunObservationStore"]
