"""Long-running film stages must emit monotonic sub-progress."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from open_storyline.simple import ffmpeg, pipeline, qa, showrunner, voice  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


async def case_shot_evidence() -> None:
    saved = (qa.sample_frames, qa.BATCH, qa.measure,
             showrunner.kernel.stills_pairs)
    events: list[tuple[int, int]] = []
    qa.sample_frames = lambda secs, fps=30: ([0, 1, 2, 3], [0, 0, 1, 1])
    qa.BATCH = 2
    qa.measure = lambda _jpeg: {
        "content": 0.2, "vivid": 0.1, "mean_lum": 50.0, "edge": 2.0}

    async def fake_stills(_code, frames, **_kwargs):
        return [{"frame": f, "jpeg_b64": "jpg", "warnings": []} for f in frames]

    showrunner.kernel.stills_pairs = fake_stills
    try:
        out = await showrunner.shot_evidence(
            "<Film/>", [2.0, 2.0], aspect="portrait",
            on_progress=lambda done, total: events.append((done, total)))
        check(events == [(1, 2), (2, 2)],
              f"静帧抽检按批次上报镜头进度：{events}")
        check(len(out) == 2 and out[0]["frames"] == 2,
              "进度接线不改变逐镜证据形状")
    finally:
        (qa.sample_frames, qa.BATCH, qa.measure,
         showrunner.kernel.stills_pairs) = saved


async def case_judge() -> None:
    saved = showrunner.judge_shot
    events: list[tuple[int, int]] = []

    async def fake_judge(*_args, **_kwargs):
        await asyncio.sleep(0)
        return ""

    showrunner.judge_shot = fake_judge
    try:
        evidence = [
            {"index": i, "jpeg": "x", "readings": {}} for i in (1, 2, 3)
        ]
        shots = [{"text": f"s{i}"} for i in (1, 2, 3)]
        await showrunner.judge(
            evidence, shots, "tone", concurrency=2,
            on_progress=lambda done, total: events.append((done, total)))
        check([done for done, _total in events] == [1, 2, 3],
              f"质检模型每完成一镜就上报：{events}")
        check(all(total == 3 for _done, total in events),
              "质检进度总量等于镜数")
    finally:
        showrunner.judge_shot = saved


async def case_judge_timeout() -> None:
    saved = showrunner.judge_shot
    events: list[tuple[int, int]] = []

    async def slow_judge(*_args, **_kwargs):
        await asyncio.sleep(2)
        return "late"

    showrunner.judge_shot = slow_judge
    try:
        start = asyncio.get_running_loop().time()
        out = await showrunner.judge(
            [{"index": 1, "jpeg": "x", "readings": {}}],
            [{"text": "s1"}], "tone", concurrency=1, timeout_sec=0.05,
            on_progress=lambda done, total: events.append((done, total)))
        elapsed = asyncio.get_running_loop().time() - start
        check(out == {} and elapsed < 0.5,
              f"质检单镜硬超时后继续，不拖住整片（{elapsed:.2f}s）")
        check(events == [(1, 1)], "超时镜也推进质检进度")
    finally:
        showrunner.judge_shot = saved


async def case_voice() -> None:
    saved = voice.synthesize
    saved_run = voice.run
    saved_retries = voice.VOICE_RETRIES
    saved_duration = voice.duration
    events: list[tuple[int, int]] = []
    synthesized: list[str] = []

    async def fake_synthesize(text, dst, **_kwargs):
        synthesized.append(str(text))
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"x" * 1024)
        return 1.2

    voice.synthesize = fake_synthesize
    voice.duration = lambda _path: 1.2
    try:
        voice_dir = Path(tempfile.mkdtemp(prefix="voice-progress-"))
        out = await voice.narrate(
            ["一", "二", "三"], voice_dir,
            on_progress=lambda done, total: events.append((done, total)))
        check([done for done, _total in events] == [1, 2, 3],
              f"配音每完成一镜就上报：{events}")
        check(len(out["files"]) == 3 and not out["failed"],
              "配音进度接线不改变返回契约")
        second = await voice.narrate(["一", "二", "三"], voice_dir)
        check(second.get("reused") == 3 and len(synthesized) == 3,
              "同文本/音色/语速直接复用逐镜 TTS，不重复请求")
        check(Path(second["manifest"]).exists()
              and len((json.loads(
                  Path(second["manifest"]).read_text(encoding="utf-8")
              ).get("shots") or [])) == 3,
              "每片配音 manifest 记录三镜完成状态")
        calls: list[list[str]] = []
        voice.run = lambda args, **_kwargs: calls.append(list(args))
        voice._pad_to(Path("in.mp3"), Path("out.wav"), 2.5)
        filt = next(x for x in calls[0] if "apad" in x)
        check("pad_dur" not in filt and filt.startswith("apad,atrim=0:2.500"),
              f"音频补齐兼容旧版 ffmpeg：{filt}")
        calls.clear()

        def fake_mux_run(args, **_kwargs):
            calls.append(list(args))
            Path(args[-1]).write_bytes(b"x" * 2048)

        voice.run = fake_mux_run
        with tempfile.TemporaryDirectory(prefix="mux-map-") as td:
            dst = Path(td) / "out.mp4"
            voice.mux(Path(td) / "old.mp4", Path(td) / "new.m4a", dst)
        cmd = calls[0] if calls else []
        check("-map" in cmd and "0:v:0" in cmd and "1:a:0" in cmd,
              "替换旧成片音轨时显式选新音轨，不会继续混入第一路旧声音")
    finally:
        voice.synthesize = saved
        voice.run = saved_run
        voice.VOICE_RETRIES = saved_retries
        voice.duration = saved_duration

    async def slow_synth(_text, _dst, **_kwargs):
        await asyncio.sleep(2)
        return 1.0

    voice.synthesize = slow_synth
    voice.VOICE_RETRIES = 1
    try:
        timed = await voice.narrate(
            ["会超时"], Path(tempfile.mkdtemp(prefix="voice-timeout-")),
            timeout_sec=0.05)
        check(timed["failed"] == [1]
              and "超时" in ((Path(timed["manifest"]).read_text(
                  encoding="utf-8")) if Path(timed["manifest"]).exists() else ""),
              "单镜 TTS 硬超时后标记失败并写入 manifest")
    finally:
        voice.synthesize = saved
        voice.VOICE_RETRIES = saved_retries
        voice.duration = saved_duration


async def case_render_pipeline() -> None:
    saved = (pipeline.kernel.render, pipeline.voice.mux_async,
             pipeline.deliver.publish)
    events: list[tuple[str, int, int]] = []
    tmp = Path(tempfile.mkdtemp(prefix="pipeline-progress-"))
    rendered = tmp / "raw.mp4"
    rendered.write_bytes(b"x")
    track = tmp / "track.m4a"
    track.write_bytes(b"x")

    async def fake_render(_code, *, seconds, aspect, on_progress=None):
        on_progress(3, 10)
        on_progress(10, 10)
        return rendered, {"timings": {"render_ms": 10}}

    async def fake_mux_async(_video, _audio, dst):
        Path(dst).write_bytes(b"x")
        return Path(dst)

    async def fake_publish(path, **_kwargs):
        return {"url": "http://media/out.mp4", "object_key": "renders/out.mp4",
                "bytes": Path(path).stat().st_size}

    pipeline.kernel.render = fake_render
    pipeline.voice.mux_async = fake_mux_async
    pipeline.deliver.publish = fake_publish
    try:
        out = await pipeline.render_code_and_publish(
            "<Film/>", seconds=2, aspect="portrait", storage=None,
            user_id="u", track=track, key="progress",
            on_stage=lambda stage, done, total: events.append((stage, done, total)))
        check(("render", 3, 10) in events and ("render", 10, 10) in events,
              "编码阶段逐帧进度接到统一阶段回调")
        check(("mux", 0, 1) in events and ("mux", 1, 1) in events,
              "合音轨阶段有起止进度")
        check(("upload", 0, 1) in events and ("upload", 1, 1) in events,
              "上传阶段有起止进度")
        check(out["mp4_url"] == "http://media/out.mp4",
              "进度接线不改变成片回执")
    finally:
        (pipeline.kernel.render, pipeline.voice.mux_async,
         pipeline.deliver.publish) = saved


async def case_render_cancel() -> None:
    saved = (showrunner.kernel.rc.render_shot,
             showrunner.kernel.rc.cancel_render,
             showrunner.kernel.rc.fetch_artifact)
    cancelled: list[str] = []

    def fake_render_shot(**_kwargs):
        time.sleep(0.2)
        return {"artifact": "/artifact/x", "composition": {"durationInFrames": 30}}

    def fake_cancel(key, **_kwargs):
        cancelled.append(key)
        return {"ok": True, "found": True}

    showrunner.kernel.rc.render_shot = fake_render_shot
    showrunner.kernel.rc.cancel_render = fake_cancel
    showrunner.kernel.rc.fetch_artifact = lambda *_a, **_k: 0
    try:
        task = asyncio.create_task(showrunner.kernel.render(
            "<Film/>", seconds=1.0, aspect="portrait"))
        await asyncio.sleep(0.03)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        check(bool(cancelled), "取消 Agent 渲染时会通知 Remotion 终止对应任务")
    finally:
        (showrunner.kernel.rc.render_shot,
         showrunner.kernel.rc.cancel_render,
         showrunner.kernel.rc.fetch_artifact) = saved


async def case_atomic_audio_cancel() -> None:
    """ffmpeg 中途被取消：最终路径不出现半成品，临时文件也清掉。"""
    saved = ffmpeg.run_async

    async def cancelled(args, **_kwargs):
        Path(args[-1]).write_bytes(b"half-written")
        raise asyncio.CancelledError()

    ffmpeg.run_async = cancelled
    try:
        with tempfile.TemporaryDirectory(prefix="atomic-audio-") as td:
            dst = Path(td) / "audio.m4a"
            try:
                await ffmpeg.run_async_atomic(
                    ["-i", "in.wav", str(dst)], dst)
            except asyncio.CancelledError:
                pass
            parts = list(Path(td).glob("*.part*"))
            check(not dst.exists(), "取消后不把半成品写到最终音轨路径")
            check(not parts, f"取消后清理临时音频文件：{parts}")
    finally:
        ffmpeg.run_async = saved


async def main() -> int:
    await case_shot_evidence()
    await case_judge()
    await case_judge_timeout()
    await case_voice()
    await case_render_pipeline()
    await case_render_cancel()
    await case_atomic_audio_cancel()
    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
