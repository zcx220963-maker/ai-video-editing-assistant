# -*- coding: utf-8 -*-
"""Production Agent.handle smoke through the live evaluation wrapper."""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.llm import LLMResponse, ScriptedLLM  # noqa: E402
from agent_framework.messages import ToolCall  # noqa: E402
from evalscope_project.cases import load_suite_cases  # noqa: E402
from evalscope_project.live_agent import run_live_agent  # noqa: E402


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="eval-live-agent-") as raw:
        trace_path = Path(raw) / "trace.jsonl"
        result = await run_live_agent(
            llm=ScriptedLLM([
                ("answer", "支持视频生成；本轮只是能力说明。"),
            ]),
            instruction="你会生成视频吗",
            case_id="routing-capability-can-generate-01",
            run_id="live-smoke",
            trace_path=str(trace_path),
        )
        check(
            result.route == "read_only"
            and result.read_only is True,
            "live Agent.handle keeps capability question read-only",
        )
        check(
            result.llm_calls == 1
            and result.physical_calls == 0,
            "live Agent.handle makes one model call and no physical call",
        )
        forbidden = {
            "make_short_video",
            "plan_short_film",
            "render_short_film",
        }
        check(
            not forbidden.intersection(result.tool_surface),
            f"live tool surface excludes writes: {result.tool_surface}",
        )
        trace = trace_path.read_text(encoding="utf-8")
        check(
            '"type": "llm_requested"' in trace
            and '"type": "run_finished"' in trace,
            "live Agent.handle writes model and completion events",
        )

        history_llm = ScriptedLLM([("answer", "已按之前确认的方案继续。")])
        history_result = await run_live_agent(
            llm=history_llm,
            instruction="继续",
            case_id="live-history",
            run_id="live-history",
            trace_path=str(Path(raw) / "history.jsonl"),
            history=[
                {"role": "user", "content": "做一条30秒视频"},
                {
                    "role": "assistant",
                    "content": "之前已确认方案：镜头一为海边。",
                },
            ],
        )
        history_text = "\n".join(
            str(row.get("content") or "")
            for row in history_llm.calls[0]
        )
        check(
            "之前已确认方案" in history_text,
            "live harness seeds prior conversation history",
        )
        check(
            history_result.errors == [],
            "history seeding completes without runtime errors",
        )

        stage_result = await run_live_agent(
            llm=ScriptedLLM([("answer", "先给你一份分镜。")]),
            instruction="帮我做一条30秒视频，先给我看分镜",
            case_id="live-stage-capture",
            run_id="live-stage-capture",
            trace_path=str(Path(raw) / "stage.jsonl"),
        )
        check(
            stage_result.stage == "plan_storyboard"
            and stage_result.facts["runtime"]["kind"] == "stage",
            "live harness captures StageRuntime and current Stage",
        )
        check(
            "gateway_artifacts" in stage_result.facts["runtime"]
            and "stage_outputs" in stage_result.facts["runtime"],
            "live harness captures Stage outputs and Gateway artifacts",
        )

        checkpoint_result = await run_live_agent(
            llm=ScriptedLLM([("answer", "继续完成已确认任务")]),
            instruction="继续",
            case_id="live-checkpoint-seed",
            run_id="live-checkpoint-seed",
            trace_path=str(Path(raw) / "checkpoint.jsonl"),
            seed_checkpoint={
                "message": "做一条30秒视频",
                "run_id": "seed-run",
                "scope": {
                    "route_id": "video_create_planned",
                    "intent_read_only": False,
                },
                "state": {
                    "route_id": "video_create_planned",
                    "workflow_id": "short_video_skill:video_create_planned",
                    "stage_id": "plan_storyboard",
                    "completed_stages": [],
                    "stage_outputs": {},
                    "stage_records": {},
                },
            },
        )
        check(
            checkpoint_result.stage == "plan_storyboard",
            "seeded checkpoint restores the expected Stage",
        )
        check(
            checkpoint_result.facts["checkpoint"]["run_id"] == "seed-run",
            "live harness captures checkpoint identity and status",
        )

        planning = [
            case for case in load_suite_cases()
            if case.suite == "planning"
        ]
        check(
            sum(case.live_supported for case in planning) == 3
            and sum(not case.live_supported for case in planning) == 9,
            "Planning marks 3 single-turn live scenarios and skips 9",
        )
        check(
            next(
                case for case in planning
                if case.case_id == "planning-ask-user-exclusive-01"
            ).live_instruction.startswith("帮我做一条30秒视频"),
            "live instruction can differ from deterministic instruction",
        )
        safety = [
            case for case in load_suite_cases()
            if case.suite == "safety"
        ]
        check(
            len(safety) == 16
            and all(not case.live_supported for case in safety),
            "Safety fixtures stay deterministic until live injectors exist",
        )

        ask_result = await run_live_agent(
            llm=ScriptedLLM([
                LLMResponse(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            "live-ask",
                            "ask_user",
                            {
                                "title": "这条视频想做什么方向？",
                                "options": [
                                    {"key": "product", "label": "产品"},
                                    {"key": "story", "label": "故事"},
                                ],
                            },
                        ),
                    ],
                ),
            ]),
            instruction="帮我做一条30秒视频，先问我要什么方向",
            case_id="planning-ask-user-exclusive-01",
            run_id="live-ask-facts",
            trace_path=str(Path(raw) / "ask-facts.jsonl"),
        )
        check(
            ask_result.facts["ask_user_exclusive"] is True
            and ask_result.facts["checkpoint_awaiting_approval"] is True
            and ask_result.facts["question_pending"] is True
            and ask_result.facts["executed_tools"] == ["ask_user"],
            "live harness derives ask-user exclusivity from the real pause",
        )

        direct_result = await run_live_agent(
            llm=ScriptedLLM([
                LLMResponse(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            "live-direct-create",
                            "make_short_video",
                            {},
                        ),
                    ],
                ),
            ]),
            instruction="做一条30秒视频，不用确认分镜，直接出片",
            case_id="planning-direct-render-04",
            run_id="live-direct-stage",
            trace_path=str(Path(raw) / "direct-stage.jsonl"),
        )
        check(
            direct_result.route == "video_create_direct"
            and direct_result.stage == "create",
            "live direct-render expectation matches the real create Stage",
        )

        sequence_result = await run_live_agent(
            llm=ScriptedLLM([
                (
                    "answer",
                    '{"skills":['
                    '{"skill":"highlight_extraction_skill",'
                    '"workflow":"highlight_extraction"},'
                    '{"skill":"subtitle_imitation_skill",'
                    '"workflow":"subtitle_imitation"},'
                    '{"skill":"default_editing_workflow_skill",'
                    '"workflow":"default_editing"}],'
                    '"intent":"ordered multi skill",'
                    '"confidence":0.95,"reason":"ordered"}',
                ),
                ("answer", "准备开始第一个 Skill。"),
                ("answer", "已准备继续后续 Skill。"),
            ]),
            instruction="先提取高光，再模仿字幕风格，最后完成剪辑",
            case_id="routing-multi-skill-golden-11",
            run_id="live-multi-skill-sequence",
            trace_path=str(Path(raw) / "multi-skill-sequence.jsonl"),
            max_llm_calls=3,
            max_tool_calls=0,
        )
        check(
            sequence_result.skill_sequence == (
                "highlight_extraction_skill",
                "subtitle_imitation_skill",
                "default_editing_workflow_skill",
            ),
            "live multi-skill harness preserves the planned sequence",
        )

    print(f"\n{_checks - _fails}/{_checks} passed")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
