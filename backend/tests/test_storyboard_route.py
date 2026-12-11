# -*- coding: utf-8 -*-
"""完整分镜路由、deferred 与无进展熔断回归。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.agent import (  # noqa: E402
    Agent, AgentConfig, AgentHookContext, AgentOnceRun, RunState, _UI_CARD_CLAIM,
    _stop_reason,
)
from agent_framework.ask_user import AskUserTool  # noqa: E402
from agent_framework.context import ContextBuilder  # noqa: E402
from agent_framework.intent_router import (  # noqa: E402
    derive_intent, storyboard_plan_from_text,
)
from agent_framework.inquiry_policy import (  # noqa: E402
    derive_inquiry_policy, use_inquiry_policy,
)
from agent_framework.llm import LLMResponse  # noqa: E402
from agent_framework.messages import (  # noqa: E402
    ToolCall, assistant, system, tool_result, user,
)
from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, RouteRegistry, WorkflowRegistry,
)
from agent_framework.session import Session  # noqa: E402
from agent_framework.tool import Tool, ToolRegistry  # noqa: E402
from agent_framework.video_policy import VideoPolicy, use_video_policy  # noqa: E402


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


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
        return "{}"


STORYBOARD = """搏击理论的知识大赏
分镜顺序：慢动作拳击沙袋、汗珠飞溅（0-3秒）；拳手剪影在绳圈内转身，金属质感标题浮现（3-6秒）；两名拳手对峙，发光距离线随之伸缩变化（6-10秒）；抓住空隙反击，金色高亮标记时机窗口（10-14秒）；侧身滑步改变角度，拳头擦着镜头挥空（14-18秒）；低扫腿击溃重心，对手失衡倒地（18-22秒）；快慢交替的连击与假动作蒙太奇（22-26秒）；极速闪回后定格双拳相碰，字幕浮现平静收尾（26-30秒）。"""


async def main() -> int:
    plan = storyboard_plan_from_text(STORYBOARD)
    check(plan is not None and len(plan["shots"]) == 8,
          "完整 8 镜时间轴解析为结构化分镜")
    check(plan is not None and plan["total_sec"] == 30.0,
          "分镜总时长保持 30 秒")
    check(plan is not None and plan["shots"][0]["start_sec"] == 0
          and plan["shots"][-1]["end_sec"] == 30,
          "分镜时间轴从 0 连续覆盖到 30 秒")

    intent = derive_intent(STORYBOARD)
    check(intent.route == "video_create_from_storyboard" and not intent.read_only,
          "完整新分镜不再误判为 video_edit")
    check(derive_intent("改第 2 镜，把太阳缩小").route == "video_edit",
          "明确指定镜号的修改仍进入 video_edit")
    check(derive_intent("把字幕整体改一下").read_only,
          "没有镜号的改镜请求只读澄清，不进入 edit_shot")
    check(bool(_UI_CARD_CLAIM.search("确认卡已经弹出来了，你点一下就行")),
          "只读轮假称确认卡已弹出会被确定性校验识别")
    check(bool(_UI_CARD_CLAIM.search("计划卡已创建，请在右侧查看")),
          "只读轮假称计划卡已创建会被确定性校验识别")
    read_only_explainer = (
        "我能帮你做短视频。渲染前系统会弹一张计划确认卡给你过目，"
        "那是唯一的确认点。想做什么直接说选题。"
    )
    check(not _UI_CARD_CLAIM.search(read_only_explainer),
          "介绍未来会弹计划确认卡不会被误判成已经创建")
    check(not _UI_CARD_CLAIM.search("我会在渲染前生成计划确认卡供你确认"),
          "说明将来的确认流程不会被假卡校验误伤")
    check(not _UI_CARD_CLAIM.search("请明确说明是否现在开始制作"),
          "普通确认提问不会被假卡校验误伤")

    class ReadOnlyExplainerLLM:
        async def complete(self, _messages, tools=None) -> LLMResponse:
            return LLMResponse(content=read_only_explainer)

    explainer = AgentOnceRun(
        ReadOnlyExplainerLLM(),
        ToolRegistry(),
        context_builder=ContextBuilder("BASE"),
        config=AgentConfig(max_iterations=2),
    )
    with use_inquiry_policy(derive_inquiry_policy("你会做什么")):
        explained = await explainer.run(
            Session(user_id="u", conversation_id="c-read-only-explainer"),
            "你会做什么",
            inquiry_read_only=True,
        )
    check(explained == read_only_explainer,
          "只读能力介绍必须原样返回，不能被固定提示替换")

    backend = Path(__file__).resolve().parents[1]
    registry = ToolRegistry()
    inventory = json.loads(
        (backend / "config" / "tool_inventory.json").read_text(encoding="utf-8"))
    for row in inventory["tools"]:
        registry.register(NamedTool(
            str(row["canonical_name"]), read_only=bool(row.get("read_only"))))
    caps = CapabilityRegistry.load(
        registry, backend / "config" / "capabilities.json")
    workflows = WorkflowRegistry.load_dir(
        backend / "examples" / "skills", caps)
    routes = RouteRegistry.load(backend / "config" / "routes.json", workflows)
    agent = Agent.__new__(Agent)
    agent.registry = registry
    agent.capabilities = caps
    agent.workflows = workflows
    agent.routes = routes
    session = Session(user_id="u", conversation_id="c")
    runtime = await agent._stage_runtime_for_intent(
        intent, session, message=STORYBOARD)
    check(runtime is not None
          and runtime.route_id == "video_create_from_storyboard",
          "Agent 为新分镜创建专用 Route")
    check(runtime is not None
          and runtime.stage_outputs["structured_storyboard"]["shots"],
          "Stage 收到结构化分镜")
    instruction = runtime.instruction() if runtime is not None else ""
    check("用户分镜 JSON：" in instruction
          and "不得重新规划" in instruction,
          "Stage 指令要求原样使用用户分镜")
    tools = runtime.tool_registry(registry, user_id="u").tool_names \
        if runtime is not None else []
    check("make_short_video" in tools and "plan_short_film" not in tools,
          "专用 Route 直接出片，不暴露重新分镜工具")
    structured = runtime.stage_outputs["structured_storyboard"] \
        if runtime is not None else {}
    check(runtime is not None and runtime.validate_tool_call(
        "make_short_video",
        {"prompt": STORYBOARD, "seconds": 30, "scenes": structured}) == "",
        "专用 Route 接受原样传入的 8 镜/30 秒分镜")
    check(runtime is not None and "scenes" in runtime.validate_tool_call(
        "make_short_video", {"prompt": STORYBOARD, "seconds": 30}),
        "专用 Route 不允许省略用户分镜后自由生成")
    altered = json.loads(json.dumps(structured, ensure_ascii=False))
    altered["shots"][0]["text"] = "模型私自改写的镜头"
    check(runtime is not None and "不一致" in runtime.validate_tool_call(
        "make_short_video",
        {"prompt": STORYBOARD, "seconds": 30, "scenes": altered}),
        "模型篡改任一分镜文本会被硬拒绝")
    check(runtime is not None and runtime.validate_tool_call(
        "make_short_video",
        {"prompt": STORYBOARD, "seconds": 24, "scenes": structured}) == "",
        "Stage 不再信任模型传入的 seconds，时长由工具按分镜总和覆盖")

    remix_intent = derive_intent(
        "就用原视频的音乐", attachments=["mat-33e761"])
    remix_runtime = await agent._stage_runtime_for_intent(
        remix_intent, session, message="就用原视频的音乐")
    remix_tools = remix_runtime.tool_registry(
        registry, user_id="u").tool_names if remix_runtime is not None else []
    check(remix_runtime is not None
          and remix_runtime.route_id == "multi_skill"
          and remix_runtime.current_skill == "highlight_extraction_skill",
          "上传视频追问创建的运行时从素材提取 Skill 开始")
    check(set(remix_tools) == {"load_media", "ask_user"},
          f"素材剪辑首 Stage 只暴露 load_media/ask_user：{remix_tools}")
    with use_video_policy(VideoPolicy(
            is_video=True, direct_output=True, suppress_questions=True)):
        direct_remix_tools = remix_runtime.tool_registry(
            registry, user_id="u").tool_names if remix_runtime is not None else []
        direct_remix_instruction = remix_runtime.instruction() \
            if remix_runtime is not None else ""
    check(direct_remix_tools == ["load_media"],
          f"明确执行模式从 Stage 工具面物理移除 ask_user：{direct_remix_tools}")
    check("不提供 ask_user" in direct_remix_instruction,
          "明确执行模式的 Stage 指令禁止额外选择题")

    state = RunState()
    repeated = [
        assistant("没有可执行动作"),
        system("继续当前 Stage"),
        assistant("没有可执行动作"),
    ]
    fake_runtime = SimpleNamespace(all_done=False)
    check(_stop_reason(
        state, repeated, stage_runtime=fake_runtime) == "stalled",
        "连续相同无工具回答触发无进展熔断")
    state.stall_floor = 0
    no_tools = [
        assistant("第一轮说明"),
        system("继续"),
        assistant("第二轮说明"),
    ]
    check(_stop_reason(
        state, no_tools, stage_runtime=fake_runtime) == "stalled",
        "连续两轮无工具且 Stage 未推进触发熔断")

    call_id = "call-wait"
    cp = SimpleNamespace(
        run_id="run-wait",
        approval={
            "pending_calls": [{
                "id": call_id, "name": "ask_user",
                "arguments": {"title": "现在继续吗"},
            }],
            "fallback_options": [],
            "ask": {"title": "现在继续吗", "options": [{"key": "wait"}]},
        },
    )
    ctx = AgentHookContext(
        session=session,
        messages=[
            assistant(None, [ToolCall(
                id=call_id, name="ask_user", arguments={})]),
            tool_result(call_id, "ask_user", '{"ok": true}'),
        ],
        state=state,
    )
    runner = AgentOnceRun.__new__(AgentOnceRun)
    asked = await runner._settle_pending(
        ctx, cp, ToolRegistry(), "wait", note="等工具恢复", state=state)
    check(asked and ctx.extras.get("deferred_answer"),
          "wait 决策进入 deferred，不再恢复模型循环")
    check(cp.approval == {},
          "wait 决策清理审批，避免选项卡重复")

    upload_call_id = "call-upload"
    upload_cp = SimpleNamespace(
        run_id="run-upload",
        approval={
            "pending_calls": [{
                "id": upload_call_id, "name": "ask_user",
                "arguments": {"title": "选择音频来源"},
            }],
            "fallback_options": [],
            "ask": {
                "title": "选择音频来源",
                "options": [
                    {"key": "upload", "label": "我上传一段音频"},
                    {"key": "name", "label": "我直接说歌名"},
                ],
            },
        },
    )
    upload_ctx = AgentHookContext(
        session=session,
        messages=[
            assistant(None, [ToolCall(
                id=upload_call_id, name="ask_user", arguments={})]),
            tool_result(upload_call_id, "ask_user", '{"ok": true}'),
        ],
        state=RunState(),
    )
    upload_paused = await runner._settle_pending(
        upload_ctx, upload_cp, ToolRegistry(), "upload",
        note="我上传一段音频", state=upload_ctx.state)
    check(upload_paused and upload_ctx.extras.get("deferred_answer"),
          "选择上传附件后直接暂停，不再空转模型")
    check("需要先把文件作为新消息附件上传"
          in str(upload_ctx.extras.get("deferred_answer")),
          "上传选项的暂停文案明确要求新消息附件")

    class AskOnceLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(self, messages, tools=None) -> LLMResponse:
            self.calls += 1
            return LLMResponse(
                content="请选择处理方式",
                tool_calls=[ToolCall(
                    id="ask-no-checkpoint",
                    name="ask_user",
                    arguments={
                        "title": "选择处理方式",
                        "options": [
                            {"key": "a", "label": "方式 A"},
                            {"key": "b", "label": "方式 B"},
                        ],
                    },
                )],
            )

    ask_registry = ToolRegistry()
    ask_registry.register(AskUserTool())
    ask_llm = AskOnceLLM()
    without_checkpoint = AgentOnceRun(
        ask_llm,
        ask_registry,
        context_builder=ContextBuilder("BASE"),
        config=AgentConfig(max_iterations=4),
    )
    answer = await without_checkpoint.run(
        Session(user_id="u", conversation_id="ask-no-checkpoint"),
        "请给我选项",
    )
    check(ask_llm.calls == 1,
          "ask_user 没有 checkpoint 时不再进入下一轮模型调用")
    check(
        "选择处理方式" in answer
        and "方式 A" in answer
        and "方式 B" in answer,
        "ask_user 无法落盘时返回可读文字问题，不伪称弹窗已出现",
    )

    losing_registry = ToolRegistry()
    losing_registry.register(NamedTool("ask_user"))
    losing_llm = AskOnceLLM()
    losing_tool = AgentOnceRun(
        losing_llm,
        losing_registry,
        context_builder=ContextBuilder("BASE"),
        config=AgentConfig(max_iterations=4),
    )
    losing_answer = await losing_tool.run(
        Session(user_id="u", conversation_id="ask-lost-question"),
        "请给我选项",
    )
    check(losing_llm.calls == 1,
          "ask_user 回执成功但问题丢失时立即失败，不再循环")
    check("没有捕获到问题内容" in losing_answer,
          "问题捕获失败会给出明确错误而不是假称已经弹卡")

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
