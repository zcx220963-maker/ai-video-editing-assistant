# -*- coding: utf-8 -*-
"""Queue-level regression for numeric answers to an awaiting question card."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.connection_manager import OUTBOUND_TOPIC  # noqa: E402
from agent_framework.consumer import SessionConsumer  # noqa: E402
from agent_framework.identity import session_key  # noqa: E402

CHECKS = 0
FAILS = 0


def check(ok: bool, label: str) -> None:
    global CHECKS, FAILS
    CHECKS += 1
    print(("  ok   " if ok else "  XX   ") + label)
    if not ok:
        FAILS += 1


class FakeMQ:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def publish(self, topic: str, key: str, payload: dict) -> None:
        self.frames.append(dict(payload))


class FakeCheckpoint:
    def __init__(self, pending: object) -> None:
        self.pending = pending

    async def interrupted_execution_for_session(self, _sid: str):
        return None

    async def awaiting_approval_for_session(self, _sid: str):
        return self.pending


class FakeAgent:
    def __init__(self, pending: object) -> None:
        self.runner = SimpleNamespace(checkpoint=FakeCheckpoint(pending))
        self.approvals: list[dict] = []
        self.handles: list[dict] = []

    async def approve(
        self, run_id: str, user_id: str, conversation_id: str, *,
        decision: str, stream: bool = False, note: str = "",
        answers=(),
    ) -> str:
        self.approvals.append({
            "run_id": run_id,
            "user_id": user_id,
            "conversation_id": conversation_id,
            "decision": decision,
            "stream": stream,
            "note": note,
            "answers": list(answers),
        })
        return "已按第三项继续。"

    async def handle(self, *args, **kwargs) -> str:
        self.handles.append({"args": args, "kwargs": kwargs})
        return "new run"


def pending_card() -> SimpleNamespace:
    return SimpleNamespace(
        run_id="run-old",
        approval={
            "reason": "请选择方案",
            "pending_calls": [{"id": "ask-1", "name": "ask_user", "arguments": {}}],
            "ask": {
                "title": "选择方案",
                "options": [
                    {"key": "a", "label": "第一项"},
                    {"key": "b", "label": "第二项"},
                    {"key": "c", "label": "第三项"},
                ],
            },
        },
        updated_at_ms=int(time.time() * 1000),
        iteration=2,
        messages=[],
    )


def payload(message: str) -> dict:
    return {
        "user_id": "u",
        "conversation_id": "c",
        "run_id": "run-new-uuid",
        "message": message,
    }


async def choice_case(label_text: str, expected: str) -> None:
    agent = FakeAgent(pending_card())
    mq = FakeMQ()
    consumer = SessionConsumer(agent, mq)
    answer = await consumer._handle(payload(label_text))
    types = [row.get("type") for row in mq.frames]
    adopted = next((row for row in mq.frames if row.get("type") == "run_adopted"), {})
    result = next((row for row in mq.frames if row.get("type") == "answer"), {})
    check(answer == "已按第三项继续。", f"{label_text!r} resumes the pending run")
    check(agent.handles == [], "choice reply never creates a new Agent.handle run")
    check(len(agent.approvals) == 1, "choice reply calls approve exactly once")
    call = agent.approvals[0] if agent.approvals else {}
    check(call.get("decision") == expected, f"resolved option key is {expected!r}")
    check(call.get("note") == "第三项", "resolved option label is carried as note")
    check(call.get("answers", [{}])[0].get("answer") == "第三项",
          "structured answer carries the selected label")
    check(types.count("run_adopted") == 1, "frontend is told to adopt the original run")
    check(adopted.get("run_id") == "run-old"
          and adopted.get("previous_run_id") == "run-new-uuid",
          f"run_adopted switches busy state to the old run: {adopted}")
    check(result.get("run_id") == "run-old", "answer frame belongs to the resumed run")
    check("approval" not in types and "error" not in types,
          "successful choice does not republish the card or an error")


async def non_choice_case(message: str) -> None:
    agent = FakeAgent(pending_card())
    mq = FakeMQ()
    consumer = SessionConsumer(agent, mq)
    answer = await consumer._handle(payload(message))
    types = [row.get("type") for row in mq.frames]
    check(answer == "ok" and agent.approvals == [],
          f"non-choice {message!r} does not approve the pending card")
    check(types.count("approval") == 1 and types.count("error") == 1,
          "non-choice keeps the existing card and asks the user to finish it")


async def main() -> int:
    await choice_case("3", "c")
    await choice_case("第三项", "c")
    await non_choice_case("4")
    await non_choice_case("重新做一条")
    print(f"\n{CHECKS - FAILS}/{CHECKS} passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
