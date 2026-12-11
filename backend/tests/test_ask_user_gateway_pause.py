# -*- coding: utf-8 -*-
"""D087/D088: capability questions stay read-only; wrapped ask_user pauses once."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.agent import (  # noqa: E402
    Agent, AgentConfig, AgentOnceRun,
)
from agent_framework.ask_user import AskUserTool  # noqa: E402
from agent_framework.checkpoint import (  # noqa: E402
    CheckpointManager, STATUS_AWAITING_APPROVAL, STATUS_COMPLETED,
)
from agent_framework.context import ContextBuilder  # noqa: E402
from agent_framework.hooks import CompositeHook  # noqa: E402
from agent_framework.llm import LLMResponse, ScriptedLLM  # noqa: E402
from agent_framework.messages import ToolCall  # noqa: E402
from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, RouteRegistry, StageRuntime, WorkflowRegistry,
)
from agent_framework.registries.contracts import (  # noqa: E402
    CapabilitySpec, StageSpec, WorkflowSpec,
)
from agent_framework.registries.preconditions import (  # noqa: E402
    CapabilityToolAdapter, PreconditionChecker,
)
from agent_framework.run_state import RunState  # noqa: E402
from agent_framework.session import Session  # noqa: E402
from agent_framework.storage import build_storage  # noqa: E402
from agent_framework.tool import Tool, ToolRegistry  # noqa: E402
from agent_framework.tool_gateway_coverage import (  # noqa: E402
    install_b1_readonly_gateway,
)


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


class NamedTool(Tool):
    def __init__(self, name: str, *, read_only: bool) -> None:
        self._name = name
        self._read_only = read_only
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}, "required": []}

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **_kwargs) -> str:
        self.calls += 1
        if self._name == "plan_short_film":
            return json.dumps({
                "node": "plan_short_film",
                "artifact_id": "fixture-plan",
                "output": {
                    "plan": {"title": "fixture", "shots": [{"sec": 1}]},
                    "shots": [{"id": "s1", "sec": 1}],
                    "total_sec": 1,
                },
            })
        if self._name == "make_short_video":
            return json.dumps({"ok": True, "media_url": "memory://unused"})
        return json.dumps({"ok": True})


class CountingAskUser(AskUserTool):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def execute(self, **kwargs) -> str:
        self.calls += 1
        return await super().execute(**kwargs)


class ForbiddenCheckpoint:
    def __init__(self) -> None:
        self.begin_calls = 0

    async def begin(self, *_args, **_kwargs):
        self.begin_calls += 1
        raise AssertionError("read-only capability question must not create checkpoint")


class FixedSessions:
    def __init__(self, session: Session) -> None:
        self.session = session

    async def get_or_create(self, _user_id: str, _conversation_id: str) -> Session:
        return self.session


def _registry_and_caps():
    tools = ToolRegistry()
    ask = CountingAskUser()
    plan = NamedTool("plan_short_film", read_only=False)
    make = NamedTool("make_short_video", read_only=False)
    search = NamedTool("web_search", read_only=True)
    for tool in (ask, plan, make, search):
        tools.register(tool)
    specs = {
        "interaction.ask_user": CapabilitySpec(
            "interaction.ask_user", "ask_user", read_only=True,
            surface="meta", outputs=("question",)),
        "video.storyboard": CapabilitySpec(
            "video.storyboard", "plan_short_film", read_only=False,
            outputs=("plan",)),
        "video.create": CapabilitySpec(
            "video.create", "make_short_video", read_only=False,
            outputs=("media_url",)),
        "video.search": CapabilitySpec(
            "video.search", "web_search", read_only=True,
            outputs=("results",)),
    }
    caps = CapabilityRegistry(tools, specs)
    install = install_b1_readonly_gateway(tools, caps)
    if "ask_user" not in install["installed"]:
        raise AssertionError("ask_user was not wrapped by B1")
    return tools, caps, ask, plan, make


def _workflow():
    return WorkflowSpec(
        id="ask_probe", skill="short_video_skill", version=1,
        stages=(
            StageSpec(
                "plan_storyboard", "plan",
                capabilities=("video.storyboard",),
                requires=("user_request",),
                produces=("plan",),
                artifact_map={"plan": "output"},
                completion_when={"output.shots": "__nonempty_list__"},
                completion_tool="video.storyboard",
            ),
        ),
    )


async def _capability_question_agent_check() -> None:
    tools, caps, _ask, _plan, _make = _registry_and_caps()
    session = Session(user_id="u", conversation_id="cap-question")
    checkpoint = ForbiddenCheckpoint()
    llm = ScriptedLLM([("answer", "支持生成视频，但这只是能力说明。")])
    runner = AgentOnceRun(
        llm,
        tools,
        context_builder=ContextBuilder("BASE"),
        hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=3),
        checkpoint=checkpoint,
    )
    agent = Agent.__new__(Agent)
    agent.runner = runner
    agent.session_manager = FixedSessions(session)
    agent._locks = {}
    agent.workflows = WorkflowRegistry({})
    agent.capabilities = caps
    agent.routes = RouteRegistry({})
    agent.skill_loader = None
    agent.intent_classifier = None
    stage_calls = {"n": 0}

    async def forbidden_stage(*_args, **_kwargs):
        stage_calls["n"] += 1
        raise AssertionError("capability question must not create StageRuntime")

    agent._stage_runtime_for_intent = forbidden_stage
    answer = await agent.handle("u", "cap-question", "你会生成视频吗")
    tool_names = {
        str(row.get("function", {}).get("name") or "")
        for row in llm.tools_seen[-1]
    }
    check("能力说明" in answer, "capability question receives direct read-only answer")
    check(stage_calls["n"] == 0, "capability question creates no StageRuntime")
    check(checkpoint.begin_calls == 0,
          "capability question creates no checkpoint/write run")
    check(
        "make_short_video" not in tool_names
        and "plan_short_film" not in tool_names,
        f"capability question exposes no write tools: {sorted(tool_names)}",
    )
    check(
        _plan.calls == 0 and _make.calls == 0,
        "capability question never calls plan_short_film or make_short_video",
    )


async def _readonly_ask_on_demand_and_numeric_choice_check() -> None:
    tools, caps, _ask, plan, make = _registry_and_caps()
    session = Session(user_id="u", conversation_id="readonly-ask")
    with tempfile.TemporaryDirectory(prefix="readonly-ask-") as td:
        root = Path(td)
        storage = build_storage(
            "memory",
            cache_root=root / "cache",
            workspace_root=root / "workspace",
        )
        cp_mgr = CheckpointManager(storage)
        llm = ScriptedLLM([
            LLMResponse(
                content=None,
                tool_calls=[ToolCall(
                    "readonly-question",
                    "ask_user",
                    {
                        "title": "选择方案",
                        "options": [
                            {"key": "a", "label": "第一项"},
                            {"key": "b", "label": "第二项"},
                            {"key": "c", "label": "第三项"},
                        ],
                    },
                )],
            ),
            LLMResponse(content="已按第三项继续。"),
        ])
        runner = AgentOnceRun(
            llm,
            tools,
            context_builder=ContextBuilder("BASE"),
            hooks=CompositeHook([]),
            config=AgentConfig(max_iterations=4),
            checkpoint=cp_mgr,
        )
        agent = Agent.__new__(Agent)
        agent.runner = runner
        agent.session_manager = FixedSessions(session)
        agent._locks = {}
        agent.workflows = WorkflowRegistry({})
        agent.capabilities = caps
        agent.routes = RouteRegistry({})
        agent.skill_loader = None
        agent.intent_classifier = None
        agent.intent_guard = None
        agent.plan_gate = None
        agent.storage = storage

        first = await agent.handle("u", "readonly-ask", "你会生成视频吗")
        cp = await cp_mgr.awaiting_approval_for_session(session.session_id)
        check(
            cp is not None and cp.status == STATUS_AWAITING_APPROVAL,
            f"read-only ask_user creates checkpoint on demand: {first}",
        )
        check(
            cp is not None
            and (cp.approval.get("ask") or {}).get("title") == "选择方案",
            "on-demand checkpoint persists the actual question card",
        )
        second = await agent.handle("u", "readonly-ask", "3")
        resolved = await cp_mgr.load(cp.run_id) if cp is not None else None
        check(
            resolved is not None and resolved.status == STATUS_COMPLETED
            and len(llm.calls) >= 2
            and any(
                str(row.get("content") or "") == "第三项"
                for row in (resolved.messages or [])
                if isinstance(row, dict) and row.get("role") == "user"
            ),
            f"numeric reply resumes the same pending question: {second}/{getattr(resolved, 'status', '')}",
        )
        check(
            plan.calls == 0 and make.calls == 0,
            "read-only question answer stays read-only and executes no write tools",
        )
        await storage.close()


async def _wrapped_ask_user_pause_check() -> None:
    tools, caps, ask, plan, make = _registry_and_caps()
    adapter_ask = CountingAskUser()
    adapter = CapabilityToolAdapter(
        adapter_ask,
        CapabilitySpec(
            "interaction.ask_user", "ask_user", read_only=True,
            surface="meta"),
        PreconditionChecker(None),
    )
    await adapter.execute(
        title="适配器问题",
        options=[{"key": "a", "label": "A"}],
    )
    check(
        adapter.last_question is not None
        and adapter.last_question.get("title") == "适配器问题",
        "CapabilityToolAdapter proxies ask_user last_question",
    )
    adapter.last_question = None
    check(adapter_ask.last_question is None,
          "CapabilityToolAdapter clearing last_question reaches physical tool")

    workflow = _workflow()
    stage = StageRuntime(
        route_id="video_create_planned",
        workflow=workflow,
        capabilities=caps,
        sections={"plan": "ask the user when needed"},
    )
    wrapped_ask = stage.tool_registry(tools, user_id="u").get("ask_user")
    check(
        wrapped_ask is not ask
        and getattr(wrapped_ask, "_gateway_inner_tool", None) is ask,
        "Stage registry path exposes B1 GatewayTool wrapping physical ask_user",
    )

    storage = build_storage("memory")
    cp_mgr = CheckpointManager(storage)
    session = Session(user_id="u", conversation_id="ask-pause")
    ask_args = {
        "title": "请选择这次片子的方向",
        "options": [
            {"key": "calm", "label": "克制版"},
            {"key": "bold", "label": "强对比版"},
        ],
    }
    llm = ScriptedLLM([
        ("tool", "ask_user", ask_args),
        ("answer", "THIS ANSWER MUST NOT RUN"),
    ])
    once = AgentOnceRun(
        llm,
        tools,
        context_builder=ContextBuilder("BASE"),
        hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=6),
        checkpoint=cp_mgr,
    )
    paused = await once.run(
        session,
        "做一条测试片",
        registry=stage.tool_registry(tools, user_id="u"),
        extra_sections=[stage.instruction()],
        stage_runtime=stage,
        inquiry_read_only=False,
    )
    cp = await cp_mgr.awaiting_approval_for_session(session.session_id)
    check("已暂停" in paused, f"wrapped ask_user returns pause answer: {paused}")
    check(cp is not None and cp.status == STATUS_AWAITING_APPROVAL,
          f"wrapped ask_user checkpoint is awaiting_approval: {getattr(cp, 'status', None)}")
    check(
        cp is not None
        and (cp.approval or {}).get("ask", {}).get("title") == ask_args["title"],
        "checkpoint captures the actual ask_user question",
    )
    check(
        cp is not None
        and any(row.get("name") == "ask_user"
                for row in (cp.approval or {}).get("pending_calls", [])),
        "checkpoint pending_calls identifies ask_user",
    )
    check(
        cp is not None
        and "ask_user" in RunState.restore(cp).calls_executed,
        "checkpoint calls_executed records the physical ask_user call",
    )
    check(ask.calls == 1 and ask.last_question is None,
          "wrapped ask_user executes once and consumes last_question")
    check(len(llm.calls) == 1,
          f"ask_user pause does not run another Stage instruction/LLM round: {len(llm.calls)}")
    check(
        cp is not None
        and "当前 Route Skill Workflow 尚未完成" not in "\n".join(
            str(row.get("content") or "") for row in cp.messages),
        "ask_user pause adds no incomplete-Stage nudge",
    )

    resume_llm = ScriptedLLM([
        ("tool", "plan_short_film", {}),
        ("answer", "已经按选择继续并完成。"),
    ], id_prefix="resume_ask_")
    resumed = AgentOnceRun(
        resume_llm,
        tools,
        context_builder=ContextBuilder("BASE"),
        hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=6),
        checkpoint=cp_mgr,
    )
    out = await resumed.approve(
        cp,
        session,
        decision="calm",
        registry=stage.tool_registry(tools, user_id="u"),
        stage_runtime=stage,
    )
    check(ask.calls == 1, "resume does not re-execute or re-ask the consumed question")
    check(plan.calls == 1 and make.calls == 0,
          f"resume proceeds to normal plan tool without write video: plan={plan.calls}, make={make.calls}")
    check("完成" in out, f"resume closes after ask answer: {out}")
    check(cp.status == STATUS_COMPLETED,
          f"checkpoint completes after resume: {cp.status}")


async def _ask_user_exclusive_batch_check() -> None:
    tools, caps, ask, plan, make = _registry_and_caps()
    workflow = _workflow()
    stage = StageRuntime(
        route_id="video_create_planned",
        workflow=workflow,
        capabilities=caps,
        sections={"plan": "ask before planning"},
    )
    storage = build_storage("memory")
    cp_mgr = CheckpointManager(storage)
    session = Session(user_id="u", conversation_id="ask-exclusive")
    ask_args = {
        "title": "先确认方向",
        "options": [{"key": "calm", "label": "克制版"}],
    }
    llm = ScriptedLLM([LLMResponse(
        content=None,
        tool_calls=[
            ToolCall("ask-first", "ask_user", ask_args),
            ToolCall("plan-blocked", "plan_short_film", {}),
        ],
    )])
    once = AgentOnceRun(
        llm,
        tools,
        context_builder=ContextBuilder("BASE"),
        hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=4),
        checkpoint=cp_mgr,
    )
    paused = await once.run(
        session,
        "我想让你帮我做一个10s的视频，速度要快，你有什么推荐的吗",
        registry=stage.tool_registry(tools, user_id="u"),
        stage_runtime=stage,
        inquiry_read_only=False,
    )
    cp = await cp_mgr.awaiting_approval_for_session(session.session_id)
    state = RunState.restore(cp)
    pending_names = [
        str(row.get("name") or "")
        for row in (cp.approval or {}).get("pending_calls", [])
    ]
    check("已暂停" in paused, f"exclusive ask round pauses: {paused}")
    check(ask.calls == 1 and plan.calls == 0 and make.calls == 0,
          f"ask_user executes alone; siblings blocked: ask={ask.calls}, plan={plan.calls}")
    check(pending_names == ["ask_user"],
          f"checkpoint pending_calls contains only ask_user: {pending_names}")
    check(state.calls_attempted == ["ask_user", "plan_short_film"],
          f"checkpoint retains attempted sibling but not executed: {state.calls_attempted}")
    check(state.calls_executed == ["ask_user"],
          f"checkpoint executed list contains only ask_user: {state.calls_executed}")
    check(len(llm.calls) == 1,
          "exclusive ask round does not run a second LLM round")

    resume_llm = ScriptedLLM([
        ("tool", "plan_short_film", {}),
        ("answer", "按克制方向完成。"),
    ], id_prefix="exclusive_resume_")
    resumed = AgentOnceRun(
        resume_llm,
        tools,
        context_builder=ContextBuilder("BASE"),
        hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=4),
        checkpoint=cp_mgr,
    )
    out = await resumed.approve(
        cp,
        session,
        decision="calm",
        registry=stage.tool_registry(tools, user_id="u"),
        stage_runtime=stage,
    )
    check(plan.calls == 1 and make.calls == 0,
          f"resume only continues from the answer: plan={plan.calls}, make={make.calls}")
    check("完成" in out and cp.status == STATUS_COMPLETED,
          f"exclusive ask run completes after resume: {out}/{cp.status}")


async def _malformed_ask_blocks_siblings_check() -> None:
    tools, caps, ask, plan, make = _registry_and_caps()
    storage = build_storage("memory")
    cp_mgr = CheckpointManager(storage)
    session = Session(user_id="u", conversation_id="ask-malformed")
    llm = ScriptedLLM([
        LLMResponse(
            content=None,
            tool_calls=[
                ToolCall("bad-ask", "ask_user", {"title": "缺 options"}),
                ToolCall("plan-blocked-2", "plan_short_film", {}),
            ],
        ),
        ("answer", "已返回结构化错误。"),
    ])
    once = AgentOnceRun(
        llm,
        tools,
        context_builder=ContextBuilder("BASE"),
        hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=4),
        checkpoint=cp_mgr,
    )
    out = await once.run(
        session,
        "先问但参数坏了",
        registry=tools,
        inquiry_read_only=False,
    )
    check(plan.calls == 0 and make.calls == 0,
          f"malformed ask blocks all siblings: plan={plan.calls}, make={make.calls}")
    check("结构化错误" in out, f"malformed ask returns next model answer: {out}")
    check(await cp_mgr.awaiting_approval_for_session(session.session_id) is None,
          "malformed ask does not create an awaiting_approval question")


async def main() -> int:
    print("=== D087 capability question is read-only ===")
    await _capability_question_agent_check()
    print("\n=== read-only ask_user pauses on demand and accepts numeric replies ===")
    await _readonly_ask_on_demand_and_numeric_choice_check()
    print("\n=== D088 wrapped ask_user pauses exactly once ===")
    await _wrapped_ask_user_pause_check()
    print("\n=== D091 ask_user is exclusive in a batch ===")
    await _ask_user_exclusive_batch_check()
    await _malformed_ask_blocks_siblings_check()
    print(f"\n{_checks - _fails}/{_checks} passed")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
