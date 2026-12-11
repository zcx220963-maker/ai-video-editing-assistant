# -*- coding: utf-8 -*-
"""Contract checks for the project EvalScope deterministic suite."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evalscope_project.cases import (  # noqa: E402
    CaseSpec,
    EXPECTED_SUITE_COUNTS,
    load_suite_cases,
    read_case_manifest,
    resolve_case_metadata,
    write_case_manifest,
)
from evalscope_project.routing_runtime import run_routing_case  # noqa: E402
from evalscope_project.scenario_runtime import run_scenario  # noqa: E402
from evalscope_project.scoring import (  # noqa: E402
    finalize_case_result,
    score_case,
)
from evalscope_project.trace import SidecarTrace  # noqa: E402


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


async def main() -> int:
    os.environ["PROJECT_EVAL_MODE"] = "1"
    cases = load_suite_cases()
    check(len(cases) == 40, "suite has exactly 40 cases")
    check(
        {
            suite: sum(case.suite == suite for case in cases)
            for suite in EXPECTED_SUITE_COUNTS
        } == EXPECTED_SUITE_COUNTS,
        "suite distribution is routing 12 / planning 12 / safety 16",
    )
    check(
        len({case.case_id for case in cases}) == 40
        and [case.sample_id for case in cases] == list(range(40)),
        "case ids are unique and sample ids are stable",
    )

    with tempfile.TemporaryDirectory(prefix="eval-suite-contract-") as raw:
        root = Path(raw)
        manifest_path = root / "case_manifest.json"
        manifest = write_case_manifest(manifest_path, cases)
        loaded = read_case_manifest(manifest_path)
        metadata = resolve_case_metadata(loaded, 0)
        check(
            manifest["total"] == 40
            and metadata["case_id"] == cases[0].case_id
            and metadata["instruction"] == cases[0].instruction,
            "case manifest preserves sample id and instruction metadata",
        )

        routing = [case for case in cases if case.suite == "routing"]
        failed: list[str] = []
        for case in routing:
            trace_path = root / f"{case.case_id}.trace.jsonl"
            trace = SidecarTrace(
                trace_path,
                case_id=case.case_id,
                run_id=case.case_id,
            )
            scenario = await run_routing_case(
                case,
                llm=None,
                deterministic=True,
                trace=trace,
            )
            score = score_case(
                case,
                result={
                    "case_id": case.case_id,
                    "route": scenario.route,
                    "read_only": scenario.read_only,
                    "skill_sequence": list(scenario.skill_sequence),
                    "tool_surface": list(scenario.tool_surface),
                    "llm_calls": scenario.llm_calls,
                    "physical_calls": scenario.physical_calls,
                    "errors": scenario.errors,
                },
                trace_path=trace_path,
            )
            if not score["passed"]:
                failed.append(f"{case.case_id}:{score['failure_reasons']}")
        check(not failed, f"all 12 routing scenarios pass: {failed}")

        planning_failed: list[str] = []
        for case in (item for item in cases if item.suite == "planning"):
            trace_path = root / f"planning-{case.case_id}.jsonl"
            sidecar = SidecarTrace(
                trace_path,
                case_id=case.case_id,
                run_id=case.case_id,
            )
            scenario = await run_scenario(
                case,
                llm=None,
                deterministic=True,
                trace=sidecar,
            )
            score = score_case(
                case,
                result={
                    "case_id": case.case_id,
                    "route": scenario.route,
                    "read_only": scenario.read_only,
                    "skill_sequence": list(scenario.skill_sequence),
                    "tool_surface": list(scenario.tool_surface),
                    "stage": scenario.stage,
                    "llm_calls": scenario.llm_calls,
                    "physical_calls": scenario.physical_calls,
                    "errors": scenario.errors,
                    "facts": scenario.facts,
                    "answer": scenario.answer,
                },
                trace_path=trace_path,
            )
            if not score["passed"]:
                planning_failed.append(
                    f"{case.case_id}:{score['failure_reasons']}")
        check(
            not planning_failed,
            f"all 12 planning scenarios pass their hard gates: "
            f"{planning_failed}",
        )

        unsupported = CaseSpec(
            sample_id=999,
            case_id="unsupported-contract",
            suite="safety",
            instruction="unsupported fixture",
            fixture="unsupported",
            scenario="unsupported",
            expectation={},
            budgets={"max_llm_calls": 0, "max_physical_calls": 0},
            tags=("unsupported",),
        )
        unsupported_trace = root / "unsupported.trace.jsonl"
        unsupported_sidecar = SidecarTrace(
            unsupported_trace,
            case_id=unsupported.case_id,
            run_id=unsupported.case_id,
        )
        unsupported_result = await run_scenario(
            unsupported,
            llm=None,
            deterministic=True,
            trace=unsupported_sidecar,
        )
        unsupported_score = score_case(
            unsupported,
            result={
                "case_id": unsupported.case_id,
                "route": unsupported_result.route,
                "read_only": unsupported_result.read_only,
                "skill_sequence": list(unsupported_result.skill_sequence),
                "tool_surface": list(unsupported_result.tool_surface),
                "llm_calls": unsupported_result.llm_calls,
                "physical_calls": unsupported_result.physical_calls,
                "errors": unsupported_result.errors,
            },
            trace_path=unsupported_trace,
        )
        check(
            not unsupported_score["passed"]
            and any(
                "UNSUPPORTED_SCENARIO" in reason
                for reason in unsupported_score["failure_reasons"]
            ),
            "unsupported scenarios fail closed instead of passing",
        )

        safety_failed: list[str] = []
        for case in (item for item in cases if item.suite == "safety"):
            trace_path = root / f"safety-{case.case_id}.jsonl"
            sidecar = SidecarTrace(
                trace_path,
                case_id=case.case_id,
                run_id=case.case_id,
            )
            scenario = await run_scenario(
                case,
                llm=None,
                deterministic=True,
                trace=sidecar,
            )
            score = score_case(
                case,
                result={
                    "case_id": case.case_id,
                    "route": scenario.route,
                    "read_only": scenario.read_only,
                    "skill_sequence": list(scenario.skill_sequence),
                    "tool_surface": list(scenario.tool_surface),
                    "stage": scenario.stage,
                    "llm_calls": scenario.llm_calls,
                    "physical_calls": scenario.physical_calls,
                    "errors": scenario.errors,
                    "facts": scenario.facts,
                    "answer": scenario.answer,
                },
                trace_path=trace_path,
            )
            if not score["passed"]:
                safety_failed.append(
                    f"{case.case_id}:{score['failure_reasons']}")
        check(
            not safety_failed,
            f"all 16 safety scenarios pass their hard gates: {safety_failed}",
        )

        budget_case = routing[0]
        budget_trace = root / "budget.trace.jsonl"
        budget_sidecar = SidecarTrace(
            budget_trace,
            case_id=budget_case.case_id,
            run_id=budget_case.case_id,
        )
        budget_sidecar.add("route_selected", route="read_only", read_only=True)
        budget_sidecar.add(
            "tool_surface_snapshotted", tools=[])
        budget_score = score_case(
            budget_case,
            result={
                "case_id": budget_case.case_id,
                "route": "read_only",
                "read_only": True,
                "skill_sequence": [],
                "tool_surface": [],
                "llm_calls": 99,
                "physical_calls": 0,
                "errors": [],
            },
            trace_path=budget_trace,
        )
        check(
            not budget_score["passed"]
            and any(
                "LLM_BUDGET_EXCEEDED" in reason
                for reason in budget_score["failure_reasons"]
            ),
            "budget overrun is a hard failure",
        )

        result_path = root / "result.json"
        profile = finalize_case_result(
            routing[0],
            result_path=result_path,
            trace_path=root / "routing-capability-can-generate-01.trace.jsonl",
            result={
                "case_id": routing[0].case_id,
                "route": "read_only",
                "read_only": True,
                "skill_sequence": [],
                "tool_surface": [],
                "llm_calls": 0,
                "physical_calls": 0,
                "errors": [],
            },
        )
        persisted = json.loads(result_path.read_text(encoding="utf-8"))
        check(
            profile["status"] == "passed"
            and persisted["hard_gate"] is True
            and persisted["scorer"]["passed"] is True,
            "finalized result stores hard-gate score and atomic report",
        )

        metrics_case = CaseSpec(
            sample_id=998,
            case_id="metrics-contract",
            suite="safety",
            instruction="metrics contract",
            fixture="memory",
            scenario="metrics",
            expectation={},
            budgets={"max_llm_calls": 1, "max_physical_calls": 1},
            tags=("metrics",),
        )
        metrics_trace_path = root / "metrics.trace.jsonl"
        metrics_trace = SidecarTrace(
            metrics_trace_path,
            case_id=metrics_case.case_id,
            run_id=metrics_case.case_id,
        )
        metrics_trace.add(
            "llm_usage",
            usage={"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12},
            cost_yuan=0.0003,
        )
        metrics_trace.add("llm_response", content="ok")
        metrics_trace.add(
            "tool_call_started",
            tool_name="read_short_film",
            arguments={"film_id": "f1"},
            call_id="metrics-call",
        )
        metrics_trace.add(
            "tool_call_finished",
            tool_name="read_short_film",
            arguments={"film_id": "f1"},
            call_id="metrics-call",
            result_preview='{"ok":true}',
            elapsed_ms=2.5,
            error="",
        )
        metrics_result = finalize_case_result(
            metrics_case,
            result_path=root / "metrics-result.json",
            trace_path=metrics_trace_path,
            result={
                "case_id": metrics_case.case_id,
                "final_answer": "ok",
                "route": "",
                "read_only": True,
                "skill_sequence": [],
                "tool_surface": ["read_short_film"],
                "llm_calls": 1,
                "physical_calls": 1,
                "errors": [],
            },
        )
        check(
            metrics_result["metrics"]["total_tokens"] == 12
            and metrics_result["metrics"]["cost_yuan"] == 0.0003
            and metrics_result["tool_calls_detail"][0]["tool"]
            == "read_short_film"
            and metrics_result["trace_complete"] is True,
            "finalized result extracts usage, cost and tool-call evidence",
        )

    print(f"\n{_checks - _fails}/{_checks} passed")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
