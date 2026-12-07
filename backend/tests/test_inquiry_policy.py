# -*- coding: utf-8 -*-
"""咨询轮不得暴露写工具，避免能力介绍被误执行成出片任务。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.agent import Agent  # noqa: E402
from agent_framework.inquiry_policy import (  # noqa: E402
    InquiryPolicy,
    derive_inquiry_policy,
    read_only_registry,
    use_inquiry_policy,
)
from agent_framework.session import Session  # noqa: E402
from agent_framework.tool import Tool, ToolError, ToolRegistry  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


class NamedTool(Tool):
    def __init__(self, name: str, *, read_only: bool,
                 calls: list[str] | None = None) -> None:
        self._name = name
        self._read_only = read_only
        self._calls = calls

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
        if self._calls is not None:
            self._calls.append(self._name)
        return "ok"


class Sessions:
    async def get_or_create(self, user_id: str, conversation_id: str):
        return Session(user_id=user_id, conversation_id=conversation_id)


class Runner:
    checkpoint = None

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry
        self.seen: list[str] = []

    async def run(self, _session, _message, **kwargs):
        self.seen = list(kwargs["registry"].tool_names)
        return "ok"


async def main() -> int:
    for text in ("你会做什么", "这里面有几个 skill", "还有别的吗",
                 "为什么会出现这种情况", "怎么样才能完全避免",
                 "今天天气怎么样", "视频上面有字幕"):
        check(derive_inquiry_policy(text).read_only,
              f"未检测到明确执行命令时只读：{text}")
    for text in ("做一条 60 秒视频", "帮我剪一条视频", "直接出片",
                 "继续执行", "给这条视频配音，画面不要改",
                 "我选了配音", "配乐换一首"):
        check(not derive_inquiry_policy(text).read_only,
              f"明确执行意图不被降级：{text}")

    reg = ToolRegistry()
    for name in ("find_skill", "load_skill", "list_short_films", "read_short_film"):
        reg.register(NamedTool(name, read_only=True))
    for name in ("make_short_video", "write_short_shots", "render_short_film",
                 "voice_short_film", "send_message"):
        reg.register(NamedTool(name, read_only=False))

    runner = Runner(reg)
    agent = Agent.__new__(Agent)
    agent.runner = runner
    agent.session_manager = Sessions()
    agent._locks = {}
    await agent.handle("u", "c", "还有别的吗")
    check("make_short_video" not in runner.seen
          and "write_short_shots" not in runner.seen
          and "voice_short_film" not in runner.seen,
          f"咨询轮物理移除所有写工具：{runner.seen}")
    check({"find_skill", "load_skill", "read_short_film"} <= set(runner.seen),
          "咨询轮保留技能检索、读取和工程读取等只读工具")
    recovered = read_only_registry(reg)
    check("make_short_video" not in recovered.tool_names
          and "read_short_film" in recovered.tool_names,
          "崩溃恢复共用同一只读注册表构造器")
    src = (Path(__file__).resolve().parents[1] / "agent_framework" / "agent.py"
           ).read_text(encoding="utf-8")
    check(src.count("registry = read_only_registry(self.registry") >= 2,
          "resume 与 approve 恢复路径都重新执行只读判定")

    await agent.handle("u", "c", "做一条 60 秒横屏视频")
    check("make_short_video" in runner.seen,
          f"明确开始制作后恢复写工具：{runner.seen}")

    calls: list[str] = []
    guarded = ToolRegistry()
    guarded.register(NamedTool("read_probe", read_only=True, calls=calls))
    guarded.register(NamedTool("write_probe", read_only=False, calls=calls))
    with use_inquiry_policy(InquiryPolicy(True, "test")):
        blocked = await guarded.execute("write_probe", {})
        allowed = await guarded.execute("read_probe", {})
    check(isinstance(blocked, ToolError) and not blocked.counts_as_failure,
          "执行器最后一道门拒绝咨询轮写工具，且不计为工具故障")
    check(allowed == "ok" and calls == ["read_probe"],
          f"只读工具正常执行，写工具没有真正运行：{calls}")

    runner.seen = []
    await agent.handle("u", "c", "今天天气怎么样")
    check(not any(n in runner.seen for n in (
        "make_short_video", "write_short_shots", "render_short_film",
        "voice_short_film", "send_message")),
        "全新普通问题即使没命中咨询词库，也默认只读")
    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
