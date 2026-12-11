# -*- coding: utf-8 -*-
"""含音轨视频可以直接作为 BGM 源。"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework import bgm  # noqa: E402
from agent_framework.registries.preconditions import PreconditionChecker  # noqa: E402
from agent_framework.storage import build_storage  # noqa: E402
from open_storyline import mediaops  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="bgm-video-source-") as td:
        root = Path(td)
        st = build_storage(
            "memory",
            cache_root=root / "cache",
            workspace_root=root / "workspace",
        )
        real_ffmpeg = mediaops.ffmpeg
        calls: list[tuple] = []

        async def chunks():
            yield b"video-with-audio"

        def fake_ffmpeg(*args, **kwargs):
            calls.append(tuple(args))
            Path(args[-1]).write_bytes(b"extracted-audio")
            return None

        try:
            uid, conv = "u-video-bgm", "c-video-bgm"
            key = f"users/{uid}/convs/{conv}/source.mp4"
            await st.objects.put(key, chunks(), content_type="video/mp4")
            row = await st.materials.register(
                uid, conv, key, "source.mp4", "video",
                bytes_=16, sha256="0" * 64, mime="video/mp4",
                duration_sec=63.251, has_audio=True,
            )
            mediaops.ffmpeg = fake_ffmpeg
            picked = await bgm.pick(
                st, uid, "", work_dir=root / "pick",
                need_sec=27, force=row["id"],
            )
            check(picked is not None and picked["material_id"] == row["id"],
                  "视频 material_id 可作为强制 BGM 源被解析")
            check(bool(calls) and picked is not None
                  and Path(picked["path"]).name.endswith("-audio.m4a")
                  and Path(picked["path"]).read_bytes() == b"extracted-audio",
                  "视频先经 ffmpeg 抽音轨，再交给 BGM 混音链")

            checker = PreconditionChecker(st)
            spec = SimpleNamespace(preconditions=[
                SimpleNamespace(name="material.is_audio", code="BGM_SOURCE"),
            ])
            failures = await checker.check(
                spec, {"film_id": "film-1", "bgm": row["id"]}, user_id=uid)
            check(not failures,
                  f"含音轨视频通过 BGM 前置条件：{failures}")
        finally:
            mediaops.ffmpeg = real_ffmpeg
            await st.close()

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 0 if _fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
