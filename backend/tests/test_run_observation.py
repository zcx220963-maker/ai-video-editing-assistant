# -*- coding: utf-8 -*-
"""Production run observation is complete, isolated and behavior-neutral."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from agent_framework.agent import Agent, AgentConfig
from agent_framework.context import ContextBuilder, DEFAULT_SYSTEM_PROMPT
from agent_framework.hooks import CompositeHook
from agent_framework.intent_guard import IntentGuardVerdict
from agent_framework.llm import LLMResponse, ScriptedLLM
from agent_framework.messages import ToolCall
from agent_framework.mq import InMemoryMessageQueue
from agent_framework.run_observation import RunObservationHook, RunObservationStore
from agent_framework.server import create_app
from agent_framework.session import SessionManager
from agent_framework.storage import build_storage
from agent_framework.tool import Tool, ToolRegistry


checks = 0
fails = 0


def check(ok: bool, label: str) -> None:
    global checks, fails
    checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        fails += 1


class EchoTool(Tool):
    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "Echo one value."

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        }

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, text: str = "", **_kwargs) -> str:
        return json.dumps({"echo": text}, ensure_ascii=False)


async def run_once() -> int:
    with tempfile.TemporaryDirectory(prefix="run-observe-") as raw:
        root = Path(raw)
        storage = build_storage(
            "memory",
            cache_root=root / "cache",
            workspace_root=root / "workspace",
        )
        registry = ToolRegistry()
        registry.register(EchoTool())
        trace_root = root / "observations"
        store = RunObservationStore(trace_root)
        llm = ScriptedLLM([
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCall("call-1", "echo", {"text": "hello"})
                ],
            ),
            LLMResponse(
                content="任务完成。",
                usage={"prompt_tokens": 11, "completion_tokens": 4,
                       "total_tokens": 15},
            ),
        ])

        class ExecuteGuard:
            async def review(self, _message, *, history=(), intent=None, user_id=""):
                return IntentGuardVerdict(
                    False, True, "execute", inquiry=0.04, execute=0.94,
                    reason="test Jev execute", confidence=0.94,
                )

        agent = Agent(
            llm=llm,
            registry=registry,
            session_manager=SessionManager(storage),
            context_builder=ContextBuilder(DEFAULT_SYSTEM_PROMPT),
            hooks=CompositeHook([RunObservationHook(store)]),
            config=AgentConfig(max_iterations=4),
            storage=storage,
            intent_guard=ExecuteGuard(),
        )
        answer = await agent.handle(
            "u-observe",
            "conv-observe",
            "帮我执行任务 sk-abcdefghijklmnop",
        )
        check(answer == "任务完成。", "observation hook does not change final answer")
        runs = store.list_runs("u-observe")
        check(len(runs) == 1, "one production run creates one observation record")
        run = runs[0]
        check(
            run["status"] == "completed"
            and run["llm_calls"] == 2
            and run["tool_calls"] == 1
            and run["total_tokens"] == 15,
            f"record summarizes status, models, tools and tokens: {run}",
        )
        detail = store.get_run("u-observe", run["run_id"])
        events = detail["events"] if detail else []
        types = [event["type"] for event in events]
        check(
            "run_started" in types
            and "intent_guard" in types
            and "llm_requested" in types
            and "llm_response" in types
            and "tool_call_started" in types
            and "tool_call_finished" in types
            and "run_completed" in types,
            f"trace contains full Agent lifecycle: {types}",
        )
        guard_event = next(
            event for event in events if event["type"] == "intent_guard")
        check(
            guard_event["used_jev"] is True
            and guard_event["decision_source"] == "jev"
            and guard_event["choice"] == "execute"
            and guard_event["confidence"] == 0.94
            and guard_event["read_only"] is False,
            f"trace records structured Jev verdict: {guard_event}",
        )
        serialized = json.dumps(events, ensure_ascii=False)
        check(
            "sk-abcdefghijklmnop" not in serialized
            and "[REDACTED]" in serialized,
            "run trace redacts secret-shaped values",
        )
        check(
            store.list_runs("u-other") == []
            and store.get_run("u-other", run["run_id"]) is None,
            "run traces are isolated by authenticated user",
        )
        reloaded = RunObservationStore(trace_root)
        check(
            len(reloaded.list_runs("u-observe")) == 1,
            "run trace index can be rebuilt from durable JSONL",
        )
        await storage.close()
    return 1 if fails else 0


async def chat_api_once() -> None:
    with tempfile.TemporaryDirectory(prefix="run-observe-api-") as raw:
        root = Path(raw)
        storage = build_storage(
            "memory",
            cache_root=root / "cache",
            workspace_root=root / "workspace",
        )
        store = RunObservationStore(root / "observations")
        agent = Agent(
            llm=ScriptedLLM([("answer", "在线任务完成。")]),
            registry=ToolRegistry(),
            session_manager=SessionManager(storage),
            context_builder=ContextBuilder(DEFAULT_SYSTEM_PROMPT),
            hooks=CompositeHook([RunObservationHook(store)]),
            config=AgentConfig(max_iterations=2),
            storage=storage,
        )
        app = create_app(
            agent,
            InMemoryMessageQueue(),
            storage=storage,
            upload_sweep_sec=0,
            run_observations=store,
        )
        with TestClient(app) as client:
            registered = client.post("/register", json={}).json()
            headers = {"Authorization": "Bearer " + registered["token"]}
            sent = client.post(
                "/chat/sync",
                json={
                    "conversation_id": "conv-api-observe",
                    "message": "执行一次普通会话任务",
                },
                headers=headers,
            )
            check(sent.status_code == 200, "chat/sync executes normally")
            runs = client.get("/eval/live/runs", headers=headers)
            payload = runs.json()
            check(
                runs.status_code == 200
                and payload["total"] == 1
                and payload["runs"][0]["status"] == "completed",
                "a normal chat/sync task appears in online run API",
            )
            run_id = payload["runs"][0]["run_id"]
            detail = client.get(
                f"/eval/live/runs/{run_id}", headers=headers)
            check(
                detail.status_code == 200
                and any(
                    event["type"] == "run_completed"
                    for event in detail.json()["events"]
                ),
                "chat/sync trace detail includes lifecycle completion",
            )
        await storage.close()


def main() -> int:
    asyncio.run(run_once())
    asyncio.run(chat_api_once())
    print(f"\n{checks - fails}/{checks} passed")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
