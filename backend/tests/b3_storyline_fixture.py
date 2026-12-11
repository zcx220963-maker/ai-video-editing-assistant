"""Isolated Storyline FastMCP server with memory storage and controlled media.

This is real StorylineServer/node code. Only external providers and the
Remotion boundary are replaced with deterministic fixtures. It writes no
production database, object store, or render state.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.storage import to_ref

from open_storyline import server as server_module
from open_storyline import mediaops as mediaops_module
from open_storyline.motion import selfcheck as selfcheck_module
from open_storyline.nodes import core_nodes as core_nodes_module
from open_storyline.simple import project as simple_project
from open_storyline.settings import Settings
from open_storyline.server import StorylineServer


SESSION_ID = "u:b3:c:fixture"
ARTIFACT_ID = "b3fixture"
SHORT_ARTIFACT_ID = "b3short"
TRANSITION_ARTIFACT_ID = "b3transition"
RENDER_BASE_ARTIFACT_ID = "b3renderbase"
USER_ID = "b3"
CONVERSATION_ID = "fixture"


def _write_wav(path: Path, seconds: float = 1.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 16_000
    frames = max(1, int(rate * max(0.2, seconds)))
    with wave.open(str(path), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(rate)
        fh.writeframes(b"\x00\x00" * frames)


class FixtureProviders:
    def __init__(self, caps: Any) -> None:
        self.caps = caps

    async def resolve_key(self, user_id: str = "") -> tuple[str, str]:
        return "fixture-vl-key", "fixture"

    async def resolve_asr_key(self, user_id: str = "") -> tuple[str, str]:
        return "fixture-asr-key", "fixture"

    def vision(
        self,
        images: list[Path],
        prompt: str,
        *,
        api_key: str | None = None,
        key_source: str = "",
    ) -> str:
        return json.dumps(
            [f"fixture frame {index + 1}" for index in range(len(images))],
            ensure_ascii=False,
        )

    def transcribe(
        self,
        wav: Path,
        *,
        api_key: str = "",
        key_source: str = "",
    ) -> list[dict[str, Any]]:
        return [
            {"start": 0.0, "end": 1.2, "text": "原始测试字幕"},
            {"start": 1.2, "end": 2.4, "text": "第二段测试字幕"},
        ]

    async def llm(self, messages: list[dict[str, str]]) -> str:
        return '{"title":"fixture","groups":[{"raw_text":"测试文案。"}]}'

    async def tts(self, text: str, dst: Path) -> Path:
        path, _ = await self.tts_timed(text, dst)
        return path

    async def tts_timed(
        self,
        text: str,
        dst: Path,
        *,
        voice: str = "",
        rate: str = "",
    ) -> tuple[Path, list[dict[str, Any]]]:
        _write_wav(dst, max(0.5, min(2.0, len(text) * 0.05)))
        return dst, [{
            "text": text[:8],
            "start_ms": 0.0,
            "duration_ms": 500.0,
        }]


class FixtureLLM:
    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: Any = None,
        **kwargs: Any,
    ) -> Any:
        text = json.dumps(messages, ensure_ascii=False, default=str)
        if "你在画一个叙事短片的一镜" in text:
            code = """```tsx
const MOTIF_AT = null;
const Scene = ({ dur }: { dur: number }) => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  const t = dur > 0 ? frame / dur : 0;
  return (
    <svg viewBox={`0 0 ${width} ${height}`} style={{ width: '100%', height: '100%' }}>
      <rect width={width} height={height} fill="#0b1620" />
      <circle cx={width * (0.28 + 0.44 * t)} cy={height * 0.52} r={height * 0.24} fill="#FF6B2C" />
      <path d={`M ${width * 0.1} ${height * 0.8} L ${width * 0.9} ${height * 0.2}`}
            stroke="#22D3EE" strokeWidth={height * 0.035} />
    </svg>
  );
};
```"""
            return SimpleNamespace(content=code)
        if "不用改就回" in text or "判断这一镜能不能交付" in text:
            return SimpleNamespace(content="过")
        if "画面审读员" in text or "静帧" in text:
            return SimpleNamespace(content="fixture review: a visible vector subject")
        if "导演" in text or "分镜表" in text:
            plan = {
                "title": "fixture film",
                "tone": (
                    "near-black #0b1620 background, cool white and cyan, "
                    "off-center instrument composition, vector strokes"
                ),
                "motif": "clock",
                "motif_bridge": False,
                "caption": {
                    "size": 0.045,
                    "at": "lower",
                    "color": "#F2F5F8",
                    "scrim": 0,
                },
                "fx": ["grain"],
                "shots": [
                    {
                        "sec": 1.0,
                        "text": "fixture one",
                        "plan": "draw a vector clock",
                        "transition": "cut",
                    },
                    {
                        "sec": 1.0,
                        "text": "fixture two",
                        "plan": "draw a vector waveform",
                        "transition": "cut",
                    },
                    {
                        "sec": 1.0,
                        "text": "fixture three",
                        "plan": "draw a vector dot",
                        "transition": "cut",
                    },
                ],
                "coverage": [],
            }
            return SimpleNamespace(content=json.dumps(plan, ensure_ascii=False))
        return SimpleNamespace(content="fixture response")


_STILL_JPEG: bytes | None = None


def _test_still_jpeg() -> bytes:
    global _STILL_JPEG
    if _STILL_JPEG is not None:
        return _STILL_JPEG
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for controlled still frames")
    with tempfile.TemporaryDirectory(prefix="b3-still-") as raw:
        path = Path(raw) / "still.jpg"
        subprocess.run(
            [
                ffmpeg, "-y",
                "-f", "lavfi",
                "-i", "testsrc2=size=320x180:rate=1",
                "-frames:v", "1",
                "-q:v", "2",
                str(path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _STILL_JPEG = path.read_bytes()
    return _STILL_JPEG


def _controlled_lint(
    code: str,
    declared_fields: list[str] | None = None,
    **_: Any,
) -> dict[str, Any]:
    text = str(code or "")
    if not text.strip() or "export default" not in text:
        return {
            "ok": False,
            "errors": [{
                "rule": "fixture-contract",
                "line": 1,
                "column": 1,
                "msg": "missing executable export default component",
            }],
            "declared": list(declared_fields or []),
        }
    return {
        "ok": True,
        "errors": [],
        "declared": list(declared_fields or []),
    }


def _controlled_stills(
    *,
    code: str,
    input_props: dict[str, Any],
    frames: list[int],
    scale: float = 0.4,
    base: str | None = None,
    timeout: int = 120,
    with_layout: bool = False,
    with_warnings: bool = False,
) -> Any:
    if not _controlled_lint(code).get("ok"):
        raise server_module.rc.RemotionError("controlled still lint failed")
    jpeg = base64.b64encode(_test_still_jpeg()).decode("ascii")
    stills = [
        {"frame": int(frame), "jpeg_b64": jpeg, "warnings": []}
        for frame in frames
    ]
    if with_layout or with_warnings:
        out: dict[str, Any] = {"stills": stills, "layout": None}
        if with_warnings:
            out["warnings"] = []
        return out
    return stills


def _controlled_render_shot(
    *,
    code: str,
    cache_key: str,
    input_props: dict[str, Any],
    declared_fields: list[str] | None = None,
    render: dict[str, Any] | None = None,
    base: str | None = None,
    timeout: int = 900,
) -> dict[str, Any]:
    if not _controlled_lint(code, declared_fields).get("ok"):
        raise server_module.rc.RemotionError("controlled render lint failed")
    fps = int(input_props.get("fps") or 30)
    frames = int(input_props.get("durationInFrames") or 1)
    width = int(input_props.get("width") or 320)
    height = int(input_props.get("height") or 180)
    seconds = max(1.0 / max(1, fps), frames / max(1, fps))
    root = Path(os.environ.get(
        "SIMPLE_OUT_DIR",
        str(Path(tempfile.gettempdir()) / "b3-simple"),
    )) / "render_artifacts"
    root.mkdir(parents=True, exist_ok=True)
    artifact = root / f"{cache_key}.mp4"
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise server_module.rc.RemotionError("ffmpeg missing")
    subprocess.run(
        [
            ffmpeg, "-y",
            "-f", "lavfi",
            "-i", f"testsrc2=size={width}x{height}:rate={fps}",
            "-t", f"{seconds:.3f}",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-pix_fmt", "yuv420p",
            str(artifact),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {
        "ok": True,
        "cache_key": cache_key,
        "artifact": str(artifact),
        "bytes": artifact.stat().st_size,
        "composition": {
            "fps": fps,
            "durationInFrames": frames,
            "width": width,
            "height": height,
        },
        "timings": {"render_ms": 1.0},
        "warnings": [],
        "motion": {"status": "animated"},
    }


def _controlled_fetch_artifact(
    artifact: str,
    dest: Path,
    *,
    base: str | None = None,
    timeout: int = 900,
) -> int:
    src = Path(artifact)
    if not src.is_file():
        raise server_module.rc.RemotionError(
            f"controlled artifact missing: {artifact}"
        )
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    return dest.stat().st_size


def _controlled_progress(
    cache_key: str,
    *,
    base: str | None = None,
    timeout: int = 10,
) -> dict[str, Any]:
    return {
        "found": True,
        "status": "done",
        "progress": 1.0,
        "rendered_frames": 0,
    }


def _controlled_cancel(
    cache_key: str,
    *,
    base: str | None = None,
    timeout: int = 10,
) -> dict[str, Any]:
    return {"ok": True, "cache_key": cache_key}


def _controlled_xfade_clip(
    tail_src: str | Path,
    head_src: str | Path,
    start_a: float,
    start_b: float,
    dst: str | Path,
    style: str = "fade",
    duration: float = 0.4,
    size: tuple[int, int] | None = None,
) -> Path:
    """Controlled local xfade using this image's ffmpeg `blend` filter.

    The repository's bundled ffmpeg predates `xfade`; this boundary still
    performs a real ffmpeg encode from both media inputs and fails on invalid
    or empty output.
    """
    tail = Path(tail_src)
    head = Path(head_src)
    if not tail.is_file() or not head.is_file():
        raise mediaops_module.MediaError("controlled xfade input is missing")
    out = Path(dst)
    out.parent.mkdir(parents=True, exist_ok=True)
    d = max(0.1, float(duration))
    w, h = size or (1280, 720)
    expr = f"A*(1-T/{d:.3f})+B*(T/{d:.3f})"
    mediaops_module.ffmpeg(
        "-ss", f"{start_a:.3f}", "-t", f"{d:.3f}", "-i", str(tail),
        "-ss", f"{start_b:.3f}", "-t", f"{d:.3f}", "-i", str(head),
        "-filter_complex",
        (
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p,"
            f"settb=AVTB,setpts=PTS-STARTPTS[a];"
            f"[1:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p,"
            f"settb=AVTB,setpts=PTS-STARTPTS[b];"
            f"[a][b]blend=all_expr='{expr}'[v]"
        ),
        "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(out),
    )
    if not out.is_file() or out.stat().st_size == 0:
        raise mediaops_module.MediaError("controlled xfade produced empty output")
    return out


def _controlled_moviepy_render(
    tl: dict[str, Any],
    dst: Path,
    settings: Any,
    notify: Any = None,
) -> None:
    """Local ffmpeg replacement for the unavailable MoviePy backend.

    The real node still builds, validates, localizes and processes the timeline;
    only the unavailable encoder backend is replaced with the repository's own
    ffmpeg fallback encoder.
    """
    core_nodes_module._render_via_ffmpeg(tl, Path(dst), notify)


def _fixture_endpoints() -> dict[str, Any]:
    jpeg = base64.b64encode(_test_still_jpeg()).decode("ascii")

    def lint(code: str, fields: Any = None) -> dict[str, Any]:
        return {"ok": True, "errors": [], "declared": list(fields or [])}

    def stills(
        code: str,
        props: dict[str, Any],
        frames: list[int],
        scale: Any = None,
    ) -> list[dict[str, Any]]:
        return [
            {"frame": int(frame), "jpeg_b64": jpeg, "mime": "image/jpeg"}
            for frame in frames
        ]

    return {
        "health": lambda: {"ok": True, "master_hash": "fixture"},
        "lint": lint,
        "stills": stills,
    }


async def _put_object(storage: Any, key: str, data: bytes, content_type: str) -> None:
    async def chunks():
        yield data

    await storage.objects.put(key, chunks(), content_type=content_type)


def _make_video(root: Path) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for the B3 controlled fixture")
    path = root / "fixture.mp4"
    subprocess.run(
        [
            ffmpeg, "-y",
            "-f", "lavfi", "-i", "color=c=blue:s=320x180:d=3",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
            "-t", "3",
            "-shortest",
            "-c:v", "mpeg4",
            "-q:v", "5",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            str(path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return path


async def _seed(storage: Any, root: Path) -> None:
    video = _make_video(root)
    blob = video.read_bytes()
    media_key = "fixture/media.mp4"
    transition_key = "fixture/transition.mp4"
    render_key = "fixture/render.mp4"
    await _put_object(storage, media_key, blob, "video/mp4")
    await _put_object(storage, transition_key, blob, "video/mp4")
    await _put_object(storage, render_key, blob, "video/mp4")

    existing = await storage.materials.get("matb3vid")
    if existing is None:
        await storage.materials.register(
            USER_ID,
            CONVERSATION_ID,
            media_key,
            "fixture.mp4",
            "video",
            bytes_=len(blob),
            sha256=hashlib.sha256(blob).hexdigest(),
            mime="video/mp4",
            duration_sec=3.0,
            width=320,
            height=180,
            has_audio=True,
            origin="upload",
            material_id="matb3vid",
        )

    artifacts = storage.artifacts(SESSION_ID, ARTIFACT_ID)
    await artifacts.put("fixture_note", {"ok": True, "note": "fixture history"})
    await artifacts.put(
        "generate_ai_transition",
        {
            "ai_transitions": [{
                "path": to_ref(transition_key),
                "style": "fade",
                "between": ["group_0001", "group_0002"],
                "duration": 0.4,
            }],
        },
    )
    transition_artifacts = storage.artifacts(SESSION_ID, TRANSITION_ARTIFACT_ID)
    clip = {
        "clip": "m0_s0",
        "path": to_ref(media_key),
        "start": 0.0,
        "end": 1.0,
        "duration": 1.0,
        "width": 320,
        "height": 180,
        "fps": 25.0,
        "caption": "fixture clip",
    }
    await transition_artifacts.put(
        "group_clips",
        {
            "groups": [
                {
                    "group_id": "group_0001",
                    "clips": [clip],
                    "duration": 1.0,
                    "summary": "fixture group one",
                },
                {
                    "group_id": "group_0002",
                    "clips": [clip],
                    "duration": 1.0,
                    "summary": "fixture group two",
                },
            ],
            "source": "fixture",
        },
    )

    short_artifacts = storage.artifacts(SESSION_ID, SHORT_ARTIFACT_ID)
    short_plan = {
        "title": "fixture short",
        "tone": (
            "near-black #0b1620 background, cool white and cyan, "
            "off-center instrument composition, vector strokes"
        ),
        "motif": "clock",
        "motif_bridge": False,
        "caption": {
            "size": 0.045,
            "at": "lower",
            "color": "#F2F5F8",
            "scrim": 0,
        },
        "fx": ["grain"],
        "shots": [
            {
                "sec": 1.0,
                "text": "fixture one",
                "plate": "draw a vector clock",
                "transition": "cut",
            },
            {
                "sec": 1.0,
                "text": "fixture two",
                "plate": "draw a vector waveform",
                "transition": "cut",
            },
            {
                "sec": 1.0,
                "text": "fixture three",
                "plate": "draw a vector dot",
                "transition": "cut",
            },
        ],
        "coverage": [],
    }
    await short_artifacts.put(
        "plan_short_film",
        {
            "plan": short_plan,
            "shots": len(short_plan["shots"]),
            "total_sec": 3.0,
        },
    )
    film_id = "b3shortfilm"
    film_code = """import React from 'react';
import { AbsoluteFill, useCurrentFrame, useVideoConfig } from 'remotion';
const Scene = () => {
  const frame = useCurrentFrame();
  const { width, height } = useVideoConfig();
  return (
    <AbsoluteFill style={{ backgroundColor: '#0b1620' }}>
      <svg viewBox={`0 0 ${width} ${height}`} style={{ width: '100%', height: '100%' }}>
        <circle cx={width * (0.2 + 0.02 * frame)} cy={height / 2} r={height * 0.25} fill="#FF6B2C" />
        <path d={`M 0 ${height} L ${width} 0`} stroke="#22D3EE" strokeWidth="12" />
      </svg>
    </AbsoluteFill>
  );
};
export default Scene;
"""
    simple_project.save(
        film_id,
        code=film_code,
        prompt="fixture short film",
        seconds=1.0,
        aspect="landscape",
        fps=10,
        plan=short_plan,
        secs=[1.0, 1.0, 1.0],
        kinds=["cut", "cut"],
        bodies=["const Scene = () => <AbsoluteFill/>;"],
        mode="fixture",
        owner_user_id=USER_ID,
    )
    (simple_project.dir_of(film_id) / "film.tsx").write_text(
        film_code, encoding="utf-8"
    )
    await short_artifacts.put(
        "write_short_shots",
        {
            "film_id": film_id,
            "shots": len(short_plan["shots"]),
            "secs": [1.0, 1.0, 1.0],
            "total_sec": 3.0,
            "audit": {"ratio": 1.0, "bad": []},
            "voice": "none",
        },
    )
    render_job = await storage.render_jobs.open(SESSION_ID, ARTIFACT_ID)
    await storage.render_jobs.succeed(
        SESSION_ID,
        ARTIFACT_ID,
        render_key,
        3.0,
        result={"fixture": True},
        attempt=str(render_job.get("attempt") or ""),
    )


class FixtureServer(StorylineServer):
    def __init__(self, settings: Settings) -> None:
        self._fixture_ready = False
        super().__init__(settings)

    async def _boot(self) -> None:
        if self._fixture_ready:
            return
        await super()._boot()
        try:
            with tempfile.TemporaryDirectory(prefix="b3-seed-") as raw:
                await _seed(self.storage, Path(raw))
        except Exception:
            self._booted = False
            raise
        self._fixture_ready = True


async def _render_caption_fixture(
    *,
    client: dict[str, Any],
    storage: Any,
    caption_style: str = "",
    highlight_style: str = "",
    palette_key: str = "",
    highlight_color: str = "",
) -> dict[str, str]:
    material = json.dumps(
        [caption_style, highlight_style, palette_key, highlight_color],
        ensure_ascii=False,
    )
    key = "captionpreview/fixture-" + hashlib.sha256(
        material.encode("utf-8")).hexdigest()[:12] + ".jpg"
    await _put_object(
        storage,
        key,
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9",
        "image/jpeg",
    )
    return {caption_style or "fixture": key}


def make_fixture_server(settings: Settings) -> FixtureServer:
    endpoints = _fixture_endpoints()
    server_module.build_providers = lambda caps: FixtureProviders(caps)
    server_module.rc.endpoints = lambda: endpoints
    server_module.rc.lint = _controlled_lint
    server_module.rc.render_stills = _controlled_stills
    server_module.rc.render_shot = _controlled_render_shot
    server_module.rc.fetch_artifact = _controlled_fetch_artifact
    server_module.rc.render_progress = _controlled_progress
    server_module.rc.cancel_render = _controlled_cancel
    mediaops_module.xfade_clip = _controlled_xfade_clip
    core_nodes_module._render_with_moviepy = _controlled_moviepy_render
    server_module.cpreview.render_one = _render_caption_fixture
    selfcheck_module._default_llm = lambda: FixtureLLM()

    from agent_framework import llm_openai
    llm_openai.get_default_llm = lambda: FixtureLLM()
    return FixtureServer(settings)


def _start_web_fixture(root: Path) -> str:
    web_root = root / "web"
    web_root.mkdir(parents=True, exist_ok=True)
    (web_root / "index.html").write_text(
        """<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#0b1620}
.stage{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
font:700 54px sans-serif;color:#fff;background:linear-gradient(120deg,#0b1620,#155e75)}
.dot{width:120px;height:120px;border-radius:50%;background:#FF6B2C;
box-shadow:0 0 40px #FF8A3D;margin-right:50px}
</style></head><body><div class="stage"><div class="dot"></div><div id="label">B3 WEB</div></div>
<script>
const t=Number(new URLSearchParams(location.search).get('t')||0);
document.getElementById('label').textContent='B3 WEB '+t+'ms';
document.querySelector('.dot').style.transform='translateX('+Math.min(80,t/20)+'px)';
</script></body></html>""",
        encoding="utf-8",
    )

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

    handler = lambda *args, **kwargs: Handler(  # noqa: E731
        *args, directory=str(web_root), **kwargs)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    url = f"http://{host}:{port}/index.html"
    os.environ["NO_PROXY"] = (
        "127.0.0.1,localhost," + os.environ.get("NO_PROXY", "")
    )
    os.environ["no_proxy"] = os.environ["NO_PROXY"]
    return url


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config_path = Path(args.config).resolve()
    runtime = config_path.parent / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    os.environ["SIMPLE_OUT_DIR"] = str(runtime / "simple")
    web_url = _start_web_fixture(runtime)
    (config_path.parent / "fixture_web_url.txt").write_text(
        web_url, encoding="utf-8"
    )
    make_fixture_server(Settings.load(config_path)).run()


if __name__ == "__main__":
    main()
