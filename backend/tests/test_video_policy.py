"""Deterministic short-video policy tests."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.tool import Tool, ToolError, ToolRegistry  # noqa: E402
from agent_framework.ask_user import AskUserTool  # noqa: E402
from agent_framework.tools.short_video import PlanShortFilmTool  # noqa: E402
from agent_framework.tools.web import SearchResult, SearchTool  # noqa: E402
from agent_framework.agent import Agent, AgentConfig, AgentOnceRun  # noqa: E402
from agent_framework.context import ContextBuilder  # noqa: E402
from agent_framework.identity import use_identity  # noqa: E402
from agent_framework.llm import LLMResponse  # noqa: E402
from agent_framework.messages import ToolCall  # noqa: E402
from agent_framework.session import Session  # noqa: E402
from agent_framework.video_policy import (  # noqa: E402
    VideoPolicy,
    current_video_policy,
    derive_video_policy,
    policy_from_scope,
    use_video_policy,
)

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    if ok:
        print(f"  ok   {label}")
    else:
        _fails += 1
        print(f"  XX   {label}")


def case_derive() -> None:
    text = """
    【全自动：不用给我看分镜，直接出片】
    做一条 165 秒的横屏片子。
    配乐我自己后期加。
    硬事实：Libet 1983，type II 准备电位约 350 ms，最少约 150 ms。
    Nijhawan 1994 Nature；Schurger 2012 和 Schultze-Kraft 2016 提出批评。
    """
    policy = derive_video_policy(text)
    check(policy.is_video, "识别为短视频任务")
    check(policy.direct_output and policy.hide_storyboard,
          "全自动/不看分镜转成硬策略")
    check(policy.suppress_questions,
          "明确执行模式关闭额外提问")
    check(policy.research_policy == "none" and not policy.research_allowed,
          "用户已给事实和出处时禁止联网检索")
    check(policy.bgm_policy == "none", "后期自己加音乐时禁止工具解析配乐")
    planned_no_search = derive_video_policy(
        "做一条 60 秒横屏片子，先给我看分镜，不要联网")
    check(planned_no_search.research_policy == "none",
          "★ 计划模式明确禁止联网时也必须关闭研究")
    check(policy.duration_sec == 165.0 and policy.aspect == "landscape",
          "时长与横屏由代码解析")
    scope = {"video_policy": policy.to_scope()}
    check(policy_from_scope(scope) == policy, "策略可随 checkpoint 往返")
    editing = derive_video_policy(
        "做一条 60 秒视频，用我上传的素材剪辑并保留口播。",
        attachments=("mat-1",),
    )
    check(not editing.is_video, "已有素材剪辑不会被误判为零素材短视频")
    voice = derive_video_policy(
        "给这条现有视频按画面字幕配音，保持画面不要改。")
    check(voice.is_video and voice.existing_voice,
          "已有影片配音进入专用策略，不按新建视频处理")
    selected = derive_video_policy("我选了配音")
    check(selected.is_video and selected.existing_voice,
          "用户确认“我选了配音”也进入专用策略")
    reference = derive_video_policy(
        "参考这个视频的节奏和字幕，做一条 60 秒视频。",
        attachments=("mat-ref",),
    )
    check(not reference.is_video and reference.reference_material,
          "上传参考视频后不会误入零素材出片，保留素材理解/剪辑工具面")
    for text in (
        "按这个执行，不要再问我",
        "直接执行，不用确认",
        "开始制作，你自己决定",
    ):
        check(derive_video_policy(text).suppress_questions,
              f"明确执行表达关闭提问：{text}")
    no_confirm_policy = derive_video_policy(
        "做一条 60 秒视频，先给我看分镜")
    check(
        not no_confirm_policy.direct_output
        and not no_confirm_policy.hide_storyboard
        and no_confirm_policy.wants_storyboard
        and no_confirm_policy.suppress_questions
        and no_confirm_policy.skip_confirmations,
        "明确看分镜时仍不弹确认，只展示分镜后自动继续",
    )
    plain_create = derive_video_policy(
        "你知道邵艾伦的薄肌理论吗，帮我生成一条vibe知识大赏视频")
    check(
        plain_create.is_video
        and plain_create.direct_output
        and plain_create.hide_storyboard
        and plain_create.suppress_questions
        and plain_create.skip_confirmations,
        "没有写时长的明确创作请求也默认直接出片且不弹确认",
    )
    choice_music = derive_video_policy(
        "做一条60秒视频，但让我选配乐")
    check(
        choice_music.allow_choice_questions
        and not choice_music.suppress_questions
        and choice_music.skip_confirmations,
        "只有明确要求选择音乐/字体等时才保留提问工具",
    )


async def case_hard_guards() -> None:
    policy = derive_video_policy(
        "全自动直接出片，不要给我看分镜；165秒横屏；"
        "数字和出处按 Libet 1983、350 ms 原文使用。"
    )
    called = 0

    def provider(_query: str, _n: int):
        nonlocal called
        called += 1
        return []

    search = SearchTool(provider=provider)
    plan = PlanShortFilmTool()
    with use_video_policy(policy):
        try:
            await search.execute("Libet 350 ms")
            check(False, "禁止检索时 web_search 应拒绝")
        except ToolError as exc:
            check(exc.counts_as_failure is False and "禁止联网检索" in str(exc),
                  "web_search 被代码层硬拦截")
        try:
            await plan.execute("测试")
            check(False, "跳过展示分镜时 plan_short_film 应拒绝")
        except ToolError as exc:
            check(exc.counts_as_failure is False and "跳过展示分镜" in str(exc),
                  "plan_short_film 被代码层硬拦截")
    check(called == 0, "硬拦截发生在任何网络请求之前")


async def case_search_budget() -> None:
    seen: list[int] = []

    def provider(_query: str, n: int):
        seen.append(n)
        return [
            SearchResult(title=f"R{i}", url=f"https://example.com/{i}",
                         snippet="中" * 10_000, backend="test")
            for i in range(5)
        ]

    policy = derive_video_policy(
        "做一条 60 秒横屏短片，可以查视觉参考，但不要给我看分镜。")
    search = SearchTool(provider=provider)
    with use_video_policy(policy), use_identity("u-budget", "c-budget"):
        text = await search.execute("视觉参考", max_results=5)
        text2 = await search.execute("再补充视觉参考", max_results=5)
        text3 = await search.execute("第三次视觉参考", max_results=5)
        try:
            await search.execute("第四次视觉参考", max_results=5)
            capped = False
        except ToolError as exc:
            capped = exc.counts_as_failure is False and (
                "24 KB" in str(exc) or "3 次硬上限" in str(exc))
    check(seen and set(seen) == {3}, f"视频任务每次最多请求 3 条结果（{seen}）")
    check(text.count("- R") == 3, "返回内容只保留 3 条结果")
    check(len(text.encode("utf-8")) <= 20_000, "视频检索结果总预算不超过 20 KB")
    check("..." in text, "超长摘要被截断而不是整段塞入上下文")
    check(len((text + text2 + text3).encode("utf-8")) <= 24_000,
          "同一视频 run 的检索上下文累计不超过 24 KB")
    check(capped, "累计预算用完后后续检索被硬拒绝")


async def case_agent_wiring() -> None:
    class FakeSessions:
        async def get_or_create(self, user_id: str, conversation_id: str):
            return Session(user_id=user_id, conversation_id=conversation_id)

    class NamedTool(Tool):
        def __init__(self, tool_name: str) -> None:
            self._name = tool_name

        @property
        def name(self):
            return self._name

        @property
        def description(self):
            return self._name

        @property
        def parameters(self):
            return {"type": "object", "properties": {}}

        async def execute(self, **_kwargs):
            return "ok"

    base = ToolRegistry()
    base.register(SearchTool(provider=lambda _q, _n: []))
    base.register(PlanShortFilmTool())
    for name in ("make_short_video", "reshoot_shot", "render_short_film",
                 "set_film_bgm", "voice_short_film", "read_short_film", "list_short_films",
                 "export_film_project", "write_short_shots", "load_skill",
                 "ask_user", "render_video", "send_message"):
        base.register(NamedTool(name))

    class FakeRunner:
        checkpoint = None

        def __init__(self) -> None:
            self.straight = False
            self.policy = None
            self.registry = base
            self.tool_names = []

        async def run(self, _session, _message, **kwargs):
            self.straight = bool(kwargs.get("go_straight"))
            self.policy = current_video_policy()
            self.tool_names = kwargs["registry"].tool_names
            return "ok"

    agent = Agent.__new__(Agent)
    agent.session_manager = FakeSessions()
    agent.runner = FakeRunner()
    agent._locks = {}
    result = await agent.handle(
        "u-policy", "c-policy",
        "【全自动：不用给我看分镜，直接出片】"
        "做一条 165 秒横屏片子，配乐我自己后期加；"
        "数字按 Libet 1983 的 350 ms 使用。",
    )
    check(result == "ok", "Agent.handle 正常进入执行")
    check(agent.runner.straight, "直接出片短语自动设置 go_straight")
    check(agent.runner.policy is not None
          and agent.runner.policy.research_policy == "none"
          and agent.runner.policy.bgm_policy == "none",
          "策略在执行协程上下文中可见")
    check("make_short_video" in agent.runner.tool_names
          and "voice_short_film" in agent.runner.tool_names
          and "read_short_film" in agent.runner.tool_names
          and "ask_user" not in agent.runner.tool_names
          and "web_search" not in agent.runner.tool_names
          and "plan_short_film" not in agent.runner.tool_names
          and "render_video" not in agent.runner.tool_names,
          "视频 run 使用精简工具集并排除搜索/分镜/无关剪辑工具")
    await agent.handle(
        "u-policy", "c-policy",
        "做一条 60 秒横屏短片，可以查视觉参考，也先给我看分镜。",
    )
    check("web_search" in agent.runner.tool_names
          and "plan_short_film" in agent.runner.tool_names
          and "ask_user" not in agent.runner.tool_names,
          "明确看分镜时恢复联网与分镜工具，但不暴露确认提问："
          f"{agent.runner.tool_names}")
    await agent.handle(
        "u-policy", "c-policy",
        "做一条 60 秒视频，但让我选配乐",
    )
    check("ask_user" in agent.runner.tool_names
          and "make_short_video" in agent.runner.tool_names
          and "plan_short_film" not in agent.runner.tool_names,
          "明确要求选配乐时才恢复 ask_user，仍不恢复分镜确认")
    await agent.handle(
        "u-policy", "c-policy",
        "给这条现有视频按画面字幕配音，保持画面不要改。",
    )
    check({"list_short_films", "read_short_film", "voice_short_film"}
          <= set(agent.runner.tool_names)
          and "set_film_bgm" not in agent.runner.tool_names,
          "已有影片纯配音只开放列片、读字幕与配音，不误开 BGM 工具")
    check("write_short_shots" not in agent.runner.tool_names
          and "make_short_video" not in agent.runner.tool_names
          and "plan_short_film" not in agent.runner.tool_names,
          "已有影片配音时，重建分镜/新建整片工具从工具面消失")

    class AskTextLLM:
        def __init__(self):
            self.calls = 0

        async def complete(self, messages, tools=None):
            self.calls += 1
            return LLMResponse(content="请你选择一个方向")

    llm = AskTextLLM()
    direct_run = AgentOnceRun(
        llm,
        ToolRegistry(),
        context_builder=ContextBuilder("BASE"),
        config=AgentConfig(max_iterations=4),
    )
    with use_video_policy(VideoPolicy(
            is_video=True, direct_output=True, suppress_questions=True)):
        await direct_run.run(
            Session(user_id="u-policy", conversation_id="c-direct"),
            "直接执行，不要问我",
        )
    check(llm.calls == 1,
          "直接执行模式下不会把正文提问二次纠偏成 ask_user")

    class ChoiceNudgeLLM:
        def __init__(self):
            self.calls = 0

        async def complete(self, messages, tools=None):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(tool_calls=[
                    ToolCall("choice-plan", "plan_short_film", {}),
                ])
            return LLMResponse(tool_calls=[
                ToolCall("choice-ask", "ask_user", {
                    "title": "选择字体和方向",
                    "options": [
                        {"key": "serif", "label": "衬线字体 / 知识解说"},
                        {"key": "sans", "label": "无衬线字体 / 产品介绍"},
                    ],
                }),
            ])

    class CountingPlan(NamedTool):
        def __init__(self):
            super().__init__("plan_short_film")
            self.calls = 0

        async def execute(self, **kwargs):
            self.calls += 1
            return await super().execute(**kwargs)

    choice_registry = ToolRegistry()
    choice_plan = CountingPlan()
    choice_registry.register(choice_plan)
    choice_registry.register(AskUserTool())
    choice_llm = ChoiceNudgeLLM()
    choice_run = AgentOnceRun(
        choice_llm,
        choice_registry,
        context_builder=ContextBuilder("BASE"),
        config=AgentConfig(max_iterations=4),
    )
    with use_video_policy(VideoPolicy(
            is_video=True,
            allow_choice_questions=True,
            suppress_questions=False,
            skip_confirmations=True)):
        choice_answer = await choice_run.run(
            Session(user_id="u-policy", conversation_id="c-choice"),
            "做一条30秒视频，让我选字体和方向",
        )
    check(
        choice_llm.calls == 2
        and choice_plan.calls == 0
        and "选择字体和方向" in choice_answer,
        "显式选择请求第一轮未调 ask_user 时，其他工具被拦截并强制提问",
    )


def case_skill_contract() -> None:
    skill = (
        Path(__file__).resolve().parents[1]
        / "examples" / "skills" / "short_video" / "SKILL.md"
    ).read_text(encoding="utf-8")
    check("全 run 最多 3 次" in skill and "最多 8 次" not in skill,
          "技能搜索预算与代码层 3 次硬上限一致")
    check("用户已经给出事实、数字、论文或出处时" in skill
          and "不做核对搜索，也不做视觉参考搜索" in skill,
          "技能明确禁止对用户已给事实重复搜索")
    check("不调用 `plan_short_film`" in skill
          and "直接出片时，展示分镜就是偏离" in skill,
          "技能把直接出片与跳过分镜写成硬流程")
    check("配乐后期自己加" in skill and "`bgm` 留空" in skill,
          "技能明确禁止处理用户后期自配的音乐")
    check("16 个信息点" in skill and "不等于" in skill and "16 镜" in skill,
          "技能禁止机械按信息点拆镜")
    check("3~240 秒" in skill and "8~300" not in skill,
          "技能时长范围与工具上限一致")
    check("期间没有中间反馈" not in skill and "前端会显示" in skill,
          "技能不再宣称长任务没有进度反馈")
    check("不要把几百字符的 presigned 地址贴进正文" in skill,
          "交付话术与播放卡片契约一致")
    check("voice_short_film(film_id" in skill
          and "不要调用 `write_short_shots`" in skill,
          "已有影片配音明确路由到 voice_short_film，禁止重建分镜")
    check("set_film_bgm(film_id" in skill
          and "只要音乐" in skill,
          "★ 纯 BGM 明确路由到 set_film_bgm")


async def main() -> int:
    case_derive()
    await case_hard_guards()
    await case_search_budget()
    await case_agent_wiring()
    case_skill_contract()
    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
