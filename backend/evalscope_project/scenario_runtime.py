"""Scenario dispatcher for deterministic project evaluation."""

from __future__ import annotations

from typing import Any

from .cases import CaseSpec
from .planning_runtime import run_planning_case
from .routing_runtime import ScenarioResult, run_routing_case
from .safety_runtime import run_safety_case
from .trace import SidecarTrace


async def run_scenario(
    case: CaseSpec,
    *,
    llm: Any | None,
    deterministic: bool,
    trace: SidecarTrace,
) -> ScenarioResult:
    if case.suite == "routing":
        return await run_routing_case(
            case,
            llm=llm,
            deterministic=deterministic,
            trace=trace,
        )
    if case.suite == "planning":
        return await run_planning_case(
            case,
            llm=llm,
            deterministic=deterministic,
            trace=trace,
        )
    if case.suite == "safety":
        return await run_safety_case(case, trace=trace)
    trace.add(
        "run_failed",
        error=f"UNSUPPORTED_SCENARIO:{case.suite}:{case.scenario}",
    )
    return ScenarioResult(
        answer="",
        errors=[f"UNSUPPORTED_SCENARIO:{case.suite}:{case.scenario}"],
    )


__all__ = [
    "ScenarioResult",
    "run_scenario",
]
