# -*- coding: utf-8 -*-
"""Explicit built-in skill retirement and attachment cleanup."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.skill import SkillLoader  # noqa: E402
from agent_framework.storage import build_storage  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def write_skill(root: Path, name: str, body: str) -> None:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: test\n---\n\n{body}\n",
        encoding="utf-8")


async def put_row(storage, name: str, *, owner_user_id: str | None,
                  object_key: str) -> None:
    async def chunks():
        yield b"attachment"

    await storage.objects.put(
        object_key, chunks(), content_type="text/plain", size=10)
    await storage.skills.upsert(
        name, "retired body", description="retired",
        owner_user_id=owner_user_id,
        files=[{"relpath": "demo.txt", "object_key": object_key, "bytes": 10}])


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="retired-skills-") as td:
        base = Path(td)
        skills = base / "skills"
        write_skill(skills, "active_skill", "active")
        (base / "retired_skills.json").write_text(json.dumps({
            "builtin_skills": [
                "motion_explainer_skill",
                "user_owned_same_name",
            ],
        }), encoding="utf-8")
        write_skill(base / "retired", "legacy_skill", "legacy")

        storage = build_storage("memory")
        await storage.start()
        loader = SkillLoader(storage)

        retired_key = "skills/motion_explainer_skill/demo.txt"
        await put_row(
            storage, "motion_explainer_skill", owner_user_id=None,
            object_key=retired_key)
        await put_row(
            storage, "legacy_skill", owner_user_id=None,
            object_key="skills/legacy_skill/demo.txt")
        await put_row(
            storage, "keep_system_skill", owner_user_id=None,
            object_key="skills/keep_system_skill/demo.txt")
        await put_row(
            storage, "style_existing", owner_user_id=None,
            object_key="skills/style_existing/demo.txt")
        await put_row(
            storage, "user_owned_same_name", owner_user_id="u1",
            object_key="skills/user_owned_same_name/demo.txt")

        imported1 = await loader.sync_from_dir(skills)
        names1 = {s.name for s in await loader.discover()}
        check(imported1 == ["active_skill"], f"活跃技能正常导入：{imported1}")
        check("motion_explainer_skill" not in names1
              and "legacy_skill" not in names1,
              "显式清单和旧 retired/ 目录中的内置技能都被删除")
        check(await storage.skills.get("motion_explainer_skill") is None,
              "退役技能 skills 行已删除")
        check(await storage.db.select(
                  "skill_files", where={"skill": "motion_explainer_skill"}) == [],
              "退役技能 skill_files 行已删除")
        check(await storage.objects.head(retired_key) is None,
              "退役技能对象存储附件已清理")
        check({"keep_system_skill", "style_existing", "user_owned_same_name"}
              <= names1,
              "非退役系统技能、style 技能和用户技能保留")
        check(await storage.skills.get("user_owned_same_name") is not None,
              "即使同名出现在清单中，用户技能也不能被系统退役删除")

        imported2 = await loader.sync_from_dir(skills)
        names2 = {s.name for s in await loader.discover()}
        check(imported2 == ["active_skill"] and names2 == names1,
              "重复同步幂等，不报错也不改变结果")

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
