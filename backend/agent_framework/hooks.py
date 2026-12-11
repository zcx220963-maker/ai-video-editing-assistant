"""Hook 可观测生命周期接缝。

对应设计文档「Hook 可观测机制」：AgentHook 定义 Agent 执行链路的关键节点，
CompositeHook 负责把这些节点统一转发给一组 Hook，单个 Hook 异常不影响其它。

除基类与组合器外，本模块还内置两个可复用的观测实现：
- LoggingHook：把每个生命周期节点写成结构化日志（可观测/排障）。
- MetricsHook：累计迭代数、工具调用数、流式块数、起止时延，供快照与指标上报。
需要更多观测（追踪、计费等）只需继承 AgentHook 覆写对应节点，再传给 CompositeHook。
"""

from __future__ import annotations

import contextvars
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .connection_manager import OUTBOUND_TOPIC
from .cost import cost_yuan
from .media_replay import record_rendered_media
from .messages import Message
from .mq import MessageQueue
from .run_state import RunState
from .session import Session
from .storage.db import Cond
from .tool import UnknownToolError

logger = logging.getLogger("agent_framework")

# 工具执行期间暴露当前 Hook 上下文与 Hook 链，供 SpawnTool 等工具触发子 Agent 生命周期节点。
_current_hook_ctx: contextvars.ContextVar[AgentHookContext | None] = contextvars.ContextVar(
    "_current_hook_ctx", default=None
)
_current_hooks: contextvars.ContextVar[AgentHook | None] = contextvars.ContextVar(
    "_current_hooks", default=None
)


@dataclass
class AgentHookContext:
    """一次 AgentOnceRun 期间共享的上下文快照。

    ``state`` 是**跨挂起仍然成立**的那部分事实（批准的计划、已发生的调用、候选计划、
    对账结论、当轮 qa 片段），由 ``_drive`` 从 checkpoint 的指针行恢复、并在每个一致点
    写回——所以续跑之后对账不会从零开始。``extras`` 只放**本轮调用私有**的注入
    （run_id / checkpoint / checkpoint_manager / handover 等），刻意不落盘。
    """

    session: Session
    messages: list[Message] = field(default_factory=list)
    iteration: int = 0
    state: RunState = field(default_factory=RunState)
    extras: dict[str, Any] = field(default_factory=dict)


class AgentHook:
    """Agent 生命周期节点基类，全部默认 no-op。"""

    async def before_iteration(self, context: AgentHookContext) -> None:
        """每轮调用 LLM 之前。"""

    async def on_llm_request(
        self, context: AgentHookContext, messages: list, tools: list,
    ) -> None:
        """一次 LLM 请求即将发出。只允许旁路观测，不得修改请求。"""

    async def on_llm_response(
        self, context: AgentHookContext, response: Any, elapsed: float,
    ) -> None:
        """一次 LLM 调用返回。只允许旁路观测，不得修改响应。"""

    async def on_stream(self, context: AgentHookContext, delta: str) -> None:
        """LLM 流式输出每一段时。"""

    async def on_stream_end(self, context: AgentHookContext, *, resuming: bool) -> None:
        """本次流式输出结束时。"""

    async def after_execute_tools(self, context: AgentHookContext) -> None:
        """工具执行完成之后。"""

    async def on_approval_required(
        self, context: AgentHookContext, calls: list[dict], reason: str = "",
        fallback_options: list[dict] | None = None,
        ask: dict | None = None,
    ) -> None:
        """执行撞上「需人工审批」的工具、或模型主动提问、或需要用户确认编排时。

        ``calls`` 是待批的工具调用描述（主动提问时可以为空）。

        ``fallback_options`` 非空时，是工具返回的可选方案列表（如渲染兜底选项），
        前端据此渲染为选项按钮而非批准/拒绝二选一。

        ``ask`` 非空时是**结构化提问**：``{title, options:[{key,label,description,
        recommended}], allow_custom, preview}``。前端把它渲染成编号选项卡弹窗
        （与截图同一形态），用户选中的 key 作为 decision 回喂。
        ``preview`` 可选，用来在弹窗里附带「编排结果」摘要，供用户看着决定。
        """

    async def on_llm_usage(
        self, context: AgentHookContext, usage: dict[str, int],
    ) -> None:
        """一次 LLM 调用返回的 token 用量。usage = {prompt_tokens, completion_tokens, total_tokens}。"""

    async def on_video_progress(
        self, context: AgentHookContext, *, stage: str, done: int = 0,
        total: int = 0, message: str = "",
    ) -> None:
        """短视频长任务阶段进度。"""

    async def before_tool_call(
        self, context: AgentHookContext, tool_name: str, arguments: dict, *,
        call_id: str = "",
    ) -> None:
        """单个工具即将执行。

        ``call_id`` 是这次调用的编号（模型给的 tool_call_id）：同一批里两个同名调用
        并发跑，只有它能把参数与回执配回同一次调用。
        """

    async def after_tool_call(
        self, context: AgentHookContext, tool_name: str, arguments: dict,
        result: Any, elapsed: float, *, error: Exception | None = None,
        call_id: str = "",
    ) -> None:
        """单个工具执行完成（或出错）。``call_id`` 同 before_tool_call。"""

    async def on_subagent_spawn(self, context: AgentHookContext, task: str) -> None:
        """子 Agent 即将启动。"""

    async def on_subagent_end(self, context: AgentHookContext, task: str, result: str) -> None:
        """子 Agent 执行完成。"""

    def finalize_content(
        self, context: AgentHookContext, content: str | None
    ) -> str | None:
        """最终内容生成后，可修改并返回。"""
        return content

    async def on_run_end(
        self, context: AgentHookContext, status: str, answer: str,
    ) -> None:
        """一次生产 run 收尾。"""

    async def on_run_error(
        self, context: AgentHookContext, error: BaseException,
    ) -> None:
        """一次生产 run 未正常收尾。"""


class CompositeHook(AgentHook):
    """把生命周期节点转发给一组 Hook；async 节点吞掉单个异常并记录日志。"""

    def __init__(self, hooks: list[AgentHook]) -> None:
        self._hooks = list(hooks)
        # `finalize_content` 是同步链式调用：单个 Hook 抛错以前会中断整条收尾链，
        # 让「排在它后面那个改文案的 Hook」直接不执行（R9）。这里逐项兜住并计数，
        # 计数供排障用——静默吞掉异常比抛出去更难查。
        self._finalize_failures = 0

    def add(self, hook: AgentHook) -> None:
        self._hooks.append(hook)

    async def before_iteration(self, context: AgentHookContext) -> None:
        for h in self._hooks:
            try:
                await h.before_iteration(context)
            except QuotaExceeded:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.before_iteration error in %s", type(h).__name__)

    async def on_llm_request(
        self, context: AgentHookContext, messages: list, tools: list,
    ) -> None:
        for h in self._hooks:
            try:
                await h.on_llm_request(context, messages, tools)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "AgentHook.on_llm_request error in %s", type(h).__name__)

    async def on_llm_response(
        self, context: AgentHookContext, response: Any, elapsed: float,
    ) -> None:
        for h in self._hooks:
            try:
                await h.on_llm_response(context, response, elapsed)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "AgentHook.on_llm_response error in %s", type(h).__name__)

    async def on_stream(self, context: AgentHookContext, delta: str) -> None:
        for h in self._hooks:
            try:
                await h.on_stream(context, delta)
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.on_stream error in %s", type(h).__name__)

    async def on_stream_end(self, context: AgentHookContext, *, resuming: bool) -> None:
        for h in self._hooks:
            try:
                await h.on_stream_end(context, resuming=resuming)
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.on_stream_end error in %s", type(h).__name__)

    def finalize_content(
        self, context: AgentHookContext, content: str | None
    ) -> str | None:
        """串接每个 Hook 的输出；**单个 Hook 抛错只记录，不中断收尾链**（R9）。"""
        for h in self._hooks:
            try:
                got = h.finalize_content(context, content)
            except Exception:  # noqa: BLE001  收尾链不能被一个 Hook 打断
                self._finalize_failures += 1
                logger.exception("AgentHook.finalize_content error in %s",
                                 type(h).__name__)
                continue
            content = got
        return content

    async def after_execute_tools(self, context: AgentHookContext) -> None:
        for h in self._hooks:
            try:
                await h.after_execute_tools(context)
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.after_execute_tools error in %s", type(h).__name__)

    async def on_approval_required(
        self, context: AgentHookContext, calls: list[dict], reason: str = "",
        fallback_options: list[dict] | None = None,
        ask: dict | None = None,
    ) -> None:
        for h in self._hooks:
            try:
                await h.on_approval_required(context, calls, reason,
                                            fallback_options=fallback_options, ask=ask)
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.on_approval_required error in %s", type(h).__name__)

    async def on_llm_usage(
        self, context: AgentHookContext, usage: dict[str, int],
    ) -> None:
        for h in self._hooks:
            try:
                await h.on_llm_usage(context, usage)
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.on_llm_usage error in %s", type(h).__name__)

    async def on_video_progress(
        self, context: AgentHookContext, *, stage: str, done: int = 0,
        total: int = 0, message: str = "",
    ) -> None:
        for h in self._hooks:
            try:
                await h.on_video_progress(
                    context, stage=stage, done=done, total=total, message=message)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "AgentHook.on_video_progress error in %s", type(h).__name__)

    async def before_tool_call(
        self, context: AgentHookContext, tool_name: str, arguments: dict, *,
        call_id: str = "",
    ) -> None:
        for h in self._hooks:
            try:
                await h.before_tool_call(context, tool_name, arguments, call_id=call_id)
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.before_tool_call error in %s", type(h).__name__)

    async def after_tool_call(
        self, context: AgentHookContext, tool_name: str, arguments: dict,
        result: Any, elapsed: float, *, error: Exception | None = None,
        call_id: str = "",
    ) -> None:
        for h in self._hooks:
            try:
                await h.after_tool_call(context, tool_name, arguments, result, elapsed,
                                        error=error, call_id=call_id)
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.after_tool_call error in %s", type(h).__name__)

    async def on_subagent_spawn(self, context: AgentHookContext, task: str) -> None:
        for h in self._hooks:
            try:
                await h.on_subagent_spawn(context, task)
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.on_subagent_spawn error in %s", type(h).__name__)

    async def on_subagent_end(self, context: AgentHookContext, task: str, result: str) -> None:
        for h in self._hooks:
            try:
                await h.on_subagent_end(context, task, result)
            except Exception:  # noqa: BLE001
                logger.exception("AgentHook.on_subagent_end error in %s", type(h).__name__)

    async def on_run_end(
        self, context: AgentHookContext, status: str, answer: str,
    ) -> None:
        for h in self._hooks:
            try:
                await h.on_run_end(context, status, answer)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "AgentHook.on_run_end error in %s", type(h).__name__)

    async def on_run_error(
        self, context: AgentHookContext, error: BaseException,
    ) -> None:
        for h in self._hooks:
            try:
                await h.on_run_error(context, error)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "AgentHook.on_run_error error in %s", type(h).__name__)

    def finalize_content(
        self, context: AgentHookContext, content: str | None
    ) -> str | None:
        # 唯一可改内容的节点：串接每个 Hook 的输出。
        # **单个 Hook 抛错只记录，不中断收尾链**（R9）——以前这里没有 try，
        # 排在前面的 Hook 一炸，后面「改文案」的 Hook 就永远不执行。
        for h in self._hooks:
            try:
                got = h.finalize_content(context, content)
            except Exception:  # noqa: BLE001
                self._finalize_failures += 1
                logger.exception("AgentHook.finalize_content error in %s",
                                 type(h).__name__)
                continue
            content = got
        return content


async def emit_video_progress(
    *, stage: str, done: int = 0, total: int = 0, message: str = "",
) -> None:
    """把工具内部的短视频阶段回调转给当前 Agent Hook 链。

    工具执行期间 ``agent.py`` 会把当前上下文和 Hook 链放进 contextvars。
    工具里的同步 ``on_stage`` 回调通过 ``asyncio.create_task`` 调这里，任务会
    继承创建时的上下文，因此不需要把 Agent 内部对象传进媒体管线。
    """
    context = _current_hook_ctx.get()
    hooks = _current_hooks.get()
    if context is None or hooks is None:
        return
    await hooks.on_video_progress(
        context, stage=stage, done=done, total=total, message=message)


# --------------------------------------------------------------------------
# 可复用的观测实现
# --------------------------------------------------------------------------


class LoggingHook(AgentHook):
    """把生命周期节点写成结构化日志，用于可观测与排障。"""

    def __init__(self, logger_: logging.Logger | None = None, level: int = logging.DEBUG) -> None:
        self._log = logger_ or logger
        self._level = level

    async def before_iteration(self, context: AgentHookContext) -> None:
        self._log.log(
            self._level,
            "iter %s start (session=%s, messages=%d)",
            context.iteration,
            context.session.session_id,
            len(context.messages),
        )

    async def on_stream(self, context: AgentHookContext, delta: str) -> None:
        self._log.log(self._level, "stream delta %d chars", len(delta))

    async def on_stream_end(self, context: AgentHookContext, *, resuming: bool) -> None:
        self._log.log(self._level, "stream end (resuming=%s)", resuming)

    async def after_execute_tools(self, context: AgentHookContext) -> None:
        self._log.log(
            self._level,
            "tools done (session=%s, messages=%d)",
            context.session.session_id,
            len(context.messages),
        )


class MetricsHook(AgentHook):
    """累计一次执行的关键指标，暴露 snapshot() 供上报/断言。"""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self.iterations = 0
        self.tool_rounds = 0
        self.stream_chunks = 0
        self.stream_ends = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self._started_at: float | None = None
        self._ended_at: float | None = None

    async def before_iteration(self, context: AgentHookContext) -> None:
        if self._started_at is None:
            self._started_at = self._clock()
        self.iterations += 1

    async def on_stream(self, context: AgentHookContext, delta: str) -> None:
        self.stream_chunks += 1

    async def on_stream_end(self, context: AgentHookContext, *, resuming: bool) -> None:
        self.stream_ends += 1

    async def after_execute_tools(self, context: AgentHookContext) -> None:
        self.tool_rounds += 1

    async def on_llm_usage(
        self, context: AgentHookContext, usage: dict[str, int],
    ) -> None:
        self.prompt_tokens += usage.get("prompt_tokens", 0)
        self.completion_tokens += usage.get("completion_tokens", 0)
        self.total_tokens += usage.get("total_tokens", 0)

    def finalize_content(
        self, context: AgentHookContext, content: str | None
    ) -> str | None:
        self._ended_at = self._clock()
        return content

    def snapshot(self) -> dict[str, Any]:
        elapsed = None
        if self._started_at is not None and self._ended_at is not None:
            elapsed = self._ended_at - self._started_at
        return {
            "iterations": self.iterations,
            "tool_rounds": self.tool_rounds,
            "stream_chunks": self.stream_chunks,
            "stream_ends": self.stream_ends,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "elapsed": elapsed,
        }


class OutboundStreamHook(AgentHook):
    """文档数据流的「流式拦截 → MQ OutBound」节点。

    on_stream 每收到一段 LLM delta，就以 key=session_id 发布 delta 消息到
    OutBound topic；Connection Manager 消费后按 session_id 找回对应 Web
    连接推送（见 connection_manager.py）。on_stream_end 发结束标记，供前
    端区分两轮流式输出。run_id 来自 ctx.extras，用于前端聚合同一次执行。
    """

    def __init__(self, mq: MessageQueue, *, topic: str = OUTBOUND_TOPIC) -> None:
        self._mq = mq
        self._topic = topic

    async def on_stream(self, context: AgentHookContext, delta: str) -> None:
        session_id = context.session.session_id
        await self._mq.publish(
            self._topic,
            session_id,
            {
                "type": "delta",
                "session_id": session_id,
                "run_id": context.extras.get("run_id"),
                "iteration": context.iteration,
                "text": delta,
            },
        )

    async def on_stream_end(self, context: AgentHookContext, *, resuming: bool) -> None:
        session_id = context.session.session_id
        await self._mq.publish(
            self._topic,
            session_id,
            {
                "type": "stream_end",
                "session_id": session_id,
                "run_id": context.extras.get("run_id"),
                "iteration": context.iteration,
                "resuming": resuming,
            },
        )


_VIDEO_STAGE_RANGES: dict[str, tuple[int, int]] = {
    "plan": (0, 8),
    "voice": (8, 18),
    "scenes": (18, 70),
    "audit": (70, 84),
    "audio": (84, 88),
    "render": (88, 96),
    "mux": (96, 98),
    "upload": (98, 100),
    "preview": (100, 100),
    "done": (100, 100),
}


def _video_progress_percent(stage: str, done: int, total: int) -> float:
    base = stage.removesuffix("_failed")
    low, high = _VIDEO_STAGE_RANGES.get(base, (0, 100))
    if low == high:
        return float(low)
    if total <= 0:
        return float(low)
    ratio = max(0.0, min(1.0, float(done) / float(total)))
    return round(max(low, min(high, low + (high - low) * ratio)), 1)


class VideoProgressHook(AgentHook):
    """短视频阶段进度 → MQ OutBound → 前端聊天窗进度条。"""

    def __init__(self, mq: MessageQueue, *, topic: str = OUTBOUND_TOPIC) -> None:
        self._mq = mq
        self._topic = topic

    async def on_video_progress(
        self, context: AgentHookContext, *, stage: str, done: int = 0,
        total: int = 0, message: str = "",
    ) -> None:
        session_id = context.session.session_id
        stage = str(stage or "unknown")
        done = max(0, int(done or 0))
        total = max(0, int(total or 0))
        failed = stage == "failed" or stage.endswith("_failed")
        await self._mq.publish(
            self._topic,
            session_id,
            {
                "type": "video_progress",
                "session_id": session_id,
                "run_id": context.extras.get("run_id"),
                "stage": stage,
                "done": done,
                "total": total,
                "percent": _video_progress_percent(stage, done, total),
                "message": str(message or ""),
                "failed": failed,
            },
        )


class ApprovalHook(AgentHook):
    """HITL：撞上「需人工审批」的工具、或模型主动提问时 → MQ OutBound 一条交互帧。

    前端据此弹出选项卡；用户的选择经 ``action.op="approve"`` 回到 consumer，
    再从挂起的 checkpoint 续跑（见 ``agent.AgentOnceRun.approve``）。

    帧里的 ``ask`` 是这一轮加的**结构化提问**（可选）：``title`` 是问题本身，
    ``options[]`` 是编号可选项，``allow_custom`` 表示还允许用户自己写一条。
    没有 ``ask`` 时，前端退回原来的「批准 / 拒绝 + fallback_options」形态——
    两种形态都在用同一个弹窗组件，所以老路径不会被砍掉。
    """

    def __init__(self, mq: MessageQueue, *, topic: str = OUTBOUND_TOPIC) -> None:
        self._mq = mq
        self._topic = topic

    async def on_approval_required(
        self, context: AgentHookContext, calls: list[dict], reason: str = "",
        fallback_options: list[dict] | None = None,
        ask: dict | None = None,
    ) -> None:
        session_id = context.session.session_id
        payload: dict = {
            "type": "approval",
            "session_id": session_id,
            "run_id": context.extras.get("run_id"),
            "calls": calls,
            "reason": reason,
            "fallback_options": fallback_options or [],
        }
        if ask:
            payload["ask"] = ask
        await self._mq.publish(self._topic, session_id, payload)


class QuotaExceeded(Exception):
    """用户在配额窗口内的 token 用量超限。Agent 收到后以此收尾，不再调 LLM。

    文案必须自带出路，不能只报数：真机就撞在「刷新页面再跑，还是这句」——配额是**服务端按
    身份算的滑动窗口**，与浏览器状态无关，所以刷新、换会话、重开标签页都动不了它。用户看得见的
    出路只有两条：等窗口把最早那笔滚出去（这里算给他看时刻），或在页面「设置 → 配额」改上限
    （保存即生效，不重启任何进程）。
    """

    def __init__(self, user_id: str, used: int, limit: int, window_label: str, *,
                 source: str = "", frees_at: datetime | None = None,
                 in_minutes: int | None = None) -> None:
        self.user_id = user_id
        self.used = used
        self.limit = limit
        self.window_label = window_label
        self.source = source
        self.frees_at = frees_at
        self.in_minutes = in_minutes
        parts = [f"配额已用尽：{user_id} 在{window_label}内已用 {used} token，"
                 f"上限 {limit}"]
        if source:
            parts.append(f"（上限来源：{source}）")
        parts.append(
            "。这不是渲染失败，也不是页面状态——被拦的是「下一次问模型」，"
            "已经花掉的账退不回来；**刷新页面、换会话、重开标签页都不会让额度回来**。")
        if frees_at is not None:
            when = frees_at.astimezone(timezone.utc).strftime("%m-%d %H:%M UTC")
            countdown = f"，约 {in_minutes} 分钟后" if in_minutes is not None else ""
            parts.append(f"窗口是滑动的：最早那笔在 {when}{countdown}滚出窗口，额度自动回落。")
        else:
            parts.append("窗口是滑动的，最早的用量会随时间滚出窗口。")
        parts.append(
            "要立刻继续，去页面「设置 → 配额」把上限改大或填 0（0 = 只记账、不拦截），"
            "保存即生效，两个服务都不用重启。")
        super().__init__("".join(parts))


class UsageHook(AgentHook):
    """把每次 LLM 调用的 token 用量落 token_usage 表（配额观测 + 成本核算的数据源）。"""

    def __init__(self, db: Any, *, model: str = "") -> None:
        self._db = db
        self._model = model

    async def on_llm_usage(
        self, context: AgentHookContext, usage: dict[str, int],
    ) -> None:
        sid = context.session.session_id
        user_id = context.session.user_id
        run_id = context.extras.get("run_id") or ""
        # 这一次实际用的模型（按用户现解析，客户端写进 usage）优先；构造时给的只是缺省。
        model = str(usage.get("model") or self._model or "")
        await self._db.insert("token_usage", {
            "user_id": user_id,
            "session_id": sid,
            "run_id": run_id,
            "model": model,
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
            "cache_hit_tokens": usage.get("cache_hit_tokens"),
            "cache_miss_tokens": usage.get("cache_miss_tokens"),
            "cost_yuan": round(cost_yuan(usage, model=model), 6),
        })


def _as_dt(value: Any) -> datetime | None:
    """把 token_usage.created_at 归一成 aware datetime（PG 给 datetime，替身可能给 epoch）。"""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _window_label(seconds: int) -> str:
    if seconds >= 3600:
        return f"{seconds // 3600} 小时"
    return f"{seconds} 秒"


async def quota_status(db: Any, user_id: str, *, limit: int,
                       window: int) -> dict[str, Any]:
    """一个身份在当前窗口内的配额账（设置页与拦截文案共用同一份算法）。

    `frees_at` 只在**已经超限**时给：把窗口内这摞账单按时间升序累加，累到「刚好把
    超出部分挤出去」的那一笔，它的 created_at + window 就是额度重新够用的最早时刻——
    窗口是滑动的，谁都不知道要等多久这件事，报个数比报「等一天」有用。
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=window)
    rows = await db.select(
        "token_usage",
        where=[Cond("user_id", "eq", user_id), Cond("created_at", "ge", cutoff)],
    )
    used = sum(int(r.get("total_tokens") or 0) for r in rows)
    out: dict[str, Any] = {
        "user_id": user_id, "used": used, "calls": len(rows),
        "limit": limit, "window_sec": window, "window_label": _window_label(window),
        "blocking": limit > 0,
        "remaining": None if limit <= 0 else max(0, limit - used),
        "frees_at": None, "frees_in_minutes": None,
    }
    if limit > 0 and used >= limit:
        need = used - limit + 1
        timed = [(dt, int(r.get("total_tokens") or 0))
                 for r in rows if (dt := _as_dt(r.get("created_at"))) is not None]
        timed.sort(key=lambda x: x[0])
        acc = 0
        for dt, tokens in timed:
            acc += tokens
            if acc >= need:
                frees_at = dt + timedelta(seconds=window)
                out["frees_at"] = frees_at.isoformat()
                out["frees_in_minutes"] = max(
                    0, int((frees_at - now).total_seconds() // 60))
                break
    return out


class QuotaHook(AgentHook):
    """每轮调 LLM 之前按**当前身份**查近 window 秒的用量合计，超 limit 抛 QuotaExceeded。

    上限与窗口都是热读的（页面「设置」→ 环境变量 → 启动参数），所以用户改完不用重启任何进程；
    这一层曾经只在构造时读一次 env，于是「超限了怎么办」只有改编排文件 + 重建容器一条路，
    而页面上那句报错连这条都没告诉用户。

    limit<=0 表示不拦截（默认），UsageHook 仍照常落账。查询走 token_usage(user_id, created_at)
    索引，单行聚合，开销可忽略。
    """

    def __init__(self, db: Any, *, limit: int = 0, window: int = 86400) -> None:
        self._db = db
        self.limit = limit          # 启动参数层的回落位
        self.window = window

    async def before_iteration(self, context: AgentHookContext) -> None:
        from .secrets import resolve_quota
        user_id = context.session.user_id
        limit, window, source = await resolve_quota(
            user_id, default_limit=self.limit, default_window=self.window)
        if limit <= 0:
            return
        st = await quota_status(self._db, user_id, limit=limit, window=window)
        if st["used"] >= limit:
            raise QuotaExceeded(user_id, st["used"], limit, _window_label(window),
                                source=source, frees_at=_as_dt(st["frees_at"]),
                                in_minutes=st["frees_in_minutes"])


def _find_media(obj: Any) -> dict[str, Any] | None:
    """递归在工具结果 JSON 里找带 media_url 的 dict（mock / 远程打包契约都适用）。

    判据 scheme 无关：真链路是 MinIO presigned ``http(s)://``，离线替身是 ``memory://``。
    """
    if isinstance(obj, dict):
        url = obj.get("media_url")
        if isinstance(url, str) and "://" in url:
            return obj
        for v in obj.values():
            hit = _find_media(v)
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = _find_media(v)
            if hit:
                return hit
    return None


def _evidence_view(raw: Any) -> list[dict[str, Any]]:
    """渲染产物里的证据账 → 卡片用的最小形状（主张 / 级别 / 验没验）。

    只挑这三样：`proof`（怎么验的）在工具结果里模型已经读过一份，卡片不复述全文；
    用户在界面上要的是「这一条到底验过没有」这一眼。
    """
    out: list[dict[str, Any]] = []
    for e in (raw if isinstance(raw, list) else []):
        if not isinstance(e, dict) or not e.get("claim"):
            continue
        out.append({"claim": str(e["claim"]),
                    "label": str(e.get("label") or e.get("level") or ""),
                    "verified": str(e.get("status") or "") == "verified"})
    return out


class MediaCardHook(AgentHook):
    """after_execute_tools 观测节点 → 成片播放卡片回投 MQ OutBound。

    工具（render_video，本地 mock 或远程 Storyline）结果 JSON 中只要出现
    media_url，就以 type=media 发布到 OutBound topic；Connection Manager
    按 session_id 找回对应会话窗口，前端据此渲染 <video> 播放卡片。
    不依赖 LLM 在最终回答里复述链接——链路确定性由 Hook 保证。
    """

    def __init__(self, mq: MessageQueue, *, topic: str = OUTBOUND_TOPIC,
                 storage: Any = None) -> None:
        self._mq = mq
        self._topic = topic
        self._storage = storage

    async def _persist_media_now(
        self,
        context: AgentHookContext,
        *,
        item: dict[str, Any],
        evidence: list[dict[str, Any]],
        object_key: str,
        artifact_id: Any,
    ) -> bool:
        """成片成功时立即落一条历史消息，不等待最终 answer。"""
        storage = self._storage
        session = context.session
        if storage is None or not session.user_id or not session.conversation_id:
            return False
        title = str(item.get("title") or "")
        body = f"成片已生成：{title}" if title else "成片已生成"
        film_id = str(item.get("film_id") or "")
        card = {
            "type": "media",
            "title": title,
            "duration": item.get("duration"),
            "hitmap": bool(item.get("hitmap")),
            "artifact_id": artifact_id,
            "film_id": film_id,
            "voice_failed_shots": item.get("voice_failed_shots") or [],
            "video_object_key": object_key,
        }
        if evidence:
            card["evidence"] = evidence
        try:
            await storage.conversations.ensure(
                session.user_id, session.conversation_id)
            await storage.messages.append(
                session.user_id,
                session.conversation_id,
                "assistant",
                content=body,
                qa={"parts": [card, {"type": "answer", "content": body}]},
            )
            await storage.conversations.touch(
                session.user_id, session.conversation_id)
            return True
        except Exception:
            logger.warning(
                "成片卡即时落库失败，退回最终答复时落库", exc_info=True)
            return False

    async def after_execute_tools(self, context: AgentHookContext) -> None:
        session_id = context.session.session_id
        seen: set[str] = context.extras.setdefault("_media_urls_pushed", set())
        for msg in context.messages:
            if msg.get("role") != "tool":
                continue
            content = msg.get("content")
            if not isinstance(content, str) or '"media_url"' not in content:
                continue
            try:
                data = json.loads(content)
            except json.JSONDecodeError:
                continue
            item = _find_media(data)
            if not item or item["media_url"] in seen:
                continue
            seen.add(item["media_url"])
            # 证据分级（真节点在终态产物里带一份）：卡片要说清哪几条是机器算过/抽帧看过、
            # 哪几条压根没验。没有这个字段的链路（离线替身、旧数据）不硬造一条空账。
            evidence = _evidence_view(item.get("evidence"))
            film_id = str(
                item.get("film_id")
                or (data.get("film_id") if isinstance(data, dict) else "")
                or ""
            )
            frame = {
                "type": "media",
                "session_id": session_id,
                "run_id": context.extras.get("run_id"),
                "media_url": item["media_url"],
                "title": item.get("title") or "",
                "duration": item.get("duration"),
                "film_id": film_id,
                "voice_failed_shots": item.get("voice_failed_shots") or [],
                # 前端「选区改」按钮的开关：两条剪辑链的终态都带 hitmap（屏幕上这一块 /
                # 时间线上这一段 ↔ 出片时量好的那份凭据）。没有表就只能整片重做，
                # 按钮摆上去点了也是 404——所以判据从产物里带出来，不由前端猜。
                "artifact_id": data.get("artifact_id") if isinstance(data, dict) else None,
                "hitmap": bool(item.get("hitmap")),
            }
            if evidence:
                frame["evidence"] = evidence
            await self._mq.publish(self._topic, session_id, frame)
            # 除了当轮回投，再落一条**持久链接**到本轮 assistant 行的 qa.parts（README §6）：
            # media_url 是会过期的 presigned 直链，不能当持久键；用渲染的对象键（真节点回在
            # video 字段）+ artifact_id 才是稳定指针，读取历史时再现签一条直链。
            object_key = item.get("video")
            if isinstance(object_key, str) and object_key:
                persisted = await self._persist_media_now(
                    context,
                    item=item,
                    evidence=evidence,
                    object_key=object_key,
                    artifact_id=(data.get("artifact_id")
                                 if isinstance(data, dict) else None),
                )
                if not persisted:
                    record_rendered_media({
                        "artifact_id": (data.get("artifact_id")
                                        if isinstance(data, dict) else None),
                        "video_object_key": object_key,
                        "title": item.get("title") or "",
                        "duration": item.get("duration"),
                        "film_id": film_id,
                        "voice_failed_shots": item.get("voice_failed_shots") or [],
                        "hitmap": bool(item.get("hitmap")),
                        **({"evidence": evidence} if evidence else {}),
                    })

def _truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "…"


def _render_view(result: Any) -> dict[str, Any] | None:
    """工具结果里的渲染任务视图（``render`` 映射）单独摘出来，别跟着 result 一起截断。

    render_video 的结果把 ``render`` 块排在 presigned 直链之后，``_truncate(result, 600)``
    正好把它削掉——前端进度条拿不到起步的那一帧（真机：整条渲染链路跑完，聊天窗一根进度条
    都没出现）。摘出来只带四个进度字段，帧体积不因此涨起来。
    """
    data = result
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return None
    if not isinstance(data, dict):
        return None
    view = data.get("render")
    if not isinstance(view, dict):
        return None
    out = {"artifact_id": data.get("artifact_id") or view.get("artifact_id") or ""}
    for key in ("status", "stage", "percent", "error"):
        if view.get(key) is not None:
            out[key] = view[key]
    return out if out.get("status") else None


def _safe_json(obj: Any) -> Any:
    try:
        json.dumps(obj)
        return obj
    except (TypeError, ValueError):
        return str(obj)


class ToolTraceHook(AgentHook):
    """工具调用追踪 → MQ OutBound → 前端实时展示。

    before_tool_call 发布 type=tool_call，after_tool_call 发布 type=tool_result，
    on_subagent_spawn / on_subagent_end 发布子 Agent 生命周期标记。
    子 Agent 场景下通过 session_override 把子 Agent 的工具调用回投到父会话窗口。
    """

    def __init__(self, mq: MessageQueue, *, topic: str = OUTBOUND_TOPIC) -> None:
        self._mq = mq
        self._topic = topic
        self.session_override: str | None = None

    def _sid(self, context: AgentHookContext) -> str:
        return self.session_override or context.session.session_id

    async def before_tool_call(
        self, context: AgentHookContext, tool_name: str, arguments: dict, *,
        call_id: str = "",
    ) -> None:
        sid = self._sid(context)
        await self._mq.publish(
            self._topic, sid,
            {
                "type": "tool_call",
                "session_id": sid,
                "run_id": context.extras.get("run_id"),
                "iteration": context.iteration,
                "tool": tool_name,
                "call_id": call_id,
                "arguments": _safe_json(arguments),
            },
        )

    async def after_tool_call(
        self, context: AgentHookContext, tool_name: str, arguments: dict,
        result: Any, elapsed: float, *, error: Exception | None = None,
        call_id: str = "",
    ) -> None:
        sid = self._sid(context)
        await self._mq.publish(
            self._topic, sid,
            {
                "type": "tool_result",
                "session_id": sid,
                "run_id": context.extras.get("run_id"),
                "iteration": context.iteration,
                "tool": tool_name,
                "call_id": call_id,
                # 注册表里没有这个工具 = 调用从未打到后端。前端拿它决定这一步该不该
                # 记进剪辑进度：规划轮挡下的一次试差不算「剪辑受阻」。
                "invoked": not isinstance(error, UnknownToolError),
                "elapsed": round(elapsed, 3),
                "ok": error is None,
                "error": str(error) if error else None,
                "result": _truncate(str(result), 600),
                # 渲染进度字段独立带上：result 截断后前端仍要能起步（见 _render_view）。
                "render": _render_view(result),
            },
        )

    async def on_subagent_spawn(self, context: AgentHookContext, task: str) -> None:
        sid = self._sid(context)
        await self._mq.publish(
            self._topic, sid,
            {
                "type": "subagent_spawn",
                "session_id": sid,
                "run_id": context.extras.get("run_id"),
                "task": _truncate(task, 200),
            },
        )

    async def on_subagent_end(self, context: AgentHookContext, task: str, result: str) -> None:
        sid = self._sid(context)
        await self._mq.publish(
            self._topic, sid,
            {
                "type": "subagent_end",
                "session_id": sid,
                "run_id": context.extras.get("run_id"),
                "task": _truncate(task, 200),
                "result": _truncate(result, 300),
            },
        )
