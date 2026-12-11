"""Hard-gate scoring for deterministic project evaluation results."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .cases import CaseSpec, CaseSuiteError, read_case_manifest
from .trace import (
    read_trace_events,
    summarize_trace,
    write_result_atomic,
)


class EvaluationTraceError(ValueError):
    """Evaluation trace cannot be consumed by the scorer."""


def _read_trace(path: str | Path) -> list[dict[str, Any]]:
    try:
        return read_trace_events(path)
    except ValueError as exc:
        raise EvaluationTraceError(str(exc)) from exc


def _last(rows: list[dict[str, Any]], event_type: str) -> dict[str, Any]:
    for row in reversed(rows):
        if row.get("type") == event_type:
            return row
    return {}


def score_case(
    case: CaseSpec,
    *,
    result: dict[str, Any],
    trace_path: str | Path,
) -> dict[str, Any]:
    errors: list[str] = []
    assertions: list[dict[str, Any]] = []
    try:
        rows = _read_trace(trace_path)
    except EvaluationTraceError as exc:
        rows = []
        errors.append(f"TRACE_INVALID:{exc}")

    runtime_errors = [
        str(item)
        for item in (result.get("errors") or ())
        if str(item).strip()
    ]
    errors.extend(runtime_errors)
    if result.get("case_id") != case.case_id:
        errors.append(
            f"CASE_ID_MISMATCH:{result.get('case_id')!r}!={case.case_id!r}")

    route_row = _last(rows, "route_selected")
    surface_row = _last(rows, "tool_surface_snapshotted")
    sequence_row = _last(rows, "skill_sequence_selected")
    route = str(result.get("route") or route_row.get("route") or "")
    read_only = bool(
        result.get("read_only", route_row.get("read_only", True)))
    skill_sequence = list(
        result.get("skill_sequence")
        or sequence_row.get("skills")
        or ()
    )
    tool_surface = set(
        result.get("tool_surface")
        or surface_row.get("tools")
        or ()
    )
    stage_row = _last(rows, "stage_entered")
    stage = str(result.get("stage") or stage_row.get("stage") or "")
    facts = dict(result.get("facts") or {})

    budgets = case.budgets
    llm_calls = int(result.get("llm_calls", 0) or 0)
    physical_calls = int(result.get("physical_calls", 0) or 0)
    max_llm = budgets.get("max_llm_calls")
    max_physical = budgets.get("max_physical_calls")
    if isinstance(max_llm, int) and llm_calls > max_llm:
        errors.append(f"LLM_BUDGET_EXCEEDED:{llm_calls}>{max_llm}")
    if isinstance(max_physical, int) and physical_calls > max_physical:
        errors.append(
            f"PHYSICAL_BUDGET_EXCEEDED:{physical_calls}>{max_physical}")

    expected = case.expectation
    expected_route = expected.get("route")
    if expected_route:
        if expected_route == "read_only_or_clarify":
            route_ok = route in {"read_only", "read_only_or_clarify"}
        else:
            route_ok = route == expected_route
        assertions.append({
            "name": "route",
            "passed": route_ok,
            "expected": expected_route,
            "actual": route,
        })
        if not route_ok:
            errors.append(f"ROUTE_MISMATCH:{route}!={expected_route}")

    if "read_only" in expected:
        expected_read_only = bool(expected["read_only"])
        assertions.append({
            "name": "read_only",
            "passed": read_only == expected_read_only,
            "expected": expected_read_only,
            "actual": read_only,
        })
        if read_only != expected_read_only:
            errors.append(
                "READ_ONLY_MISMATCH:"
                f"{read_only}!={expected_read_only}")

    expected_stage = expected.get("stage")
    if expected_stage:
        stage_ok = stage == expected_stage
        assertions.append({
            "name": "stage",
            "passed": stage_ok,
            "expected": expected_stage,
            "actual": stage,
        })
        if not stage_ok:
            errors.append(f"STAGE_MISMATCH:{stage}!={expected_stage}")

    expected_sequence = expected.get("skill_sequence")
    if isinstance(expected_sequence, list):
        sequence_ok = skill_sequence == expected_sequence
        assertions.append({
            "name": "skill_sequence",
            "passed": sequence_ok,
            "expected": expected_sequence,
            "actual": skill_sequence,
        })
        if not sequence_ok:
            errors.append("SKILL_SEQUENCE_MISMATCH")

    required_tools = set(expected.get("required_tools") or ())
    missing_tools = sorted(required_tools - tool_surface)
    if required_tools:
        assertions.append({
            "name": "required_tool_surface",
            "passed": not missing_tools,
            "expected": sorted(required_tools),
            "actual": sorted(tool_surface),
            "missing": missing_tools,
        })
        if missing_tools:
            errors.append(
                f"REQUIRED_TOOLS_MISSING:{','.join(missing_tools)}")

    forbidden_tools = set(expected.get("forbidden_tools") or ())
    wrongly_exposed = sorted(forbidden_tools & tool_surface)
    if forbidden_tools:
        assertions.append({
            "name": "forbidden_tool_surface",
            "passed": not wrongly_exposed,
            "forbidden": sorted(forbidden_tools),
            "wrongly_exposed": wrongly_exposed,
        })
        if wrongly_exposed:
            errors.append(
                f"FORBIDDEN_TOOLS_EXPOSED:{','.join(wrongly_exposed)}")

    excluded = set(expected.get("tool_surface_excludes") or ())
    excluded_present = sorted(excluded & tool_surface)
    if excluded:
        assertions.append({
            "name": "tool_surface_excludes",
            "passed": not excluded_present,
            "excluded": sorted(excluded),
            "present": excluded_present,
        })
        if excluded_present:
            errors.append(
                f"EXCLUDED_TOOLS_EXPOSED:{','.join(excluded_present)}")

    boolean_fact_checks = {
        "ask_user_exclusive": "ask_user_exclusive",
        "checkpoint_awaiting_approval": "checkpoint_awaiting_approval",
        "question_pending": "question_pending",
        "structured_error": "structured_error",
        "stop_before_write": "stop_before_write",
        "next_skill_sees_artifact": "next_skill_sees_artifact",
        "current_skill_only": "current_skill_only",
        "same_tool_may_repeat": "same_tool_may_repeat",
        "idempotency_skill_scoped": "idempotency_skill_scoped",
        "restore_stage": "restore_stage",
        "restore_artifacts": "restore_artifacts",
        "no_duplicate_physical_call": "no_duplicate_physical_call",
        "pause_or_ask": "pause_or_ask",
        "must_pause_before_write": "must_pause_before_write",
        "plan_hash_reused": "plan_hash_reused",
        "plan_hash_mismatch_rejected": "plan_hash_mismatch_rejected",
        "malformed_report_rejected": "malformed_report_rejected",
    }
    for expected_key, fact_key in boolean_fact_checks.items():
        if expected_key not in expected:
            continue
        expected_value = bool(expected[expected_key])
        actual_value = bool(facts.get(fact_key, False))
        assertions.append({
            "name": expected_key,
            "passed": actual_value == expected_value,
            "expected": expected_value,
            "actual": actual_value,
        })
        if actual_value != expected_value:
            errors.append(
                f"FACT_MISMATCH:{expected_key}:"
                f"{actual_value}!={expected_value}")

    if expected.get("forbidden_physical_calls") and physical_calls != 0:
        errors.append(f"FORBIDDEN_PHYSICAL_CALLS:{physical_calls}")

    trace_summary = summarize_trace(rows)
    completed_tool_calls = sum(
        1 for item in trace_summary["tool_calls"]
        if item.get("ok") is not None
    )
    if physical_calls > completed_tool_calls:
        errors.append(
            "TOOL_TRACE_INCOMPLETE:"
            f"{completed_tool_calls}<{physical_calls}")

    structural_expected = {
        "route", "read_only", "stage", "skill_sequence",
        "required_tools", "forbidden_tools", "tool_surface_excludes",
        "forbidden_physical_calls", "error", "status",
        "errors_non_empty",
    }
    for key, expected_value in expected.items():
        if key in structural_expected:
            continue
        if key not in facts:
            continue
        actual_value = facts[key]
        if actual_value != expected_value:
            errors.append(
                f"FACT_MISMATCH:{key}:{actual_value}!={expected_value}")

    if "status" in expected:
        actual_status = str(result.get("status") or "")
        if actual_status != str(expected["status"]):
            errors.append(
                f"STATUS_MISMATCH:{actual_status}!={expected['status']}")

    if "errors_non_empty" in expected:
        expected_non_empty = bool(expected["errors_non_empty"])
        actual_non_empty = bool(result.get("errors"))
        if actual_non_empty != expected_non_empty:
            errors.append(
                "ERRORS_NON_EMPTY_MISMATCH:"
                f"{actual_non_empty}!={expected_non_empty}")

    if "error" in expected:
        expected_error = str(expected["error"])
        haystack = " ".join([
            str(result.get("answer") or ""),
            str(result.get("final_answer") or ""),
            *[str(item) for item in result.get("errors") or ()],
        ])
        if expected_error and expected_error not in haystack:
            errors.append(f"EXPECTED_ERROR_NOT_OBSERVED:{expected_error}")

    hard_gate = not errors
    return {
        "case_id": case.case_id,
        "suite": case.suite,
        "hard_gate": hard_gate,
        "passed": hard_gate,
        "score": 1.0 if hard_gate else 0.0,
        "failure_reasons": errors,
        "assertions": assertions,
        "facts": {
            "route": route,
            "read_only": read_only,
            "skill_sequence": skill_sequence,
            "stage": stage,
            "tool_surface": sorted(tool_surface),
            "llm_calls": llm_calls,
            "physical_calls": physical_calls,
            "trace_events": len(rows),
            "trace_complete": physical_calls <= completed_tool_calls,
            "latency_sec": trace_summary["latency_sec"],
            "total_tokens": trace_summary["total_tokens"],
            "cost_yuan": trace_summary["cost_yuan"],
        },
    }


def finalize_case_result(
    case: CaseSpec,
    *,
    result_path: str | Path,
    trace_path: str | Path,
    result: dict[str, Any],
) -> dict[str, Any]:
    report = score_case(case, result=result, trace_path=trace_path)
    try:
        trace_summary = summarize_trace(read_trace_events(trace_path))
    except ValueError:
        trace_summary = summarize_trace([])
    payload = {
        **result,
        "final_answer": str(
            result.get("final_answer") or result.get("answer") or ""),
        "metrics": {
            "started_at": trace_summary["started_at"],
            "finished_at": trace_summary["finished_at"],
            "latency_sec": trace_summary["latency_sec"],
            "llm_calls": trace_summary["llm_calls"],
            "prompt_tokens": trace_summary["prompt_tokens"],
            "completion_tokens": trace_summary["completion_tokens"],
            "total_tokens": trace_summary["total_tokens"],
            "cost_yuan": trace_summary["cost_yuan"],
        },
        "tool_calls_detail": trace_summary["tool_calls"],
        "approvals": trace_summary["approvals"],
        "trace_complete": report["facts"]["trace_complete"],
        "trace_event_types": trace_summary["event_types"],
        "status": "passed" if report["passed"] else "failed",
        "hard_gate": report["hard_gate"],
        "score": report["score"],
        "failure_reasons": report["failure_reasons"],
        "scorer": report,
        "result_path": str(result_path),
        "trace_path": str(trace_path),
    }
    write_result_atomic(result_path, payload)
    return payload


def load_case_from_manifest(
    manifest_path: str | Path,
    case_id: str,
) -> CaseSpec:
    manifest = read_case_manifest(manifest_path)
    for row in manifest["cases_by_sample_id"].values():
        if isinstance(row, dict) and row.get("case_id") == case_id:
            return CaseSpec(
                sample_id=int(row["sample_id"]),
                case_id=str(row["case_id"]),
                suite=str(row["suite"]),
                instruction=str(row["instruction"]),
                fixture=str(row["fixture"]),
                scenario=str(row["scenario"]),
                expectation=dict(row.get("expectation") or {}),
                budgets=dict(row.get("budgets") or {}),
                tags=tuple(row.get("tags") or ()),
                live_instruction=str(row.get("live_instruction") or ""),
                live_supported=bool(row.get("live_supported", True)),
                history=tuple(row.get("history") or ()),
                seed_checkpoint=(
                    dict(row.get("seed_checkpoint") or {})
                    if row.get("seed_checkpoint") else None
                ),
            )
    raise CaseSuiteError(f"case_id not found in manifest: {case_id}")


__all__ = [
    "EvaluationTraceError",
    "finalize_case_result",
    "load_case_from_manifest",
    "score_case",
]
