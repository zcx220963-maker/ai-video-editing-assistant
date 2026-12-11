# -*- coding: utf-8 -*-
"""成片配音的检查与“只重配失败镜”。

这条服务把配音从一次性生成提升成可恢复的工程能力：

    1. 读取工程里保存的 ``voice_manifest.json``，说清哪几镜失败；
    2. 复用已成功镜头的 mp3，只让失败镜重新请求 TTS；
    3. 重建纯旁白轨，并把原配乐重新混回去；
    4. 用原视频画面 + 新音轨重封装、上传，回一张可直接替换的播放卡。

所有音频写入都走 ``simple.voice`` 的原子实现。重配中途取消时，旧成片与旧音轨
都不会先被删掉；只有新轨完整生成后才更新工程指针。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from open_storyline.simple import deliver, kernel, project, voice
from open_storyline.simple.ffmpeg import run_async
from open_storyline import mediaops

from . import bgm as bgm_pick


def _film_dir(film_id: str) -> Path:
    root = project.root().resolve()
    target = project.dir_of(str(film_id)).resolve()
    if target == root or root not in target.parents:
        raise ValueError("film_id 不合法")
    return target


def _manifest_path(film_id: str, doc: dict[str, Any]) -> Path:
    film_dir = _film_dir(film_id)
    raw = str(doc.get("voice_manifest") or "voice/voice_manifest.json")
    path = (film_dir / raw).resolve()
    if film_dir not in path.parents:
        raise ValueError("voice_manifest 路径越界")
    return path


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        return row if isinstance(row, dict) else {}
    except (OSError, ValueError):
        return {}


def _failed(manifest: dict[str, Any]) -> list[int]:
    out: list[int] = []
    for row in manifest.get("shots") or []:
        if not isinstance(row, dict):
            continue
        try:
            shot = int(row.get("index"))
        except (TypeError, ValueError):
            continue
        if str(row.get("status") or "") != "done":
            out.append(shot)
    return sorted(set(out))


def _over_for_secs(voiced: dict[str, Any], secs: list[float]) -> list[int]:
    """按现有工程每镜真实时长判断旁白是否会被截断。"""
    out: list[int] = []
    for i, sec in enumerate(float(v or 0.0) for v in (voiced.get("secs") or [])):
        if i < len(secs) and sec > secs[i] + 0.02:
            out.append(i + 1)
    return out


def _copy_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex}.part")
    try:
        shutil.copyfile(src, tmp)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def status(film_id: str, *, user_id: str = "") -> dict[str, Any]:
    """配音 manifest 的只读视图。没有 manifest 的旧工程如实返回 unavailable。"""
    doc = project.load(str(film_id), user_id=user_id)
    path = _manifest_path(film_id, doc)
    if not path.is_file():
        return {
            "film_id": str(film_id),
            "available": False,
            "message": "这条片子是旧工程，没有逐镜配音清单，不能只重配失败镜。",
            "failed_shots": [],
            "done_shots": 0,
            "total_shots": len(doc.get("secs") or []),
        }
    manifest = _read_manifest(path)
    shots = [row for row in (manifest.get("shots") or []) if isinstance(row, dict)]
    failed = _failed(manifest)
    return {
        "film_id": str(film_id),
        "available": True,
        "voice": manifest.get("voice") or (doc.get("voice_profile") or {}).get("voice") or "",
        "rate": manifest.get("rate") or (doc.get("voice_profile") or {}).get("rate") or "",
        "failed_shots": failed,
        "done_shots": sum(1 for row in shots if row.get("status") == "done"),
        "total_shots": len(shots) or len(doc.get("secs") or []),
    }


async def retry_failed(film_id: str, *, storage: Any, user_id: str) -> dict[str, Any]:
    """只重配 manifest 中非 done 的镜头，并发布一条音轨已替换的新成片。"""
    film_id = str(film_id)
    doc = project.load(film_id, user_id=user_id)
    film_dir = _film_dir(film_id)
    manifest_path = _manifest_path(film_id, doc)
    if not manifest_path.is_file():
        raise ValueError("这条旧工程没有逐镜配音清单，无法只重配失败镜")

    manifest = _read_manifest(manifest_path)
    failed = _failed(manifest)
    if not failed:
        return {"ok": True, "film_id": film_id, "changed": False,
                "failed_shots": [], "message": "没有失败镜，不需要重配。"}

    shots = list((doc.get("plan") or {}).get("shots") or [])
    secs = [float(v) for v in (doc.get("secs") or [])]
    if not shots or len(shots) != len(secs):
        raise ValueError("工程分镜与镜长不一致，不能安全重配")
    texts = [str((row or {}).get("text") or "") for row in shots]
    over_shots: list[int] = []

    with tempfile.TemporaryDirectory(prefix=f"voice-retry-{film_id}-") as td:
        work = Path(td)
        staged_voice_dir = work / "voice"
        shutil.copytree(manifest_path.parent, staged_voice_dir)
        profile = doc.get("voice_profile") or {}
        voiced = await voice.narrate(
            texts,
            staged_voice_dir,
            voice=str(manifest.get("voice")
                      or profile.get("voice") or voice.DEFAULT_VOICE),
            rate=str(manifest.get("rate")
                     or profile.get("rate") or voice.DEFAULT_RATE),
        )
        if voiced.get("failed"):
            raise RuntimeError(
                "重试仍有失败镜："
                + "、".join(str(n) for n in voiced["failed"])
            )
        over_shots = _over_for_secs(voiced, secs)

        voice_track = await voice.build_track_async(
            [Path(p) if p else None for p in voiced.get("files") or []],
            secs,
            work / "voice.m4a",
            work=work / "pieces",
        )

        final_track = voice_track
        bgm_meta = doc.get("bgm") or {}
        bgm_name = str(bgm_meta.get("material_id") or bgm_meta.get("filename") or "")
        if bgm_name:
            mixed, tune = await bgm_pick.mix_into(
                voice_track,
                work / "audio.m4a",
                storage=storage,
                user_id=user_id,
                prompt=str(doc.get("prompt") or ""),
                total_sec=sum(secs),
                work_dir=kernel.out_dir() / "bgm",
                bgm_name=bgm_name,
            )
            if tune is None:
                raise RuntimeError(
                    "原配乐无法重新取回；为免新旁白覆盖掉配乐，本次没有替换旧成片")
            final_track = mixed

        object_key = str(doc.get("object_key") or "")
        if not object_key:
            raise ValueError("工程里没有成片对象键，无法只替换音轨")
        old_video = await storage.objects.localize(object_key, work / "old")
        new_video = work / "retry-av.mp4"
        await voice.mux_async(Path(old_video), Path(final_track), new_video)
        pub = await deliver.publish(
            new_video, storage=storage, user_id=user_id)

        # 成功镜先在临时目录里生成；直到新成片已上传，才提交回工程。
        for src in voiced.get("files") or []:
            if src:
                src = Path(src)
                if src.is_file():
                    _copy_atomic(src, manifest_path.parent / src.name)
        _copy_atomic(voice_track, manifest_path.parent / "voice.m4a")
        _copy_atomic(final_track, film_dir / "audio.m4a")
        project.update(
            film_id, user_id=user_id,
            audio="audio.m4a",
            voice_only="voice/voice.m4a",
            voice_profile={
                **(doc.get("voice_profile") or {}),
                "voice": voiced.get("voice") or "",
                "rate": voiced.get("rate") or "",
                "failed_shots": [],
                "over_shots": over_shots,
                "dir": "voice",
            },
            mp4_url=pub["url"],
            object_key=pub["object_key"],
        )
        # manifest 最后提交：即使前面任何一步失败，旧清单仍会显示“失败镜”，
        # 用户可以安全再点一次，不会出现“按钮消失但成片其实没换成新音轨”。
        _copy_atomic(staged_voice_dir / "voice_manifest.json", manifest_path)
    return {
        "ok": True,
        "film_id": film_id,
        "changed": True,
        "failed_shots": [],
        "retried_shots": failed,
        "over_shots": over_shots,
        "media_url": pub["url"],
        "video": pub["object_key"],
        "duration": round(sum(secs), 2),
        "size_mb": round(pub["bytes"] / 1048576, 1),
    }


async def apply_voiceover(
    film_id: str,
    *,
    storage: Any,
    user_id: str,
    voice_name: str = voice.DEFAULT_VOICE,
    rate: str = voice.DEFAULT_RATE,
    bgm_name: str = "",
) -> dict[str, Any]:
    """给一条已有成片加旁白，画面不重渲染。

    旧工程如果已有 ``audio`` 但从未生成过 ``voice_manifest``/``voice_only``，
    那段音频视为原配乐：先保留成 ``bgm-source.m4a``，再与新的逐镜旁白混音。
    全程在临时目录生成，只有新成片上传成功后才更新工程。
    """
    film_id = str(film_id)
    doc = project.load(film_id, user_id=user_id)
    film_dir = _film_dir(film_id)
    shots = list((doc.get("plan") or {}).get("shots") or [])
    secs = [float(v) for v in (doc.get("secs") or [])]
    if not shots or len(shots) != len(secs):
        raise ValueError("工程分镜与镜长不一致，不能安全加旁白")
    texts = [str((row or {}).get("text") or "") for row in shots]
    voice_dir = film_dir / "voice"

    old_audio_name = str(doc.get("audio") or "")
    old_audio = film_dir / old_audio_name if old_audio_name else None
    old_is_bgm = bool(
        old_audio and old_audio.is_file()
        and not doc.get("voice_manifest") and not doc.get("voice_only")
    )
    local_bgm = film_dir / str((doc.get("bgm") or {}).get("filename") or "")
    if not local_bgm.is_file():
        local_bgm = None

    with tempfile.TemporaryDirectory(prefix=f"voice-add-{film_id}-") as td:
        work = Path(td)
        staged_voice_dir = work / "voice"
        if voice_dir.is_dir():
            shutil.copytree(voice_dir, staged_voice_dir)
        else:
            staged_voice_dir.mkdir(parents=True)
        voiced = await voice.narrate(
            texts, staged_voice_dir, voice=voice_name, rate=rate)
        if voiced.get("failed"):
            raise RuntimeError(
                "仍有镜头配音失败："
                + "、".join(str(n) for n in voiced["failed"]))
        over_shots = _over_for_secs(voiced, secs)

        voice_track = await voice.build_track_async(
            [Path(p) if p else None for p in voiced.get("files") or []],
            secs,
            work / "voice.m4a",
            work=work / "pieces",
        )
        final_track = voice_track
        bgm_meta: dict[str, Any] = {}
        object_key = str(doc.get("object_key") or "")
        if not object_key:
            raise ValueError("工程里没有成片对象键，无法只替换音轨")
        old_video = await storage.objects.localize(object_key, work / "old")

        picked: dict[str, Any] | None = None
        if local_bgm is not None:
            picked = {"path": local_bgm, "filename": local_bgm.name,
                      "material_id": "", "origin": "project"}
        elif old_is_bgm:
            picked = {"path": old_audio, "filename": old_audio.name,
                      "material_id": "", "origin": "project"}
        elif not doc.get("voice_manifest") and not doc.get("voice_only"):
            # 旧工程可能只存了成片指针，工程目录里的 audio 文件已被清理。
            # 没有旁白 manifest 说明这条视频当前是“纯配乐版”，可安全从
            # 旧成片里抽回原配乐作为 BGM 源；抽不出来就退化为无配乐。
            extracted = work / "bgm-from-video.m4a"
            try:
                await run_async([
                    "-i", str(old_video), "-map", "0:a:0", "-vn",
                    "-c:a", "aac", "-b:a", "192k", str(extracted),
                ], stage="audio")
                picked = {"path": extracted, "filename": "bgm-from-video.m4a",
                          "material_id": "", "origin": "project_video"}
            except Exception:  # noqa: BLE001 - 没音轨就继续生成无声旁白片
                picked = None
        else:
            name = str(bgm_name or "").strip()
            if name:
                picked = await bgm_pick.resolve(
                    storage, user_id, str(doc.get("prompt") or ""),
                    work_dir=kernel.out_dir() / "bgm",
                    need_sec=sum(secs), name=name)
        if picked is not None:
            mixed, tune = await bgm_pick.mix_into(
                voice_track, work / "audio.m4a",
                storage=storage, user_id=user_id,
                prompt=str(doc.get("prompt") or ""),
                total_sec=sum(secs),
                work_dir=kernel.out_dir() / "bgm",
                bgm_name="", picked=picked,
            )
            if tune is None:
                raise RuntimeError("原配乐混音失败，未生成新成片")
            final_track = mixed
            bgm_meta = {
                "filename": "bgm-source.m4a",
                "source": "project",
                "origin": tune.get("origin") or "project",
            }

        new_video = work / "voiced.mp4"
        await voice.mux_async(Path(old_video), Path(final_track), new_video)
        pub = await deliver.publish(new_video, storage=storage, user_id=user_id)

        voice_dir.mkdir(parents=True, exist_ok=True)
        for src in voiced.get("files") or []:
            if src:
                src = Path(src)
                if src.is_file():
                    _copy_atomic(src, voice_dir / src.name)
        _copy_atomic(voice_track, voice_dir / "voice.m4a")
        _copy_atomic(final_track, film_dir / "audio.m4a")
        if bgm_meta and picked is not None:
            _copy_atomic(Path(picked["path"]), film_dir / "bgm-source.m4a")

        project.update(
            film_id, user_id=user_id,
            audio="audio.m4a",
            voice_only="voice/voice.m4a",
            voice_manifest="voice/voice_manifest.json",
            voice_profile={
                "voice": voiced.get("voice") or voice_name,
                "rate": voiced.get("rate") or rate,
                "failed_shots": [],
                "over_shots": over_shots,
                "dir": "voice",
            },
            bgm=bgm_meta,
            mp4_url=pub["url"],
            object_key=pub["object_key"],
        )
        _copy_atomic(
            staged_voice_dir / "voice_manifest.json",
            voice_dir / "voice_manifest.json")
    return {
        "ok": True,
        "film_id": film_id,
        "title": (doc.get("plan") or {}).get("title") or "",
        "shots": len(shots),
        "duration": round(sum(secs), 2),
        "voice": voiced.get("voice") or voice_name,
        "rate": voiced.get("rate") or rate,
        "failed_shots": [],
        "over_shots": over_shots,
        "bgm": bgm_meta.get("filename") or "",
        "media_url": pub["url"],
        "video": pub["object_key"],
        "size_mb": round(pub["bytes"] / 1048576, 1),
    }


async def apply_bgm(
    film_id: str,
    *,
    storage: Any,
    user_id: str,
    bgm_name: str,
    start_sec: float = 0.0,
    play_sec: float = 0.0,
    preserve_voice: bool = True,
) -> dict[str, Any]:
    """给已有成片添加/替换 BGM，画面不重渲染，也不需要重新生成旁白。

    有 ``voice/voice.m4a`` 时把它作为人声底轨并与 BGM 混音；没有旁白轨时输出纯 BGM。
    ``start_sec`` / ``play_sec`` 控制从原音频哪里取多长，短于成片时会循环铺满。
    """
    fid = str(film_id)
    doc = project.load(fid, user_id=user_id)
    film_dir = _film_dir(fid)
    object_key = str(doc.get("object_key") or "")
    if not object_key:
        raise ValueError("工程里没有成片对象键，无法替换音轨")
    secs = [float(v) for v in (doc.get("secs") or [])]
    start = max(0.0, float(start_sec or 0.0))
    play = max(0.0, float(play_sec or 0.0))

    with tempfile.TemporaryDirectory(prefix=f"bgm-edit-{fid}-") as td:
        work = Path(td)
        old_video = await storage.objects.localize(object_key, work / "old")
        total_sec = sum(secs)
        if total_sec <= 0:
            total_sec = float((await asyncio.to_thread(mediaops.probe, old_video))["duration"])
        name = str(bgm_name or "").strip()
        existing = doc.get("bgm") or {}
        if not name:
            name = str(existing.get("material_id") or existing.get("source") or "")
        if not name:
            raise ValueError("没有指定 BGM：请传 material_id 或曲名")
        picked = await bgm_pick.resolve(
            storage, user_id, str(doc.get("prompt") or ""),
            work_dir=kernel.out_dir() / "bgm",
            need_sec=play or total_sec, name=name)
        if picked is None:
            raise ValueError(f"找不到指定的 BGM：{name}")

        source = Path(picked["path"])
        excerpt = source
        if start > 0 or play > 0:
            excerpt = work / "bgm-excerpt.m4a"
            args = ["-ss", f"{start:.3f}", "-i", str(source), "-vn"]
            if play > 0:
                args += ["-t", f"{play:.3f}"]
            args += ["-c:a", "aac", "-b:a", "192k", str(excerpt)]
            await run_async(args, stage="audio")

        voice_track: Path | None = None
        if preserve_voice:
            relative = str(doc.get("voice_only") or "voice/voice.m4a")
            candidate = (film_dir / relative).resolve()
            if film_dir in candidate.parents and candidate.is_file():
                voice_track = candidate

        final_track = await bgm_pick.mix_into(
            voice_track, work / "audio.m4a",
            storage=storage, user_id=user_id,
            prompt=str(doc.get("prompt") or ""),
            total_sec=total_sec,
            work_dir=kernel.out_dir() / "bgm",
            bgm_name="",
            picked={**picked, "path": excerpt},
        )
        if final_track[1] is None:
            raise RuntimeError("BGM 混音失败，未生成新成片")

        new_video = work / "bgm-video.mp4"
        await voice.mux_async(Path(old_video), Path(final_track[0]), new_video)
        pub = await deliver.publish(new_video, storage=storage, user_id=user_id)

        _copy_atomic(Path(final_track[0]), film_dir / "audio.m4a")
        _copy_atomic(excerpt, film_dir / "bgm-source.m4a")
        bgm_meta = {
            "filename": "bgm-source.m4a",
            "source": picked.get("filename") or name,
            "material_id": picked.get("material_id") or "",
            "origin": picked.get("origin") or "project",
            "start_sec": round(start, 3),
            "play_sec": round(play, 3),
        }
        project.update(
            fid, user_id=user_id,
            audio="audio.m4a",
            bgm=bgm_meta,
            mp4_url=pub["url"],
            object_key=pub["object_key"],
        )
    return {
        "ok": True,
        "film_id": fid,
        "title": (doc.get("plan") or {}).get("title") or "",
        "duration": round(total_sec, 2),
        "bgm": bgm_meta,
        "preserved_voice": bool(voice_track),
        "media_url": pub["url"],
        "video": pub["object_key"],
        "size_mb": round(pub["bytes"] / 1048576, 1),
    }
