"""Deterministic run-level policy for conversational short-video tasks.

This layer intentionally does not ask a model to interpret safety-critical
workflow flags such as "direct output", "do not research", or "music later".
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any, Iterator, Mapping, Sequence


_DIRECT_PATTERNS = (
    r"全自动",
    r"直接出片",
    r"直接生成",
    r"直接执行",
    r"马上执行",
    r"现在执行",
    r"立即执行",
    r"按这个执行",
    r"照这个执行",
    r"按这个做",
    r"就按这个",
    r"开始执行",
    r"开始制作",
    r"不用给我看.{0,8}分镜",
    r"不要给我看.{0,8}分镜",
    r"跳过.{0,8}分镜",
    r"无需.{0,8}分镜",
)
_NO_QUESTION_PATTERNS = (
    r"(?:不要|不用|别|无需).{0,6}(?:问|询问|确认|弹窗|选项)",
    r"(?:我|用户).{0,4}(?:已经?|都)(?:确认|决定|说过了)",
    r"(?:你|系统).{0,8}(?:自己决定|自己判断|自行决定|按最佳|按你的判断)",
)
_CHOICE_REQUEST_PATTERNS = (
    r"(?:让我|由我|给我|我要|我想).{0,8}(?:选|挑|选择).{0,10}"
    r"(?:音乐|配乐|字体|音色|旁白|声音)",
    r"(?:音乐|配乐|字体|音色|旁白|声音).{0,10}"
    r"(?:让我|由我|给我).{0,8}(?:选|挑|选择)",
    r"(?:提供|列出|给几个).{0,8}(?:音乐|配乐|字体|音色|旁白|声音).{0,8}(?:选项|选择)",
)
_STORYBOARD_VIEW_PATTERNS = (
    r"(?:先|只).{0,6}(?:给我)?看.{0,6}分镜",
    r"(?:先|只).{0,6}出.{0,6}分镜",
    r"不要.{0,6}(?:直接|马上).{0,6}(?:出片|生成|渲染)",
)
_CREATE_PATTERNS = (
    r"(?:做|制作|生成|出)(?:一|1)?(?:条|个)?[^\n。；]{0,40}(?:片子|短片|视频)",
    r"(?:全自动|直接出片)[^\n。；]{0,80}(?:片子|短片|视频|出片)",
)
_EDIT_PATTERNS = (
    r"剪辑.{0,12}(?:上传|素材|这段|已有|口播|采访)",
    r"(?:上传|已有|这段).{0,12}(?:素材|视频).{0,12}剪辑",
    r"(?:口播|采访).{0,12}(?:素材|视频|粗剪)",
)
_REFERENCE_MATERIAL_PATTERNS = (
    r"(?:参考|模仿|照着|根据).{0,24}(?:上传的?|这条|这段|这个|已有).{0,12}(?:视频|素材|片子)",
    r"(?:参考|模仿|照着).{0,18}(?:节奏|字幕|转场|画面风格|剪辑风格)",
)
_EXISTING_VOICE_PATTERNS = (
    r"(?:给|为|替).{0,30}(?:这条|这个|现有|已有|上面|当前).{0,20}(?:视频|成片|片子).{0,20}(?:配音|加旁白)",
    r"(?:照|按).{0,16}(?:字幕|画面).{0,12}(?:配音|念(?:出来)?)",
    r"(?:不要改|保持).{0,12}(?:画面|视频).{0,16}(?:只|重新).{0,8}(?:配音|加声音)",
    r"(?:开始|我选(?:了)?|就).{0,4}(?:配音|旁白)",
)
_SOURCE_PATTERNS = (
    r"doi",
    r"pmid",
    r"nature",
    r"pnas",
    r"brain",
    r"libet",
    r"nijhawan",
    r"schurger",
    r"schultze",
    r"出处",
    r"来源",
    r"论文",
    r"硬事实",
)
_NO_SEARCH_PATTERNS = (
    r"不要.{0,8}(?:联网|搜索|检索|核查)",
    r"禁止.{0,8}(?:联网|搜索|检索)",
    r"按我给的.{0,12}(?:数字|出处|原文)",
)
_NO_BGM_PATTERNS = (
    r"(?:自己|后期|之后).{0,8}(?:加|配).{0,4}(?:音乐|配乐)",
    r"(?:音乐|配乐).{0,8}(?:自己|后期|之后).{0,4}(?:加|配)",
    r"不要.{0,8}(?:音乐|配乐|音频附件)",
)


def _matches(patterns: Sequence[str], text: str) -> bool:
    return any(re.search(pattern, text, re.I | re.S) for pattern in patterns)


def _duration(text: str) -> float | None:
    patterns = (
        r"(?:全片总长|总长度|总时长|成片时长)\s*[：:]?\s*(\d+(?:\.\d+)?)\s*秒",
        r"做(?:一|1)(?:条|个)\s*(\d+(?:\.\d+)?)\s*秒",
        r"(\d+(?:\.\d+)?)\s*秒.{0,12}(?:横屏|竖屏|方形).{0,8}(?:片子|视频|短片)",
    )
    for pattern in patterns:
        found = re.search(pattern, text, re.I | re.S)
        if found:
            return float(found.group(1))
    return None


def _aspect(text: str) -> str:
    if "横屏" in text or "横向" in text or "16:9" in text:
        return "landscape"
    if "竖屏" in text or "纵向" in text or "9:16" in text:
        return "portrait"
    if "方形" in text or "1:1" in text:
        return "square"
    return ""


@dataclass(frozen=True)
class VideoPolicy:
    is_video: bool = False
    direct_output: bool = False
    hide_storyboard: bool = False
    research_policy: str = "normal"
    bgm_policy: str = "unspecified"
    duration_sec: float | None = None
    aspect: str = ""
    user_facts_provided: bool = False
    existing_voice: bool = False
    reference_material: bool = False
    suppress_questions: bool = False
    allow_choice_questions: bool = False
    skip_confirmations: bool = False
    wants_storyboard: bool = False

    @property
    def research_allowed(self) -> bool:
        return self.research_policy != "none"

    def to_scope(self) -> dict[str, Any]:
        return asdict(self)


def derive_video_policy(
    message: str,
    *,
    go_straight: bool = False,
    attachments: Sequence[str] = (),
) -> VideoPolicy:
    text = str(message or "")
    explicit_direct = bool(go_straight or _matches(_DIRECT_PATTERNS, text))
    duration = _duration(text)
    aspect = _aspect(text)
    editing_request = bool(attachments and _matches(_EDIT_PATTERNS, text))
    reference_material = bool(attachments and _matches(_REFERENCE_MATERIAL_PATTERNS, text))
    existing_voice = _matches(_EXISTING_VOICE_PATTERNS, text)
    create_request = _matches(_CREATE_PATTERNS, text)
    is_video = bool(existing_voice or (
        create_request and not editing_request and not reference_material
    ))
    video_task = bool(
        is_video or editing_request or reference_material
        or (attachments and existing_voice)
    )
    allow_choice_questions = _matches(_CHOICE_REQUEST_PATTERNS, text)
    wants_storyboard = _matches(_STORYBOARD_VIEW_PATTERNS, text)
    force_no_questions = _matches(_NO_QUESTION_PATTERNS, text)
    suppress_questions = bool(
        force_no_questions or (video_task and not allow_choice_questions)
    )
    user_facts = bool(
        _matches(_SOURCE_PATTERNS, text)
        and re.search(r"\d+(?:\.\d+)?\s*(?:ms|毫秒|秒|%|年)", text, re.I)
    )
    research_none = bool(
        is_video and (
            user_facts or _matches(_NO_SEARCH_PATTERNS, text)
        )
    )
    bgm_none = bool(is_video and _matches(_NO_BGM_PATTERNS, text))
    return VideoPolicy(
        is_video=is_video,
        direct_output=bool(
            explicit_direct or (video_task and not wants_storyboard)),
        hide_storyboard=bool(
            explicit_direct or (video_task and not wants_storyboard)),
        research_policy="none" if research_none else "normal",
        bgm_policy="none" if bgm_none else (
            "attachment" if attachments else "unspecified"),
        duration_sec=duration,
        aspect=aspect,
        user_facts_provided=user_facts,
        existing_voice=existing_voice,
        reference_material=reference_material,
        suppress_questions=suppress_questions,
        allow_choice_questions=allow_choice_questions,
        skip_confirmations=bool(explicit_direct or video_task),
        wants_storyboard=wants_storyboard,
    )


def policy_from_scope(scope: Mapping[str, Any] | None) -> VideoPolicy:
    raw = (scope or {}).get("video_policy")
    if not isinstance(raw, Mapping):
        return VideoPolicy()
    allowed = set(VideoPolicy.__dataclass_fields__)
    return VideoPolicy(**{k: raw[k] for k in allowed if k in raw})


_CURRENT: ContextVar[VideoPolicy] = ContextVar("video_run_policy", default=VideoPolicy())


def current_video_policy() -> VideoPolicy:
    return _CURRENT.get()


@contextmanager
def use_video_policy(policy: VideoPolicy) -> Iterator[VideoPolicy]:
    token = _CURRENT.set(policy)
    try:
        yield policy
    finally:
        _CURRENT.reset(token)
