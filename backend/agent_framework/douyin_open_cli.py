"""Official ``douyin-open-cli`` adapter.

The official CLI exposes account authorization, published-video listing, favorites,
and high-quality work text.  It does not return a video/audio byte stream for an
arbitrary public share link.  Keep that distinction explicit so callers never treat
text lookup as a successful media download.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlparse

CLI_PATH_ENV = "DOUYIN_OPEN_CLI_PATH"
AUTH_DIR_ENV = "DOUYIN_OPEN_CLI_AUTH_DIR"
DEFAULT_TIMEOUT_SEC = 20.0
DEFAULT_MAX_OUTPUT_BYTES = 2 * 1024 * 1024

_SAFE_ENV_KEYS = (
    "APPDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "LOCALAPPDATA",
    "PATH",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "USERNAME",
    "USERPROFILE",
    "WINDIR",
    AUTH_DIR_ENV,
)

_VIDEO_ID_PATH = re.compile(
    r"/(?:share/)?video/(?P<video_id>[1-9][0-9]{5,})"
    r"(?=[/?#\s，。；！？、）】]|$)",
    re.I,
)
_VIDEO_ID_QUERY = re.compile(
    r"(?:modal_id|aweme_id|item_id|itemId|video_id)=([1-9][0-9]{5,})", re.I)
_VIDEO_ID_JSON = re.compile(
    r'["\'](?:aweme_id|item_id|itemId|video_id)["\']\s*:\s*["\']?([1-9][0-9]{5,})',
    re.I)

Runner = Callable[
    [str, tuple[str, ...], float, int],
    Awaitable[tuple[int, str, str]],
]


class DouyinCliError(Exception):
    """Stable adapter error; never include credentials or full command output."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def is_douyin_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host == "douyin.com" or host.endswith(".douyin.com")


def extract_douyin_video_id(value: str) -> str:
    """Extract an item ID from a public URL/page text without guessing arbitrary IDs."""
    text = str(value or "")
    parsed = urlparse(text)
    if parsed.hostname:
        match = _VIDEO_ID_PATH.search(parsed.path)
        if match:
            return match.group("video_id")
        for key in ("modal_id", "aweme_id", "item_id", "itemId", "video_id"):
            candidate = (parse_qs(parsed.query).get(key) or [""])[0]
            if re.fullmatch(r"[1-9][0-9]{5,}", candidate or ""):
                return candidate
    match = _VIDEO_ID_PATH.search(text)
    if match:
        return match.group("video_id")
    match = _VIDEO_ID_QUERY.search(text)
    if match:
        return match.group(1)
    match = _VIDEO_ID_JSON.search(text)
    return match.group(1) if match else ""


def extract_high_quality_text(payload: Any, *, limit: int = 4000) -> str:
    """Find the official ``high_quality_text`` field without recursive fuzzing."""
    stack = [payload]
    seen = 0
    while stack and seen < 500:
        seen += 1
        current = stack.pop()
        if isinstance(current, dict):
            value = current.get("high_quality_text")
            if isinstance(value, str):
                return value.strip()[:limit]
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return ""


def find_executable(explicit: str | os.PathLike[str] | None = None) -> str:
    """Resolve one stable CLI installation path.

    ``DOUYIN_OPEN_CLI_PATH`` takes precedence, followed by PATH and the documented
    Windows per-user install location.
    """
    if explicit:
        chosen = Path(explicit).expanduser()
        if chosen.is_file():
            return str(chosen.resolve())
        raise DouyinCliError(
            "DOUYIN_CLI_NOT_FOUND",
            f"指定的 douyin-open-cli 不存在：{chosen}",
        )
    env_path = os.environ.get(CLI_PATH_ENV, "").strip()
    if env_path:
        chosen = Path(env_path).expanduser()
        if chosen.is_file():
            return str(chosen.resolve())
        raise DouyinCliError(
            "DOUYIN_CLI_NOT_FOUND",
            f"{CLI_PATH_ENV} 指向的文件不存在：{chosen}",
        )
    candidates: list[Path] = []
    on_path = shutil.which("douyin-open-cli")
    if on_path:
        candidates.append(Path(on_path))
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(
            Path(local_app_data) / "douyin-open-cli" / "bin" /
            "douyin-open-cli.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate.resolve())
    raise DouyinCliError(
        "DOUYIN_CLI_NOT_FOUND",
        "未找到 douyin-open-cli；请安装官方 CLI 或设置 "
        f"{CLI_PATH_ENV} 为可执行文件绝对路径。",
    )


def _safe_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}
    env.setdefault("METRICS_LOG_LEVEL", "none")
    return env


async def _default_runner(
    executable: str,
    args: tuple[str, ...],
    timeout: float,
    max_output_bytes: int,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        executable,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_safe_env(),
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise DouyinCliError(
            "DOUYIN_CLI_TIMEOUT",
            f"douyin-open-cli 在 {timeout:g} 秒内未完成。",
        ) from None
    if len(stdout_b) > max_output_bytes or len(stderr_b) > max_output_bytes:
        raise DouyinCliError(
            "DOUYIN_CLI_OUTPUT_TOO_LARGE",
            "douyin-open-cli 输出超过安全上限。",
        )
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8-sig", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


class DouyinOpenCli:
    """Small, timeout-bounded adapter around the official executable."""

    def __init__(
        self,
        executable: str | os.PathLike[str] | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        runner: Runner | None = None,
    ) -> None:
        self._explicit_executable = str(executable) if executable else None
        self.timeout = max(1.0, float(timeout))
        self.max_output_bytes = max(4096, int(max_output_bytes))
        self._runner = runner or _default_runner

    @property
    def executable(self) -> str:
        return find_executable(self._explicit_executable)

    async def run_json(self, *args: str) -> dict[str, Any]:
        executable = self.executable
        try:
            code, stdout, stderr = await self._runner(
                executable,
                tuple(args),
                self.timeout,
                self.max_output_bytes,
            )
        except DouyinCliError:
            raise
        except Exception as exc:  # noqa: BLE001 - adapter boundary
            raise DouyinCliError(
                "DOUYIN_CLI_EXEC_FAILED",
                f"douyin-open-cli 执行失败：{type(exc).__name__}。",
            ) from None
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            detail = " ".join(stderr.split())[:160]
            suffix = f" stderr={detail}" if detail else ""
            raise DouyinCliError(
                "DOUYIN_CLI_INVALID_JSON",
                f"douyin-open-cli 未返回合法 JSON（exit={code}）。{suffix}".strip(),
            ) from None
        if not isinstance(payload, dict):
            raise DouyinCliError(
                "DOUYIN_CLI_INVALID_JSON",
                "douyin-open-cli 顶层结果必须是 JSON 对象。",
            )
        return payload

    async def auth_status(self) -> dict[str, Any]:
        return await self.run_json("auth", "status")

    async def video_text(self, video_id: str) -> dict[str, Any]:
        item_id = str(video_id).strip()
        if not re.fullmatch(r"[1-9][0-9]{5,}", item_id):
            raise DouyinCliError(
                "DOUYIN_VIDEO_ID_INVALID",
                "抖音作品 ID 必须是正整数。",
            )
        return await self.run_json(
            "video", "parse", "--video-id", item_id, "--output", "json")


__all__ = [
    "AUTH_DIR_ENV",
    "CLI_PATH_ENV",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_TIMEOUT_SEC",
    "DouyinCliError",
    "DouyinOpenCli",
    "extract_douyin_video_id",
    "extract_high_quality_text",
    "find_executable",
    "is_douyin_url",
]
