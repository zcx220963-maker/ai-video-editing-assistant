"""Ownership and FilmVersion metadata helpers for simple film projects."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

_OWNER_IN_KEY = re.compile(r"(?:^|/)(u-[^/]+)/")


def id_for_conversation(user_id: str, conversation_id: str) -> str:
    payload = f"{str(user_id or '')}\0{str(conversation_id or '')}".encode("utf-8")
    return "fp-" + hashlib.sha256(payload).hexdigest()[:20]


def infer_owner(doc: dict[str, Any]) -> str:
    key = str(doc.get("object_key") or "").replace("\\", "/")
    if "/cron/" in key:
        return "cron"
    match = _OWNER_IN_KEY.search(key)
    if match:
        return match.group(1)
    return str(doc.get("owner_user_id") or "").strip()


def creative_hash(doc: dict[str, Any]) -> str:
    payload = {
        "plan": doc.get("plan") or {},
        "secs": doc.get("secs") or [],
        "bodies": doc.get("bodies") or [],
        "kinds": doc.get("kinds") or [],
        "code": doc.get("_code") or "",
    }
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def version_dir(film_id: str, version: int, version_id: str) -> Path:
    from . import project

    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(version_id or "")).strip("._")
    return project.dir_of(film_id) / "versions" / f"v{int(version):04d}-{safe or 'snapshot'}"


def archive_current(film_id: str, doc: dict[str, Any]) -> None:
    from . import project

    version = max(1, int(doc.get("version") or 1))
    version_id = str(doc.get("version_id") or creative_hash(doc)[:24])
    target = version_dir(film_id, version, version_id)
    target.mkdir(parents=True, exist_ok=True)
    source = project.dir_of(film_id)
    for name in ("film.json", "film.tsx"):
        path = source / name
        if path.is_file():
            shutil.copy2(path, target / name)
    for path in source.glob("s*.tsx"):
        if path.is_file():
            shutil.copy2(path, target / path.name)


def append_history(doc: dict[str, Any]) -> None:
    history = list(doc.get("version_history") or [])
    version = max(1, int(doc.get("version") or 1))
    if any(int(row.get("version") or 0) == version for row in history):
        doc["version_history"] = history
        return
    history.append({
        "version": version,
        "version_id": str(doc.get("version_id") or ""),
        "version_hash": str(doc.get("version_hash") or ""),
        "created_at": float(doc.get("created_at") or time.time()),
        "snapshot": version_dir(
            str(doc.get("id") or ""), version,
            str(doc.get("version_id") or ""),
        ).name,
    })
    doc["version_history"] = history


def backfill(root: Path, *, write: bool = False,
             default_owner: str = "") -> dict[str, Any]:
    changed: list[str] = []
    unresolved: list[str] = []
    try:
        dirs = list(root.iterdir())
    except OSError:
        return {"changed": changed, "unresolved": unresolved}
    for directory in dirs:
        path = directory / "film.json"
        if not path.is_file():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        owner = infer_owner(doc)
        if not owner and default_owner:
            owner = str(default_owner)
        if not owner:
            unresolved.append(directory.name)
            continue
        if str(doc.get("owner_user_id") or "") == owner:
            continue
        changed.append(directory.name)
        if write:
            doc["owner_user_id"] = owner
            path.write_text(
                json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"changed": changed, "unresolved": unresolved}
