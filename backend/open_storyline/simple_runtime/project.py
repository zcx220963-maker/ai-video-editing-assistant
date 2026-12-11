# -*- coding: utf-8 -*-
"""工程落盘：一条片子的**全部可重算材料**存成一个目录，随时能改一镜再渲。

为什么必须有这一层：没有它，用户说"第 7 镜那个太阳太大了"，
唯一的办法是**整条重跑**——24 次调用、15 分钟，而且重跑出来的第 7 镜还是另一个样子。
这正是"Claude + Remotion"那种工作流和"点一下生成"的分界线：
前者的产物是**工程**（可改、可只重渲一镜），后者是**一个 mp4**（黑箱）。

目录结构（`/app/.runtime/simple/films/<id>/`）：

    film.json     分镜 / 每镜秒数 / 转场 / 每镜代码 / 质检读数 / 成片链接
    film.tsx      拼好的整片模块（渲不出来时这是唯一能查的东西）
    s01.tsx …     每镜单独一份，方便人直接读改

`film.json` 里的 `bodies` 是**每镜的组件体**（不含 import/export），
拼装规则在 `film.assemble()`——所以改完一镜只需要重新拼一次，不用再问模型。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from ..simple import kernel, project_meta

#: 一屏能列几条。列表只是给"我刚才做的那个片子呢"用的，不做分页。
LIST_LIMIT = 10


def root() -> Path:
    d = kernel.out_dir() / "films"
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_id() -> str:
    """按时间排序的短 id：`20261025-0829-3f2a`。

    为什么不用 uuid：人要在日志和对话里认出"哪一条"，时间前缀比随机串有用得多。
    """
    import uuid
    return time.strftime("%Y%m%d-%H%M") + "-" + uuid.uuid4().hex[:4]


def id_for_conversation(user_id: str, conversation_id: str) -> str:
    """A conversation maps to one stable main-film id."""
    return project_meta.id_for_conversation(user_id, conversation_id)


def dir_of(film_id: str) -> Path:
    return root() / film_id


def _subtitles(plan: dict[str, Any], secs: list[float]) -> list[dict[str, Any]]:
    """把逐镜字幕从分镜里抽成工程级稳定副本。

    未来分镜内部字段可以演进，但 ``subtitles`` 的读取契约不变：
    ``[{shot, text, sec}]``。读字幕的人不需要再猜计划结构，也不需要
    ``read_node_history``。
    """
    rows: list[dict[str, Any]] = []
    for i, shot in enumerate((plan or {}).get("shots") or []):
        text = str((shot or {}).get("text") or "").strip()
        if not text:
            continue
        rows.append({
            "shot": i + 1,
            "text": text,
            "sec": round(float(secs[i]), 2) if i < len(secs) else None,
        })
    return rows


def save(film_id: str, *, code: str, prompt: str, seconds: float, aspect: str,
         fps: int, plan: dict[str, Any], secs: list[float], kinds: list[str],
         bodies: list[str], audit: dict[str, Any] | None = None,
         coverage: dict[str, Any] | None = None, calls: int = 0,
         rewritten: list[int] | None = None,
         fallback: list[int] | None = None,
         mp4_url: str = "", object_key: str = "",
         audio: str = "", mode: str = "", owner_user_id: str = "",
         conversation_id: str = "", version_id: str = "",
         version_hash: str = "") -> Path:
    """落盘。返回 film.json 的路径。

    `audio` 是这条片子的音轨（工程目录里的相对文件名）。重渲时**画面重做、音轨照用**
    ——旁白与镜长是一起定下来的，重渲不该让声音变一遍。

    `mode` 必须落盘：改一镜时要按这条片子自己的画法重写（叙事片用动效写手重画，
    出来就是一帧几何色块混在剪影叙事里）。不存它，`reshoot` 只能猜。
    """
    d = dir_of(film_id)
    d.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    existing_path = d / "film.json"
    if existing_path.is_file():
        try:
            existing = json.loads(existing_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
    old_owner = project_meta.infer_owner(existing) if existing else ""
    owner = str(
        owner_user_id or existing.get("owner_user_id") or old_owner or "").strip()
    if owner and old_owner and owner != old_owner:
        raise PermissionError("影片工程不属于当前用户")
    history = list(existing.get("version_history") or [])
    version = max(1, int(existing.get("version") or 1))
    next_hash = str(version_hash or "").strip()
    if existing and not next_hash:
        next_hash = project_meta.creative_hash({
            **existing, "_code": code,
            "plan": plan or {}, "secs": list(secs),
            "bodies": list(bodies), "kinds": list(kinds),
        })
    old_hash = str(existing.get("version_hash") or "").strip()
    if existing and next_hash and next_hash != old_hash:
        project_meta.archive_current(film_id, existing)
        project_meta.append_history(existing)
        history = list(existing.get("version_history") or [])
        version += 1
    if not existing:
        version = 1
    if next_hash:
        version_id = str(version_id or f"ver-{next_hash[:24]}")

    (d / "film.tsx").write_text(code, encoding="utf-8")
    for i, body in enumerate(bodies):
        (d / f"s{i + 1:02d}.tsx").write_text(body, encoding="utf-8")

    rounded_secs = [round(float(s), 2) for s in secs]
    plan = plan or {}
    final_hash = next_hash or project_meta.creative_hash({
        "plan": plan, "secs": rounded_secs, "bodies": list(bodies),
        "kinds": list(kinds), "code": code,
    })
    doc = {
        "id": film_id,
        "created_at": time.time(),
        "prompt": prompt,
        "seconds": round(float(seconds), 2),
        "aspect": aspect,
        "fps": int(fps),
        "mode": mode or "",
        "title": str((plan or {}).get("title") or ""),
        "plan": plan,
        "secs": rounded_secs,
        "subtitles": _subtitles(plan, rounded_secs),
        "subtitle_source": "plan.shots[].text",
        "kinds": list(kinds),
        "bodies": list(bodies),
        "audit": audit or {},
        "coverage": coverage or {},
        "calls": int(calls),
        "rewritten": list(rewritten or []),
        "fallback": list(fallback or []),
        "mp4_url": mp4_url,
        "object_key": object_key,
        "audio": audio,
        "owner_user_id": owner,
        "conversation_id": str(
            conversation_id or existing.get("conversation_id") or ""),
        "main_film_id": str(existing.get("main_film_id") or film_id),
        "version": version,
        "version_id": version_id,
        "version_hash": final_hash,
        "version_history": history,
    }
    path = d / "film.json"
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def load(film_id: str, *, user_id: str = "") -> dict[str, Any]:
    """读工程。不存在就抛 `FileNotFoundError`——调用方负责翻成一句人话。"""
    path = dir_of(film_id) / "film.json"
    if not path.exists():
        raise FileNotFoundError(f"找不到工程 {film_id}")
    doc = json.loads(path.read_text(encoding="utf-8"))
    owner = project_meta.infer_owner(doc)
    if user_id and owner != str(user_id):
        raise PermissionError("影片工程不属于当前用户")
    return doc


def update(film_id: str, *, user_id: str = "", creative: bool = False,
           version_id: str = "", version_hash: str = "", **fields: Any) -> dict[str, Any]:
    """改几个字段再存回去；creative=True 时先快照旧 FilmVersion。"""
    doc = load(film_id, user_id=user_id)
    if creative:
        next_doc = {**doc, **fields}
        next_hash = str(version_hash or project_meta.creative_hash(next_doc))
        if next_hash != str(doc.get("version_hash") or ""):
            project_meta.archive_current(film_id, doc)
            project_meta.append_history(doc)
            doc["version"] = max(1, int(doc.get("version") or 1)) + 1
            doc["version_id"] = str(version_id or f"ver-{next_hash[:24]}")
            doc["version_hash"] = next_hash
    doc.update(fields)
    if "subtitles" not in fields and ("plan" in fields or "secs" in fields):
        doc["subtitles"] = _subtitles(
            doc.get("plan") or {}, [float(v) for v in (doc.get("secs") or [])])
        doc["subtitle_source"] = "plan.shots[].text"
    (dir_of(film_id) / "film.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return doc


def list_recent(limit: int = LIST_LIMIT, *, user_id: str = "",
                conversation_id: str = "") -> list[dict[str, Any]]:
    """最近的工程（只读 film.json 的头部字段，不读 bodies——那会很慢）。"""
    out: list[dict[str, Any]] = []
    try:
        dirs = sorted(root().iterdir(), key=lambda p: p.name, reverse=True)
    except OSError:
        return []
    for d in dirs:
        if len(out) >= limit:
            break
        f = d / "film.json"
        if not f.exists():
            continue
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        owner = project_meta.infer_owner(doc)
        if user_id and owner != str(user_id):
            continue
        if conversation_id and str(doc.get("conversation_id") or "") != str(conversation_id):
            continue
        out.append({
            "id": doc.get("id") or d.name,
            "title": doc.get("title") or "",
            "prompt": doc.get("prompt") or "",
            "seconds": doc.get("seconds"),
            "mode": doc.get("mode") or "",
            "shots": len(doc.get("bodies") or []),
            "calls": doc.get("calls"),
            "audio": doc.get("audio") or "",
            "voice_manifest": doc.get("voice_manifest") or "",
            "voice_failed_shots": list(
                (doc.get("voice_profile") or {}).get("failed_shots") or []),
            "object_key": doc.get("object_key") or "",
            "mp4_url": doc.get("mp4_url") or "",
            "created_at": doc.get("created_at"),
            "owner_user_id": owner,
            "conversation_id": doc.get("conversation_id") or "",
            "version": int(doc.get("version") or 1),
            "version_id": doc.get("version_id") or "",
        })
    return out


def main_film_id(user_id: str, conversation_id: str) -> str:
    """Return the existing main film or create a stable id for this conversation."""
    if not user_id or not conversation_id:
        return new_id()
    rows = list_recent(
        limit=1, user_id=str(user_id), conversation_id=str(conversation_id))
    return str(rows[0]["id"]) if rows else id_for_conversation(
        str(user_id), str(conversation_id))


def backfill_legacy_owners(*, write: bool = False,
                           default_owner: str = "") -> dict[str, Any]:
    """Infer legacy owner ids from object keys and optionally persist them."""
    return project_meta.backfill(
        root(), write=write, default_owner=default_owner)
