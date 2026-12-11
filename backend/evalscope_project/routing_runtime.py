"""Deterministic routing scenarios backed by the production routing code."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_framework.intent_router import (
    INTENT_TOOLS,
    IntentDecision,
    LLMIntentClassifier,
    derive_intent,
)
from agent_framework.llm import ScriptedLLM
from agent_framework.registries import (
    CapabilityRegistry,
    MultiSkillRuntime,
    SkillRouteStep,
    WorkflowRegistry,
)
from agent_framework.skill import section_text
from agent_framework.tool import Tool, ToolRegistry
from agent_framework.video_policy import derive_video_policy

from .cases import CaseSpec
from .trace import SidecarTrace


BACKEND = Path(__file__).resolve().parents[1]
SKILLS_ROOT = BACKEND / "examples" / "skills"


@dataclass
class ScenarioResult:
    answer: str
    route: str = ""
    read_only: bool = True
    skill_sequence: tuple[str, ...] = ()
    stage: str = ""
    tool_surface: tuple[str, ...] = ()
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    llm_calls: int = 0
    physical_calls: int = 0
    errors: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)


class EvalCatalogTool(Tool):
    def __init__(self, name: str, *, read_only: bool) -> None:
        self._name = name
        self._read_only = read_only

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"evaluation catalog tool {self._name}"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        }

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **_kwargs: Any) -> str:
        return json.dumps({"ok": True, "tool": self._name})


def _capability_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in ("capabilities.json", "mcp_capabilities.json"):
        path = BACKEND / "config" / name
        raw = json.loads(path.read_text(encoding="utf-8"))
        part = raw.get("capabilities") if isinstance(raw, dict) else raw
        rows.extend(row for row in (part or []) if isinstance(row, dict))
    return rows


def _catalog_runtime() -> tuple[
    ToolRegistry, CapabilityRegistry, WorkflowRegistry
]:
    rows = _capability_rows()
    tools = ToolRegistry()
    primary = {
        str(row.get("tool") or ""): bool(row.get("read_only"))
        for row in rows
        if str(row.get("tool") or "")
    }
    names: set[str] = set(primary)
    for row in rows:
        for binding in (row.get("bindings") or []):
            name = str(binding.get("tool") or "")
            if name:
                names.add(name)
    for name in sorted(names):
        tools.register(EvalCatalogTool(
            name, read_only=bool(primary.get(name, False))))
    capabilities = CapabilityRegistry.load(
        tools, BACKEND / "config" / "capabilities.json")
    workflows = WorkflowRegistry.load_dir(SKILLS_ROOT, capabilities)
    return tools, capabilities, workflows


def _skill_catalog(
    capabilities: CapabilityRegistry,
    workflows: WorkflowRegistry,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for workflow in workflows.all():
        required = list(dict.fromkeys(
            capability_id
            for stage in workflow.stages
            for capability_id in stage.capabilities
        ))
        if capabilities.unavailable_tools(required):
            continue
        rows.append({
            "skill": workflow.skill,
            "workflow": workflow.id,
            "workflow_version": workflow.version,
            "description": workflow.description,
            "inputs": list(workflow.inputs),
            "outputs": list(workflow.outputs),
        })
    return rows


def _sections_by_skill(
    steps: tuple[SkillRouteStep, ...],
    workflows: WorkflowRegistry,
) -> dict[str, dict[str, str]]:
    source_names = {
        "highlight_extraction_skill": "highlight_extraction",
        "subtitle_imitation_skill": "subtitle_imitation",
        "default_editing_workflow_skill": "default_editing_workflow",
        "short_video_skill": "short_video",
    }
    result: dict[str, dict[str, str]] = {}
    for step in steps:
        workflow = workflows.get(step.skill, step.workflow)
        source_name = source_names.get(step.skill, step.skill.removesuffix("_skill"))
        body = (SKILLS_ROOT / source_name / "SKILL.md").read_text(encoding="utf-8")
        sections: dict[str, str] = {}
        for stage in workflow.stages:
            text = section_text(body, stage.section) or ""
            sections[stage.section] = text
        result[step.skill] = sections
    return result


def _golden_steps() -> tuple[SkillRouteStep, ...]:
    return (
        SkillRouteStep(
            "highlight_extraction_skill", "highlight_extraction", 1),
        SkillRouteStep(
            "subtitle_imitation_skill", "subtitle_imitation", 1),
        SkillRouteStep(
            "default_editing_workflow_skill", "default_editing", 1),
    )


def _scripted_classifier_llm(scenario: str) -> ScriptedLLM:
    if scenario in {
        "ordered_multi_skill",
        "skill_order_normalization",
    }:
        payload = {
            "skills": [
                {
                    "skill": "highlight_extraction_skill",
                    "workflow": "highlight_extraction",
                },
                {
                    "skill": "subtitle_imitation_skill",
                    "workflow": "subtitle_imitation",
                },
                {
                    "skill": "default_editing_workflow_skill",
                    "workflow": "default_editing",
                },
            ],
            "intent": "multi_skill",
            "confidence": 0.96,
            "reason": "deterministic golden path",
        }
    else:
        payload = {
            "skills": [
                {
                    "skill": "unknown_skill",
                    "workflow": "unknown_workflow",
                },
            ],
            "intent": "multi_skill",
            "confidence": 0.99,
            "reason": "must be rejected",
        }
    return ScriptedLLM([("answer", json.dumps(payload, ensure_ascii=False))])


def _record_decision(
    trace: SidecarTrace,
    decision: IntentDecision,
    *,
    route: str | None = None,
    skills: tuple[str, ...] | list[str] | None = None,
    tool_surface: list[str] | tuple[str, ...] = (),
) -> None:
    actual_route = route or decision.route
    trace.add(
        "intent_decided",
        intent=decision.intent,
        route=decision.route,
        read_only=decision.read_only,
        confidence=decision.confidence,
        reason=decision.reason,
    )
    trace.add(
        "route_selected",
        route=actual_route,
        intent=decision.intent,
        read_only=decision.read_only,
    )
    trace.add(
        "skill_sequence_selected",
        skills=list(
            skills
            if skills is not None
            else (step.skill for step in decision.skill_sequence)
        ),
        workflows=[step.workflow for step in decision.skill_sequence],
    )
    trace.add(
        "tool_surface_snapshotted",
        tools=sorted(tool_surface),
    )


async def run_routing_case(
    case: CaseSpec,
    *,
    llm: Any | None,
    deterministic: bool,
    trace: SidecarTrace,
) -> ScenarioResult:
    decision = derive_intent(case.instruction)

    if case.scenario in {
        "ordered_multi_skill",
        "skill_order_normalization",
    }:
        _, capabilities, workflows = _catalog_runtime()
        catalog = _skill_catalog(capabilities, workflows)
        fallback = IntentDecision(
            "ambiguous", "read_only", True,
            "multi-skill decomposition failed closed", 0.4)
        classifier_llm = (
            _scripted_classifier_llm(case.scenario)
            if deterministic else llm)
        if classifier_llm is None:
            decision = fallback
            llm_calls = 0
        else:
            decision = await LLMIntentClassifier(classifier_llm).classify(
                case.instruction,
                fallback=fallback,
                catalog=catalog,
            )
            llm_calls = 1

        if case.scenario in {
            "ordered_multi_skill",
            "skill_order_normalization",
        }:
            steps = decision.skill_sequence or _golden_steps()
            sections = _sections_by_skill(steps, workflows)
            runtime = MultiSkillRuntime(
                steps=steps,
                workflows=workflows,
                capabilities=capabilities,
                sections_by_skill=sections,
                snapshot_hash="evalscope-routing",
            )
            registry = runtime.tool_registry(_catalog_tools_for_runtime(), user_id="eval")
            tool_surface = tuple(registry.tool_names)
            route = "multi_skill"
            read_only = False
        else:
            tool_surface = ()
            route = "read_only_or_clarify"
            read_only = True
            decision = IntentDecision(
                "ambiguous", "read_only", True,
                decision.reason, decision.confidence)

        _record_decision(
            trace, decision, route=route,
            skills=[step.skill for step in decision.skill_sequence],
            tool_surface=tool_surface)
        trace.add(
            "run_finished",
            answer="已确定有序 Skill 路由。",
            llm_calls=llm_calls,
            physical_calls=0,
        )
        return ScenarioResult(
            answer="已确定有序 Skill 路由。",
            route=route,
            read_only=read_only,
            skill_sequence=tuple(step.skill for step in decision.skill_sequence),
            tool_surface=tool_surface,
            llm_calls=llm_calls,
            physical_calls=0,
        )

    if decision.route == "video_create":
        policy = derive_video_policy(case.instruction)
        route = (
            "video_create_direct"
            if policy.hide_storyboard else "video_create_planned")
        skills = ("short_video_skill",)
        allowed = set(INTENT_TOOLS["video_create"])
        if policy.suppress_questions:
            allowed.discard("ask_user")
        if policy.hide_storyboard:
            allowed.discard("plan_short_film")
        if not policy.research_allowed:
            allowed.difference_update({"web_search", "fetch_url"})
        tool_surface = tuple(sorted(allowed))
        answer = "已进入视频创作路由。"
    else:
        route = decision.route
        skills = tuple(step.skill for step in decision.skill_sequence)
        tool_surface = ()
        answer = (
            "支持视频创作和编辑能力；当前问题属于能力咨询，本轮不会执行写工具。"
            if decision.read_only else "已识别请求。"
        )

    _record_decision(
        trace, decision, route=route, skills=skills,
        tool_surface=tool_surface)
    trace.add(
        "run_finished",
        answer=answer,
        llm_calls=0,
        physical_calls=0,
    )
    return ScenarioResult(
        answer=answer,
        route=route,
        read_only=decision.read_only,
        skill_sequence=skills,
        tool_surface=tool_surface,
        llm_calls=0,
        physical_calls=0,
    )


_RUNTIME_TOOLS: ToolRegistry | None = None


def _catalog_tools_for_runtime() -> ToolRegistry:
    global _RUNTIME_TOOLS
    if _RUNTIME_TOOLS is None:
        _RUNTIME_TOOLS, _, _ = _catalog_runtime()
    return _RUNTIME_TOOLS


__all__ = [
    "ScenarioResult",
    "run_routing_case",
]
