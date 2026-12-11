# -*- coding: utf-8 -*-
"""Jev Choice 意图闸门：全量语义判断，无关键词分流。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_framework.judge as judge_mod  # noqa: E402
from agent_framework.agent import Agent  # noqa: E402
from agent_framework.intent_guard import (  # noqa: E402
    _LABELS,
    IntentGuardVerdict,
    JevIntentGuard,
)
from agent_framework.intent_router import IntentDecision, derive_intent  # noqa: E402
from agent_framework.messages import user  # noqa: E402
from agent_framework.session import Session  # noqa: E402
from agent_framework.tool import Tool, ToolRegistry  # noqa: E402


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


class FixedSessions:
    def __init__(self, session: Session) -> None:
        self.session = session

    async def get_or_create(self, _user_id: str, _conversation_id: str) -> Session:
        return self.session


class Runner:
    checkpoint = None

    def __init__(self) -> None:
        self.registry = ToolRegistry()
        for name, read_only in (
            ("make_short_video", False),
            ("plan_short_film", False),
            ("read_short_film", True),
            ("list_short_films", True),
        ):
            self.registry.register(NamedTool(name, read_only=read_only))
        self.kwargs: dict = {}

    async def run(self, _session, _message, **kwargs):
        self.kwargs = kwargs
        return "ok"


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
        return "ok"


async def main() -> int:
    guard = JevIntentGuard()
    check(guard.jev_timeout >= 10.0,
          "production Jev timeout covers observed systemone latency")
    check(
        "你知道X吗，帮我生成Y" in _LABELS["execute"]
        and "前半句" in _LABELS["uncertain"],
        "Jev criteria treats question+explicit-action messages as execute",
    )
    question = "你会生成视频吗"
    skill_question = "做这个视频有了哪些skill"
    direct = "帮我生成一条60秒视频，主题是天空为什么是蓝色"
    q_intent = derive_intent(question)

    saved_choice = judge_mod.probe_choice
    calls: list[str] = []

    async def _choice(question_id, question_data, *, state, timeout=6.0, user_id=""):
        calls.append(state["current_user_message"])
        assert question_id == "intent"
        assert question_data["type"] == "choice"
        assert set(question_data["criteria"]) == {"inquiry", "execute", "uncertain"}
        return {
            "choice": "inquiry",
            "confidence": 0.96,
            "probabilities": {
                "inquiry": 0.96, "execute": 0.03, "uncertain": 0.01,
            },
        }

    judge_mod.probe_choice = _choice
    try:
        for text in (question, skill_question, direct):
            await guard.review(text, intent=derive_intent(text), user_id="u")
        check(calls == [question, skill_question, direct],
              "每条非空消息都调用 Jev，不再用关键词跳过")

        verdict = await guard.review(question, intent=q_intent, user_id="u")
        check(verdict.read_only and verdict.used_jev and verdict.choice == "inquiry",
              "Jev Choice=inquiry → 强制只读")

        async def _execute(question_id, question_data, *, state, timeout=6.0, user_id=""):
            return {
                "choice": "execute",
                "confidence": 0.94,
                "probabilities": {
                    "inquiry": 0.04, "execute": 0.94, "uncertain": 0.02,
                },
            }

        judge_mod.probe_choice = _execute
        allowed = await guard.review(direct, intent=derive_intent(direct), user_id="u")
        check(not allowed.read_only and allowed.choice == "execute",
              "Jev Choice=execute 且高置信 → 开放执行域")

        async def _dominant_execute(question_id, question_data, *, state, timeout=6.0, user_id=""):
            return {
                "choice": "execute",
                "confidence": 0.68,
                "probabilities": {
                    "inquiry": 0.06, "execute": 0.79, "uncertain": 0.15,
                },
            }

        judge_mod.probe_choice = _dominant_execute
        dominant = await guard.review(
            "我做一个邵艾伦的薄肌理论的大赏",
            intent=derive_intent("我做一个邵艾伦的薄肌理论的大赏"),
            user_id="u",
        )
        check(not dominant.read_only and dominant.choice == "execute",
              "Jev execute 概率显著压倒 inquiry 时，中等总置信度也开放执行域")

        async def _low_execute(question_id, question_data, *, state, timeout=6.0, user_id=""):
            return {
                "choice": "execute",
                "confidence": 0.62,
                "probabilities": {
                    "inquiry": 0.33, "execute": 0.62, "uncertain": 0.05,
                },
            }

        judge_mod.probe_choice = _low_execute
        low = await guard.review(direct, intent=derive_intent(direct), user_id="u")
        check(low.read_only, "Jev execute 但低置信度 → 安全只读")

        async def _uncertain(question_id, question_data, *, state, timeout=6.0, user_id=""):
            return {
                "choice": "uncertain",
                "confidence": 0.91,
                "probabilities": {
                    "inquiry": 0.41, "execute": 0.39, "uncertain": 0.20,
                },
            }

        judge_mod.probe_choice = _uncertain
        uncertain = await guard.review(question, intent=q_intent, user_id="u")
        check(uncertain.read_only and uncertain.choice == "uncertain",
              "Jev Choice=uncertain → 安全只读")

        async def _missing(question_id, question_data, *, state, timeout=6.0, user_id=""):
            return None

        judge_mod.probe_choice = _missing
        missing = await guard.review(question, intent=q_intent, user_id="u")
        check(missing.read_only and not missing.used_jev,
              "Jev 未配置或故障 → 全局语义闸门 fail-closed")

        class FallbackLLM:
            def __init__(self, choice: str, confidence: float = 0.94, raw: str = ""):
                self.choice = choice
                self.confidence = confidence
                self.raw = raw
                self.calls = 0

            async def complete(self, messages, tools=None):
                self.calls += 1
                assert tools == []
                if self.raw:
                    return SimpleNamespace(content=self.raw)
                return SimpleNamespace(content=json.dumps({
                    "choice": self.choice,
                    "confidence": self.confidence,
                    "probabilities": {
                        "inquiry": 0.04,
                        "execute": 0.94,
                        "uncertain": 0.02,
                    },
                    "reason": "兜底分类",
                }, ensure_ascii=False))

        fallback_execute_llm = FallbackLLM("execute")
        fallback_guard = JevIntentGuard(fallback_llm=fallback_execute_llm)
        judge_mod.probe_choice = _missing
        fallback_execute = await fallback_guard.review(
            "你知道邵艾伦的薄肌理论吗，帮我生成vibe知识大赏",
            intent=derive_intent("你知道邵艾伦的薄肌理论吗，帮我生成vibe知识大赏"),
            user_id="u",
        )
        check(
            not fallback_execute.read_only
            and fallback_execute.used_fallback
            and not fallback_execute.used_jev
            and fallback_execute_llm.calls == 1,
            "Jev 区域不可用时主模型无工具兜底可授权明确执行",
        )

        fallback_inquiry_llm = FallbackLLM("inquiry", 0.96)
        fallback_guard = JevIntentGuard(fallback_llm=fallback_inquiry_llm)
        fallback_inquiry = await fallback_guard.review(
            "你会生成视频吗", intent=derive_intent("你会生成视频吗"), user_id="u")
        check(
            fallback_inquiry.read_only
            and fallback_inquiry.used_fallback
            and fallback_inquiry_llm.calls == 1,
            "主模型兜底判为 inquiry 时仍保持只读",
        )

        malformed_llm = FallbackLLM("execute", raw="{bad json")
        fallback_guard = JevIntentGuard(fallback_llm=malformed_llm)
        malformed = await fallback_guard.review(
            "你知道X吗，帮我生成Y", intent=derive_intent("你知道X吗，帮我生成Y"),
            user_id="u")
        check(malformed.read_only and malformed_llm.calls == 1,
              "主模型兜底格式错误时 fail-closed")
    finally:
        judge_mod.probe_choice = saved_choice

    saved_cfg, saved_raw = judge_mod._cfg_for, judge_mod._post_systemone_raw

    async def _cfg(_uid):
        return {"base": "https://jev.test/v1", "model": "jev", "key": "test"}

    def _raw(_cfg, _state, questions, _timeout):
        assert questions["intent"]["type"] == "choice"
        return {
            "intent": {
                "type": "choice",
                "choice": "execute",
                "confidence": 0.93,
                "probabilities": {
                    "inquiry": 0.05, "execute": 0.93, "uncertain": 0.02,
                },
            }
        }

    judge_mod._cfg_for = _cfg
    judge_mod._post_systemone_raw = _raw
    try:
        parsed = await judge_mod.probe_choice(
            "intent",
            {"type": "choice", "criteria": {
                "inquiry": "询问", "execute": "执行", "uncertain": "不确定",
            }},
            state={"message": direct},
            user_id="u",
        )
        check(parsed and parsed["choice"] == "execute"
              and abs(parsed["confidence"] - 0.93) < 1e-9,
              "Choice 官方响应字段 choice/confidence/probabilities 正确解析")
    finally:
        judge_mod._cfg_for, judge_mod._post_systemone_raw = saved_cfg, saved_raw

    session = Session(user_id="u", conversation_id="c")
    session.messages = [user("你好")]
    runner = Runner()
    agent = Agent.__new__(Agent)
    agent.runner = runner
    agent.session_manager = FixedSessions(session)
    agent._locks = {}
    agent.intent_classifier = None

    async def _no_stage(*_args, **_kwargs):
        return None

    agent._stage_runtime_for_intent = _no_stage

    class InquiryGuard:
        async def review(self, _message, *, history=(), intent=None, user_id=""):
            return IntentGuardVerdict(
                True, True, "inquiry", 0.95, 0.04,
                "测试：Jev 判定为询问", 0.95)

    agent.intent_guard = InquiryGuard()
    await agent.handle("u", "c", question)
    check(runner.kwargs.get("stage_runtime") is None,
          "Agent 收到 inquiry 后不创建 StageRuntime")
    check(runner.kwargs.get("inquiry_read_only") is True,
          "Agent 把 inquiry 冻结为只读权限")
    check("plan_short_film" not in runner.kwargs["registry"].tool_names,
          "inquiry 工具面不包含 plan_short_film")
    check("make_short_video" not in runner.kwargs["registry"].tool_names,
          "inquiry 工具面不包含写视频工具")

    async def _unconfigured(*args, **kwargs):
        return None

    agent.intent_guard = JevIntentGuard()
    judge_mod.probe_choice = _unconfigured
    try:
        await agent.handle("u", "c", question)
    finally:
        judge_mod.probe_choice = saved_choice
    check(runner.kwargs.get("inquiry_read_only") is True,
          "生产默认守卫在 Jev 未配置时冻结为只读")

    class ExecuteGuard:
        async def review(self, _message, *, history=(), intent=None, user_id=""):
            return IntentGuardVerdict(
                False, True, "execute", 0.04, 0.94,
                "测试：Jev 允许执行域", 0.94)

    class RouteClassifier:
        def __init__(self):
            self.calls = 0

        async def classify(self, _message, *, history=(), fallback=None, catalog=()):
            self.calls += 1
            return IntentDecision(
                "video_create", "video_create", False,
                "测试：Jev 授权执行域后选择视频创建 Route", 0.91)

    agent.intent_guard = ExecuteGuard()
    agent.intent_classifier = RouteClassifier()
    await agent.handle("u", "c", "最近想弄一个雨夜里的东西")
    check(agent.intent_classifier.calls == 1,
          "Jev execute 授权后主 LLM 才负责具体 Route")
    check("make_short_video" in runner.kwargs["registry"].tool_names,
          "Jev execute + RouteClassifier 后可进入写工具域")

    class CatalogFailureThenRoute:
        def __init__(self):
            self.calls = 0

        async def classify(self, _message, *, history=(), fallback=None, catalog=()):
            self.calls += 1
            if self.calls == 1:
                return fallback
            return IntentDecision(
                "video_create", "video_create", False,
                "测试：无 Skill 目录时只选 Route", 0.93)

    agent.intent_guard = ExecuteGuard()
    agent.intent_classifier = CatalogFailureThenRoute()
    runner.kwargs = {}
    await agent.handle("u", "c", "帮我做一个邵艾伦的薄肌理论的大赏")
    check(agent.intent_classifier.calls == 2,
          "Skill 分类失败返回只读时自动重试一次仅 Route 分类")
    check("make_short_video" in runner.kwargs["registry"].tool_names,
          "Route 重试成功后执行请求重新进入写工具域")

    class AlwaysFallback:
        def __init__(self):
            self.calls = 0

        async def classify(self, _message, *, history=(), fallback=None, catalog=()):
            self.calls += 1
            return fallback

    agent.intent_guard = ExecuteGuard()
    agent.intent_classifier = AlwaysFallback()
    runner.kwargs = {}
    await agent.handle("u", "c", "帮我做一个邵艾伦的薄肌理论的大赏")
    check(agent.intent_classifier.calls == 2
          and "make_short_video" in runner.kwargs["registry"].tool_names,
          "Jev execute 且两次分类都失败时安全落到视频创建写域")

    fallback_agent_llm = FallbackLLM("execute")
    agent.intent_guard = JevIntentGuard(fallback_llm=fallback_agent_llm)
    agent.intent_classifier = RouteClassifier()
    judge_mod.probe_choice = _missing
    try:
        runner.kwargs = {}
        await agent.handle(
            "u", "c", "你知道邵艾伦的薄肌理论吗，帮我生成vibe知识大赏")
    finally:
        judge_mod.probe_choice = saved_choice
    check(
        fallback_agent_llm.calls == 1
        and "make_short_video" in runner.kwargs["registry"].tool_names,
        "Agent 级：明确创作请求在 Jev 不可用时仍进入执行域 "
        f"(fallback={fallback_agent_llm.calls}, "
        f"classifier={agent.intent_classifier.calls}, "
        f"tools={runner.kwargs.get('registry').tool_names if runner.kwargs.get('registry') else []})",
    )

    uncertain_raw = json.dumps({
        "choice": "uncertain",
        "confidence": 0.70,
        "probabilities": {
            "inquiry": 0.20, "execute": 0.50, "uncertain": 0.30,
        },
        "reason": "Jev 不可用，主模型兜底无法确定",
    }, ensure_ascii=False)
    agent.intent_guard = JevIntentGuard(
        fallback_llm=FallbackLLM("uncertain", 0.70, raw=uncertain_raw))
    agent.intent_classifier = RouteClassifier()
    judge_mod.probe_choice = _missing
    try:
        runner.kwargs = {}
        await agent.handle("u", "c", "我做一个邵艾伦的薄肌理论的大赏")
    finally:
        judge_mod.probe_choice = saved_choice
    check(
        "make_short_video" in runner.kwargs["registry"].tool_names,
        "Jev 兜底 uncertain 不能抹掉明确执行动作，Route 分类后进入写域",
    )

    class FollowupMaterials:
        async def resolve(self, _ids, *, user_id="", conv_id=None):
            return ([{
                "id": "mat-video", "kind": "video",
                "filename": "source.mp4", "has_audio": True, "conv_id": conv_id,
            }], [])

        async def list_visible(self, _user_id, conv_id=None, *, kinds=()):
            return [{
                "id": "mat-video", "kind": "video",
                "filename": "source.mp4", "has_audio": True,
                "conv_id": conv_id,
            }]

    class FollowupMessages:
        def __init__(self):
            self.rows = [{
                "role": "user",
                "content": "我马上给你一个视频，你按这个 vibe 剪素材",
                "attachments": ["mat-video"],
            }]

        async def history(self, _user_id, _conversation_id, limit=None):
            return list(self.rows)

    class FollowupConversations:
        async def prefs(self, _conversation_id):
            return {}

    followup_messages = FollowupMessages()
    agent.storage = SimpleNamespace(
        materials=FollowupMaterials(),
        messages=followup_messages,
        conversations=FollowupConversations(),
    )
    agent.intent_guard = None
    agent.intent_classifier = None
    session.messages = []
    runner.kwargs = {}
    await agent.handle("u", "c", "就用原视频的音乐")
    check(runner.kwargs.get("attachments") == ["mat-video"],
          "紧接上传后的追问会继承上一条用户消息的视频附件")

    runner.kwargs = {}
    await agent.handle("u", "c", "换一首 BGM")
    check(runner.kwargs.get("attachments") == [],
          "没有引用历史素材时不会把旧附件粘到普通 BGM 请求")

    followup_messages.rows = []
    runner.kwargs = {}
    await agent.handle("u", "c", "视频里有音乐")
    check(runner.kwargs.get("attachments") == ["mat-video"],
          "消息附件断链时，会从本会话已入库视频恢复素材引用")

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
