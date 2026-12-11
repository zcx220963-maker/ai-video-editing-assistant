"""Conversation deletion must be lifecycle-safe and reclaim workspace rows."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from agent_framework.agent import Agent, AgentConfig
from agent_framework.checkpoint import CheckpointManager
from agent_framework.context import ContextBuilder, DEFAULT_SYSTEM_PROMPT
from agent_framework.identity import storyline_session_id
from agent_framework.llm import ScriptedLLM
from agent_framework.mq import InMemoryMessageQueue
from agent_framework.server import create_app
from agent_framework.session import SessionManager
from agent_framework.storage import build_storage
from agent_framework.tool import ToolRegistry


def test_conversation_delete_purges_and_blocks_active_runs() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as td:
            storage = build_storage(
                "memory",
                cache_root=Path(td) / "cache",
                workspace_root=Path(td) / "ws",
            )
            agent = Agent(
                llm=ScriptedLLM([("answer", "x")]),
                registry=ToolRegistry(),
                session_manager=SessionManager(storage),
                context_builder=ContextBuilder(DEFAULT_SYSTEM_PROMPT),
                config=AgentConfig(max_iterations=3),
                storage=storage,
            )
            app = create_app(
                agent, InMemoryMessageQueue(), storage=storage,
                upload_sweep_sec=0,
            )
            with TestClient(app) as client:
                registered = client.post("/register", json={}).json()
                uid = registered["user_id"]
                headers = {"Authorization": f"Bearer {registered['token']}"}

                await storage.conversations.ensure(uid, "c-done")
                sid = storyline_session_id(uid, "c-done")
                await storage.artifacts(sid, "art-done").put("node", {"ok": True})
                await storage.render_jobs.open(sid, "art-done")
                await storage.render_jobs.succeed(
                    sid, "art-done", "renders/x.mp4", 1.0, {"ok": True})
                await CheckpointManager(storage).begin(
                    f"{uid}:c-done", "done", [], run_id="run-done")

                response = client.delete("/convs/c-done", headers=headers)
                assert response.status_code == 200, response.text
                assert await storage.db.get_by_pk(
                    "conversations", {"id": "c-done"}) is None
                assert await storage.db.select(
                    "artifacts", where={"session_id": sid}) == []
                assert await storage.db.select(
                    "render_jobs", where={"session_id": sid}) == []
                assert await storage.db.select(
                    "checkpoints", where={"run_id": "run-done"}) == []

                await storage.conversations.ensure(uid, "c-active")
                await CheckpointManager(storage).begin(
                    f"{uid}:c-active", "active", [], run_id="run-active")
                blocked = client.delete("/convs/c-active", headers=headers)
                assert blocked.status_code == 409, blocked.text
                assert await storage.db.get_by_pk(
                    "conversations", {"id": "c-active"}) is not None
            await storage.close()

    asyncio.run(run())


def test_conversation_pagination_reaches_older_rows() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as td:
            storage = build_storage(
                "memory",
                cache_root=Path(td) / "cache",
                workspace_root=Path(td) / "ws",
            )
            agent = Agent(
                llm=ScriptedLLM([("answer", "x")]),
                registry=ToolRegistry(),
                session_manager=SessionManager(storage),
                context_builder=ContextBuilder(DEFAULT_SYSTEM_PROMPT),
                config=AgentConfig(max_iterations=3),
                storage=storage,
            )
            app = create_app(
                agent, InMemoryMessageQueue(), storage=storage,
                upload_sweep_sec=0,
            )
            with TestClient(app) as client:
                registered = client.post("/register", json={}).json()
                uid = registered["user_id"]
                headers = {"Authorization": f"Bearer {registered['token']}"}
                for index in range(55):
                    await storage.conversations.ensure(
                        uid, f"c-{index:02d}", title=f"conv-{index:02d}")
                first = client.get(
                    "/convs?limit=50&offset=0", headers=headers).json()
                assert len(first["conversations"]) == 50
                assert first["has_more"] is True
                second = client.get(
                    f"/convs?limit=50&offset={first['next_offset']}",
                    headers=headers,
                ).json()
                ids = {
                    row["conversation_id"]
                    for row in first["conversations"] + second["conversations"]
                }
                assert "c-00" in ids and "c-54" in ids and len(ids) == 55
            await storage.close()

    asyncio.run(run())
