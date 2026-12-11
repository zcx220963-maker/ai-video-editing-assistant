"""Minimal project AgentOnceRun path used for the first bridge vertical slice."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from agent_framework.agent import AgentConfig, AgentOnceRun
from agent_framework.checkpoint import CheckpointManager
from agent_framework.context import ContextBuilder
from agent_framework.cost import cost_yuan
from agent_framework.hooks import AgentHook, AgentHookContext, CompositeHook
from agent_framework.llm import LLMResponse
from agent_framework.session import Session
from agent_framework.storage import build_storage
from agent_framework.tool import ToolRegistry

from .trace import SidecarTrace


@contextmanager
def _disable_second_opinion_judge():
    """Evaluation fixtures must never make an unplanned judge API call."""
    import agent_framework.judge as judge_module

    saved = judge_module.get_judge

    async def _no_judge():
        return None

    judge_module.get_judge = _no_judge
    try:
        yield
    finally:
        judge_module.get_judge = saved


class SidecarHook(AgentHook):
    def __init__(self, trace: SidecarTrace) -> None:
        self.trace = trace

    async def before_iteration(self, context: AgentHookContext) -> None:
        self.trace.add(
            "iteration_started",
            iteration=context.iteration,
            message_count=len(context.messages),
        )

    async def before_tool_call(
        self,
        context: AgentHookContext,
        tool_name: str,
        arguments: dict,
        *,
        call_id: str = "",
    ) -> None:
        self.trace.add(
            "tool_call_started",
            tool_name=tool_name,
            arguments=arguments,
            call_id=call_id,
        )

    async def after_tool_call(
        self,
        context: AgentHookContext,
        tool_name: str,
        arguments: dict,
        result: Any,
        elapsed: float,
        *,
        error: Exception | None = None,
        call_id: str = "",
    ) -> None:
        self.trace.add(
            "tool_call_finished",
            tool_name=tool_name,
            arguments=arguments,
            call_id=call_id,
            error=str(error or ""),
            result_preview=str(result)[:1000],
            elapsed_ms=round(elapsed * 1000.0, 3),
        )

    async def on_approval_required(
        self,
        context: AgentHookContext,
        calls: list[dict],
        reason: str = "",
        fallback_options: list[dict] | None = None,
        ask: dict | None = None,
    ) -> None:
        self.trace.add(
            "approval_required",
            calls=calls,
            reason=reason,
            ask=ask or {},
            question_pending=bool(ask),
        )


class CountingLLM:
    def __init__(
        self,
        llm: Any,
        trace: SidecarTrace,
        *,
        max_calls: int | None = None,
    ) -> None:
        self._llm = llm
        self._trace = trace
        self.calls = 0
        self.tools_seen: list[list[str]] = []
        self.max_calls = max_calls
        self.budget_exceeded = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._llm, name)

    async def complete(self, messages: list[Any], tools: Any = None, **kwargs: Any):
        if self.max_calls is not None and self.calls >= self.max_calls:
            self.budget_exceeded = True
            self._trace.add(
                "run_failed",
                error="LLM_CALL_BUDGET_EXCEEDED",
                max_calls=self.max_calls,
            )
            return LLMResponse(
                content=(
                    "LLM_CALL_BUDGET_EXCEEDED: "
                    f"{self.calls}>={self.max_calls}"
                ),
                tool_calls=[],
            )
        self.calls += 1
        tool_names = [
            str(row.get("function", {}).get("name") or "")
            for row in (tools or ())
            if isinstance(row, dict)
        ]
        self.tools_seen.append(tool_names)
        self._trace.add(
            "llm_requested",
            call_index=self.calls,
            message_count=len(messages),
            tool_count=len(tools or ()),
            tool_names=tool_names,
        )
        response = await self._llm.complete(messages, tools, **kwargs)
        usage = getattr(response, "usage", None)
        if isinstance(usage, dict) and usage:
            self._trace.add(
                "llm_usage",
                usage=usage,
                cost_yuan=cost_yuan(
                    usage,
                    model=str(
                        usage.get("model")
                        or getattr(self._llm, "model", "")
                        or ""),
                ),
            )
        self._trace.add(
            "llm_response",
            call_index=self.calls,
            content=str(getattr(response, "content", "") or "")[:1200],
            tool_calls=[
                {
                    "id": str(call.id),
                    "name": str(call.name),
                    "arguments": dict(call.arguments),
                }
                for call in (getattr(response, "tool_calls", None) or ())
            ],
        )
        return response


@dataclass
class MinimalAgentResult:
    answer: str
    llm_calls: int
    tool_calls: int


async def run_minimal_agent(
    *,
    llm: Any,
    instruction: str,
    case_id: str,
    run_id: str,
    trace_path: str,
) -> MinimalAgentResult:
    """Run the real project AgentOnceRun with an isolated memory environment."""
    trace = SidecarTrace(trace_path, case_id=case_id, run_id=run_id)
    trace.add("run_started", instruction=instruction, mode="minimal")
    storage = build_storage("memory")
    checkpoint = CheckpointManager(storage)
    session = Session(
        user_id="eval-user",
        conversation_id=f"eval-{case_id}",
    )
    counted_llm = CountingLLM(llm, trace)
    runner = AgentOnceRun(
        counted_llm,
        ToolRegistry(),
        context_builder=ContextBuilder("EVAL"),
        hooks=CompositeHook([SidecarHook(trace)]),
        config=AgentConfig(max_iterations=2),
        checkpoint=checkpoint,
    )
    with _disable_second_opinion_judge():
        previous_judge_threshold = os.environ.get("JUDGE_MIN_CONFIDENCE")
        os.environ["JUDGE_MIN_CONFIDENCE"] = "2"
        try:
            answer = await runner.run(
                session,
                instruction,
                suppress_checkpoint=False,
                inquiry_read_only=False,
            )
            calls = counted_llm.calls
            trace.add(
                "run_finished",
                answer=answer,
                llm_calls=calls,
                stage_count=0,
                tool_count=0,
            )
            return MinimalAgentResult(
                answer=answer,
                llm_calls=calls,
                tool_calls=0,
            )
        finally:
            if previous_judge_threshold is None:
                os.environ.pop("JUDGE_MIN_CONFIDENCE", None)
            else:
                os.environ["JUDGE_MIN_CONFIDENCE"] = previous_judge_threshold
            await storage.close()
