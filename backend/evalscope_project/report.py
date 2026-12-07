"""Canonical, replayable reports for deterministic EvalScope runs."""

from __future__ import annotations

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
from .trace import write_result_atomic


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


def _event_summary(trace_path: Path) -> list[str]:
    if not trace_path.is_file():
        return []
    events: list[str] = []
    for raw in trace_path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("type"):
            events.append(str(row["type"]))
    return events


def build_canonical_report(
    *,
    manifest_path: str | Path,
    sidecar_index_path: str | Path,
    output_root: str | Path,
    cases: tuple[CaseSpec, ...] | None = None,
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
        events = _event_summary(trace_path)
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
            "physical_calls": int(result.get("physical_calls", 0) or 0),
            "facts": dict(result.get("facts") or {}),
            "trace_events": events,
        })
    case_rows.sort(key=lambda row: row["case_id"])
    suites: dict[str, dict[str, int]] = {}
    for row in case_rows:
        suite = str(row["suite"])
        bucket = suites.setdefault(suite, {"total": 0, "passed": 0})
        bucket["total"] += 1
        bucket["passed"] += int(bool(row["hard_gate"]))
    body = {
        "schema_version": 1,
        "suite_digest": manifest.get("suite_digest", ""),
        "case_count": len(specs),
        "reported_cases": len(case_rows),
        "missing_cases": missing,
        "suites": suites,
        "cases": case_rows,
    }
    canonical_hash = _sha256(body)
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
    return _sha256(payload)


__all__ = [
    "build_canonical_report",
    "replay_hash",
    "write_canonical_report",
]
