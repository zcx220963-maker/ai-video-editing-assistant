"""Successful terminal tools must close the tool surface."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.agent import AgentConfig, AgentOnceRun, _terminal_delivery
from agent_framework.context import ContextBuilder
from agent_framework.hooks import CompositeHook
from agent_framework.llm import ScriptedLLM
from agent_framework.session import Session
from agent_framework.run_state import RunState
from agent_framework.tool import Tool, ToolRegistry

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


class TerminalFilmTool(Tool):
    terminal_on_success = True

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    @property
    def name(self) -> str:
        return "make_short_video"

    @property
    def description(self) -> str:
        return "deliver a complete film"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **_kwargs) -> str:
        self.calls.append("make")
        return json.dumps({
            "ok": True,
            "film_id": "f1",
            "title": "测试成片",
            "shots": 24,
            "seconds": 161,
            "duration": 161,
            "media_url": "http://media/f1.mp4",
            "mp4_url": "http://media/f1.mp4",
        })


class ForbiddenRerenderTool(Tool):
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    @property
    def name(self) -> str:
        return "render_short_film"

    @property
    def description(self) -> str:
        return "must never run after successful delivery"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **_kwargs) -> str:
        self.calls.append("rerender")
        return "should not happen"


async def main() -> int:
    calls: list[str] = []
    reg = ToolRegistry()
    reg.register(TerminalFilmTool(calls))
    reg.register(ForbiddenRerenderTool(calls))
    llm = ScriptedLLM([
        ("tool", "make_short_video", {}),
        # 模拟模型无视已关闭的工具面，仍然试图重渲。
        ("tool", "render_short_film", {}),
        ("answer", "不应该走到这里"),
    ], stream_chunk_size=8)
    agent = AgentOnceRun(
        llm, reg, ContextBuilder("BASE"), hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=6),
    )
    final = await agent.run(Session("u-terminal", "c-terminal"), "做一条片")

    check(calls == ["make"], f"只执行交付工具，不再重渲：{calls}")
    check("测试成片" in final and "不会再次重渲" in final,
          f"成功交付后返回确定性收尾：{final!r}")
    delivered = _terminal_delivery(json.dumps({
        "ok": True, "film_id": "f1", "media_url": "http://media/f1.mp4",
    }))
    state = RunState(terminal_tool=delivered)
    check(RunState.from_json(state.to_json()).terminal_tool == delivered,
          "终态锁写入 RunState，可随 checkpoint 恢复")

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
