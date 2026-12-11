# -*- coding: utf-8 -*-
"""咨询轮硬策略：只回答，不执行有副作用的工具。

能力清单、概念解释、「为什么」「怎么做」「还有别的吗」这类消息可能在历史里
顺带出现“做一条视频”等示例词。模型或文本守卫一旦误判，就可能调用生成工具。
这里不猜模型意图，而是在工具面直接移除所有 ``read_only=False`` 的工具。
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator


#: 明确要求执行的动作。带“我”的委托、量词命令或开始执行才算。
_ACTION_REQUEST = re.compile(
    r"(?:帮|给|替|为)我.{0,12}(?:做|剪|生成|制作|创作|渲染|导出|修改|重做|上传|配音)"
    r"|(?:做|剪|生成|制作|创作|渲染|导出|修改|重做|上传)"
    r"(?:一|1|这|那|个|条|段|部|成|完|下|吧)"
    r"|直接(?:出片|执行|开始|生成)"
    r"|(?:开始|继续)(?:做|剪|配音|渲染|执行|生成)"
    r"|(?:请|麻烦).{0,12}(?:做|剪|生成|制作|创作|渲染|导出|修改|重做|上传)"
    r"|重新(?:做|剪|生成|制作|创作|配音|渲染|导出|修改|重做)"
    r"|(?:返回|发|导出|下载|保存|打开|上传).{0,20}(?:视频|工程|链接|文件|素材|给我|发我)"
    r"|(?:把|将).{0,20}(?:改|换|调|剪|生成|制作|创作|重做|重配|删除|上传|导出|返回|发)"
    r"|(?:第\s*\d+\s*镜|字幕|配音|配乐|音乐|画面|时长|版本|视频)"
    r".{0,20}(?:改|换|调|重做|重配|删|加|缩短|延长|提高|降低|返回|导出|下载)"
    r"|(?:换|改|调)(?:一个|一首|一版|一下|成|为)"
    r"|(?:我选了|就用|按这个|选这个|确认执行|执行计划)",
    re.I | re.S,
)

#: 纯咨询的典型形状。问号、疑问词、能力询问都属于这一类。
_INQUIRY = re.compile(
    r"(?:你会|你能|可以做|有什么|有哪些|几个|分别|是什么|什么意思|为什么|怎么|如何|"
    r"是否|能不能|可不可以|区别|介绍|解释|还有别|还有吗|吗[?？]?|[?？])",
    re.I | re.S,
)


@dataclass(frozen=True)
class InquiryPolicy:
    read_only: bool = False
    reason: str = ""


def derive_inquiry_policy(message: str, *, go_straight: bool = False) -> InquiryPolicy:
    text = str(message or "").strip()
    if not text:
        return InquiryPolicy(True, "没有明确执行命令：本轮只允许只读工具")
    if go_straight or _ACTION_REQUEST.search(text):
        return InquiryPolicy()
    reason = ("咨询/说明请求：本轮只允许只读工具" if _INQUIRY.search(text)
              else "未检测到明确执行命令：本轮只允许只读工具")
    return InquiryPolicy(True, reason)


_CURRENT: ContextVar[InquiryPolicy] = ContextVar(
    "inquiry_policy", default=InquiryPolicy())


def current_inquiry_policy() -> InquiryPolicy:
    return _CURRENT.get()


@contextmanager
def use_inquiry_policy(policy: InquiryPolicy) -> Iterator[InquiryPolicy]:
    token = _CURRENT.set(policy)
    try:
        yield policy
    finally:
        _CURRENT.reset(token)


def read_only_registry(registry: Any, *, user_id: str = "") -> Any:
    """从注册表构造只读子集；Agent 与崩溃恢复共用同一份实现。"""
    from .tool import ToolRegistry

    subset = ToolRegistry()
    for name in sorted(registry.tool_names):
        tool = registry.get(name, user_id=user_id or None)
        if tool is not None and tool.read_only:
            subset.register(tool)
    subset.set_approval(registry.approvals())
    subset.unknown_tool_hint = (
        "本轮是咨询/说明请求，只提供只读工具。不要生成、修改、渲染、上传或删除任何内容；"
        "直接回答用户的问题。"
    )
    return subset
