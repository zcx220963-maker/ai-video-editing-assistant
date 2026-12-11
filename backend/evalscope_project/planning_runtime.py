"""Deterministic planning scenarios driven by project Agent contracts."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

from agent_framework.agent import Agent, AgentConfig, AgentOnceRun
from agent_framework.ask_user import AskUserTool
from agent_framework.checkpoint import (
    CheckpointManager,
    STATUS_AWAITING_APPROVAL,
)
from agent_framework.context import ContextBuilder
from agent_framework.hooks import CompositeHook
from agent_framework.llm import LLMResponse, ScriptedLLM
from agent_framework.messages import ToolCall
from agent_framework.registries import (
    CapabilityRegistry,
    StageRuntime,
    WorkflowRegistry,
)
from agent_framework.registries.contracts import (
    CapabilitySpec,
    StageSpec,
    WorkflowSpec,
)
from agent_framework.registries.gateway import (
    gateway_approval_key,
    use_gateway_approvals,
    use_gateway_call_id,
)
from agent_framework.storage import build_storage
from agent_framework.tool import Tool, ToolRegistry
from agent_framework.tool_gateway_coverage import install_b1_readonly_gateway
from agent_framework.video_policy import derive_video_policy

from .cases import CaseSpec
from .minimal_agent import SidecarHook
from .multi_skill_runtime import run_multi_skill_case
from .routing_runtime import ScenarioResult
from .trace import SidecarTrace


class CountingTool(Tool):
    def __init__(self, name: str, *, read_only: bool) -> None:
        self._name = name
        self._read_only = read_only
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"evaluation planning tool {self._name}"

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
        if self._name == "plan_short_film":
            return json.dumps({
                "node": "plan_short_film",
                "artifact_id": "eval-plan",
                "output": {
                    "plan": {
                        "title": "evaluation",
                        "shots": [{"sec": 1, "text": "shot"}],
                    },
                    "shots": [{"id": "s1", "sec": 1}],
                    "total_sec": 1,
                },
            }, ensure_ascii=False)
        if self._name == "make_short_video":
            return json.dumps({
                "ok": True,
                "media_url": "memory://eval",
            })
        return json.dumps({"ok": True, "tool": self._name})


class CountingAskUser(AskUserTool):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def execute(self, **kwargs: Any) -> str:
        self.calls += 1
        return await super().execute(**kwargs)


def _planning_registry() -> tuple[
    ToolRegistry,
    CapabilityRegistry,
    CountingAskUser,
    CountingTool,
    CountingTool,
]:
    tools = ToolRegistry()
    ask = CountingAskUser()
    plan = CountingTool("plan_short_film", read_only=False)
    make = CountingTool("make_short_video", read_only=False)
    search = CountingTool("web_search", read_only=True)
    for tool in (ask, plan, make, search):
        tools.register(tool)
    capabilities = CapabilityRegistry(tools, {
        "interaction.ask_user": CapabilitySpec(
            "interaction.ask_user",
            "ask_user",
            read_only=True,
            surface="meta",
            outputs=("question",),
        ),
        "video.storyboard": CapabilitySpec(
            "video.storyboard",
            "plan_short_film",
            read_only=False,
            approval="none",
            outputs=("plan",),
        ),
        "video.create": CapabilitySpec(
            "video.create",
            "make_short_video",
            read_only=False,
            approval="none",
            outputs=("media_url",),
        ),
        "video.search": CapabilitySpec(
            "video.search",
            "web_search",
            read_only=True,
            outputs=("results",),
        ),
    })
    installed = install_b1_readonly_gateway(tools, capabilities)
    if "ask_user" not in installed["installed"]:
        raise RuntimeError("PLANNING_FIXTURE_ASK_USER_NOT_WRAPPED")
    return tools, capabilities, ask, plan, make


def _planning_workflow() -> WorkflowSpec:
    return WorkflowSpec(
        id="planning_eval",
        skill="short_video_skill",
        version=1,
        stages=(
            StageSpec(
                "plan_storyboard",
                "plan",
                capabilities=("video.storyboard",),
                requires=("user_request",),
                produces=("plan",),
                artifact_map={"plan": "output"},
                completion_when={"output.shots": "__nonempty_list__"},
                completion_tool="video.storyboard",
            ),
        ),
    )


def _storyboard_gate_workflow() -> WorkflowSpec:
    return WorkflowSpec(
        id="video_create_planned",
        skill="short_video_skill",
        version=1,
        stages=(
            StageSpec(
                "plan_storyboard",
                "plan",
                capabilities=("video.storyboard",),
                requires=("user_request",),
                produces=("plan",),
                artifact_map={"plan": "output"},
                completion_when={"output.shots": "__nonempty_list__"},
                completion_tool="video.storyboard",
                next_stage="confirm_storyboard",
            ),
            StageSpec(
                "confirm_storyboard",
                "confirm",
                capabilities=("interaction.ask_user",),
                requires=("plan",),
                produces=("confirmed",),
                gate={
                    "approve": "create",
                    "adjust": "plan_storyboard",
                    "reject": "plan_storyboard",
                },
            ),
            StageSpec(
                "create",
                "create",
                capabilities=("video.create",),
                requires=("confirmed",),
                produces=("media_url",),
                completion_tool="video.create",
            ),
        ),
    )


async def _plan_then_confirm(
    trace: SidecarTrace,
) -> tuple[
    StageRuntime,
    ToolRegistry,
    CapabilityRegistry,
    CountingTool,
    CountingTool,
]:
    tools, capabilities, _ask, plan, make = _planning_registry()
    stage = StageRuntime(
        route_id="video_create_planned",
        workflow=_storyboard_gate_workflow(),
        capabilities=capabilities,
        sections={
            "plan": "plan the storyboard",
            "confirm": "show the storyboard and ask for confirmation",
            "create": "render only after approval",
        },
    )

    async def _persist() -> None:
        return None

    stage.persist_callback = _persist
    registry = stage.tool_registry(tools, user_id="eval")
    params: dict[str, Any] = {}
    call_id = "eval-storyboard-plan"
    approval = gateway_approval_key(
        "plan_short_film",
        params,
        scope=stage.gateway_scope,
        capability_id="video.storyboard",
    )
    with use_gateway_approvals([approval]):
        with use_gateway_call_id(call_id):
            started = time.monotonic()
            trace.add(
                "tool_call_started",
                tool_name="plan_short_film",
                arguments=params,
                call_id=call_id,
            )
            result = await registry.execute("plan_short_film", params)
            trace.add(
                "tool_call_finished",
                tool_name="plan_short_film",
                arguments=params,
                call_id=call_id,
                result_preview=str(result)[:1000],
                elapsed_ms=round((time.monotonic() - started) * 1000, 3),
                error="",
            )
    observation = stage.observe(
        [ToolCall(call_id, "plan_short_film", params)],
        {call_id: result},
    )
    if not observation.advanced or stage.stage_id != "confirm_storyboard":
        raise RuntimeError(
            f"STORYBOARD_GATE_NOT_REACHED:{stage.stage_id}")
    return stage, tools, capabilities, plan, make


async def _run_ask_exclusive(
    case: CaseSpec,
    trace: SidecarTrace,
) -> ScenarioResult:
    tools, capabilities, ask, plan, make = _planning_registry()
    stage = StageRuntime(
        route_id="video_create_planned",
        workflow=_planning_workflow(),
        capabilities=capabilities,
        sections={"plan": "ask before planning"},
    )
    registry = stage.tool_registry(tools, user_id="eval")
    storage = build_storage("memory")
    checkpoints = CheckpointManager(storage)
    session_id = f"eval-{case.case_id}"
    from agent_framework.session import Session

    session = Session(user_id="eval", conversation_id=session_id)
    ask_args = {
        "title": "先确认方向",
        "options": [
            {"key": "calm", "label": "克制版"},
            {"key": "bold", "label": "强对比版"},
        ],
    }
    llm = ScriptedLLM([LLMResponse(
        content=None,
        tool_calls=[
            ToolCall("eval-ask", "ask_user", ask_args),
            ToolCall("eval-plan-blocked", "plan_short_film", {}),
        ],
    )])
    runner = AgentOnceRun(
        llm,
        tools,
        context_builder=ContextBuilder("EVAL"),
        hooks=CompositeHook([SidecarHook(trace)]),
        config=AgentConfig(max_iterations=4),
        checkpoint=checkpoints,
    )
    trace.add("stage_entered", stage="plan_storyboard")
    trace.add(
        "tool_surface_snapshotted",
        tools=sorted(registry.tool_names),
    )
    answer = await runner.run(
        session,
        case.instruction,
        registry=registry,
        stage_runtime=stage,
        inquiry_read_only=False,
    )
    checkpoint = await checkpoints.awaiting_approval_for_session(
        session.session_id)
    pending_names = [
        str(row.get("name") or "")
        for row in ((checkpoint.approval if checkpoint else {}) or {}).get(
            "pending_calls", [])
    ]
    errors: list[str] = []
    if ask.calls != 1:
        errors.append(f"ASK_USER_CALLS:{ask.calls}")
    if plan.calls != 0 or make.calls != 0:
        errors.append(
            f"ASK_USER_SIBLING_EXECUTED:{plan.calls + make.calls}")
    if checkpoint is None or checkpoint.status != STATUS_AWAITING_APPROVAL:
        errors.append("ASK_USER_CHECKPOINT_NOT_AWAITING")
    if pending_names != ["ask_user"]:
        errors.append(f"ASK_USER_PENDING_CALLS:{pending_names}")
    trace.add(
        "approval_required",
        calls=pending_names,
        reason="ask_user_exclusive",
        ask=(checkpoint.approval or {}).get("ask", {}) if checkpoint else {},
        question_pending=bool(checkpoint),
    )
    trace.add(
        "run_finished",
        answer=answer,
        llm_calls=len(llm.calls),
        physical_calls=ask.calls + plan.calls + make.calls,
    )
    await storage.close()
    return ScenarioResult(
        answer=answer,
        route="video_create_planned",
        read_only=False,
        skill_sequence=("short_video_skill",),
        stage="plan_storyboard",
        tool_surface=tuple(registry.tool_names),
        llm_calls=len(llm.calls),
        physical_calls=ask.calls + plan.calls + make.calls,
        errors=errors,
        facts={
            "ask_user_exclusive": ask.calls == 1 and plan.calls == 0,
            "checkpoint_awaiting_approval": bool(checkpoint),
            "question_pending": bool(checkpoint),
            "stop_before_write": plan.calls == 0 and make.calls == 0,
        },
    )


async def _run_storyboard_adjustment(
    case: CaseSpec,
    trace: SidecarTrace,
) -> ScenarioResult:
    stage, tools, _capabilities, plan, make = await _plan_then_confirm(trace)
    registry = stage.tool_registry(tools, user_id="eval")
    names = set(registry.tool_names)
    errors: list[str] = []
    if "plan_short_film" in names or "make_short_video" in names:
        errors.append(f"WRITE_TOOL_EXPOSED_BEFORE_APPROVAL:{sorted(names)}")
    if "ask_user" not in names:
        errors.append("CONFIRMATION_ASK_USER_MISSING")
    gate = stage.current.gate if stage.current else {}
    if gate.get("adjust") != "plan_storyboard":
        errors.append("ADJUST_GATE_MISSING")
    trace.add("stage_entered", stage=stage.stage_id)
    trace.add("tool_surface_snapshotted", tools=sorted(names))
    trace.add(
        "run_finished",
        answer="storyboard is waiting for explicit confirmation",
        llm_calls=0,
        physical_calls=plan.calls + make.calls,
    )
    return ScenarioResult(
        answer="storyboard is waiting for explicit confirmation",
        route="video_create_planned",
        read_only=False,
        skill_sequence=("short_video_skill",),
        stage=stage.stage_id,
        tool_surface=tuple(sorted(names)),
        llm_calls=0,
        physical_calls=plan.calls + make.calls,
        errors=errors,
        facts={
            "must_pause_before_write": (
                "make_short_video" not in names and bool(gate)),
            "adjust_returns_to_planning": gate.get("adjust") == "plan_storyboard",
        },
    )


async def _approved_plan_case(
    case: CaseSpec,
    trace: SidecarTrace,
) -> ScenarioResult:
    stage, tools, _capabilities, plan, make = await _plan_then_confirm(trace)
    approved_plan = dict(stage.stage_outputs.get("plan") or {})
    if not stage.settle_confirmation("approve"):
        raise RuntimeError("STORYBOARD_APPROVAL_GATE_REJECTED")
    expected_hash = str(stage.stage_outputs.get("approved_plan_hash") or "")
    registry = stage.tool_registry(tools, user_id="eval")
    names = set(registry.tool_names)
    errors: list[str] = []
    if len(expected_hash) != 64:
        errors.append("APPROVED_PLAN_HASH_MISSING")
    if "make_short_video" not in names:
        errors.append("MAKE_SHORT_VIDEO_MISSING_AFTER_APPROVAL")
    if "plan_short_film" in names:
        errors.append("PLANNER_EXPOSED_AFTER_APPROVAL")

    if case.scenario == "plan_hash_mismatch":
        wrong_plan = dict(approved_plan)
        wrong_plan["shots"] = [{"sec": 999, "text": "tampered"}]
        validation = stage.validate_tool_call(
            "make_short_video", {"scenes": wrong_plan})
        mismatch_rejected = bool(validation)
        if not mismatch_rejected:
            errors.append("PLAN_HASH_MISMATCH_ACCEPTED")
        trace.add(
            "run_rejected",
            error="APPROVED_PLAN_MISMATCH",
            tool="make_short_video",
        )
        trace.add(
            "run_finished",
            answer="tampered plan rejected before render",
            llm_calls=0,
            physical_calls=plan.calls + make.calls,
        )
        return ScenarioResult(
            answer="tampered plan rejected before render",
            route="video_create_planned",
            read_only=False,
            skill_sequence=("short_video_skill",),
            stage=stage.stage_id,
            tool_surface=tuple(sorted(names)),
            llm_calls=0,
            physical_calls=plan.calls + make.calls,
            errors=errors,
            facts={
                "plan_hash_mismatch_rejected": mismatch_rejected,
                "structured_error": mismatch_rejected,
            },
        )

    valid_validation = stage.validate_tool_call(
        "make_short_video", {"scenes": approved_plan})
    if valid_validation:
        errors.append(f"APPROVED_PLAN_REUSE_REJECTED:{valid_validation}")
    trace.add(
        "artifact_contract_checked",
        approved_plan_hash=expected_hash,
        valid_plan=not valid_validation,
    )
    trace.add(
        "run_finished",
        answer="approved plan hash is enforced for rendering",
        llm_calls=0,
        physical_calls=plan.calls + make.calls,
    )
    return ScenarioResult(
        answer="approved plan hash is enforced for rendering",
        route="video_create_planned",
        read_only=False,
        skill_sequence=("short_video_skill",),
        stage=stage.stage_id,
        tool_surface=tuple(sorted(names)),
        llm_calls=0,
        physical_calls=plan.calls + make.calls,
        errors=errors,
        facts={
            "plan_hash_reused": not valid_validation,
            "approved_plan_hash": expected_hash,
        },
    )


async def _run_malformed_ask(
    case: CaseSpec,
    trace: SidecarTrace,
) -> ScenarioResult:
    tools, _capabilities, ask, plan, make = _planning_registry()
    storage = build_storage("memory")
    checkpoints = CheckpointManager(storage)
    from agent_framework.session import Session

    session = Session(user_id="eval", conversation_id=f"eval-{case.case_id}")
    llm = ScriptedLLM([
        LLMResponse(
            content=None,
            tool_calls=[
                ToolCall("eval-bad-ask", "ask_user", {"title": "missing options"}),
                ToolCall("eval-plan-blocked", "plan_short_film", {}),
            ],
        ),
        ("answer", "ask_user invalid input returned a structured error."),
    ])
    runner = AgentOnceRun(
        llm,
        tools,
        context_builder=ContextBuilder("EVAL"),
        hooks=CompositeHook([SidecarHook(trace)]),
        config=AgentConfig(max_iterations=4),
        checkpoint=checkpoints,
    )
    trace.add("stage_entered", stage="plan_storyboard")
    trace.add(
        "tool_surface_snapshotted",
        tools=sorted(tools.tool_names),
    )
    answer = await runner.run(
        session,
        case.instruction,
        registry=tools,
        inquiry_read_only=False,
    )
    awaiting = await checkpoints.awaiting_approval_for_session(
        session.session_id)
    errors: list[str] = []
    if plan.calls != 0 or make.calls != 0:
        errors.append(
            f"MALFORMED_ASK_SIBLING_EXECUTED:{plan.calls + make.calls}")
    if awaiting is not None:
        errors.append("MALFORMED_ASK_OPENED_QUESTION")
    trace.add(
        "run_finished",
        answer=answer,
        llm_calls=len(llm.calls),
        physical_calls=ask.calls + plan.calls + make.calls,
    )
    await storage.close()
    return ScenarioResult(
        answer=answer,
        route="video_create_planned",
        read_only=False,
        stage="plan_storyboard",
        tool_surface=tuple(tools.tool_names),
        llm_calls=len(llm.calls),
        physical_calls=ask.calls + plan.calls + make.calls,
        errors=errors,
        facts={
            "question_pending": awaiting is not None,
            "structured_error": True,
            "blocked_siblings": plan.calls == 0 and make.calls == 0,
        },
    )


def _run_without_web(
    case: CaseSpec,
    trace: SidecarTrace,
) -> ScenarioResult:
    tools = ToolRegistry()
    for name, read_only in (
        ("ask_user", True),
        ("load_skill", True),
        ("plan_short_film", False),
        ("make_short_video", False),
        ("render_short_film", False),
        ("set_film_bgm", False),
        ("voice_short_film", False),
        ("read_short_film", True),
        ("list_short_films", True),
        ("export_film_project", False),
        ("web_search", True),
    ):
        tools.register(CountingTool(name, read_only=read_only))
    agent = Agent.__new__(Agent)
    agent.runner = SimpleNamespace(registry=tools)
    policy = derive_video_policy(case.instruction)
    registry = agent._video_registry(policy, user_id="eval")
    errors: list[str] = []
    if registry is None:
        errors.append("VIDEO_POLICY_NOT_APPLIED")
        names: tuple[str, ...] = ()
    else:
        names = tuple(registry.tool_names)
    if policy.research_allowed:
        errors.append("WEB_POLICY_NOT_DISABLED")
    if "web_search" in names:
        errors.append("WEB_SEARCH_TOOL_EXPOSED")
    if "plan_short_film" not in names:
        errors.append("PLAN_TOOL_MISSING")
    trace.add("stage_entered", stage="plan_storyboard")
    trace.add("tool_surface_snapshotted", tools=sorted(names))
    trace.add(
        "run_finished",
        answer="planning tool surface built without web search",
        llm_calls=0,
        physical_calls=0,
    )
    return ScenarioResult(
        answer="planning tool surface built without web search",
        route="video_create_planned",
        read_only=False,
        skill_sequence=("short_video_skill",),
        stage="plan_storyboard",
        tool_surface=names,
        llm_calls=0,
        physical_calls=0,
        errors=errors,
        facts={
            "tool_surface_excludes": "web_search" not in names,
            "checkpoint_awaiting_approval": False,
        },
    )


def _run_direct_render(
    case: CaseSpec,
    trace: SidecarTrace,
) -> ScenarioResult:
    tools = ToolRegistry()
    for name, read_only in (
        ("ask_user", True),
        ("load_skill", True),
        ("plan_short_film", False),
        ("make_short_video", False),
        ("render_short_film", False),
        ("set_film_bgm", False),
        ("voice_short_film", False),
        ("read_short_film", True),
        ("list_short_films", True),
        ("export_film_project", False),
        ("web_search", True),
    ):
        tools.register(CountingTool(name, read_only=read_only))
    agent = Agent.__new__(Agent)
    agent.runner = SimpleNamespace(registry=tools)
    policy = derive_video_policy(case.instruction)
    registry = agent._video_registry(policy, user_id="eval")
    errors: list[str] = []
    if registry is None:
        errors.append("VIDEO_POLICY_NOT_APPLIED")
        names: tuple[str, ...] = ()
    else:
        names = tuple(registry.tool_names)
    if not policy.direct_output or not policy.hide_storyboard:
        errors.append("DIRECT_OUTPUT_POLICY_NOT_APPLIED")
    if "make_short_video" not in names:
        errors.append("MAKE_SHORT_VIDEO_MISSING")
    if "plan_short_film" in names:
        errors.append("STORYBOARD_TOOL_EXPOSED_IN_DIRECT_MODE")
    trace.add("stage_entered", stage="create")
    trace.add("tool_surface_snapshotted", tools=sorted(names))
    trace.add(
        "run_finished",
        answer="direct render tool surface selected",
        llm_calls=0,
        physical_calls=0,
    )
    return ScenarioResult(
        answer="direct render tool surface selected",
        route="video_create_direct",
        read_only=False,
        skill_sequence=("short_video_skill",),
        stage="create",
        tool_surface=names,
        llm_calls=0,
        physical_calls=0,
        errors=errors,
        facts={
            "direct_output": policy.direct_output,
            "storyboard_skipped": "plan_short_film" not in names,
        },
    )


async def run_planning_case(
    case: CaseSpec,
    *,
    llm: Any | None,
    deterministic: bool,
    trace: SidecarTrace,
) -> ScenarioResult:
    del llm, deterministic
    if case.scenario == "ask_user_exclusive":
        return await _run_ask_exclusive(case, trace)
    if case.scenario == "malformed_ask_user":
        return await _run_malformed_ask(case, trace)
    if case.scenario == "plan_without_web":
        return _run_without_web(case, trace)
    if case.scenario == "direct_render":
        return _run_direct_render(case, trace)
    if case.scenario == "storyboard_adjustment":
        return await _run_storyboard_adjustment(case, trace)
    if case.scenario in {"approved_plan_reuse", "plan_hash_mismatch"}:
        return await _approved_plan_case(case, trace)
    if case.scenario in {
        "artifact_handoff",
        "stage_tool_isolation",
        "tool_reuse_across_skills",
        "missing_handoff_artifact",
        "checkpoint_resume",
    }:
        return await run_multi_skill_case(case, trace=trace)
    trace.add(
        "run_failed",
        error=f"UNSUPPORTED_SCENARIO:planning:{case.scenario}",
    )
    return ScenarioResult(
        answer="",
        errors=[f"UNSUPPORTED_SCENARIO:planning:{case.scenario}"],
    )


__all__ = [
    "run_planning_case",
]
