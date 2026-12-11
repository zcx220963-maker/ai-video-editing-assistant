# -*- coding: utf-8 -*-
"""Three registries + Route Skills stage/tool exposure regression."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.agent import Agent, AgentConfig, AgentOnceRun  # noqa: E402
from agent_framework.ask_user import AskUserTool  # noqa: E402
from agent_framework.checkpoint import CheckpointManager  # noqa: E402
from agent_framework.context import ContextBuilder  # noqa: E402
from agent_framework.hooks import CompositeHook  # noqa: E402
from agent_framework.llm import ScriptedLLM  # noqa: E402
from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, GatewayCompletionReceipt, GatewayResult, GatewayTool,
    RouteRegistry, StageRuntime, WorkflowRegistry,
)
from agent_framework.registries.gateway import (  # noqa: E402
    artifact_record_digest, canonical_digest,
)
from agent_framework.registries.contracts import StageSpec, WorkflowSpec  # noqa: E402
from agent_framework.registries.preconditions import (  # noqa: E402
    CapabilityToolAdapter, PreconditionChecker,
)
from agent_framework.run_state import RunState  # noqa: E402
from agent_framework.session import Session  # noqa: E402
from agent_framework.storage import build_storage  # noqa: E402
from agent_framework.tool import Tool, ToolRegistry  # noqa: E402
from agent_framework.video_policy import (  # noqa: E402
    VideoPolicy, derive_video_policy, use_video_policy,
)
from open_storyline.simple import project  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def storyboard_envelope(plan: dict) -> dict:
    return {
        "node": "plan_short_film",
        "artifact_id": "fixture-storyboard",
        "output": plan,
    }


def gateway_result(
    runtime: StageRuntime, call_id: str, capability_id: str,
    data: dict,
) -> GatewayResult:
    stage = runtime.current
    assert stage is not None
    key = f"test-key-{call_id}"
    artifact_id = f"test-artifact-{call_id}"
    physical_tool = runtime.capabilities.require(capability_id).tool
    result_text = json.dumps(data)
    artifact = {
        "artifact_id": artifact_id, "capability_id": capability_id,
        "stage_id": stage.id, "tool": physical_tool,
        "binding": {"kind": "native", "server": "", "priority": 100},
        "data": data,
    }
    result_digest = canonical_digest(result_text)
    artifact_digest = artifact_record_digest(artifact)
    receipt = GatewayCompletionReceipt(
        capability_id=capability_id, stage_id=stage.id, call_id=call_id,
        idempotency_key=key, status="completed", artifact_id=artifact_id,
        physical_tool=physical_tool, binding_kind="native",
        result_digest=result_digest, artifact_digest=artifact_digest,
    )
    runtime.gateway_idempotency[key] = {
        "status": "completed", "stage_id": stage.id,
        "result": result_text, "artifact_id": artifact_id,
        "capability_id": capability_id, "tool": physical_tool,
        "binding": {"kind": "native", "server": "", "priority": 100},
        "result_digest": result_digest, "artifact_digest": artifact_digest,
        "receipt": receipt.to_json(),
    }
    runtime.gateway_artifacts[artifact_id] = artifact
    runtime.gateway_receipts[call_id] = receipt.to_json()
    return GatewayResult(result_text, receipt=receipt)


class NamedTool(Tool):
    def __init__(self, name: str, *, read_only: bool = False) -> None:
        self._name = name
        self._read_only = read_only

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **_kwargs) -> str:
        if self._name == "read_short_film":
            return json.dumps({
                "ok": True, "film_id": "film-1",
                "verified_result": {"film_id": "film-1"},
            })
        if self._name == "set_film_bgm":
            return json.dumps({
                "ok": True, "video_object_key": "simple/new.mp4",
                "bgm_metadata": {"filename": "bgm.m4a"},
            })
        if self._name == "voice_short_film":
            return json.dumps({
                "ok": True, "video_object_key": "simple/new.mp4",
                "voice_profile": {"voice": "v"},
            })
        if self._name == "plan_short_film":
            return json.dumps(storyboard_envelope({
                "title": "plan",
                "shots": [{"sec": 5, "text": "字幕"}],
            }))
        if self._name == "make_short_video":
            return json.dumps({
                "ok": True, "film_id": "film-1", "video": "simple/new.mp4",
                "media_url": "http://media/new.mp4", "shots": 1,
            })
        if self._name == "reshoot_shot":
            return json.dumps({
                "ok": True, "film_id": "film-1", "shot": 1, "stills": [],
            })
        if self._name == "render_short_film":
            return json.dumps({
                "ok": True, "film_id": "film-1", "video": "simple/new.mp4",
                "media_url": "http://media/new.mp4",
            })
        if self._name == "export_film_project":
            return json.dumps({
                "ok": True, "film_id": "film-1", "zip_url": "http://zip",
            })
        if self._name == "web_search":
            return json.dumps({"ok": True, "results": []})
        return json.dumps({"ok": True})


def registry() -> ToolRegistry:
    tools = ToolRegistry()
    tools.register(AskUserTool())
    for name in ("load_skill",):
        tools.register(NamedTool(name, read_only=True))
    for name in ("list_short_films", "read_short_film", "web_search"):
        tools.register(NamedTool(name, read_only=True))
    for name in ("plan_short_film", "set_film_bgm", "voice_short_film",
                 "make_short_video", "reshoot_shot", "render_short_film",
                 "export_film_project"):
        tools.register(NamedTool(name))
    return tools


def registries(root: Path):
    tools = registry()
    caps = CapabilityRegistry.load(tools, root / "config" / "capabilities.json")
    workflows = WorkflowRegistry.load_dir(
        root / "examples" / "skills", caps)
    routes = RouteRegistry.load(root / "config" / "routes.json", workflows)
    return tools, caps, workflows, routes


class SkillLoader:
    async def get(self, _name: str):
        return SimpleNamespace(body="""
<!-- section: existing-film -->
先用 list_short_films 和 read_short_film。
<!-- /section -->
<!-- section: bgm-edit -->
只调用 set_film_bgm，不要重新配音。
<!-- /section -->
<!-- section: voice-edit -->
只调用 voice_short_film。
<!-- /section -->
<!-- section: audio-edit-bgm -->
先调用 set_film_bgm，下一阶段再配音。
<!-- /section -->
<!-- section: audio-edit-voice -->
再调用 voice_short_film，保留 BGM。
<!-- /section -->
<!-- section: audio-edit-verify -->
调用 read_short_film 核验音频。
<!-- /section -->
<!-- section: video-create-direct -->
直接调用 make_short_video。
<!-- /section -->
<!-- section: video-create-plan -->
只调用 plan_short_film。
<!-- /section -->
<!-- section: video-create-confirm -->
展示分镜并调用 ask_user。
<!-- /section -->
<!-- section: video-create-confirmed -->
把确认的 plan 交给 make_short_video。
<!-- /section -->
<!-- section: video-edit-shot -->
只调用 reshoot_shot。
<!-- /section -->
<!-- section: video-edit-confirm -->
展示静帧并调用 ask_user。
<!-- /section -->
<!-- section: video-edit-render -->
确认后调用 render_short_film。
<!-- /section -->
<!-- section: video-render -->
调用 render_short_film。
<!-- /section -->
<!-- section: video-export -->
调用 export_film_project。
<!-- /section -->
<!-- section: video-verify -->
调用 read_short_film 核验。
<!-- /section -->
""")


class Sessions:
    async def get_or_create(self, user_id: str, conversation_id: str):
        return Session(user_id=user_id, conversation_id=conversation_id)


class Runner:
    checkpoint = None

    def __init__(self, tools: ToolRegistry) -> None:
        self.registry = tools
        self.seen: list[str] = []
        self.sections: list[str] = []
        self.stage = None

    async def run(self, _session, _message, **kwargs):
        self.seen = list(kwargs["registry"].tool_names)
        self.sections = [
            getattr(s, "text", str(s)) for s in (kwargs.get("extra_sections") or [])
        ]
        self.stage = kwargs.get("stage_runtime")
        return "ok"


async def continue_write_approvals(
    once: AgentOnceRun,
    stage: StageRuntime,
    session: Session,
    checkpoint: CheckpointManager,
    out: str,
    *,
    tools: ToolRegistry,
    capabilities: CapabilityRegistry,
    workflows: WorkflowRegistry,
    sections: dict[str, str],
) -> tuple[str, StageRuntime]:
    """Approve write-capable Stage calls, stopping at user-question gates."""
    for _ in range(8):
        if "已暂停" not in out:
            break
        row = await checkpoint.awaiting_approval_for_session(
            session.session_id)
        if row is None:
            break
        pending = list((row.approval or {}).get("pending_calls") or [])
        if any(str(call.get("name") or "") == "ask_user" for call in pending):
            break
        state = RunState.restore(row)
        restored = StageRuntime.restore(
            state, capabilities=capabilities, workflows=workflows,
            sections=sections, snapshot_hash=state.registry_snapshot)
        if restored is None:
            break
        stage = restored
        resumed = AgentOnceRun(
            once.llm, once.registry,
            context_builder=once.context_builder,
            hooks=once.hooks,
            config=once.config,
            checkpoint=once.checkpoint,
            storage=once.storage,
            plan_gate=once.plan_gate,
        )
        out = await resumed.approve(
            row, session, decision="approve",
            registry=stage.tool_registry(tools, user_id=session.user_id),
            stage_runtime=stage,
        )
        once = resumed
    return out, stage


async def main() -> int:
    root = Path(__file__).resolve().parents[1]
    tools, caps, workflows, routes = registries(root)
    workflow = workflows.get("short_video_skill", "bgm_edit")
    sections = {
        "existing-film": "先用 list_short_films 和 read_short_film。",
        "bgm-edit": "只调用 set_film_bgm，不要重新配音。",
        "voice-edit": "只调用 voice_short_film。",
        "audio-edit-bgm": "先调用 set_film_bgm，下一阶段再配音。",
        "audio-edit-voice": "再调用 voice_short_film，保留 BGM。",
        "audio-edit-verify": "调用 read_short_film 核验音频。",
        "video-create-direct": "直接调用 make_short_video。",
        "video-create-plan": "只调用 plan_short_film。",
        "video-create-confirm": "展示分镜并调用 ask_user。",
        "video-create-confirmed": "把确认的 plan 交给 make_short_video。",
        "video-edit-shot": "只调用 reshoot_shot。",
        "video-edit-confirm": "展示静帧并调用 ask_user。",
        "video-edit-render": "确认后调用 render_short_film。",
        "video-render": "调用 render_short_film。",
        "video-export": "调用 export_film_project。",
        "video-verify": "调用 read_short_film 核验。",
    }

    check(len(workflow.stages) == 3, "BGM Workflow 编译为三个 Stage")
    check([s.id for s in workflow.stages]
          == ["resolve_film", "apply_bgm", "verify"],
          "BGM Stage 顺序稳定：查片 → 换 BGM → 核验")

    class Materials:
        def get(self, _mid):
            return None

    class Storage:
        materials = Materials()

    failures = await PreconditionChecker(Storage()).check(
        caps.require("film.replace_bgm"),
        {"film_id": "missing-film", "bgm": "mat-missing"},
        user_id="u")
    codes = {item.code for item in failures}
    check({"film.exists", "material.is_audio"} <= codes,
          f"★ 前置条件在工具执行前真实生效：{sorted(codes)}")

    invalid = WorkflowSpec(
        id="broken", skill="short_video_skill", version=1,
        stages=(
            StageSpec("a", "existing-film", ("film.inspect",),
                      produces=("film_id",), completion_tool="film.inspect",
                      next_stage="missing"),
        ))
    try:
        WorkflowRegistry._validate_spec(invalid, caps)
        next_rejected = False
    except ValueError as exc:
        next_rejected = "不存在 Stage" in str(exc)
    check(next_rejected, "Workflow 拒绝指向不存在 Stage 的 next")

    cycle = WorkflowSpec(
        id="cycle", skill="short_video_skill", version=1,
        stages=(
            StageSpec("a", "existing-film", ("film.inspect",),
                      produces=("film_id",), completion_tool="film.inspect",
                      next_stage="b"),
            StageSpec("b", "bgm-edit", ("film.replace_bgm",),
                      produces=("video_object_key",),
                      completion_tool="film.replace_bgm", next_stage="a"),
        ))
    try:
        WorkflowRegistry._validate_spec(cycle, caps)
        cycle_rejected = False
    except ValueError as exc:
        cycle_rejected = "存在环" in str(exc)
    check(cycle_rejected, "Workflow 拒绝循环 next 图")

    unreachable = WorkflowSpec(
        id="unreachable", skill="short_video_skill", version=1,
        stages=(
            StageSpec("a", "existing-film", ("film.inspect",),
                      produces=("film_id",), completion_tool="film.inspect",
                      next_stage="c"),
            StageSpec("b", "bgm-edit", ("film.replace_bgm",),
                      produces=("video_object_key",),
                      completion_tool="film.replace_bgm"),
            StageSpec("c", "bgm-edit", ("film.inspect",),
                      produces=("verified_result",),
                      completion_tool="film.inspect"),
        ))
    try:
        WorkflowRegistry._validate_spec(unreachable, caps)
        unreachable_rejected = False
    except ValueError as exc:
        unreachable_rejected = "不可达 Stage" in str(exc)
    check(unreachable_rejected, "Workflow 拒绝不可达 Stage")

    stuck = WorkflowSpec(
        id="stuck", skill="short_video_skill", version=1,
        stages=(
            StageSpec("prepare", "existing-film", ()),
        ))
    try:
        WorkflowRegistry._validate_spec(stuck, caps)
        stuck_rejected = False
    except ValueError as exc:
        stuck_rejected = "无法推进" in str(exc)
    check(stuck_rejected,
          "★ Workflow 拒绝既无 completion 又无 gate 的停滞 Stage")

    stage = StageRuntime(
        route_id="audio_bgm_edit", workflow=workflow,
        capabilities=caps, sections=sections)
    current = stage.tool_registry(tools, user_id="u")
    check(set(current.tool_names)
          == {"ask_user", "list_short_films", "read_short_film"},
          f"Stage 1 只暴露查片工具：{current.tool_names}")
    check("load_skill" not in current.tool_names,
          "Stage 禁止 load_skill 绕过章节隔离")
    check("set_film_bgm" not in current.tool_names,
          "Stage 1 不提前暴露 BGM 写工具")
    check("set_film_bgm" not in stage.instruction(),
          "Stage 1 指令只包含能力说明，不包含下一阶段可执行 schema")

    read_call = SimpleNamespace(id="c1", name="read_short_film")
    changed = stage.observe([read_call], {
        "c1": gateway_result(
            stage, "c1", "film.inspect",
            {"ok": True, "film_id": "film-1"})})
    check(changed.advanced and stage.stage_id == "apply_bgm",
          "读取影片成功后进入 apply_bgm")
    current = stage.tool_registry(tools, user_id="u")
    check(set(current.tool_names) == {"ask_user", "set_film_bgm"},
          f"Stage 2 才暴露 set_film_bgm：{current.tool_names}")

    set_call = SimpleNamespace(id="c2", name="set_film_bgm")
    changed = stage.observe([set_call], {
        "c2": gateway_result(
            stage, "c2", "film.replace_bgm",
            {"ok": True, "video_object_key": "simple/new.mp4",
             "bgm_metadata": {"filename": "bgm.m4a"}})})
    check(changed.advanced and stage.stage_id == "verify",
          "BGM 替换成功后进入 verify")
    current = stage.tool_registry(tools, user_id="u")
    check(set(current.tool_names) == {"ask_user", "read_short_film"},
          f"Stage 3 收回写工具，只暴露核验：{current.tool_names}")

    changed = stage.observe([SimpleNamespace(id="c3", name="read_short_film")], {
        "c3": gateway_result(
            stage, "c3", "film.inspect",
            {"ok": True, "verified_result": {"film_id": "film-1"}})})
    check(changed.advanced and stage.all_done, "核验成功后 Workflow 完成")
    check(stage.tool_registry(tools, user_id="u").tool_names == [],
          "Workflow 完成后工具面必须完全关闭")

    missing_stage = StageRuntime(
        route_id="audio_bgm_edit", workflow=workflow,
        capabilities=caps, sections=sections, stage_id="apply_bgm",
        completed_stages=["resolve_film"])
    result = missing_stage.observe([set_call], {
        "c2": gateway_result(
            missing_stage, "c2", "film.replace_bgm",
            {"ok": True, "video_object_key": "simple/new.mp4"})})
    check(not result.advanced and result.missing_outputs == ("bgm_metadata",),
          f"★ Stage 缺少 produces 时拒绝推进：{result}")
    result_ref = json.loads(missing_stage.result_reference(json.dumps({
        "ok": True,
        "video_object_key": "simple/new.mp4",
        "bgm_metadata": {"filename": "bgm.m4a"},
        "unrelated_blob": "x" * 10000,
    })))
    check(result_ref == {
        "ok": True,
        "video_object_key": "simple/new.mp4",
        "bgm_metadata": {"filename": "bgm.m4a"},
    }, "★ 逐调用检查点只保存当前 Stage 的最小结构化产出")

    state = RunState()
    stage.apply_state(state)
    restored = StageRuntime.restore(
        state, capabilities=caps, workflows=workflows, sections=sections)
    check(restored is not None and restored.workflow.id == "bgm_edit"
          and restored.all_done,
          "Route/Workflow/Stage 状态可随 RunState 恢复")
    check(restored.stage_outputs == stage.stage_outputs
          and restored.stage_records == stage.stage_records,
          "★ Stage 分阶段产出记录可随 RunState 无损恢复")

    fake_tools = registry()
    caps2 = CapabilityRegistry.load(fake_tools, root / "config" / "capabilities.json")
    wfs2 = WorkflowRegistry.load_dir(root / "examples" / "skills", caps2)
    routes2 = RouteRegistry.load(root / "config" / "routes.json", wfs2)
    runner = Runner(fake_tools)
    agent = Agent.__new__(Agent)
    agent.runner = runner
    agent.session_manager = Sessions()
    agent._locks = {}
    agent.skill_loader = SkillLoader()
    agent.capabilities = caps2
    agent.workflows = wfs2
    agent.routes = routes2
    agent.intent_classifier = None
    await agent.handle("u", "c", "用这个音乐的前 8 秒")
    check(set(runner.seen) == {
        "list_short_films", "read_short_film"},
        f"Agent 入口直接进入 Stage 1 工具面：{runner.seen}")
    check(runner.stage is not None
          and runner.stage.workflow.id == "bgm_edit",
          "Agent 自动绑定 audio_bgm_edit → short_video_skill:bgm_edit")
    check(any("route_skills" in text for text in runner.sections),
          "Agent 自动注入当前 Skill Stage 指令")

    await agent.handle(
        "u", "c-create-direct",
        "全自动做一条 60 秒横屏片子，不要给我看分镜，不要联网")
    check(runner.stage is not None
          and runner.stage.workflow.id == "video_create_direct"
          and "make_short_video" in runner.seen
          and "plan_short_film" not in runner.seen,
          f"Agent.handle 直接出片进入正确 Stage：{runner.seen}")

    await agent.handle(
        "u", "c-create-planned",
        "做一条 60 秒横屏片子，先给我看分镜")
    check(runner.stage is not None
          and runner.stage.workflow.id == "video_create_planned"
          and "plan_short_film" in runner.seen
          and "make_short_video" not in runner.seen,
          f"Agent.handle 计划模式先暴露分镜工具：{runner.seen}")

    direct_policy = derive_video_policy(
        "全自动做一条 60 秒横屏片子，不要给我看分镜，不要联网",
        go_straight=True)
    direct_intent = SimpleNamespace(intent="video_create", route="video_create")
    with use_video_policy(direct_policy):
        direct_runtime = await agent._stage_runtime_for_intent(
            direct_intent, Session(user_id="u", conversation_id="c"),
            direct_policy)
    check(direct_runtime is not None
          and direct_runtime.workflow.id == "video_create_direct",
          "直接出片选择 video_create_direct")
    with use_video_policy(direct_policy):
        direct_tools = direct_runtime.tool_registry(fake_tools, user_id="u")
    check(set(direct_tools.tool_names) == {"make_short_video"},
          f"直接出片 Stage 不暴露分镜与研究工具：{direct_tools.tool_names}")

    planned_policy = VideoPolicy(
        is_video=True,
        hide_storyboard=False,
        suppress_questions=False,
        skip_confirmations=False,
    )
    planned_intent = SimpleNamespace(intent="video_create", route="video_create")
    with use_video_policy(planned_policy):
        planned_runtime = await agent._stage_runtime_for_intent(
            planned_intent, Session(user_id="u", conversation_id="c"),
            planned_policy)
    check(planned_runtime is not None
          and planned_runtime.workflow.id == "video_create_planned",
          "要求看分镜时选择 video_create_planned")
    with use_video_policy(planned_policy):
        plan_tools = planned_runtime.tool_registry(fake_tools, user_id="u")
    check(set(plan_tools.tool_names)
          == {"ask_user", "plan_short_film", "web_search"},
          f"分镜 Stage 不提前暴露出片工具：{plan_tools.tool_names}")
    planned_no_search = derive_video_policy(
        "做一条 60 秒横屏片子，先给我看分镜，不要联网")
    with use_video_policy(planned_no_search):
        no_search_tools = planned_runtime.tool_registry(
            fake_tools, user_id="u")
    check("web_search" not in no_search_tools.tool_names,
          f"★ 计划模式禁止联网时物理移除 web_search：{no_search_tools.tool_names}")
    approved_plan = {
        "title": "plan",
        "shots": [{"sec": 5, "text": "字幕"}],
    }
    plan_obs = planned_runtime.observe(
        [SimpleNamespace(id="p1", name="plan_short_film")],
        {"p1": gateway_result(
            planned_runtime, "p1", "video.storyboard",
            storyboard_envelope(approved_plan))})
    check(plan_obs.advanced and planned_runtime.stage_id == "confirm_storyboard",
          "分镜成功后先进入确认 Stage，不直接出片")
    with use_video_policy(planned_policy):
        confirm_tools = planned_runtime.tool_registry(fake_tools, user_id="u")
    check(set(confirm_tools.tool_names) == {"ask_user"},
          f"确认 Stage 只暴露提问工具：{confirm_tools.tool_names}")
    confirm_obs = planned_runtime.observe(
        [SimpleNamespace(id="q1", name="ask_user")],
        {"q1": json.dumps({"ok": True, "asked": True})})
    check(not confirm_obs.advanced
          and planned_runtime.stage_id == "confirm_storyboard",
          "★ ask_user 发出问题本身不算批准，Stage 保持 confirm")
    check(planned_runtime.settle_confirmation("adjust")
          and planned_runtime.stage_id == "plan_storyboard",
          "★ 用户选择 adjust 后退回分镜 Stage")
    with use_video_policy(planned_policy):
        adjusted_tools = planned_runtime.tool_registry(fake_tools, user_id="u")
    check("make_short_video" not in adjusted_tools.tool_names,
          f"退回分镜后不能直接出片：{adjusted_tools.tool_names}")
    planned_runtime.observe(
        [SimpleNamespace(id="p2", name="plan_short_film")],
        {"p2": gateway_result(
            planned_runtime, "p2", "video.storyboard",
            storyboard_envelope(approved_plan))})
    planned_runtime.observe(
        [SimpleNamespace(id="q2", name="ask_user")],
        {"q2": json.dumps({"ok": True, "asked": True})})
    check(planned_runtime.settle_confirmation("approve")
          and planned_runtime.stage_id == "create",
          "★ 只有显式 approve 才开放 create Stage")
    check(
        set(planned_runtime.stage_records)
        == set(planned_runtime.completed_stages)
        == {"plan_storyboard", "confirm_storyboard"},
        "★ 确认 Stage 批准后同时写入 completed_stages 与 stage_records",
    )
    check(
        planned_runtime.stage_outputs.get("approved_plan_hash")
        == planned_runtime.stage_records["plan_storyboard"]["plan_hash"],
        "★ 批准哈希保存在确认 Stage 记录并可重建 stage_outputs",
    )
    with use_video_policy(planned_policy):
        create_tools = planned_runtime.tool_registry(fake_tools, user_id="u")
    check(set(create_tools.tool_names) == {"ask_user", "make_short_video"},
          f"确认后 create Stage 只暴露出片工具：{create_tools.tool_names}")
    check(bool(planned_runtime.validate_tool_call(
              "make_short_video", {"scenes": {"shots": []}})),
          "★ 与确认 plan 不一致的 scenes 被硬拒绝")
    check(not planned_runtime.validate_tool_call(
              "make_short_video", {"scenes": approved_plan}),
          "★ 只有与确认 plan 哈希一致的 scenes 才允许出片")

    auto_policy = VideoPolicy(
        is_video=True,
        hide_storyboard=False,
        suppress_questions=True,
        skip_confirmations=True,
        wants_storyboard=True,
    )
    with use_video_policy(auto_policy):
        auto_runtime = await agent._stage_runtime_for_intent(
            planned_intent, Session(user_id="u", conversation_id="c"),
            auto_policy)
        auto_plan_tools = auto_runtime.tool_registry(fake_tools, user_id="u")
    check(
        "plan_short_film" in auto_plan_tools.tool_names
        and "ask_user" not in auto_plan_tools.tool_names,
        "自动执行的分镜 Stage 物理移除 ask_user",
    )
    with use_video_policy(auto_policy):
        auto_plan_obs = auto_runtime.observe(
            [SimpleNamespace(id="auto-plan", name="plan_short_film")],
            {"auto-plan": gateway_result(
                auto_runtime, "auto-plan", "video.storyboard",
                storyboard_envelope(approved_plan))})
    check(
        auto_plan_obs.advanced
        and auto_runtime.stage_id == "create"
        and set(auto_runtime.completed_stages)
        == {"plan_storyboard", "confirm_storyboard"}
        and auto_runtime.stage_outputs.get("approved_plan_hash"),
        "自动执行时分镜确认 Stage 由代码直接批准并推进到 create："
        f"advanced={auto_plan_obs.advanced} stage={auto_runtime.stage_id} "
        f"completed={auto_runtime.completed_stages} "
        f"missing={auto_plan_obs.missing_outputs} "
        f"checks={auto_plan_obs.failed_checks}",
    )
    with use_video_policy(auto_policy):
        auto_create_tools = auto_runtime.tool_registry(
            fake_tools, user_id="u")
    check(
        set(auto_create_tools.tool_names) == {"make_short_video"},
        f"自动执行 create Stage 只暴露写片工具：{auto_create_tools.tool_names}",
    )

    for route_id, workflow_id, first_tools in (
        ("video_edit", "video_edit",
         {"ask_user", "list_short_films", "read_short_film"}),
        ("video_render", "video_render",
         {"ask_user", "list_short_films", "read_short_film"}),
        ("video_export", "video_export",
         {"ask_user", "list_short_films", "read_short_film"}),
        ("audio_edit", "audio_edit",
         {"ask_user", "list_short_films", "read_short_film"}),
    ):
        route_intent = SimpleNamespace(intent=route_id, route=route_id)
        runtime = await agent._stage_runtime_for_intent(
            route_intent, Session(user_id="u", conversation_id="c"))
        check(runtime is not None and runtime.workflow.id == workflow_id,
              f"{route_id} 已绑定 {workflow_id} Workflow")
        first = runtime.tool_registry(fake_tools, user_id="u")
        check(set(first.tool_names) == first_tools,
              f"{route_id} 首 Stage 只暴露定位工具：{first.tool_names}")

    edit_stage = StageRuntime(
        route_id="video_edit",
        workflow=wfs2.get("short_video_skill", "video_edit"),
        capabilities=caps2, sections=sections)
    edit_stage.observe(
        [SimpleNamespace(id="e-read", name="read_short_film")],
        {"e-read": gateway_result(
            edit_stage, "e-read", "film.inspect",
            {"ok": True, "film_id": "film-1"})})
    check(set(edit_stage.tool_registry(
              fake_tools, user_id="u").tool_names)
          == {"ask_user", "read_short_film", "reshoot_shot"},
          "video_edit 第二 Stage 才暴露改镜工具")
    edit_stage.observe(
        [SimpleNamespace(id="e-shot", name="reshoot_shot")],
        {"e-shot": gateway_result(
            edit_stage, "e-shot", "film.reshoot", {
                "ok": True, "film_id": "film-1", "shot": 1, "stills": [],
            })})
    check(set(edit_stage.tool_registry(
              fake_tools, user_id="u").tool_names) == {"ask_user"},
          "单镜修改后必须先确认静帧")
    edit_confirm_obs = edit_stage.observe(
        [SimpleNamespace(id="e-confirm", name="ask_user")],
        {"e-confirm": json.dumps({"ok": True, "asked": True})})
    check(not edit_confirm_obs.advanced and edit_stage.stage_id == "confirm_shot",
          "★ 静帧问题发出后仍停留在确认 Stage")
    check(edit_stage.settle_confirmation("adjust")
          and edit_stage.stage_id == "edit_shot",
          "★ 选择继续修改后退回改镜 Stage")
    check("render_short_film" not in edit_stage.tool_registry(
              fake_tools, user_id="u").tool_names,
          "★ 退回改镜后不能提前重渲")
    edit_stage.observe(
        [SimpleNamespace(id="e-shot2", name="reshoot_shot")],
        {"e-shot2": gateway_result(
            edit_stage, "e-shot2", "film.reshoot", {
                "ok": True, "film_id": "film-1", "shot": 1, "stills": [],
            })})
    edit_stage.observe(
        [SimpleNamespace(id="e-confirm2", name="ask_user")],
        {"e-confirm2": json.dumps({"ok": True, "asked": True})})
    check(edit_stage.settle_confirmation("approve")
          and edit_stage.stage_id == "render",
          "★ 只有显式 approve 才进入重渲 Stage")
    check(set(edit_stage.tool_registry(
              fake_tools, user_id="u").tool_names)
          == {"ask_user", "render_short_film"},
          "用户认可后才暴露重渲工具")

    render_stage = StageRuntime(
        route_id="video_render",
        workflow=wfs2.get("short_video_skill", "video_render"),
        capabilities=caps2, sections=sections)
    render_stage.observe(
        [SimpleNamespace(id="r-read", name="read_short_film")],
        {"r-read": gateway_result(
            render_stage, "r-read", "film.inspect",
            {"ok": True, "film_id": "film-1"})})
    check(set(render_stage.tool_registry(
              fake_tools, user_id="u").tool_names)
          == {"ask_user", "render_short_film"},
          "video_render 定位后只暴露重渲工具")

    export_stage = StageRuntime(
        route_id="video_export",
        workflow=wfs2.get("short_video_skill", "video_export"),
        capabilities=caps2, sections=sections)
    export_stage.observe(
        [SimpleNamespace(id="x-read", name="read_short_film")],
        {"x-read": gateway_result(
            export_stage, "x-read", "film.inspect",
            {"ok": True, "film_id": "film-1"})})
    check(set(export_stage.tool_registry(
              fake_tools, user_id="u").tool_names)
          == {"ask_user", "export_film_project"},
          "video_export 定位后只暴露工程导出工具")

    audio_stage = StageRuntime(
        route_id="audio_edit",
        workflow=wfs2.get("short_video_skill", "audio_edit"),
        capabilities=caps2, sections=sections)
    audio_stage.observe(
        [SimpleNamespace(id="a-read", name="read_short_film")],
        {"a-read": gateway_result(
            audio_stage, "a-read", "film.inspect",
            {"ok": True, "film_id": "film-1"})})
    check(set(audio_stage.tool_registry(
              fake_tools, user_id="u").tool_names)
          == {"ask_user", "set_film_bgm"},
          "组合音频先执行 BGM Stage")
    audio_stage.observe(
        [SimpleNamespace(id="a-bgm", name="set_film_bgm")],
        {"a-bgm": gateway_result(
            audio_stage, "a-bgm", "film.replace_bgm", {
                "ok": True, "video_object_key": "simple/new.mp4",
                "bgm_metadata": {"filename": "bgm.m4a"},
            })})
    check(set(audio_stage.tool_registry(
              fake_tools, user_id="u").tool_names)
          == {"ask_user", "voice_short_film"},
          "BGM 完成后才进入配音 Stage")

    stale = RunState(
        route_id="audio_bgm_edit",
        workflow_id="short_video_skill:bgm_edit",
        workflow_version=3,
        registry_snapshot="stale",
        stage_id="resolve_film",
    )
    stale_cp = SimpleNamespace(scope={}, plan={"state": stale.to_json()})
    try:
        await agent._stage_runtime_for_checkpoint(
            stale_cp, Session(user_id="u", conversation_id="c"))
        stale_rejected = False
    except RuntimeError as exc:
        stale_rejected = "注册表定义已变化" in str(exc)
    check(stale_rejected, "★ 恢复时拒绝旧 Stage 状态使用新注册表")

    bad_stage_state = RunState(
        route_id="audio_bgm_edit",
        workflow_id="short_video_skill:bgm_edit",
        workflow_version=3,
        registry_snapshot=(f"cap:{caps2.snapshot_hash};"
                           f"wf:{wfs2.snapshot_hash};"
                           f"route:{routes2.snapshot_hash}"),
        stage_id="does_not_exist",
    )
    bad_stage_cp = SimpleNamespace(
        scope={}, plan={"state": bad_stage_state.to_json()})
    try:
        await agent._stage_runtime_for_checkpoint(
            bad_stage_cp, Session(user_id="u", conversation_id="c"))
        bad_stage_rejected = False
    except ValueError as exc:
        bad_stage_rejected = "Stage 不存在" in str(exc)
    check(bad_stage_rejected,
          "★ 恢复时拒绝未知 Stage，不静默回到第一阶段")

    unsnapshotted = RunState(
        route_id="audio_bgm_edit",
        workflow_id="short_video_skill:bgm_edit",
        workflow_version=3,
        registry_snapshot="",
        stage_id="resolve_film",
    )
    unsnapshotted_cp = SimpleNamespace(
        scope={}, plan={"state": unsnapshotted.to_json()})
    try:
        await agent._stage_runtime_for_checkpoint(
            unsnapshotted_cp, Session(user_id="u", conversation_id="c"))
        missing_snapshot_rejected = False
    except RuntimeError as exc:
        missing_snapshot_rejected = "缺少注册表快照" in str(exc)
    check(missing_snapshot_rejected,
          "★ 恢复时拒绝缺少注册表快照的 Route checkpoint")

    partial_tools = ToolRegistry()
    for name in ("ask_user", "load_skill", "list_short_films", "read_short_film"):
        partial_tools.register(NamedTool(name, read_only=True))
    try:
        Agent(llm=ScriptedLLM([]), registry=partial_tools)
        partial_rejected = False
    except RuntimeError as exc:
        partial_rejected = "必需工具缺失" in str(exc)
    check(partial_rejected,
          "★ 只存在部分 Route 工具时拒绝启动，不静默降级到旧路由")

    empty_config_rejected = False
    with tempfile.TemporaryDirectory(prefix="route-config-") as config_td:
        try:
            CapabilityRegistry.load(
                fake_tools, Path(config_td) / "missing.json")
        except FileNotFoundError as exc:
            empty_config_rejected = "Capability 配置不存在" in str(exc)
    check(empty_config_rejected,
          "★ Capability 配置缺失时拒绝启动，不加载空注册表")

    with tempfile.TemporaryDirectory(prefix="capability-contract-") as cap_td:
        bad_read_only = Path(cap_td) / "read-only.json"
        bad_read_only.write_text(json.dumps({
            "capabilities": [{
                "id": "film.fake_write",
                "tool": "set_film_bgm",
                "read_only": True,
            }],
        }), encoding="utf-8")
        try:
            CapabilityRegistry.load(fake_tools, bad_read_only)
            read_only_mismatch_rejected = False
        except ValueError as exc:
            read_only_mismatch_rejected = "read_only=True" in str(exc)
        check(read_only_mismatch_rejected,
              "★ Capability 只读声明与真实工具不一致时拒绝启动")

        bad_precondition = Path(cap_td) / "precondition.json"
        bad_precondition.write_text(json.dumps({
            "capabilities": [{
                "id": "film.bad_guard",
                "tool": "read_short_film",
                "read_only": True,
                "preconditions": ["film.typo_guard"],
            }],
        }), encoding="utf-8")
        try:
            CapabilityRegistry.load(fake_tools, bad_precondition)
            typo_rejected = False
        except ValueError as exc:
            typo_rejected = "未实现的前置条件" in str(exc)
        check(typo_rejected,
              "★ 未知前置条件在启动时拒绝，不拖到执行阶段")

    eager_tools = ToolRegistry()
    eager_tools.register(AskUserTool())
    for name in ("load_skill", "list_short_films", "read_short_film",
                 "web_search"):
        eager_tools.register(NamedTool(name, read_only=True))
    for name in ("make_short_video", "reshoot_shot", "export_film_project",
                 "set_film_bgm", "voice_short_film"):
        eager_tools.register(NamedTool(name))
    deferred_agent = Agent(llm=ScriptedLLM([]), registry=eager_tools)
    with use_video_policy(direct_policy):
        deferred_direct = await deferred_agent._stage_runtime_for_intent(
            SimpleNamespace(intent="video_create", route="video_create"),
            Session(user_id="u", conversation_id="c-deferred"),
            direct_policy)
    check(deferred_direct is not None
          and deferred_direct.workflow.id == "video_create_direct",
          "★ MCP 后置工具缺失时，直接出片 Route 仍可启动")
    try:
        await deferred_agent._stage_runtime_for_intent(
            SimpleNamespace(intent="video_create", route="video_create"),
            Session(user_id="u", conversation_id="c-deferred"),
            planned_policy)
        deferred_plan_rejected = False
    except RuntimeError as exc:
        deferred_plan_rejected = "尚未就绪" in str(exc)
    check(deferred_plan_rejected,
          "★ 分镜 Route 在 MCP 未就绪时明确拒绝，不降级旧路由")

    old_out = os.environ.get("SIMPLE_OUT_DIR")
    with tempfile.TemporaryDirectory(prefix="route-skills-") as td:
        os.environ["SIMPLE_OUT_DIR"] = td
        project.save(
            "film-1", code="<Film/>", prompt="test", seconds=8,
            aspect="portrait", fps=30,
            plan={"title": "test", "shots": [{"text": "字幕"}]},
            secs=[8.0], kinds=["cut"], bodies=["<Shot/>"],
            object_key="simple/u/old.mp4", audio="audio.m4a",
            owner_user_id="u")

        real_storage = build_storage(
            "memory", workspace_root=Path(td) / "async-ws",
            cache_root=Path(td) / "async-cache")
        await real_storage.start()
        material = await real_storage.materials.register(
            "u", None, "materials/audio.mp3", "bgm.mp3", "audio",
            bytes_=16, sha256="0" * 64, mime="audio/mpeg", origin="bgm")
        async_failures = await PreconditionChecker(real_storage).check(
            caps2.require("film.replace_bgm"),
            {"film_id": "film-1", "bgm": material["id"]},
            user_id="u")
        check(async_failures == [],
              f"★ 真实异步 MaterialsRepo 前置条件通过：{async_failures}")

        title_failures = await PreconditionChecker(real_storage).check(
            caps2.require("film.replace_bgm"),
            {"film_id": "film-1", "bgm": "bgm.mp3"},
            user_id="u")
        check(title_failures == [],
              f"★ BGM 曲名在真实 MaterialsRepo 中存在时前置条件通过：{title_failures}")

        missing_title_failures = await PreconditionChecker(real_storage).check(
            caps2.require("film.replace_bgm"),
            {"film_id": "film-1", "bgm": "Ambient Minimal Pulse"},
            user_id="u")
        missing_codes = {item.code for item in missing_title_failures}
        check("material.is_audio" in missing_codes
              and any("bgm.mp3" in item.message
                      for item in missing_title_failures),
              f"★ 不存在的 BGM 曲名在物理执行前被拒绝并列出可用曲目："
              f"{missing_title_failures}")

        class RawRenderTool(NamedTool):
            async def execute(self, **_kwargs):
                return json.dumps({
                    "ok": True,
                    "film_id": "film-1",
                    "object_key": "simple/new.mp4",
                    "mp4_url": "http://media/new.mp4",
                })

        raw_render = CapabilityToolAdapter(
            RawRenderTool("render_short_film"),
            caps2.require("film.render"),
            caps2.preconditions,
            user_id="u",
        )
        normalized = json.loads(await raw_render.execute(film_id="film-1"))
        check(normalized.get("video") == "simple/new.mp4"
              and normalized.get("media_url") == "http://media/new.mp4",
              f"★ MCP object_key/mp4_url 归一到 video/media_url：{normalized}")

        loop_stage = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow,
            capabilities=caps2, sections=sections)
        loop_session = Session(user_id="u", conversation_id="c-stage")
        loop_storage = build_storage(
            "memory", workspace_root=Path(td) / "loop-ws",
            cache_root=Path(td) / "loop-cache")
        loop_cp = CheckpointManager(loop_storage)
        llm = ScriptedLLM([
            ("tool", "read_short_film", {"film_id": "film-1"}),
            ("tool", "set_film_bgm", {"film_id": "film-1", "bgm": "mat-1"}),
        ])
        once = AgentOnceRun(
            llm, fake_tools, context_builder=ContextBuilder("BASE"),
            hooks=CompositeHook([]), config=AgentConfig(max_iterations=10),
            checkpoint=loop_cp)
        paused = await once.run(
            loop_session,
            "用这个音乐前 8 秒",
            registry=loop_stage.tool_registry(fake_tools, user_id="u"),
            extra_sections=[loop_stage.instruction()],
            stage_runtime=loop_stage,
            inquiry_read_only=False,
        )
        seen = [{d["function"]["name"] for d in defs}
                for defs in llm.tools_seen]
        check("set_film_bgm" not in seen[0],
              f"Agent 第 1 枪没有 BGM 写工具：{sorted(seen[0])}")
        check("set_film_bgm" in seen[1] and "read_short_film" not in seen[1],
              f"Agent 第 2 枪切到 BGM 工具：{sorted(seen[1])}")
        check("已暂停" in paused and loop_stage.stage_id == "apply_bgm",
              f"默认 Capability 审批使写调用挂起：{paused}")
        loop_row = await loop_cp.awaiting_approval_for_session(
            loop_session.session_id)
        loop_restored = StageRuntime.restore(
            RunState.restore(loop_row), capabilities=caps2,
            workflows=wfs2, sections=sections,
            snapshot_hash=RunState.restore(loop_row).registry_snapshot)
        check(loop_restored.stage_id == "apply_bgm",
              f"审批恢复 Stage 正确：{loop_restored.stage_id}")
        resume_llm = ScriptedLLM([
            ("tool", "read_short_film", {"film_id": "film-1"}),
            ("answer", "BGM 已替换并核验完成。"),
        ], id_prefix="loop_resume_")
        resumed_once = AgentOnceRun(
            resume_llm, fake_tools, context_builder=ContextBuilder("BASE"),
            hooks=CompositeHook([]), config=AgentConfig(max_iterations=10),
            checkpoint=loop_cp)
        out = await resumed_once.approve(
            loop_row, loop_session, decision="approve",
            registry=loop_restored.tool_registry(fake_tools, user_id="u"),
            stage_runtime=loop_restored)
        approved_tool_msgs = [
            m.get("content") for m in loop_row.messages
            if isinstance(m, dict) and m.get("role") == "tool"
        ]
        check(not any("GATEWAY" in str(m) for m in approved_tool_msgs[-1:]),
              f"批准后 Gateway 写回执无 WAL 错误：{approved_tool_msgs}")
        check("apply_bgm" in loop_restored.completed_stages,
              f"批准写工具后 Stage 完成：{loop_restored.completed_stages}")
        resumed_seen = [
            {d["function"]["name"] for d in defs}
            for defs in resume_llm.tools_seen
        ]
        check("set_film_bgm" not in resumed_seen[0]
              and "read_short_film" in resumed_seen[0],
              f"批准执行后收回写工具并切到核验：{sorted(resumed_seen[0])}")
        check(loop_restored.all_done and "核验完成" in out,
              f"所有 Stage 完成后才允许最终答复：{out}")

        direct_wf = wfs2.get("short_video_skill", "video_create_direct")
        direct_stage = StageRuntime(
            route_id="video_create_direct", workflow=direct_wf,
            capabilities=caps2, sections=sections)
        direct_storage = build_storage(
            "memory", workspace_root=Path(td) / "direct-ws",
            cache_root=Path(td) / "direct-cache")
        direct_cp = CheckpointManager(direct_storage)
        direct_llm = ScriptedLLM([
            ("tool", "make_short_video", {"prompt": "一分钟科普", "seconds": 60}),
            ("tool", "read_short_film", {"film_id": "film-1"}),
            ("answer", "直接出片并核验完成。想改某一镜就告诉我镜号。"),
        ])
        direct_once = AgentOnceRun(
            direct_llm, fake_tools, context_builder=ContextBuilder("BASE"),
            hooks=CompositeHook([]), config=AgentConfig(max_iterations=10),
            checkpoint=direct_cp)
        direct_session = Session(
            user_id="u", conversation_id="c-direct")
        with use_video_policy(direct_policy):
            direct_out = await direct_once.run(
                direct_session,
                "全自动做一条 60 秒横屏片子，不要给我看分镜，不要联网",
                registry=direct_stage.tool_registry(fake_tools, user_id="u"),
                extra_sections=[direct_stage.instruction()],
                stage_runtime=direct_stage,
                inquiry_read_only=False,
            )
        direct_pending = await direct_cp.awaiting_approval_for_session(
            direct_session.session_id)
        check(direct_pending is None and "已暂停" not in direct_out,
              "全自动直接执行不弹通用写审批卡")
        direct_seen = [
            {d["function"]["name"] for d in defs}
            for defs in direct_llm.tools_seen
        ]
        check("plan_short_film" not in direct_seen[0]
              and "make_short_video" in direct_seen[0],
              f"直接出片首枪不暴露分镜工具：{sorted(direct_seen[0])}")
        check("make_short_video" not in direct_seen[1]
              and "read_short_film" in direct_seen[1],
              f"直接出片完成后收回写工具并核验：{sorted(direct_seen[1])}")
        check(direct_seen[2] == set(),
              f"核验完成后最终答复轮不再暴露任何工具：{sorted(direct_seen[2])}")
        check(len(direct_llm.tools_seen) == 3,
              "交付后的可选修改说明不得触发第二次终答生成")
        check(direct_stage.all_done and "核验完成" in direct_out,
              f"直接出片闭环完成：{direct_out}")

        planned_wf = wfs2.get("short_video_skill", "video_create_planned")
        planned_stage = StageRuntime(
            route_id="video_create_planned", workflow=planned_wf,
            capabilities=caps2, sections=sections,
            snapshot_hash=(f"cap:{caps2.snapshot_hash};"
                           f"wf:{wfs2.snapshot_hash};"
                           f"route:{routes2.snapshot_hash}"))
        planned_session = Session(user_id="u", conversation_id="c-planned")
        planned_storage = build_storage(
            "memory", workspace_root=Path(td) / "planned-ws",
            cache_root=Path(td) / "planned-cache")
        planned_cp = CheckpointManager(planned_storage)
        planned_llm = ScriptedLLM([
            ("tool", "plan_short_film",
             {"prompt": "一分钟科普", "seconds": 60}),
            ("tool", "ask_user", {
                "title": "按这版分镜出片吗？",
                "options": [
                    {"key": "approve", "label": "按这版出片",
                     "recommended": True},
                    {"key": "adjust", "label": "先改分镜"},
                ],
            }),
        ])
        planned_once = AgentOnceRun(
            planned_llm, fake_tools, context_builder=ContextBuilder("BASE"),
            hooks=CompositeHook([]), config=AgentConfig(max_iterations=10),
            checkpoint=planned_cp)
        with use_video_policy(planned_policy):
            paused = await planned_once.run(
                planned_session, "做一条 60 秒片子，先给我看分镜",
                registry=planned_stage.tool_registry(fake_tools, user_id="u"),
                extra_sections=[planned_stage.instruction()],
                stage_runtime=planned_stage,
                inquiry_read_only=False,
            )
            paused, planned_stage = await continue_write_approvals(
                planned_once, planned_stage, planned_session, planned_cp,
                paused, tools=fake_tools, capabilities=caps2,
                workflows=wfs2, sections=sections)
        planned_seen = [
            {d["function"]["name"] for d in defs}
            for defs in planned_llm.tools_seen
        ]
        check("make_short_video" not in planned_seen[0]
              and "plan_short_film" in planned_seen[0],
              f"计划模式首枪只出分镜：{sorted(planned_seen[0])}")
        check("make_short_video" not in planned_seen[1]
              and planned_seen[1] == {"ask_user"},
              f"分镜确认 Stage 只能弹窗：{sorted(planned_seen[1])}")
        check("已暂停" in paused
              and planned_stage.stage_id == "confirm_storyboard",
              f"★ 用户确认前 Stage 必须停在 confirm：{planned_stage.stage_id}")

        cp_planned = await planned_cp.awaiting_approval_for_session(
            planned_session.session_id)
        check(cp_planned is not None, "分镜确认 checkpoint 已落盘")
        state_planned = RunState.restore(cp_planned)
        resumed_planned = StageRuntime.restore(
            state_planned, capabilities=caps2, workflows=wfs2,
            sections=sections, snapshot_hash=state_planned.registry_snapshot)
        check(resumed_planned is not None
              and resumed_planned.workflow.id == "video_create_planned"
              and resumed_planned.stage_id == "confirm_storyboard",
              "★ 恢复沿用 checkpoint 的 Workflow 选择，不重新按策略漂移")
        resume_planned_llm = ScriptedLLM([
            ("tool", "make_short_video",
             {"prompt": "一分钟科普", "seconds": 60,
              "scenes": {
                  "title": "plan",
                  "shots": [{"sec": 5, "text": "字幕"}],
              }}),
            ("tool", "read_short_film", {"film_id": "film-1"}),
            ("answer", "已按确认分镜出片并核验。"),
        ], id_prefix="planned_resume_")
        resumed_planned_once = AgentOnceRun(
            resume_planned_llm, fake_tools,
            context_builder=ContextBuilder("BASE"), hooks=CompositeHook([]),
            config=AgentConfig(max_iterations=10), checkpoint=planned_cp)
        with use_video_policy(planned_policy):
            resumed_out = await resumed_planned_once.approve(
                cp_planned, planned_session, decision="approve",
                registry=resumed_planned.tool_registry(
                    fake_tools, user_id="u"),
                stage_runtime=resumed_planned)
            resumed_out, resumed_planned = await continue_write_approvals(
                resumed_planned_once, resumed_planned, planned_session,
                planned_cp, resumed_out, tools=fake_tools,
                capabilities=caps2, workflows=wfs2, sections=sections)
        resumed_seen = [
            {d["function"]["name"] for d in defs}
            for defs in resume_planned_llm.tools_seen
        ]
        check("make_short_video" in resumed_seen[0]
              and "read_short_film" not in resumed_seen[0],
              f"确认恢复后才暴露 make_short_video：{sorted(resumed_seen[0])}")
        check(resumed_planned.all_done and "核验" in resumed_out,
              f"计划模式恢复后闭环完成：{resumed_out}")

        adjust_session = Session(user_id="u", conversation_id="c-plan-adjust")
        adjust_storage = build_storage(
            "memory", workspace_root=Path(td) / "adjust-ws",
            cache_root=Path(td) / "adjust-cache")
        adjust_cp = CheckpointManager(adjust_storage)
        adjust_stage = StageRuntime(
            route_id="video_create_planned", workflow=planned_wf,
            capabilities=caps2, sections=sections,
            snapshot_hash=(f"cap:{caps2.snapshot_hash};"
                           f"wf:{wfs2.snapshot_hash};"
                           f"route:{routes2.snapshot_hash}"))
        adjust_initial = AgentOnceRun(
            ScriptedLLM([
                ("tool", "plan_short_film",
                 {"prompt": "一分钟科普", "seconds": 60}),
                ("tool", "ask_user", {
                    "title": "按这版分镜出片吗？",
                    "options": [
                        {"key": "approve", "label": "按这版出片"},
                        {"key": "adjust", "label": "先改分镜"},
                    ],
                }),
            ]),
            fake_tools, context_builder=ContextBuilder("BASE"),
            hooks=CompositeHook([]), config=AgentConfig(max_iterations=10),
            checkpoint=adjust_cp)
        with use_video_policy(planned_policy):
            adjust_initial_out = await adjust_initial.run(
                adjust_session, "做一条 60 秒片子，先给我看分镜",
                registry=adjust_stage.tool_registry(fake_tools, user_id="u"),
                extra_sections=[adjust_stage.instruction()],
                stage_runtime=adjust_stage,
                inquiry_read_only=False)
            _adjust_initial_out, adjust_stage = await continue_write_approvals(
                adjust_initial, adjust_stage, adjust_session, adjust_cp,
                adjust_initial_out, tools=fake_tools, capabilities=caps2,
                workflows=wfs2, sections=sections)
        adjust_row = await adjust_cp.awaiting_approval_for_session(
            adjust_session.session_id)
        adjust_restored = StageRuntime.restore(
            RunState.restore(adjust_row), capabilities=caps2,
            workflows=wfs2, sections=sections,
            snapshot_hash=RunState.restore(adjust_row).registry_snapshot)
        adjust_resume_llm = ScriptedLLM([
            ("tool", "plan_short_film",
             {"prompt": "一分钟科普", "seconds": 60}),
            ("tool", "ask_user", {
                "title": "修改后的分镜可以出片吗？",
                "options": [
                    {"key": "approve", "label": "按这版出片"},
                    {"key": "adjust", "label": "继续改"},
                ],
            }),
        ], id_prefix="adjust_resume_")
        adjust_resume = AgentOnceRun(
            adjust_resume_llm, fake_tools,
            context_builder=ContextBuilder("BASE"), hooks=CompositeHook([]),
            config=AgentConfig(max_iterations=10), checkpoint=adjust_cp)
        with use_video_policy(planned_policy):
            adjust_out = await adjust_resume.approve(
                adjust_row, adjust_session, decision="adjust",
                registry=adjust_restored.tool_registry(fake_tools, user_id="u"),
                stage_runtime=adjust_restored)
            adjust_out, adjust_restored = await continue_write_approvals(
                adjust_resume, adjust_restored, adjust_session, adjust_cp,
                adjust_out, tools=fake_tools, capabilities=caps2,
                workflows=wfs2, sections=sections)
        adjust_seen = [
            {d["function"]["name"] for d in defs}
            for defs in adjust_resume_llm.tools_seen
        ]
        check("已暂停" in adjust_out
              and adjust_restored.stage_id in {
                  "plan_storyboard", "confirm_storyboard"}
              and "plan_short_film" in adjust_seen[0]
              and "make_short_video" not in adjust_seen[0],
              f"★ video_create 选择 adjust 后退回规划，等待 MCP 计划审批/确认："
              f"{adjust_seen}")

        edit_wf = wfs2.get("short_video_skill", "video_edit")
        edit_session = Session(user_id="u", conversation_id="c-edit-e2e")
        edit_storage = build_storage(
            "memory", workspace_root=Path(td) / "edit-ws",
            cache_root=Path(td) / "edit-cache")
        edit_cp = CheckpointManager(edit_storage)
        edit_run_stage = StageRuntime(
            route_id="video_edit", workflow=edit_wf,
            capabilities=caps2, sections=sections,
            snapshot_hash=(f"cap:{caps2.snapshot_hash};"
                           f"wf:{wfs2.snapshot_hash};"
                           f"route:{routes2.snapshot_hash}"))
        edit_llm = ScriptedLLM([
            ("tool", "read_short_film", {"film_id": "film-1"}),
            ("tool", "reshoot_shot",
             {"film_id": "film-1", "shot": 1, "note": "字幕改短"}),
            ("tool", "ask_user", {
                "title": "按这版静帧重渲整片吗？",
                "options": [
                    {"key": "approve", "label": "重渲整片", "recommended": True},
                    {"key": "adjust", "label": "继续修改"},
                ],
            }),
        ])
        edit_once = AgentOnceRun(
            edit_llm, fake_tools, context_builder=ContextBuilder("BASE"),
            hooks=CompositeHook([]), config=AgentConfig(max_iterations=10),
            checkpoint=edit_cp)
        edit_paused = await edit_once.run(
            edit_session, "把第 1 镜字幕改短一点",
            registry=edit_run_stage.tool_registry(fake_tools, user_id="u"),
            extra_sections=[edit_run_stage.instruction()],
            stage_runtime=edit_run_stage,
            inquiry_read_only=False)
        edit_paused, edit_run_stage = await continue_write_approvals(
            edit_once, edit_run_stage, edit_session, edit_cp, edit_paused,
            tools=fake_tools, capabilities=caps2, workflows=wfs2,
            sections=sections)
        check("已暂停" in edit_paused
              and edit_run_stage.stage_id == "confirm_shot",
              "★ video_edit 静帧确认前停在 confirm_shot")
        edit_cp_row = await edit_cp.awaiting_approval_for_session(
            edit_session.session_id)
        edit_restored = StageRuntime.restore(
            RunState.restore(edit_cp_row), capabilities=caps2,
            workflows=wfs2, sections=sections,
            snapshot_hash=RunState.restore(edit_cp_row).registry_snapshot)
        edit_resume_llm = ScriptedLLM([
            ("tool", "render_short_film", {"film_id": "film-1"}),
            ("tool", "read_short_film", {"film_id": "film-1"}),
            ("answer", "单镜修改已重渲并核验。"),
        ], id_prefix="edit_resume_")
        edit_resumed = AgentOnceRun(
            edit_resume_llm, fake_tools,
            context_builder=ContextBuilder("BASE"), hooks=CompositeHook([]),
            config=AgentConfig(max_iterations=10), checkpoint=edit_cp)
        edit_out = await edit_resumed.approve(
            edit_cp_row, edit_session, decision="approve",
            registry=edit_restored.tool_registry(fake_tools, user_id="u"),
            stage_runtime=edit_restored)
        edit_out, edit_restored = await continue_write_approvals(
            edit_resumed, edit_restored, edit_session, edit_cp, edit_out,
            tools=fake_tools, capabilities=caps2, workflows=wfs2,
            sections=sections)
        check(edit_restored.all_done and "核验" in edit_out,
              f"video_edit 批准后完整闭环：{edit_out}")

        edit_adjust_session = Session(
            user_id="u", conversation_id="c-edit-adjust")
        edit_adjust_storage = build_storage(
            "memory", workspace_root=Path(td) / "edit-adjust-ws",
            cache_root=Path(td) / "edit-adjust-cache")
        edit_adjust_cp = CheckpointManager(edit_adjust_storage)
        edit_adjust_stage = StageRuntime(
            route_id="video_edit", workflow=edit_wf,
            capabilities=caps2, sections=sections,
            snapshot_hash=(f"cap:{caps2.snapshot_hash};"
                           f"wf:{wfs2.snapshot_hash};"
                           f"route:{routes2.snapshot_hash}"))
        edit_adjust_initial = AgentOnceRun(
            ScriptedLLM([
                ("tool", "read_short_film", {"film_id": "film-1"}),
                ("tool", "reshoot_shot",
                 {"film_id": "film-1", "shot": 1, "note": "继续修改"}),
                ("tool", "ask_user", {
                    "title": "按这版静帧重渲吗？",
                    "options": [
                        {"key": "approve", "label": "重渲整片"},
                        {"key": "adjust", "label": "继续修改"},
                    ],
                }),
            ]),
            fake_tools, context_builder=ContextBuilder("BASE"),
            hooks=CompositeHook([]), config=AgentConfig(max_iterations=10),
            checkpoint=edit_adjust_cp)
        edit_adjust_initial_out = await edit_adjust_initial.run(
            edit_adjust_session, "把第 1 镜字幕改短",
            registry=edit_adjust_stage.tool_registry(fake_tools, user_id="u"),
            extra_sections=[edit_adjust_stage.instruction()],
            stage_runtime=edit_adjust_stage,
            inquiry_read_only=False)
        edit_adjust_initial_out, edit_adjust_stage = (
            await continue_write_approvals(
                edit_adjust_initial, edit_adjust_stage, edit_adjust_session,
                edit_adjust_cp, edit_adjust_initial_out,
                tools=fake_tools, capabilities=caps2, workflows=wfs2,
                sections=sections)
        )
        edit_adjust_row = await edit_adjust_cp.awaiting_approval_for_session(
            edit_adjust_session.session_id)
        edit_adjust_restored = StageRuntime.restore(
            RunState.restore(edit_adjust_row), capabilities=caps2,
            workflows=wfs2, sections=sections,
            snapshot_hash=RunState.restore(edit_adjust_row).registry_snapshot)
        edit_adjust_llm = ScriptedLLM([
            ("tool", "reshoot_shot",
             {"film_id": "film-1", "shot": 1, "note": "再短一点"}),
            ("tool", "ask_user", {
                "title": "修改后的静帧可以重渲吗？",
                "options": [
                    {"key": "approve", "label": "重渲整片"},
                    {"key": "adjust", "label": "继续修改"},
                ],
            }),
        ], id_prefix="edit_adjust_resume_")
        edit_adjust_resume = AgentOnceRun(
            edit_adjust_llm, fake_tools,
            context_builder=ContextBuilder("BASE"), hooks=CompositeHook([]),
            config=AgentConfig(max_iterations=10), checkpoint=edit_adjust_cp)
        edit_adjust_out = await edit_adjust_resume.approve(
            edit_adjust_row, edit_adjust_session, decision="adjust",
            registry=edit_adjust_restored.tool_registry(
                fake_tools, user_id="u"),
            stage_runtime=edit_adjust_restored)
        edit_adjust_out, edit_adjust_restored = (
            await continue_write_approvals(
                edit_adjust_resume, edit_adjust_restored,
                edit_adjust_session, edit_adjust_cp, edit_adjust_out,
                tools=fake_tools, capabilities=caps2, workflows=wfs2,
                sections=sections)
        )
        edit_adjust_seen = [
            {d["function"]["name"] for d in defs}
            for defs in edit_adjust_llm.tools_seen
        ]
        check("已暂停" in edit_adjust_out
              and edit_adjust_restored.stage_id == "confirm_shot"
              and "reshoot_shot" in edit_adjust_seen[0]
              and "render_short_film" not in edit_adjust_seen[0],
              f"★ video_edit 选择继续修改后退回改镜并再次确认：{edit_adjust_seen}")

        for workflow_id, route_id, conv_id, steps, expected in (
            (
                "video_render", "video_render", "c-render-e2e",
                [
                    ("tool", "read_short_film", {"film_id": "film-1"}),
                    ("tool", "render_short_film", {"film_id": "film-1"}),
                    ("tool", "read_short_film", {"film_id": "film-1"}),
                    ("answer", "重渲并核验完成。"),
                ],
                "核验",
            ),
            (
                "video_export", "video_export", "c-export-e2e",
                [
                    ("tool", "read_short_film", {"film_id": "film-1"}),
                    ("tool", "export_film_project", {"film_id": "film-1"}),
                    ("answer", "工程导出完成。"),
                ],
                "导出",
            ),
            (
                "audio_edit", "audio_edit", "c-audio-e2e",
                [
                    ("tool", "read_short_film", {"film_id": "film-1"}),
                    ("tool", "set_film_bgm",
                     {"film_id": "film-1", "bgm": "mat-1"}),
                    ("tool", "voice_short_film", {"film_id": "film-1"}),
                    ("tool", "read_short_film", {"film_id": "film-1"}),
                    ("answer", "组合音频编辑并核验完成。"),
                ],
                "核验",
            ),
        ):
            route_wf = wfs2.get("short_video_skill", workflow_id)
            route_stage = StageRuntime(
                route_id=route_id, workflow=route_wf,
                capabilities=caps2, sections=sections)
            route_storage = build_storage(
                "memory",
                workspace_root=Path(td) / f"{conv_id}-ws",
                cache_root=Path(td) / f"{conv_id}-cache")
            route_cp = CheckpointManager(route_storage)
            route_llm = ScriptedLLM(steps)
            route_once = AgentOnceRun(
                route_llm, fake_tools, context_builder=ContextBuilder("BASE"),
                hooks=CompositeHook([]), config=AgentConfig(max_iterations=10),
                checkpoint=route_cp)
            route_session = Session(user_id="u", conversation_id=conv_id)
            route_out = await route_once.run(
                route_session,
                "执行已有影片任务",
                registry=route_stage.tool_registry(fake_tools, user_id="u"),
                extra_sections=[route_stage.instruction()],
                stage_runtime=route_stage,
                inquiry_read_only=False)
            route_out, route_stage = await continue_write_approvals(
                route_once, route_stage, route_session, route_cp, route_out,
                tools=fake_tools, capabilities=caps2, workflows=wfs2,
                sections=sections)
            check(route_stage.all_done and expected in route_out,
                  f"{workflow_id} 完整 Agent 闭环：{route_out}")

    if old_out is None:
        os.environ.pop("SIMPLE_OUT_DIR", None)
    else:
        os.environ["SIMPLE_OUT_DIR"] = old_out

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
