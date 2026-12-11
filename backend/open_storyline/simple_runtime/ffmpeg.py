# -*- coding: utf-8 -*-
"""ffmpeg / ffprobe 的两层薄封装。

为什么单独一个文件：`voice.py` 与 `mix.py` 各抄了一份一模一样的 `_ffmpeg`
（连报错文案都一样）。两份副本的下场是可预见的——改了其中一份的报错分级，
另一份不会跟着变，然后"同一个错在两个地方长得不一样"。

只有两件事：
    run(args)       跑一条 ffmpeg，失败抛 `KernelError`
    duration(path)  读媒体时长（读不出来返回 0.0，**不抛**）

`duration()` 不抛是刻意的：它在 `synthesize()` 里只用来做"产物是不是空壳"的判定，
读不出来时上层自己会报"TTS 产物读不出时长"，不需要这里再抛一次。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from ..simple.kernel import KernelError

_BUNDLED_DIR = Path(__file__).resolve().parents[3] / "remotion" / "node_modules" / "@remotion"
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _tool(name: str) -> str:
    """环境变量 > 系统 PATH > Remotion 内置构建。

    Remotion 内置 ffmpeg 是精简构建，适合合成视频但不一定有完整音频滤镜；
    系统 ffmpeg 通常功能更全。两者都可以被 `FFMPEG_BIN` / `FFPROBE_BIN` 显式覆盖。
    """
    env_key = "FFMPEG_BIN" if name == "ffmpeg" else "FFPROBE_BIN"
    explicit = str(os.environ.get(env_key) or "").strip()
    if explicit and Path(explicit).exists():
        return explicit
    system = shutil.which(name)
    if system:
        return system
    try:
        for package in sorted(_BUNDLED_DIR.glob("compositor-*")):
            candidate = package / f"{name}.exe" if os.name == "nt" else package / name
            if candidate.exists():
                return str(candidate)
    except OSError:
        pass
    return name


def _part_path(dst: Path) -> Path:
    """给最终产物配一个同目录、同扩展名的临时文件。

    扩展名必须保留：ffmpeg 靠它选 muxer，`.part` 放在最后会让它不知道写什么格式。
    """
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    return dst.with_name(f".{dst.stem}.{uuid.uuid4().hex}.part{dst.suffix}")


def _replace_last_output(args: list[str], dst: Path, tmp: Path) -> list[str]:
    """把命令最后一个参数（输出文件）换成临时文件。

    只用于调用方明确声明“最后一项是输出”的 ffmpeg 命令；判错时立刻抛，
    绝不猜一个参数去替换。
    """
    if not args:
        raise KernelError("voice", "ffmpeg 命令为空")
    got = Path(str(args[-1]))
    if got.resolve() != Path(dst).resolve():
        raise KernelError(
            "voice", f"原子输出参数不匹配：命令输出 {got}，声明输出 {dst}")
    return [*args[:-1], str(tmp)]


def run(args: list[str], *, stage: str = "voice") -> None:
    """跑一条 ffmpeg 命令。失败时把 stderr 前 200 字带进异常——那是唯一有用的信息。"""
    exe = _tool("ffmpeg")
    proc = subprocess.run([exe, "-y", "-v", "error", *args],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise KernelError(stage, f"ffmpeg 失败：{(proc.stderr or '').strip()[:200]}")


def run_atomic(args: list[str], dst: Path, *, stage: str = "voice") -> None:
    """同步 ffmpeg 原子输出：失败/中断不把半成品留在最终路径。"""
    tmp = _part_path(dst)
    try:
        run(_replace_last_output(args, Path(dst), tmp), stage=stage)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


async def run_async(args: list[str], *, stage: str = "voice") -> None:
    """异步 ffmpeg；任务取消时主动 terminate/kill 子进程。"""
    exe = _tool("ffmpeg")
    proc = await asyncio.create_subprocess_exec(
        exe, "-y", "-v", "error", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=_NO_WINDOW,
    )
    try:
        _stdout, stderr = await proc.communicate()
    except asyncio.CancelledError:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except (asyncio.TimeoutError, ProcessLookupError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        raise
    if proc.returncode != 0:
        detail = (stderr or b"").decode("utf-8", "replace").strip()[:400]
        raise KernelError(stage, f"ffmpeg 失败：{detail}")


async def run_async_atomic(args: list[str], dst: Path,
                           *, stage: str = "voice") -> None:
    """异步 ffmpeg 原子输出；任务取消时临时文件由 `finally` 清掉。"""
    tmp = _part_path(dst)
    try:
        await run_async(
            _replace_last_output(args, Path(dst), tmp), stage=stage)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def duration(path: Path) -> float:
    """媒体时长（秒）。读不出来返回 0.0。"""
    exe = _tool("ffprobe")
    proc = subprocess.run(
        [exe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True)
    try:
        return float((proc.stdout or "").strip())
    except ValueError:
        return 0.0
