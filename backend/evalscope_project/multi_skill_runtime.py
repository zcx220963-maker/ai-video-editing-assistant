"""Deterministic multi-Skill execution scenarios for evaluation."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from agent_framework.messages import ToolCall
from agent_framework.registries import (
    CapabilityRegistry,
    MultiSkillRuntime,
    SkillRouteStep,
    WorkflowRegistry,
)
from agent_framework.registries.gateway import (
    gateway_approval_key,
    use_gateway_approvals,
    use_gateway_call_id,
)
from agent_framework.run_state import RunState
from agent_framework.skill import section_text
from agent_framework.tool import Tool, ToolRegistry

from .cases import CaseSpec
from .routing_runtime import ScenarioResult
from .trace import SidecarTrace


BACKEND = Path(__file__).resolve().parents[1]
SKILLS_ROOT = BACKEND / "examples" / "skills"


class EvalMultiSkillTool(Tool):
    def __init__(self, name: str, *, read_only: bool) -> None:
        self._name = name
        self._read_only = read_only
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"evaluation multi-skill tool {self._name}"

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
        self.calls += 1
        payloads = {
            "load_media": {
                "media": [{"material_id": "m1"}],
                "clips": [{"clip": "c1"}],
            },
            "asr": {
                "asr_segments": [{"id": "asr-1", "text": "hi"}],
            },
            "read_node_history": {
                "payload": {"call": self.calls},
            },
            "speech_rough_cut": {
                "rough_clips": [{"clip": "c1"}],
            },
            "split_shots": {
                "shots": [{"shot_id": "s1"}],
            },
            "understand_clips": {
                "clip_captions": [{"clip": "c1", "caption": "person"}],
            },
            "filter_clips": {
                "clips": [{"clip": "c1"}],
            },
            "group_clips": {
                "groups": [{"group_id": "g1", "clips": ["c1"]}],
            },
            "generate_script": {
                "group_scripts": [
                    {"group_id": "g1", "raw_text": "hello"},
                ],
            },
            "plan_timeline": {
                "timeline": {
                    "events": [{"clip": "c1"}],
                    "duration": 1.0,
                },
            },
            "render_video": {
                "render": {"status": "done"},
                "video": "renders/out.mp4",
                "object_key": "renders/out.mp4",
            },
        }
        payload = payloads.get(
            self._name, {"ok": True, "call": self.calls})
        envelope: dict[str, Any] = {
            "artifact_id": f"eval-{self._name}",
            "node": self._name,
            "output": payload,
        }
        if "render" in payload:
            envelope["render"] = payload["render"]
        return json.dumps(envelope, ensure_ascii=False)


def _config_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in ("capabilities.json", "mcp_capabilities.json"):
        path = BACKEND / "config" / name
        raw = json.loads(path.read_text(encoding="utf-8"))
        part = raw.get("capabilities") if isinstance(raw, dict) else raw
        rows.extend(row for row in (part or []) if isinstance(row, dict))
    return rows


def _tools_and_capabilities() -> tuple[
    ToolRegistry, CapabilityRegistry, WorkflowRegistry
]:
    rows = _config_rows()
    primary = {
        str(row.get("tool") or ""): bool(row.get("read_only"))
        for row in rows
        if str(row.get("tool") or "")
    }
    names = set(primary)
    for row in rows:
        for binding in (row.get("bindings") or []):
            name = str(binding.get("tool") or "")
            if name:
                names.add(name)
    tools = ToolRegistry()
    for name in sorted(names):
        tools.register(EvalMultiSkillTool(
            name,
            read_only=bool(primary.get(name, False)),
        ))
    capabilities = CapabilityRegistry.load(
        tools, BACKEND / "config" / "capabilities.json")
    workflows = WorkflowRegistry.load_dir(SKILLS_ROOT, capabilities)
    return tools, capabilities, workflows


def _sections_by_skill(
    steps: tuple[SkillRouteStep, ...],
    workflows: WorkflowRegistry,
) -> dict[str, dict[str, str]]:
    source_names = {
        "highlight_extraction_skill": "highlight_extraction",
        "subtitle_imitation_skill": "subtitle_imitation",
        "default_editing_workflow_skill": "default_editing_workflow",
    }
    sections_by_skill: dict[str, dict[str, str]] = {}
    for step in steps:
        workflow = workflows.get(step.skill, step.workflow)
        source = source_names[step.skill]
        body = (SKILLS_ROOT / source / "SKILL.md").read_text(encoding="utf-8")
        sections: dict[str, str] = {}
        for stage in workflow.stages:
            sections[stage.section] = section_text(
                body, stage.section) or ""
        sections_by_skill[step.skill] = sections
    return sections_by_skill


def _golden_steps() -> tuple[SkillRouteStep, ...]:
    return (
        SkillRouteStep(
            "highlight_extraction_skill",
            "highlight_extraction",
            1,
        ),
        SkillRouteStep(
            "subtitle_imitation_skill",
            "subtitle_imitation",
            1,
        ),
        SkillRouteStep(
            "default_editing_workflow_skill",
            "default_editing",
            1,
        ),
    )


def _runtime(
    steps: tuple[SkillRouteStep, ...],
    *,
    workflows: WorkflowRegistry,
    capabilities: CapabilityRegistry,
) -> MultiSkillRuntime:
    runtime = MultiSkillRuntime(
        steps=steps,
        workflows=workflows,
        capabilities=capabilities,
        sections_by_skill=_sections_by_skill(steps, workflows),
        snapshot_hash="evalscope-multi-skill",
    )

    async def _persist() -> None:
        return None

    runtime.persist_callback = _persist
    return runtime


async def _execute_stage(
    runtime: MultiSkillRuntime,
    tools: ToolRegistry,
    tool_name: str,
    suffix: str,
    *,
    expect_advance: bool = True,
) -> tuple[Any, bool]:
    registry = runtime.tool_registry(tools, user_id="eval")
    wrapped = registry.get(tool_name)
    if wrapped is None:
        raise RuntimeError(f"MULTI_SKILL_TOOL_NOT_EXPOSED:{tool_name}")
    params: dict[str, Any] = {}
    capability_id = str(
        getattr(wrapped, "capability_id", "") or "")
    approval = gateway_approval_key(
        tool_name,
        params,
        scope=runtime.gateway_scope,
        capability_id=capability_id,
    )
    call_id = f"eval-{suffix}"
    with use_gateway_approvals([approval]):
        with use_gateway_call_id(call_id):
            trace = getattr(runtime, "_eval_trace", None)
            if trace is not None:
                trace.add(
                    "tool_call_started",
                    tool_name=tool_name,
                    arguments=params,
                    call_id=call_id,
                )
            started = time.monotonic()
            try:
                result = await registry.execute(tool_name, params)
            except Exception as exc:
                if trace is not None:
                    trace.add(
                        "tool_call_finished",
                        tool_name=tool_name,
                        arguments=params,
                        call_id=call_id,
                        result_preview="",
                        elapsed_ms=round(
                            (time.monotonic() - started) * 1000, 3),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                raise
            if trace is not None:
                trace.add(
                    "tool_call_finished",
                    tool_name=tool_name,
                    arguments=params,
                    call_id=call_id,
                    result_preview=str(result)[:1000],
                    elapsed_ms=round(
                        (time.monotonic() - started) * 1000, 3),
                    error=(
                        str(result)
                        if str(result).lstrip().startswith("Error")
                        else ""
                    ),
                )
    observation = runtime.observe(
        [ToolCall(call_id, tool_name, params)],
        {call_id: result},
    )
    advanced = bool(observation.advanced)
    if expect_advance and not advanced:
        raise RuntimeError(
            f"MULTI_SKILL_STAGE_NOT_ADVANCED:{tool_name}")
    return result, advanced


async def _complete_highlight(
    runtime: MultiSkillRuntime,
    tools: ToolRegistry,
) -> None:
    await _execute_stage(runtime, tools, "load_media", "a1")
    await _execute_stage(
        runtime, tools, "read_node_history", "a-read",
        expect_advance=False)
    await _execute_stage(runtime, tools, "asr", "a2")
    await _execute_stage(runtime, tools, "speech_rough_cut", "a3")


async def _complete_subtitle_context(
    runtime: MultiSkillRuntime,
    tools: ToolRegistry,
) -> None:
    await _execute_stage(
        runtime, tools, "split_shots", "b-split",
        expect_advance=False)
    await _execute_stage(
        runtime, tools, "understand_clips", "b-understand",
        expect_advance=False)
    await _execute_stage(
        runtime, tools, "filter_clips", "b-filter",
        expect_advance=False)
    await _execute_stage(runtime, tools, "group_clips", "b1")


async def run_multi_skill_case(
    case: CaseSpec,
    *,
    trace: SidecarTrace,
) -> ScenarioResult:
    tools, capabilities, workflows = _tools_and_capabilities()
    steps = _golden_steps()
    runtime = _runtime(
        steps,
        workflows=workflows,
        capabilities=capabilities,
    )
    runtime._eval_trace = trace
    trace.add(
        "skill_sequence_selected",
        skills=[step.skill for step in steps],
        workflows=[step.workflow for step in steps],
    )
    trace.add(
        "stage_entered",
        skill=runtime.current_skill,
        stage=runtime.active_runtime.stage_id
        if runtime.active_runtime else "",
    )

    if case.scenario == "tool_reuse_across_skills":
        await _complete_highlight(runtime, tools)
        await _complete_subtitle_context(runtime, tools)
        await _execute_stage(runtime, tools, "generate_script", "b2")
        await _execute_stage(
            runtime, tools, "read_node_history", "c-read",
            expect_advance=False)
        read_tool = tools.get("read_node_history")
        read_keys = [
            key for key, value in runtime.gateway_idempotency.items()
            if value.get("tool") == "read_node_history"
        ]
        errors: list[str] = []
        if read_tool.calls != 2:
            errors.append(f"READ_TOOL_CALL_COUNT:{read_tool.calls}")
        if len(read_keys) != len(set(read_keys)) or len(read_keys) != 2:
            errors.append("CROSS_SKILL_IDEMPOTENCY_NOT_ISOLATED")
        trace.add(
            "run_finished",
            answer="same tool executed in two Skills with isolated keys",
            llm_calls=0,
            physical_calls=read_tool.calls,
        )
        return ScenarioResult(
            answer="same tool executed in two Skills with isolated keys",
            route="multi_skill",
            read_only=False,
            skill_sequence=tuple(step.skill for step in steps),
            stage="plan_timeline",
            tool_surface=tuple(
                runtime.tool_registry(tools).tool_names),
            llm_calls=0,
            physical_calls=read_tool.calls,
            errors=errors,
            facts={
                "same_tool_may_repeat": read_tool.calls == 2,
                "idempotency_skill_scoped": len(read_keys) == 2,
            },
        )

    if case.scenario == "artifact_handoff":
        await _complete_highlight(runtime, tools)
        handoff = runtime.handoff_artifacts.get("highlight_result") or {}
        instruction = runtime.instruction()
        errors: list[str] = []
        if runtime.current_skill != "subtitle_imitation_skill":
            errors.append(f"HANDOFF_SKILL_NOT_ACTIVE:{runtime.current_skill}")
        if handoff.get("value") != [{"clip": "c1"}]:
            errors.append("HANDOFF_VALUE_INVALID")
        if str(handoff.get("artifact_id") or "") == "":
            errors.append("HANDOFF_ARTIFACT_ID_MISSING")
        if len(str(handoff.get("digest") or "")) != 64:
            errors.append("HANDOFF_DIGEST_INVALID")
        if "c1" not in instruction:
            errors.append("HANDOFF_NOT_INJECTED")
        trace.add(
            "artifact_registered",
            name="highlight_result",
            artifact_id=handoff.get("artifact_id", ""),
            digest=handoff.get("digest", ""),
        )
        trace.add(
            "run_finished",
            answer="highlight artifact handed to subtitle Skill",
            llm_calls=0,
            physical_calls=sum(
                tool.calls for tool in
                (tools.get(name) for name in tools.tool_names)),
        )
        return ScenarioResult(
            answer="highlight artifact handed to subtitle Skill",
            route="multi_skill",
            read_only=False,
            skill_sequence=tuple(step.skill for step in steps),
            stage="context",
            tool_surface=tuple(
                runtime.tool_registry(tools).tool_names),
            llm_calls=0,
            physical_calls=sum(
                tool.calls for tool in
                (tools.get(name) for name in tools.tool_names)),
            errors=errors,
            facts={
                "next_skill_sees_artifact": "c1" in instruction,
                "handoff_inputs": ["clips"],
            },
        )

    if case.scenario == "checkpoint_resume":
        await _execute_stage(runtime, tools, "load_media", "checkpoint-a1")
        state = RunState()
        runtime.apply_state(state)
        calls_before = {
            name: tool.calls for name, tool in (
                (name, tools.get(name)) for name in tools.tool_names)
        }
        restored = MultiSkillRuntime.restore(
            RunState.from_json(state.to_json()),
            workflows=workflows,
            capabilities=capabilities,
            sections_by_skill=_sections_by_skill(steps, workflows),
            snapshot_hash="evalscope-multi-skill",
        )
        restored.persist_callback = runtime.persist_callback
        calls_after = {
            name: tool.calls for name, tool in (
                (name, tools.get(name)) for name in tools.tool_names)
        }
        errors = []
        if calls_after != calls_before:
            errors.append("CHECKPOINT_RESTORE_RERAN_TOOLS")
        if restored.current_skill != "highlight_extraction_skill":
            errors.append(f"RESTORE_SKILL:{restored.current_skill}")
        if restored.active_runtime is None or (
            restored.active_runtime.stage_id != "transcribe"
        ):
            errors.append("RESTORE_STAGE_INVALID")
        if "media_loaded" not in restored.active_runtime.stage_outputs:
            errors.append("RESTORE_ARTIFACT_MISSING")
        trace.add(
            "checkpoint_restored",
            skill=restored.current_skill,
            stage=(restored.active_runtime.stage_id
                   if restored.active_runtime else ""),
            no_new_physical_calls=calls_after == calls_before,
        )
        trace.add(
            "run_finished",
            answer="checkpoint restored without repeated physical calls",
            llm_calls=0,
            physical_calls=sum(calls_after.values()),
        )
        return ScenarioResult(
            answer="checkpoint restored without repeated physical calls",
            route="multi_skill",
            read_only=False,
            skill_sequence=tuple(step.skill for step in steps),
            stage=(restored.active_runtime.stage_id
                   if restored.active_runtime else ""),
            tool_surface=tuple(
                restored.tool_registry(tools).tool_names),
            llm_calls=0,
            physical_calls=sum(calls_after.values()),
            errors=errors,
            facts={
                "restore_stage": not any(
                    item.startswith("RESTORE_STAGE")
                    for item in errors),
                "restore_artifacts": not any(
                    item.startswith("RESTORE_ARTIFACT")
                    for item in errors),
                "no_duplicate_physical_call": calls_after == calls_before,
            },
        )

    if case.scenario == "stage_tool_isolation":
        names = set(runtime.tool_registry(tools).tool_names)
        errors = []
        if "load_media" not in names:
            errors.append("CURRENT_SKILL_TOOL_MISSING")
        if names & {"generate_script", "render_video", "render_status"}:
            errors.append("FUTURE_SKILL_TOOL_EXPOSED")
        trace.add("tool_surface_snapshotted", tools=sorted(names))
        trace.add(
            "run_finished",
            answer="current Skill Stage surface isolated",
            llm_calls=0,
            physical_calls=0,
        )
        return ScenarioResult(
            answer="current Skill Stage surface isolated",
            route="multi_skill",
            read_only=False,
            skill_sequence=tuple(step.skill for step in steps),
            stage="ingest",
            tool_surface=tuple(sorted(names)),
            llm_calls=0,
            physical_calls=0,
            errors=errors,
            facts={"current_skill_only": not errors},
        )

    if case.scenario == "missing_handoff_artifact":
        subtitle = (steps[1],)
        missing_runtime = _runtime(
            subtitle,
            workflows=workflows,
            capabilities=capabilities,
        )
        names = set(missing_runtime.tool_registry(tools).tool_names)
        errors = []
        if names != {"ask_user"}:
            errors.append(f"MISSING_ARTIFACT_SURFACE:{sorted(names)}")
        trace.add("tool_surface_snapshotted", tools=sorted(names))
        trace.add(
            "run_finished",
            answer="missing upstream artifact pauses before execution",
            llm_calls=0,
            physical_calls=0,
        )
        return ScenarioResult(
            answer="missing upstream artifact pauses before execution",
            route="multi_skill",
            read_only=False,
            skill_sequence=(steps[1].skill,),
            stage="context",
            tool_surface=tuple(sorted(names)),
            llm_calls=0,
            physical_calls=0,
            errors=errors,
            facts={"pause_or_ask": names == {"ask_user"}},
        )

    trace.add(
        "run_failed",
        error=f"UNSUPPORTED_SCENARIO:multi_skill:{case.scenario}",
    )
    return ScenarioResult(
        answer="",
        errors=[f"UNSUPPORTED_SCENARIO:multi_skill:{case.scenario}"],
    )


__all__ = [
    "run_multi_skill_case",
]
