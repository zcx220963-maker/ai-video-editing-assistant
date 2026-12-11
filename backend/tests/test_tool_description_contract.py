"""Model-facing tool copy and general-surface governance."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.intent_router import IntentDecision
from agent_framework.llm import ScriptedLLM
from run_server import build_runtime


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(("  ok   " if ok else "  XX   ") + label)
    if not ok:
        _fails += 1


async def main() -> int:
    rt = build_runtime(
        llm=ScriptedLLM([("answer", "ok")]),
        team=False,
        mcp_config=False,
        storyline_config=False,
        use_memory=False,
        skills_dir=False,
    )
    descriptions = "\n".join(
        str(getattr(tool, "description", "") or "")
        for tool in rt.registry.all_tools()
    )
    for stale in ("plan_motion", "render_motion_code", "patch_motion_code"):
        check(stale not in descriptions,
              f"native tool descriptions exclude retired node {stale}")

    general = rt.agent._intent_registry(IntentDecision(
        "general_action", "general", False, "explicit general action", 0.9,
    ))
    general_names = set(general.tool_names)
    for core in ("read_file", "write_file", "web_search", "spawn_subagent",
                 "rerun_from"):
        check(core in general_names,
              f"general surface keeps supported tool {core}")
    for hidden in ("check_film", "check_shot_code", "dag_contract",
                   "preview_shot", "preview_caption", "preview_voice",
                   "read_node_history", "render_status", "write_short_shots"):
        check(hidden not in general_names,
              f"general surface hides system/internal tool {hidden}")

    print(f"\n{_checks - _fails}/{_checks} passed")
    return 0 if not _fails else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
