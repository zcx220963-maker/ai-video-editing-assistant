"""Small pure helpers extracted from the simple-film kernel."""

from __future__ import annotations

import hashlib
import re
from typing import Any

ASPECTS = ("portrait", "landscape", "square")
DEFAULT_FPS = 30

_FENCE_RE = re.compile(r"```(?:tsx|ts|jsx|javascript|typescript)\s*\n(.*?)```", re.S)
_ANY_FENCE_RE = re.compile(r"```[a-zA-Z]*\s*\n(.*?)```", re.S)


def extract_code(text: str) -> str:
    blocks = [b.strip() for b in _FENCE_RE.findall(text or "") if b.strip()]
    if not blocks:
        blocks = [b.strip() for b in _ANY_FENCE_RE.findall(text or "") if b.strip()]
    if blocks:
        return max(blocks, key=len)
    raw = (text or "").strip()
    at = raw.find("import ")
    return raw[at:].strip() if at >= 0 else ""


def clamp_seconds(value: Any, *, default: float = 6.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    return max(2.0, min(300.0, number))


def norm_aspect(value: Any) -> str:
    aspect = str(value or "").strip().lower()
    return aspect if aspect in ASPECTS else "portrait"


def frames_of(seconds: float, fps: int) -> int:
    return max(1, int(round(float(seconds) * int(fps))))


def props_of(seconds: float, aspect: str, fps: int = DEFAULT_FPS) -> dict[str, Any]:
    return {"durationInFrames": frames_of(seconds, fps), "fps": int(fps),
            "aspect": norm_aspect(aspect), "text": ""}


def cache_key(code: str, *, aspect: str, fps: int, frames: int) -> str:
    raw = f"{aspect}|{fps}|{frames}|{code}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]
