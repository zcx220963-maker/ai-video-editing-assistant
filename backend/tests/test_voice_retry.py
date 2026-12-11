# -*- coding: utf-8 -*-
"""逐镜配音清单与“只重配失败镜”的工程级回归。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework import voice_retry  # noqa: E402
from open_storyline.simple import project  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


class _Objects:
    def __init__(self) -> None:
        self.keys: list[str] = []

    async def localize(self, key: str, dst_dir: Path) -> Path:
        self.keys.append(key)
        dst = Path(dst_dir) / "old.mp4"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"old-video")
        return dst


class _Storage:
    def __init__(self) -> None:
        self.objects = _Objects()


async def main() -> int:
    old_out = os.environ.get("SIMPLE_OUT_DIR")
    with tempfile.TemporaryDirectory(prefix="voice-retry-") as td:
        os.environ["SIMPLE_OUT_DIR"] = td
        fid = "20261203-1200-abcd"
        plan = {
            "title": "配音重试",
            "shots": [{"text": "第一镜"}, {"text": "第二镜"}],
        }
        project.save(
            fid, code="<Film/>", prompt="测试", seconds=6, aspect="portrait",
            fps=30, plan=plan, secs=[3.0, 3.0], kinds=["cut", "cut"],
            bodies=["", ""], audio="audio.m4a", owner_user_id="u1",
        )
        film_dir = project.dir_of(fid)
        voice_dir = film_dir / "voice"
        voice_dir.mkdir()
        manifest = {
            "version": 1, "voice": "zh-CN-YunxiNeural", "rate": "+8%",
            "shots": [
                {"index": 1, "status": "done", "file": "v001.mp3", "seconds": 2.0},
                {"index": 2, "status": "failed", "file": "", "seconds": 0.0},
            ],
        }
        (voice_dir / "voice_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        (voice_dir / "v001.mp3").write_bytes(b"x" * 2048)
        project.update(
            fid, object_key="simple/u/test-old.mp4",
            voice_manifest="voice/voice_manifest.json",
            voice_profile={"voice": "zh-CN-YunxiNeural", "rate": "+8%"},
        )

        view = voice_retry.status(fid)
        check(view["available"] and view["failed_shots"] == [2],
              f"状态清单准确指出失败镜：{view}")

        saved = (voice_retry.voice.narrate, voice_retry.voice.build_track_async,
                 voice_retry.voice.mux_async, voice_retry.deliver.publish)
        narrated: list[list[str]] = []

        async def fake_narrate(texts, out_dir, **_kwargs):
            narrated.append(list(texts))
            files = []
            shots = []
            for i, _text in enumerate(texts, 1):
                path = Path(out_dir) / f"v{i:03d}.mp3"
                path.write_bytes(b"x" * 2048)
                files.append(path)
                shots.append({"index": i, "status": "done", "file": path.name,
                              "seconds": 2.0})
            Path(out_dir, "voice_manifest.json").write_text(
                json.dumps({"voice": "zh-CN-YunxiNeural", "rate": "+8%",
                            "shots": shots}, ensure_ascii=False),
                encoding="utf-8")
            return {"files": files, "secs": [2.0, 2.0], "failed": [],
                    "over": [], "voice": "zh-CN-YunxiNeural", "rate": "+8%"}

        async def fake_track(files, secs, dst, **_kwargs):
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            Path(dst).write_bytes(b"voice-track")
            return Path(dst)

        async def fake_mux(_video, _audio, dst):
            Path(dst).write_bytes(b"new-video")
            return Path(dst)

        async def fake_publish(path, **_kwargs):
            check(Path(path).read_bytes() == b"new-video",
                  "上传的是替换音轨后的新视频")
            return {"url": "http://media/new.mp4", "object_key": "renders/new.mp4",
                    "bytes": Path(path).stat().st_size}

        voice_retry.voice.narrate = fake_narrate
        voice_retry.voice.build_track_async = fake_track
        voice_retry.voice.mux_async = fake_mux
        voice_retry.deliver.publish = fake_publish
        try:
            storage = _Storage()
            out = await voice_retry.retry_failed(
                fid, storage=storage, user_id="u1")
            doc = project.load(fid)
            check(narrated == [["第一镜", "第二镜"]],
                  "重试按 manifest 复用整片缓存入口，只让失败镜真正重新请求")
            check(out["changed"] and out["retried_shots"] == [2],
                  f"回执说清只重配了第 2 镜：{out}")
            check(doc["object_key"] == "renders/new.mp4"
                  and doc["voice_profile"]["failed_shots"] == [],
                  "工程回写新成片与‘无失败镜’状态")
            check((film_dir / "audio.m4a").is_file()
                  and (voice_dir / "voice.m4a").is_file(),
                  "最终音轨与纯旁白轨都原子落回工程")
            check(storage.objects.keys == ["simple/u/test-old.mp4"],
                  "重封装只回源旧画面，不重渲染整片")
        finally:
            (voice_retry.voice.narrate, voice_retry.voice.build_track_async,
             voice_retry.voice.mux_async, voice_retry.deliver.publish) = saved

        # 配乐取不回来时必须整次失败，旧 manifest 仍保留失败镜；不能只换旁白
        # 却悄悄把用户点名的配乐弄丢。
        fid2 = "20261203-1201-abce"
        project.save(
            fid2, code="<Film/>", prompt="带配乐", seconds=6, aspect="portrait",
            fps=30, plan=plan, secs=[3.0, 3.0], kinds=["cut", "cut"],
            bodies=["", ""], audio="audio.m4a", owner_user_id="u1",
        )
        film2 = project.dir_of(fid2)
        voice2 = film2 / "voice"
        voice2.mkdir()
        (voice2 / "voice_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        (voice2 / "v001.mp3").write_bytes(b"x" * 2048)
        project.update(
            fid2, object_key="simple/u/test-bgm.mp4",
            voice_manifest="voice/voice_manifest.json",
            voice_profile={"voice": "zh-CN-YunxiNeural", "rate": "+8%"},
            bgm={"material_id": "mat-lost", "filename": "lost.mp3"},
        )

        saved_mix = voice_retry.bgm_pick.mix_into

        async def fake_narrate_done(texts, out_dir, **_kwargs):
            out_dir = Path(out_dir)
            files = []
            shots = []
            for i, _text in enumerate(texts, 1):
                path = out_dir / f"v{i:03d}.mp3"
                path.write_bytes(b"x" * 2048)
                files.append(path)
                shots.append({"index": i, "status": "done", "file": path.name})
            (out_dir / "voice_manifest.json").write_text(
                json.dumps({"voice": "zh-CN-YunxiNeural", "rate": "+8%",
                            "shots": shots}, ensure_ascii=False),
                encoding="utf-8")
            return {"files": files, "failed": [], "over": [],
                    "voice": "zh-CN-YunxiNeural", "rate": "+8%"}

        async def fake_track(files, secs, dst, **_kwargs):
            Path(dst).write_bytes(b"voice")
            return Path(dst)

        async def no_bgm(track, _dst, **_kwargs):
            return track, None

        voice_retry.voice.narrate = fake_narrate_done
        voice_retry.voice.build_track_async = fake_track
        voice_retry.bgm_pick.mix_into = no_bgm
        try:
            try:
                await voice_retry.retry_failed(
                    fid2, storage=_Storage(), user_id="u1")
                failed_as_expected = False
            except RuntimeError:
                failed_as_expected = True
            check(failed_as_expected, "原配乐取不回来时整次重配失败")
            check(voice_retry.status(fid2)["failed_shots"] == [2],
                  "失败后旧 manifest 仍保留失败镜，重试按钮不会消失")
            check(project.load(fid2)["object_key"] == "simple/u/test-bgm.mp4",
                  "失败后工程仍指向旧成片，不会交付一条丢了配乐的新片")
        finally:
            (voice_retry.voice.narrate, voice_retry.voice.build_track_async,
             voice_retry.bgm_pick.mix_into) = (
                saved[0], saved[1], saved_mix)

        # 已有一条纯配乐成片：加旁白时画面不重渲染，旧配乐保留并重新混音。
        fid3 = "20261203-1202-abcf"
        project.save(
            fid3, code="<Film/>", prompt="纯配乐待配音", seconds=6,
            aspect="portrait", fps=30, plan=plan, secs=[3.0, 3.0],
            kinds=["cut", "cut"], bodies=["", ""], audio="old-bgm.m4a",
            owner_user_id="u1")
        film3 = project.dir_of(fid3)
        (film3 / "old-bgm.m4a").write_bytes(b"bgm")
        project.update(fid3, object_key="simple/u/old-picture.mp4")

        async def fake_voice_all(texts, out_dir, **_kwargs):
            out_dir = Path(out_dir)
            files, shots = [], []
            for i, _text in enumerate(texts, 1):
                path = out_dir / f"v{i:03d}.mp3"
                path.write_bytes(b"x" * 2048)
                files.append(path)
                shots.append({"index": i, "status": "done", "file": path.name})
            (out_dir / "voice_manifest.json").write_text(
                json.dumps({"voice": "zh-CN-YunxiNeural", "rate": "+8%",
                            "shots": shots}), encoding="utf-8")
            return {"files": files, "failed": [], "over": [],
                    "voice": "zh-CN-YunxiNeural", "rate": "+8%"}

        async def fake_track(files, secs, dst, **_kwargs):
            Path(dst).write_bytes(b"voice")
            return Path(dst)

        async def fake_mix(track, dst, **_kwargs):
            Path(dst).write_bytes(b"mixed")
            return Path(dst), {"origin": "project", "filename": "old-bgm.m4a"}

        async def fake_mux(_video, _audio, dst):
            Path(dst).write_bytes(b"new-video")
            return Path(dst)

        async def fake_publish(path, **_kwargs):
            return {"url": "http://media/voiced.mp4",
                    "object_key": "renders/voiced.mp4",
                    "bytes": Path(path).stat().st_size}

        saved3 = (voice_retry.voice.narrate, voice_retry.voice.build_track_async,
                  voice_retry.bgm_pick.mix_into, voice_retry.voice.mux_async,
                  voice_retry.deliver.publish)
        voice_retry.voice.narrate = fake_voice_all
        voice_retry.voice.build_track_async = fake_track
        voice_retry.bgm_pick.mix_into = fake_mix
        voice_retry.voice.mux_async = fake_mux
        voice_retry.deliver.publish = fake_publish
        try:
            got3 = await voice_retry.apply_voiceover(
                fid3, storage=_Storage(), user_id="u1")
            doc3 = project.load(fid3)
            check(got3["ok"] and doc3["object_key"] == "renders/voiced.mp4",
                  "已有成片能直接加旁白并发布新版本")
            check((film3 / "voice/voice_manifest.json").is_file()
                  and (film3 / "bgm-source.m4a").is_file(),
                  "旁白 manifest 与原配乐都留在工程里，后续可重配/重混")
            check(doc3["subtitles"][0]["text"] == "第一镜",
                  "加旁白只改音轨，不改变工程字幕")
        finally:
            (voice_retry.voice.narrate, voice_retry.voice.build_track_async,
             voice_retry.bgm_pick.mix_into, voice_retry.voice.mux_async,
             voice_retry.deliver.publish) = saved3

        # 纯 BGM：不生成旁白，只把已有旁白轨（若有）与新音乐重混、重封装。
        fid4 = "20261203-1203-abd0"
        project.save(
            fid4, code="<Film/>", prompt="现有片挂音乐", seconds=8,
            aspect="portrait", fps=30, plan=plan, secs=[4.0, 4.0],
            kinds=["cut", "cut"], bodies=["", ""], audio="audio.m4a",
            owner_user_id="u1")
        film4 = project.dir_of(fid4)
        (film4 / "audio.m4a").write_bytes(b"old-final-audio")
        (film4 / "voice").mkdir()
        (film4 / "voice/voice.m4a").write_bytes(b"voice-only")
        project.update(
            fid4, object_key="simple/u/bgm-old.mp4",
            voice_only="voice/voice.m4a")
        source_bgm = film4 / "source.mp3"
        source_bgm.write_bytes(b"music-source")

        saved_bgm = (
            voice_retry.bgm_pick.resolve, voice_retry.run_async,
            voice_retry.bgm_pick.mix_into, voice_retry.voice.mux_async,
            voice_retry.deliver.publish,
        )
        trim_args: list[list[str]] = []
        mix_seen: dict[str, Any] = {}

        async def fake_resolve(*_args, **_kwargs):
            return {"path": source_bgm, "filename": "那天下雨了.mp3",
                    "material_id": "mat-rain", "origin": "bgm", "duration": 223}

        async def fake_trim(args, **_kwargs):
            trim_args.append(list(args))
            Path(args[-1]).write_bytes(b"bgm-excerpt")
            return Path(args[-1])

        async def fake_bgm_mix(track, dst, **kwargs):
            mix_seen["track"] = Path(track) if track else None
            mix_seen["picked"] = kwargs.get("picked")
            Path(dst).write_bytes(b"mixed-audio")
            return Path(dst), {"origin": "bgm", "filename": "那天下雨了.mp3"}

        async def fake_bgm_mux(_video, _audio, dst):
            Path(dst).write_bytes(b"bgm-video")
            return Path(dst)

        async def fake_bgm_publish(path, **_kwargs):
            return {"url": "http://media/bgm.mp4",
                    "object_key": "renders/bgm.mp4",
                    "bytes": Path(path).stat().st_size}

        voice_retry.bgm_pick.resolve = fake_resolve
        voice_retry.run_async = fake_trim
        voice_retry.bgm_pick.mix_into = fake_bgm_mix
        voice_retry.voice.mux_async = fake_bgm_mux
        voice_retry.deliver.publish = fake_bgm_publish
        try:
            got4 = await voice_retry.apply_bgm(
                fid4, storage=_Storage(), user_id="u1",
                bgm_name="mat-rain", start_sec=0, play_sec=8,
                preserve_voice=True)
            doc4 = project.load(fid4)
            check(got4["ok"] and got4["preserved_voice"],
                  "纯 BGM 工具保留已有旁白轨并发布新版本")
            check(doc4["bgm"]["material_id"] == "mat-rain"
                  and doc4["bgm"]["start_sec"] == 0
                  and doc4["bgm"]["play_sec"] == 8,
                  f"音轨起点/时长写回工程：{doc4.get('bgm')}")
            check(doc4["object_key"] == "renders/bgm.mp4"
                  and (film4 / "audio.m4a").read_bytes() == b"mixed-audio"
                  and (film4 / "bgm-source.m4a").read_bytes() == b"bgm-excerpt",
                  "新成片指针与混音/截取音频均原子落盘")
            check(trim_args and "-t" in trim_args[0] and "8.000" in trim_args[0],
                  f"前 8 秒确实在混音前截取：{trim_args[:1]}")
            check(mix_seen.get("track") == film4 / "voice/voice.m4a",
                  f"混音底轨使用纯旁白而不是旧混音：{mix_seen.get('track')}")
        finally:
            (voice_retry.bgm_pick.resolve, voice_retry.run_async,
             voice_retry.bgm_pick.mix_into, voice_retry.voice.mux_async,
             voice_retry.deliver.publish) = saved_bgm

    if old_out is None:
        os.environ.pop("SIMPLE_OUT_DIR", None)
    else:
        os.environ["SIMPLE_OUT_DIR"] = old_out
    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
