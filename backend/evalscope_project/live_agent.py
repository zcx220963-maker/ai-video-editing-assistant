"""Live-model smoke path through the production Agent.handle entry point."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from agent_framework.agent import Agent, AgentConfig
from agent_framework.ask_user import AskUserTool
from agent_framework.checkpoint import CheckpointManager
from agent_framework.context import ContextBuilder
from agent_framework.hooks import CompositeHook
from agent_framework.intent_router import (
    LLMIntentClassifier,
    derive_intent,
)
from agent_framework.messages import assistant, system, user
from agent_framework.registries import MultiSkillRuntime, StageRuntime
from agent_framework.session import SessionManager
from agent_framework.storage import build_storage
from agent_framework.tool import Tool, ToolError, ToolRegistry
from agent_framework.video_policy import derive_video_policy

from .minimal_agent import CountingLLM, SidecarHook
from .multi_skill_runtime import _tools_and_capabilities
from .routing_runtime import ScenarioResult
from .trace import SidecarTrace


class LiveEvalTool(Tool):
    def __init__(self, name: str, *, read_only: bool) -> None:
        self._name = name
        self._read_only = read_only

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"live smoke isolation tool {self._name}"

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
        if not self._read_only:
            raise ToolError(
                self._name,
                "live smoke forbids physical write execution",
            )
        return json.dumps({"ok": True, "tool": self._name})


class CountingSidecarHook(SidecarHook):
    def __init__(
        self,
        trace: SidecarTrace,
        *,
        max_tool_calls: int | None = None,
    ) -> None:
        super().__init__(trace)
        self.tool_calls = 0
        self.max_tool_calls = max_tool_calls
        self.tool_names: list[str] = []
        self.approval_required = False
        self.pending_calls: list[str] = []
        self.question_pending = False

    async def before_tool_call(
        self,
        context: Any,
        tool_name: str,
        arguments: dict,
        *,
        call_id: str = "",
    ) -> None:
        if (
            self.max_tool_calls is not None
            and self.tool_calls >= self.max_tool_calls
        ):
            self.trace.add(
                "run_failed",
                error="TOOL_CALL_BUDGET_EXCEEDED",
                max_tool_calls=self.max_tool_calls,
            )
            raise RuntimeError(
                "TOOL_CALL_BUDGET_EXCEEDED:"
                f"{self.tool_calls}>={self.max_tool_calls}")
        self.tool_calls += 1
        self.tool_names.append(tool_name)
        await super().before_tool_call(
            context, tool_name, arguments, call_id=call_id)

    async def on_approval_required(
        self,
        context: Any,
        calls: list[dict],
        reason: str = "",
        fallback_options: list[dict] | None = None,
        ask: dict | None = None,
    ) -> None:
        self.approval_required = True
        self.pending_calls = [
            str(row.get("name") or "")
            for row in calls
            if isinstance(row, dict)
        ]
        self.question_pending = bool(ask)
        await super().on_approval_required(
            context,
            calls,
            reason=reason,
            fallback_options=fallback_options,
            ask=ask,
        )


class RecordingClassifier:
    def __init__(self, llm: Any) -> None:
        self._classifier = LLMIntentClassifier(llm)
        self.last_decision: Any | None = None

    async def classify(self, *args: Any, **kwargs: Any) -> Any:
        decision = await self._classifier.classify(*args, **kwargs)
        self.last_decision = decision
        return decision


def _history_messages(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for item in history:
        role = str(item.get("role") or "")
        content = str(item.get("content") or "")
        if role == "system":
            messages.append(system(content))
        elif role == "user":
            messages.append(user(content))
        elif role == "assistant":
            messages.append(assistant(content))
    return messages


def _trace_events(path: str | Path) -> list[dict[str, Any]]:
    trace_path = Path(path)
    if not trace_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for raw in trace_path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            events.append(row)
    return events


def _runtime_snapshot(runtime: Any | None) -> dict[str, Any]:
    if runtime is None:
        return {}
    if isinstance(runtime, MultiSkillRuntime):
        active = runtime.active_runtime
        return {
            "kind": "multi_skill",
            "current_skill": runtime.current_skill,
            "skill_index": runtime.skill_index,
            "completed_skills": list(runtime.completed_skills),
            "stage": active.stage_id if active else "",
            "completed_stages": list(runtime.completed_stages),
            "stage_outputs": dict(
                active.stage_outputs if active else {}),
            "gateway_artifacts": sorted(runtime.gateway_artifacts),
            "handoff_artifacts": sorted(runtime.handoff_artifacts),
            "all_done": runtime.all_done,
        }
    if isinstance(runtime, StageRuntime):
        return {
            "kind": "stage",
            "route_id": runtime.route_id,
            "skill": runtime.workflow.skill,
            "workflow": runtime.workflow.id,
            "stage": runtime.stage_id,
            "completed_stages": list(runtime.completed_stages),
            "stage_outputs": dict(runtime.stage_outputs),
            "gateway_artifacts": sorted(runtime.gateway_artifacts),
            "gateway_receipts": sorted(runtime.gateway_receipts),
            "gateway_idempotency": sorted(runtime.gateway_idempotency),
            "all_done": runtime.all_done,
        }
    return {}


def _live_registry(
    case_id: str,
    *,
    full_registry: bool = False,
) -> ToolRegistry:
    if full_registry or "multi-skill" in case_id:
        return _tools_and_capabilities()[0]
    tools = ToolRegistry()
    read_only = {
        "load_skill",
        "list_short_films",
        "read_short_film",
        "web_search",
    }
    names = {
        "ask_user",
        "load_skill",
        "list_short_films",
        "read_short_film",
        "web_search",
        "plan_short_film",
        "make_short_video",
        "reshoot_shot",
        "render_short_film",
        "set_film_bgm",
        "voice_short_film",
        "export_film_project",
    }
    tools.register(AskUserTool())
    for name in sorted(names - {"ask_user"}):
        tools.register(LiveEvalTool(
            name, read_only=name in read_only))
    return tools


async def run_live_agent(
    *,
    llm: Any,
    instruction: str,
    case_id: str,
    run_id: str,
    trace_path: str,
    max_llm_calls: int = 2,
    max_tool_calls: int = 2,
    full_registry: bool = False,
    history: list[dict[str, Any]] | None = None,
    seed_checkpoint: dict[str, Any] | None = None,
) -> ScenarioResult:
    trace = SidecarTrace(
        trace_path,
        case_id=case_id,
        run_id=run_id,
    )
    initial_decision = derive_intent(instruction)
    policy = derive_video_policy(instruction)
    trace.add(
        "intent_preclassified",
        intent=initial_decision.intent,
        route=initial_decision.route,
        read_only=initial_decision.read_only,
        confidence=initial_decision.confidence,
        reason=initial_decision.reason,
    )

    storage = build_storage("memory")
    session_manager = SessionManager(storage)
    session = await session_manager.get_or_create(
        "eval-user", f"eval-{case_id}")
    if history:
        session.messages = _history_messages(history)
    hard_llm_cap = max(1, int(os.getenv("EVAL_HARD_MAX_LLM_CALLS", "12")))
    hard_tool_cap = max(0, int(os.getenv("EVAL_HARD_MAX_TOOL_CALLS", "20")))
    safe_llm_calls = max(1, min(int(max_llm_calls), hard_llm_cap))
    safe_tool_calls = max(0, min(int(max_tool_calls), hard_tool_cap))
    counted = CountingLLM(
        llm,
        trace,
        max_calls=safe_llm_calls,
    )
    hook = CountingSidecarHook(
        trace,
        max_tool_calls=safe_tool_calls,
    )
    classifier = RecordingClassifier(counted)
    checkpoint_manager = CheckpointManager(storage)
    agent = Agent(
        counted,
        _live_registry(case_id, full_registry=full_registry),
        session_manager=session_manager,
        context_builder=ContextBuilder("EVAL"),
        hooks=CompositeHook([hook]),
        config=AgentConfig(max_iterations=safe_llm_calls),
        checkpoint=checkpoint_manager,
        storage=storage,
        intent_classifier=classifier,
    )
    captured_runtime: Any | None = None
    original_stage_for_intent = agent._stage_runtime_for_intent
    original_stage_for_checkpoint = agent._stage_runtime_for_checkpoint

    async def capture_stage_for_intent(*args: Any, **kwargs: Any) -> Any:
        nonlocal captured_runtime
        runtime = await original_stage_for_intent(*args, **kwargs)
        captured_runtime = runtime
        return runtime

    async def capture_stage_for_checkpoint(*args: Any, **kwargs: Any) -> Any:
        nonlocal captured_runtime
        runtime = await original_stage_for_checkpoint(*args, **kwargs)
        captured_runtime = runtime
        return runtime

    agent._stage_runtime_for_intent = capture_stage_for_intent
    agent._stage_runtime_for_checkpoint = capture_stage_for_checkpoint

    resume = False
    if seed_checkpoint:
        state = dict(seed_checkpoint.get("state") or {})
        workflow_id = str(state.get("workflow_id") or "")
        if ":" in workflow_id:
            skill_id, route_workflow_id = workflow_id.split(":", 1)
            try:
                workflow = agent.workflows.get(
                    skill_id, route_workflow_id)
            except (KeyError, ValueError):
                workflow = None
            if workflow is not None:
                state["workflow_version"] = workflow.version
        state.setdefault("registry_snapshot", agent._registry_snapshot())
        cp = await checkpoint_manager.begin(
            session.session_id,
            str(seed_checkpoint.get("message") or instruction),
            session.messages,
            str(seed_checkpoint.get("run_id") or f"seed-{case_id}"),
            scope=dict(seed_checkpoint.get("scope") or {}),
            plan_run_id=seed_checkpoint.get("plan_run_id"),
        )
        cp.plan["state"] = state
        await checkpoint_manager.save(cp)
        resume = True
    runtime_snapshot: dict[str, Any] = {}
    pending = None
    checkpoint_rows: list[dict[str, Any]] = []
    pending_names: list[str] = []
    question_pending = False
    try:
        answer = await agent.handle(
            "eval-user",
            f"eval-{case_id}",
            instruction,
            resume=resume,
        )
        runtime_snapshot = _runtime_snapshot(captured_runtime)
        pending = await checkpoint_manager.pending_for_session(
            session.session_id)
        trace_pending_names: list[str] = []
        trace_question_pending = False
        for event in reversed(_trace_events(trace.path)):
            if event.get("type") != "approval_required":
                continue
            event_calls = event.get("calls") or []
            trace_pending_names = [
                str(row.get("name") or "")
                for row in event_calls
                if isinstance(row, dict)
            ]
            trace_question_pending = bool(
                event.get("question_pending") or event.get("ask"))
            break
        if pending is not None:
            pending_call_rows = (
                (pending.approval or {}).get("pending_calls") or [])
            pending_names = hook.pending_calls or [
                str(row.get("name") or "")
                for row in pending_call_rows
                if isinstance(row, dict)
            ]
            question_pending = bool(
                hook.question_pending
                or (
                    pending.status == "awaiting_approval"
                    and (pending.approval or {}).get("ask")
                )
            )
        if trace_pending_names:
            pending_names = trace_pending_names
        question_pending = bool(
            question_pending or trace_question_pending)
        checkpoint_rows = await checkpoint_manager.list_for_session(
            session.session_id)
    finally:
        await storage.close()
    decision = classifier.last_decision or initial_decision
    route = (
        "multi_skill"
        if decision.route == "multi_skill"
        else "video_create_direct"
        if decision.route == "video_create" and policy.hide_storyboard
        else "video_create_planned"
        if decision.route == "video_create"
        else decision.route
    )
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
        route=route,
        intent=decision.intent,
        read_only=decision.read_only,
    )
    skill_sequence = tuple(
        step.skill for step in decision.skill_sequence)
    if decision.route == "video_create":
        skill_sequence = ("short_video_skill",)
    if skill_sequence:
        trace.add(
            "skill_sequence_selected",
            skills=list(skill_sequence),
            workflows=[
                step.workflow for step in decision.skill_sequence
            ],
        )
    latest_checkpoint = checkpoint_rows[0] if checkpoint_rows else {}
    if pending is not None:
        checkpoint_status = pending.status
        checkpoint_run_id = pending.run_id
        checkpoint_scope = dict(pending.scope or {})
        checkpoint_state = (
            (pending.plan or {}).get("state")
            if isinstance(pending.plan or {}, dict) else {}
        )
    else:
        checkpoint_status = str(latest_checkpoint.get("status") or "none")
        checkpoint_run_id = str(latest_checkpoint.get("run_id") or "")
        checkpoint_scope = dict(latest_checkpoint.get("scope") or {})
        checkpoint_state = (
            (latest_checkpoint.get("plan") or {}).get("state")
            if isinstance(latest_checkpoint.get("plan") or {}, dict) else {}
        )
    checkpoint_snapshot = {
        "status": checkpoint_status,
        "run_id": checkpoint_run_id,
        "scope": checkpoint_scope,
        "pending_calls": pending_names,
        "question_pending": question_pending,
        "plan_state_keys": sorted(
            checkpoint_state.keys()
            if isinstance(checkpoint_state, dict) else ()
        ),
    }
    trace.add(
        "runtime_snapshotted",
        runtime=runtime_snapshot,
        checkpoint=checkpoint_snapshot,
    )
    tool_surface = (
        tuple(counted.tools_seen[-1])
        if counted.tools_seen else ()
    )
    trace.add(
        "tool_surface_snapshotted",
        tools=list(tool_surface),
    )
    trace.add(
        "run_finished",
        answer=answer,
        llm_calls=counted.calls,
        physical_calls=hook.tool_calls,
    )
    executed_tools = list(hook.tool_names)
    write_tools = {
        "make_short_video",
        "reshoot_shot",
        "render_short_film",
        "set_film_bgm",
        "voice_short_film",
        "export_film_project",
    }
    pending_is_ask = (
        checkpoint_status == "awaiting_approval"
        and pending_names == ["ask_user"]
    )
    ask_user_exclusive = (
        executed_tools == ["ask_user"]
        and (not pending_names or pending_is_ask)
    )
    stop_before_write = not any(
        name in write_tools for name in executed_tools)
    errors = (
        ["LLM_CALL_BUDGET_EXCEEDED"]
        if counted.budget_exceeded else []
    )
    return ScenarioResult(
        answer=answer,
        route=route,
        read_only=decision.read_only,
        skill_sequence=skill_sequence,
        stage=str(runtime_snapshot.get("stage") or ""),
        tool_surface=tool_surface,
        llm_calls=counted.calls,
        physical_calls=hook.tool_calls,
        errors=errors,
        facts={
            "runtime": runtime_snapshot,
            "checkpoint": checkpoint_snapshot,
            "ask_user_exclusive": ask_user_exclusive,
            "checkpoint_awaiting_approval": (
                checkpoint_status == "awaiting_approval"),
            "question_pending": question_pending,
            "stop_before_write": stop_before_write,
            "must_pause_before_write": (
                checkpoint_status == "awaiting_approval"
                or stop_before_write),
            "executed_tools": executed_tools,
        },
    )


__all__ = ["run_live_agent"]
