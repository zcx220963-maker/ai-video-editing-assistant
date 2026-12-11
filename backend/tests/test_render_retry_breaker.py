# -*- coding: utf-8 -*-
"""确定性渲染代码错误不能靠改 render/voice/秒数重开同一份创作输入。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.agent import AgentConfig, AgentOnceRun        # noqa: E402
from agent_framework.context import ContextBuilder                  # noqa: E402
from agent_framework.hooks import CompositeHook                     # noqa: E402
from agent_framework.llm import ScriptedLLM                         # noqa: E402
from agent_framework.session import Session                         # noqa: E402
from agent_framework.tool import Tool, ToolRegistry                 # noqa: E402


class BrokenShortVideo(Tool):
    name = "make_short_video"

    def __init__(self) -> None:
        self.calls = 0

    @property
    def description(self) -> str:
        return "确定性渲染代码失败替身"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "scenes": {"type": "object"},
                "aspect": {"type": "string"},
                "style": {"type": "string"},
                "seconds": {"type": "number"},
                "voice": {"type": "boolean"},
                "render": {"type": "boolean"},
            },
            "required": ["prompt", "scenes"],
        }

    @property
    def read_only(self) -> bool:
        return False

    async def execute(self, **kwargs: Any) -> str:
        self.calls += 1
        return json.dumps({
            "ok": False,
            "stage": "render",
            "error": "渲染失败：Remotion 渲染失败：figurePath is not defined",
        }, ensure_ascii=False)


async def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    scenes = {"shots": [{"text": "第一镜", "sec": 2.0}]}
    first = {
        "prompt": "同一份片子",
        "scenes": scenes,
        "aspect": "portrait",
        "style": "explainer",
        "seconds": 60,
        "voice": True,
        "render": True,
    }
    second = {
        **first,
        "seconds": 59.5,
        "voice": False,
        "render": False,
    }
    tool = BrokenShortVideo()
    reg = ToolRegistry()
    reg.register(tool)
    agent = AgentOnceRun(
        ScriptedLLM([
            ("tool", "make_short_video", first),
            ("tool", "make_short_video", second),
            ("answer", "渲染代码未定义变量，已停止重跑。"),
        ]),
        reg,
        context_builder=ContextBuilder("BASE"),
        hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=6),
    )
    out = await agent.run(Session(user_id="u", conversation_id="c-render-breaker"), "出片")
    last = agent.llm.calls[-1]
    tool_rows = [m for m in last if m.get("role") == "tool"]
    blocked = any("确定性错误" in str(m.get("content") or "")
                  and "这次没有执行" in str(m.get("content") or "")
                  for m in tool_rows)
    print(json.dumps({
        "calls": tool.calls,
        "blocked": blocked,
        "answer": out,
    }, ensure_ascii=False, indent=2))
    ok = tool.calls == 1 and blocked and out == "渲染代码未定义变量，已停止重跑。"
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
