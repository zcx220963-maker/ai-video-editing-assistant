"""Agent lifecycle hook for MCP-only creative events."""

from __future__ import annotations

import logging
from typing import Any

from ..hooks import AgentHook, AgentHookContext
from ..identity import current_identity
from .events import MemoryEvent, creative_revision_hash

logger = logging.getLogger(__name__)

PLAN_TOOLS = frozenset({"plan_short_film"})
TIMELINE_TOOLS = frozenset({
    "plan_timeline",
    "plan_timeline_pro",
    "plan_timeline_ai_transition",
    "patch_video",
})
RENDER_TOOLS = frozenset({
    "render_short_film",
    "render_video",
    "render_web",
})


class GraphMemoryRecorderHook(AgentHook):
    """Record high-signal MCP tool events without changing tool behavior.

    Native short-video tools write their own events, so this hook intentionally
    excludes them and only covers nodes whose implementation lives in Storyline.
    """

    def __init__(self, graph_memory: Any) -> None:
        self.graph_memory = graph_memory

    @property
    def enabled(self) -> bool:
        return bool(self.graph_memory is not None
                    and getattr(self.graph_memory, "enabled", False))

    def _scope(self, context: AgentHookContext) -> tuple[str, str, str]:
        ident = current_identity()
        user_id = context.session.user_id or (ident.user_id if ident else "")
        conversation_id = context.session.conversation_id or (
            ident.conversation_id if ident else "")
        artifact_id = ident.artifact_id if ident else ""
        return user_id, conversation_id, artifact_id

    async def _record(self, context: AgentHookContext, *, event_type: str,
                      facts: list[str], artifact_id: str = "",
                      version_id: str = "", render_job_id: str = "",
                      call_id: str = "", source: str = "") -> None:
        if not self.enabled:
            return
        user_id, conversation_id, bound_artifact = self._scope(context)
        if not user_id or not conversation_id:
            return
        try:
            event = MemoryEvent.create(
                user_id=user_id,
                conversation_id=conversation_id,
                event_type=event_type,
                artifact_id=artifact_id or bound_artifact,
                version_id=version_id,
                render_job_id=render_job_id,
                run_id=str((context.extras or {}).get("run_id") or ""),
                agent_role="main_agent",
                payload={"facts": [str(x)[:240] for x in facts if str(x).strip()],
                         "call_id": call_id},
                evidence={"source": source or "mcp_hook", "call_id": call_id},
            )
            await self.graph_memory.record(event)
        except Exception as exc:  # noqa: BLE001 - observation sidecar only
            logger.warning("Memory v2 MCP 事件写入失败（不影响工具）：%s", exc)

    async def before_tool_call(self, context: AgentHookContext, tool_name: str,
                               arguments: dict, *, call_id: str = "") -> None:
        if tool_name not in RENDER_TOOLS:
            return
        await self._record(
            context, event_type="render_attempt_started",
            facts=[f"开始执行渲染节点 {tool_name}"],
            render_job_id=call_id, call_id=call_id, source=f"tool:{tool_name}",
        )

    async def after_tool_call(self, context: AgentHookContext, tool_name: str,
                              arguments: dict, result: Any, elapsed: float, *,
                              error: Exception | None = None,
                              call_id: str = "") -> None:
        if tool_name in PLAN_TOOLS:
            if error is None:
                version_hash = creative_revision_hash(plan=arguments)
                await self._record(
                    context, event_type="plan_submitted",
                    facts=[f"生成分镜（{tool_name}）"],
                    version_id=f"ver-{version_hash[:24]}",
                    call_id=call_id, source=f"tool:{tool_name}",
                )
            return
        if tool_name in TIMELINE_TOOLS:
            if error is None:
                version_hash = creative_revision_hash(timeline=arguments)
                await self._record(
                    context, event_type="timeline_revised",
                    facts=[f"时间线更新（{tool_name}）"],
                    version_id=f"ver-{version_hash[:24]}",
                    call_id=call_id, source=f"tool:{tool_name}",
                )
            return
        if tool_name in RENDER_TOOLS:
            failed = error is not None or str(result or "").startswith("Error")
            await self._record(
                context,
                event_type=("render_attempt_failed" if failed
                            else "render_attempt_succeeded"),
                facts=[f"{tool_name} {'失败' if failed else '完成'}"],
                render_job_id=call_id, call_id=call_id,
                source=f"tool:{tool_name}",
            )
