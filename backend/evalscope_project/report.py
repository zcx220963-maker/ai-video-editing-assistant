"""Canonical, replayable reports for deterministic EvalScope runs."""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cases import (
    CaseSpec,
    load_suite_cases,
    read_case_manifest,
)
from .trace import read_trace_events, summarize_trace, write_result_atomic


def _sha256(value: Any) -> str:
    raw = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected JSON object: {path}")
    return payload


def _latest_case_rows(index_path: Path) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    if not index_path.is_file():
        return latest
    for raw in index_path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("case_id"):
            latest[str(row["case_id"])] = row
    return latest


def _trace_summary(trace_path: Path) -> dict[str, Any]:
    try:
        return summarize_trace(read_trace_events(trace_path))
    except ValueError:
        return summarize_trace([])


def _stable_report_value(value: Any) -> Any:
    """Remove timing fields before canonical replay hashes."""
    payload = copy.deepcopy(value)
    if not isinstance(payload, dict):
        return payload
    payload.pop("output_root", None)
    aggregate_metrics = payload.get("metrics")
    if isinstance(aggregate_metrics, dict):
        aggregate_metrics.pop("latency_sec", None)
    for case in payload.get("cases") or ():
        if not isinstance(case, dict):
            continue
        case.pop("result_path", None)
        case.pop("trace_path", None)
        metrics = case.get("metrics")
        if isinstance(metrics, dict):
            for key in ("started_at", "finished_at", "latency_sec"):
                metrics.pop(key, None)
        for call in case.get("tool_calls") or ():
            if isinstance(call, dict):
                call.pop("started_at", None)
                call.pop("finished_at", None)
                call.pop("elapsed_ms", None)
        for approval in case.get("approvals") or ():
            if isinstance(approval, dict):
                approval.pop("timestamp", None)
    return payload


def build_canonical_report(
    *,
    manifest_path: str | Path,
    sidecar_index_path: str | Path,
    output_root: str | Path,
    cases: tuple[CaseSpec, ...] | None = None,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    manifest = read_case_manifest(manifest_path)
    specs = cases or load_suite_cases()
    index_rows = _latest_case_rows(Path(sidecar_index_path))
    case_rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for case in specs:
        row = index_rows.get(case.case_id)
        if not row:
            missing.append(case.case_id)
            continue
        result_path = Path(str(row.get("case_result_path") or ""))
        trace_path = Path(str(row.get("project_trace_path") or ""))
        if not result_path.is_file():
            missing.append(case.case_id)
            continue
        result = _read_json(result_path)
        trace_summary = _trace_summary(trace_path)
        physical_calls = int(result.get("physical_calls", 0) or 0)
        completed_tool_calls = sum(
            1 for item in trace_summary["tool_calls"]
            if item.get("ok") is not None
        )
        metrics = {
            **trace_summary,
            **dict(result.get("metrics") or {}),
        }
        case_rows.append({
            "case_id": case.case_id,
            "suite": case.suite,
            "status": result.get("status", ""),
            "hard_gate": bool(result.get("hard_gate")),
            "score": float(result.get("score", 0.0) or 0.0),
            "failure_reasons": list(result.get("failure_reasons") or ()),
            "route": result.get("route", ""),
            "read_only": result.get("read_only"),
            "skill_sequence": list(result.get("skill_sequence") or ()),
            "stage": result.get("stage", ""),
            "tool_surface": list(result.get("tool_surface") or ()),
            "llm_calls": int(result.get("llm_calls", 0) or 0),
            "physical_calls": physical_calls,
            "final_answer": str(
                result.get("final_answer") or result.get("answer") or ""),
            "metrics": {
                "started_at": metrics.get("started_at", ""),
                "finished_at": metrics.get("finished_at", ""),
                "latency_sec": float(metrics.get("latency_sec", 0.0) or 0.0),
                "prompt_tokens": int(metrics.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(
                    metrics.get("completion_tokens", 0) or 0),
                "total_tokens": int(metrics.get("total_tokens", 0) or 0),
                "cost_yuan": float(metrics.get("cost_yuan", 0.0) or 0.0),
            },
            "tool_calls": list(
                result.get("tool_calls_detail")
                or trace_summary["tool_calls"]),
            "approvals": list(
                result.get("approvals") or trace_summary["approvals"]),
            "trace_complete": (
                physical_calls <= completed_tool_calls),
            "result_path": str(result_path),
            "trace_path": str(trace_path),
            "facts": dict(result.get("facts") or {}),
            "trace_events": trace_summary["event_types"],
        })
    case_rows.sort(key=lambda row: row["case_id"])
    suites: dict[str, dict[str, int]] = {}
    for row in case_rows:
        suite = str(row["suite"])
        bucket = suites.setdefault(suite, {"total": 0, "passed": 0})
        bucket["total"] += 1
        bucket["passed"] += int(bool(row["hard_gate"]))
    aggregate_metrics = {
        "llm_calls": sum(int(row["llm_calls"]) for row in case_rows),
        "physical_calls": sum(int(row["physical_calls"]) for row in case_rows),
        "total_tokens": sum(
            int(row["metrics"]["total_tokens"]) for row in case_rows),
        "prompt_tokens": sum(
            int(row["metrics"]["prompt_tokens"]) for row in case_rows),
        "completion_tokens": sum(
            int(row["metrics"]["completion_tokens"]) for row in case_rows),
        "cost_yuan": round(sum(
            float(row["metrics"]["cost_yuan"]) for row in case_rows), 8),
        "latency_sec": round(sum(
            float(row["metrics"]["latency_sec"]) for row in case_rows), 6),
        "incomplete_trace_cases": sum(
            1 for row in case_rows if not row["trace_complete"]),
    }
    body = {
        "schema_version": 1,
        "suite_digest": manifest.get("suite_digest", ""),
        "case_count": len(specs),
        "reported_cases": len(case_rows),
        "missing_cases": missing,
        "suites": suites,
        "metrics": aggregate_metrics,
        "provenance": dict(provenance or {}),
        "cases": case_rows,
    }
    canonical_hash = _sha256(_stable_report_value(body))
    return {
        **body,
        "canonical_hash": canonical_hash,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "output_root": str(Path(output_root)),
    }


def write_canonical_report(
    path: str | Path,
    report: dict[str, Any],
) -> None:
    write_result_atomic(path, report)


def replay_hash(report: dict[str, Any]) -> str:
    payload = dict(report)
    payload.pop("generated_at", None)
    payload.pop("canonical_hash", None)
    return _sha256(_stable_report_value(payload))


__all__ = [
    "build_canonical_report",
    "replay_hash",
    "write_canonical_report",
]
