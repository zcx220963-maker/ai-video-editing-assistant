"""分层记忆 P0 验证（不联网）：参数槽继承、指代消解、条目落库、审计。

三段：
  A. 纯函数（不碰库）：继承优先级 / 槽名归一 / 空值不覆盖 / 别名匹配与阈值
  B. 内存引擎（build_storage("memory")）：四张表在内存引擎里同样可读写
  C. 真 PG（PgDatastore + ensure_schema）：DDL 能建出来、门面在真库上行为一致

运行：  python tests/test_memory_layer.py
退出码 0 = 全过（供 CI 用）。

P0 阶段**没有任何主流程调用点**——本用例就是这层唯一的使用者；接线在 P1/P2 再做。
"""

from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

import asyncio
import os
import sys
import uuid

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from agent_framework.memory_layer import (
    MemoryLayer,
    match_alias,
    merge_slots,
    normalize_alias,
    normalize_slot,
    resolve_slots,
)
from agent_framework.storage import build_storage
from agent_framework.storage.db import PgDatastore

_checks = 0
_fails = 0


def check(cond: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'✓' if cond else '✗'} {label}")
    if not cond:
        _fails += 1


# ---------------------------------------------------------------------------
# A. 纯函数
# ---------------------------------------------------------------------------

def test_pure() -> None:
    print("\n[A] 纯函数：参数槽继承")
    rows = [
        {"slot_key": "aspect", "scope": "user", "value": "竖屏", "source_run_id": None},
        {"slot_key": "aspect", "scope": "session", "value": "横屏", "source_run_id": None},
        {"slot_key": "aspect", "scope": "run", "value": "方形", "source_run_id": "r1"},
    ]
    check(resolve_slots(rows)["aspect"] == "方形", "三档都在时 run 最优先")
    check(resolve_slots(rows[:2])["aspect"] == "横屏", "没有 run 时 session 压 user")
    check(resolve_slots(rows[:1])["aspect"] == "竖屏", "只剩 user 时用 user")
    check(merge_slots(rows)["aspect"]["scope"] == "run", "合并结果带来源 scope（可追溯）")

    check(normalize_slot(" Aspect Ratio ") == "aspect ratio", "槽名归一：去空白/小写")
    check(resolve_slots([
        {"slot_key": "aspect", "scope": "run", "value": None},
        {"slot_key": "aspect", "scope": "user", "value": "竖屏"},
    ])["aspect"] == "竖屏", "run 级空值不覆盖 user（空值不算设置）")
    check(resolve_slots(rows, keys=["aspect"]) == {"aspect": "方形"}, "按 keys 取指定槽")
    check(resolve_slots(rows, keys=["duration"]) == {}, "缺的槽不补默认值")

    print("\n[A] 纯函数：指代消解")
    check(normalize_alias(" 上次那条「蓝天」片子！") == "上次那条蓝天片子", "别名归一（标点/空白）")
    aliases = [
        {"alias": "蓝天片子", "entity_type": "film", "entity_id": "f1", "confidence": 0.9},
        {"alias": "夜空", "entity_type": "material", "entity_id": "m1", "confidence": 0.8},
        {"alias": "低置信样例", "entity_type": "film", "entity_id": "f9", "confidence": 0.2},
    ]
    got = match_alias("上次那条蓝天片子", aliases)
    check(got is not None and got[0] == "film" and got[1] == "f1", f"包含命中 film（{got}）")
    check(match_alias("蓝天片子", aliases)[2] == 0.9, "精确命中的分数等于登记置信度")
    check(match_alias("随便聊聊", aliases) is None, "无关文本不猜（返回 None 让调用方回问）")
    check(match_alias("低置信样例", aliases) is None, "登记置信度过低的不参与")
    check(match_alias("夜空", aliases, entity_type="material")[1] == "m1", "按实体类型过滤")


# ---------------------------------------------------------------------------
# B/C. 落库（内存引擎 + 真 PG 各跑一遍）
# ---------------------------------------------------------------------------

async def exercise(db, tag: str) -> str:
    """对给定引擎跑一遍门面行为，返回测试用户 id。"""
    layer = MemoryLayer(db)
    uid = f"u-memtest-{uuid.uuid4().hex[:8]}"
    await db.insert("users", {
        "id": uid,
        "token_hash": f"th-{uuid.uuid4().hex}",
        "username": f"memtest-{uuid.uuid4().hex[:6]}",
    })

    print(f"\n[{tag}] 参数槽落库")
    await layer.set_slot(uid, "aspect", "竖屏")
    await layer.set_slot(uid, "aspect", "横屏", scope="session", scope_key="sess-1")
    await layer.set_slot(uid, "aspect", "方形", scope="run", scope_key="run-1", run_id="run-1")
    await layer.set_slot(uid, "duration", 15)
    await layer.set_slot(uid, "aspect", "方形", scope="run", scope_key="run-2", run_id="run-2")

    r_run = await layer.resolve(uid, session_key="sess-1", run_id="run-1")
    check(r_run["aspect"] == "方形", f"库内 run 覆盖（{r_run.get('aspect')}）")
    r_sess = await layer.resolve(uid, session_key="sess-1")
    check(r_sess["aspect"] == "横屏", "库内 session 覆盖 user")
    r_user = await layer.resolve(uid)
    check(r_user["aspect"] == "竖屏" and r_user["duration"] == 15, "库内 user 级 + 数字型值")
    r_other = await layer.resolve(uid, session_key="sess-OTHER")
    check(r_other["aspect"] == "竖屏", "别的会话的 session 槽不会被继承过来")

    print(f"\n[{tag}] 条目落库")
    eid = await layer.remember(uid, "preference", "默认竖屏、15 秒", source_run_id="run-1")
    tid = await layer.remember(uid, "task", "做过一条蓝天片子", source_run_id="run-1",
                               scope="session", scope_key="sess-1")
    got = await layer.entries(uid, category="preference")
    check(any(e["id"] == eid for e in got), "条目可读且按分类过滤")
    check([e["id"] for e in await layer.entries(uid, scope="session")] == [tid],
          "session 作用域条目独立可查")
    check((await layer.forget(uid, eid)) == 1, "条目可删")
    check(not any(e["id"] == eid for e in await layer.entries(uid)), "删后读不到")
    try:
        await layer.remember(uid, "不存在的分类", "x")
        check(False, "非法分类应抛")
    except ValueError:
        check(True, "非法分类直接抛（不静默降级）")

    print(f"\n[{tag}] 指代消解落库")
    await layer.record_alias(uid, "蓝天片子", "film", "film-1", confidence=0.9,
                             run_id="run-1")
    await layer.record_alias(uid, "夜空中最亮的星", "material", "mat-1", confidence=0.95)
    ref = await layer.resolve_ref(uid, "上次那条蓝天片子")
    check(ref is not None and ref[0] == "film" and ref[1] == "film-1", f"指代命中 film（{ref}）")
    check(await layer.resolve_ref(uid, "完全无关的一句话") is None, "无关文本不猜")
    mat = await layer.resolve_ref(uid, "夜空中最亮的星", entity_type="material")
    check(mat is not None and mat[1] == "mat-1", "按类型命中素材")

    print(f"\n[{tag}] 审计")
    logs = await layer.audit_log(uid, limit=50)
    ops = {str(r.get("op")) for r in logs}
    check("write" in ops and "inherit" in ops and "resolve" in ops,
          f"审计记录了 write/inherit/resolve（{sorted(ops)}）")
    check(any(r.get("run_id") == "run-1" for r in logs), "审计能按 run 追溯来源")
    return uid


async def test_memory_engine() -> None:
    storage = build_storage("memory")
    try:
        await exercise(storage.db, "B 内存引擎")
    finally:
        await storage.close()


async def test_pg() -> None:
    dsn = os.environ.get("PG_DSN")
    if not dsn:
        print("[C 真 PG] PG_DSN 未设置，跳过")
        return
    db = PgDatastore(dsn)
    try:
        await db.ping()
        await db.ensure_schema()
        uid = await exercise(db, "C 真 PG")
    finally:
        # 级联清掉四张表里这个测试用户的行（FK ON DELETE CASCADE）
        try:
            await db.delete("users", where={"id": uid})
        except Exception:  # noqa: BLE001
            pass
        await db.close()


def main() -> int:
    test_pure()
    asyncio.run(test_memory_engine())
    asyncio.run(test_pg())
    print(f"\n{'=' * 56}")
    print(f"{_checks - _fails} passed, {_fails} failed")
    return 0 if _fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
