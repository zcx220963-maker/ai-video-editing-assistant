"""Sidecar trace writer for project-internal evaluation events."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


_SECRET_KEY = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|authorization|password|secret|access[_-]?token|"
    r"bearer[_-]?token)(?:$|[_-])",
    re.I,
)
_SECRET_VALUE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")


def _redact(value: Any, *, key: str = "") -> Any:
    if key and _SECRET_KEY.search(key):
        return "[REDACTED]"
    if isinstance(value, Mapping):
        return {
            str(item_key): _redact(item, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _SECRET_VALUE.sub("[REDACTED]", value)
    return value


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SidecarTrace:
    def __init__(
        self,
        path: str | Path,
        *,
        case_id: str,
        run_id: str,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.case_id = case_id
        self.run_id = run_id
        self._events = 0

    def add(self, event_type: str, **payload: Any) -> None:
        self._events += 1
        row = {
            "schema_version": 1,
            "case_id": self.case_id,
            "run_id": self.run_id,
            "span_id": f"project-{self._events}",
            "type": event_type,
            "timestamp": _utc_now(),
            **payload,
        }
        row = _redact(row)
        line = json.dumps(
            row, ensure_ascii=False, sort_keys=True, default=str)
        with self.path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line + "\n")
            stream.flush()
            os.fsync(stream.fileno())


def write_result_atomic(path: str | Path, payload: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(
                payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def read_trace_events(path: str | Path) -> list[dict[str, Any]]:
    """Read a JSONL trace and fail closed on malformed rows."""
    trace_path = Path(path)
    if not trace_path.is_file():
        raise ValueError(f"missing trace: {trace_path}")
    rows: list[dict[str, Any]] = []
    for line_number, raw in enumerate(
        trace_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"{trace_path}:{line_number}: invalid JSON") from exc
        if not isinstance(row, dict):
            raise ValueError(
                f"{trace_path}:{line_number}: trace row must be an object")
        rows.append(row)
    return rows


def _timestamp_seconds(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def summarize_trace(events: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Build stable execution metrics from sidecar trace events."""
    tool_calls: list[dict[str, Any]] = []
    by_call_id: dict[str, dict[str, Any]] = {}
    approvals: list[dict[str, Any]] = []
    started_values: list[float] = []
    finished_values: list[float] = []
    total_tokens = 0
    prompt_tokens = 0
    completion_tokens = 0
    cost_yuan = 0.0
    llm_calls = 0

    for index, event in enumerate(events, start=1):
        stamp = _timestamp_seconds(event.get("timestamp"))
        if stamp is not None:
            started_values.append(stamp)
            finished_values.append(stamp)
        event_type = str(event.get("type") or "")
        call_id = str(event.get("call_id") or "")
        tool_name = str(
            event.get("tool_name") or event.get("tool") or "")

        if event_type == "tool_call_started":
            row = {
                "order": index,
                "call_id": call_id,
                "tool": tool_name,
                "arguments": dict(event.get("arguments") or {}),
                "started_at": str(event.get("timestamp") or ""),
                "finished_at": "",
                "elapsed_ms": None,
                "ok": None,
                "error": "",
                "result_preview": "",
            }
            tool_calls.append(row)
            if call_id:
                by_call_id[call_id] = row
        elif event_type == "tool_call_finished":
            row = by_call_id.get(call_id)
            if row is None:
                row = {
                    "order": index,
                    "call_id": call_id,
                    "tool": tool_name,
                    "arguments": dict(event.get("arguments") or {}),
                    "started_at": "",
                    "finished_at": "",
                    "elapsed_ms": None,
                    "ok": None,
                    "error": "",
                    "result_preview": "",
                }
                tool_calls.append(row)
                if call_id:
                    by_call_id[call_id] = row
            row.update({
                "tool": tool_name or row.get("tool", ""),
                "arguments": (
                    dict(event.get("arguments") or {})
                    or row.get("arguments", {})
                ),
                "finished_at": str(event.get("timestamp") or ""),
                "elapsed_ms": (
                    event.get("elapsed_ms")
                    if event.get("elapsed_ms") is not None
                    else row.get("elapsed_ms")
                ),
                "ok": not bool(event.get("error")),
                "error": str(event.get("error") or ""),
                "result_preview": str(
                    event.get("result_preview") or "")[:1200],
            })
        elif event_type in {"approval_required", "run_awaiting_approval"}:
            approvals.append({
                "order": index,
                "timestamp": str(event.get("timestamp") or ""),
                "reason": str(event.get("reason") or ""),
                "calls": list(event.get("calls") or ()),
                "question_pending": bool(event.get("question_pending")),
                "ask": dict(event.get("ask") or {}),
            })
        elif event_type in {"tool_rejected", "run_rejected"}:
            tool_calls.append({
                "order": index,
                "call_id": call_id,
                "tool": tool_name,
                "arguments": dict(event.get("arguments") or {}),
                "started_at": "",
                "finished_at": str(event.get("timestamp") or ""),
                "elapsed_ms": 0,
                "ok": False,
                "error": str(
                    event.get("reason") or event.get("error") or "rejected"),
                "result_preview": "",
                "rejected": True,
            })
        elif event_type == "llm_response":
            llm_calls += 1
        elif event_type == "llm_usage":
            usage = event.get("usage")
            usage = usage if isinstance(usage, Mapping) else {}
            total_tokens += int(usage.get("total_tokens") or 0)
            prompt_tokens += int(usage.get("prompt_tokens") or 0)
            completion_tokens += int(usage.get("completion_tokens") or 0)
            try:
                cost_yuan += float(event.get("cost_yuan") or 0)
            except (TypeError, ValueError):
                pass

    started_at = (
        min(started_values) if started_values else None
    )
    finished_at = (
        max(finished_values) if finished_values else None
    )
    latency_sec = (
        round(max(0.0, finished_at - started_at), 6)
        if started_at is not None and finished_at is not None else 0.0
    )
    return {
        "event_count": len(events),
        "event_types": [str(row.get("type") or "") for row in events],
        "started_at": (
            datetime.fromtimestamp(started_at, timezone.utc).isoformat()
            if started_at is not None else ""),
        "finished_at": (
            datetime.fromtimestamp(finished_at, timezone.utc).isoformat()
            if finished_at is not None else ""),
        "latency_sec": latency_sec,
        "llm_calls": llm_calls,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cost_yuan": round(cost_yuan, 8),
        "tool_calls": tool_calls,
        "approvals": approvals,
    }


__all__ = [
    "SidecarTrace",
    "read_trace_events",
    "summarize_trace",
    "write_result_atomic",
]
