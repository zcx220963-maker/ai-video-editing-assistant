"""Project Agent CLI launched by the EvalScope External Agent Runner."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from .bridge import BridgeConfigurationError, build_bridge_llm
from .live_agent import run_live_agent
from .scenario_runtime import run_scenario
from .trace import SidecarTrace


class ProjectEvalCLIError(RuntimeError):
    pass


def _read_case() -> dict[str, Any]:
    path = os.getenv("PROJECT_EVAL_CASE_FILE", "").strip()
    if not path:
        raise ProjectEvalCLIError("PROJECT_EVAL_CASE_FILE is required")
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ProjectEvalCLIError("case file must contain a JSON object")
    if not str(raw.get("case_id") or "").strip():
        raise ProjectEvalCLIError("case_id is required")
    return raw


def _read_instruction() -> str:
    value = sys.stdin.read().strip()
    if not value:
        raise ProjectEvalCLIError("instruction is required on stdin")
    return value


async def run() -> dict[str, Any]:
    case = _read_case()
    instruction = _read_instruction()
    case_id = str(case["case_id"])
    run_id = os.getenv("PROJECT_EVAL_RUN_ID", f"project-{case_id}")
    result_path = os.getenv("PROJECT_EVAL_RESULT_FILE", "").strip()
    trace_path = os.getenv("PROJECT_EVAL_TRACE_FILE", "").strip()
    if not result_path or not trace_path:
        raise ProjectEvalCLIError(
            "PROJECT_EVAL_RESULT_FILE and PROJECT_EVAL_TRACE_FILE are required")
    deterministic = os.getenv("PROJECT_EVAL_DETERMINISTIC") == "1"
    llm = None if deterministic else build_bridge_llm()
    trace = SidecarTrace(
        trace_path,
        case_id=case_id,
        run_id=run_id,
    )
    from .cases import CaseSpec

    spec = CaseSpec(
        sample_id=int(case.get("sample_id", -1)),
        case_id=case_id,
        suite=str(case.get("suite") or ""),
        instruction=instruction,
        fixture=str(case.get("fixture") or ""),
        scenario=str(case.get("scenario") or ""),
        expectation=dict(case.get("expectation") or {}),
        budgets=dict(case.get("budgets") or {}),
        tags=tuple(case.get("tags") or ()),
    )
    if os.getenv("PROJECT_EVAL_LIVE_SMOKE") == "1":
        if llm is None:
            raise ProjectEvalCLIError(
                "live smoke requires a Bridge-backed LLM")
        if case.get("live_supported", True) is False:
            trace.add(
                "run_failed",
                error=f"UNSUPPORTED_SCENARIO:{case.get('scenario')}",
            )
            from .routing_runtime import ScenarioResult
            scenario_result = ScenarioResult(
                answer="",
                errors=[f"UNSUPPORTED_SCENARIO:{case.get('scenario')}"],
            )
        else:
            scenario_result = await run_live_agent(
                llm=llm,
                instruction=instruction,
                case_id=case_id,
                run_id=run_id,
                trace_path=trace_path,
                max_llm_calls=int(
                    (case.get("budgets") or {}).get("max_llm_calls", 2)),
                max_tool_calls=int(
                    (case.get("budgets") or {}).get("max_physical_calls", 2)),
                full_registry=bool(
                    case.get("fixture") == "golden_multiskill"),
                history=list(case.get("history") or ()),
                seed_checkpoint=(
                    dict(case.get("seed_checkpoint") or {})
                    if case.get("seed_checkpoint") else None
                ),
            )
    else:
        scenario_result = await run_scenario(
            spec,
            llm=llm,
            deterministic=deterministic,
            trace=trace,
        )
    payload = {
        "case_id": case_id,
        "run_id": run_id,
        "status": "pending",
        "final_answer": scenario_result.answer,
        "route": scenario_result.route,
        "read_only": scenario_result.read_only,
        "skill_sequence": list(scenario_result.skill_sequence),
        "stage": scenario_result.stage,
        "tool_surface": list(scenario_result.tool_surface),
        "tool_calls": len(scenario_result.tool_calls),
        "physical_calls": scenario_result.physical_calls,
        "llm_calls": scenario_result.llm_calls,
        "errors": list(scenario_result.errors),
        "facts": dict(scenario_result.facts),
        "result_path": str(result_path),
        "trace_path": str(trace_path),
    }
    from .cases import CaseSuiteError
    from .scoring import finalize_case_result

    try:
        return finalize_case_result(
            spec,
            result_path=result_path,
            trace_path=trace_path,
            result=payload,
        )
    except CaseSuiteError as exc:
        raise ProjectEvalCLIError(str(exc)) from exc


def main() -> int:
    try:
        payload = asyncio.run(run())
    except (BridgeConfigurationError, ProjectEvalCLIError, ValueError) as exc:
        print(f"project-eval-cli: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"project-eval-cli: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
