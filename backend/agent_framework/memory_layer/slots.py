"""参数槽解析（纯函数，不碰库）。

继承顺序 **run > session > user**：越靠近「这一次」的越优先。

两条纪律：

* **空值不算设置**。``None`` 一律跳过——否则一次 run 级空槽会把用户级偏好盖掉，
  表现是「用户明明设过竖屏，这次却按默认走」，而且排查时看不出是谁盖的。
* **槽名归一**（去空白、小写）。模型写 ``Aspect Ratio`` / ``aspect_ratio`` / ``  aspect``
  指的是同一个槽，不归一会变成三个槽、各继承各的。

值为 ``None`` 表示「这次不设」而不是「设成 none」：需要显式清空时用删除，不要写空值。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

#: 优先级从高到低；下标越小越优先。
SLOT_PRIORITY: tuple[str, ...] = ("run", "session", "user")
_RANK: dict[str, int] = {name: i for i, name in enumerate(SLOT_PRIORITY)}


def normalize_slot(key: str) -> str:
    """槽位名的归一：去首尾空白 + 小写。"""
    return (key or "").strip().lower()


def merge_slots(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """行列表 → ``{slot_key: {value, scope, source_run_id}}``。

    同一个槽出现多档时按 ``SLOT_PRIORITY`` 取第一档；返回值里带 ``scope`` 与
    ``source_run_id``，调用方据此能解释「这个值是从哪继承来的」（审计与排障都要）。
    """
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = normalize_slot(str(row.get("slot_key") or ""))
        scope = str(row.get("scope") or "")
        value = row.get("value")
        if not key or scope not in _RANK or value is None:
            continue
        cur = out.get(key)
        if cur is None or _RANK[scope] < _RANK[cur["scope"]]:
            out[key] = {
                "value": value,
                "scope": scope,
                "source_run_id": row.get("source_run_id"),
            }
    return out


def resolve_slots(rows: Iterable[Mapping[str, Any]],
                  keys: Iterable[str] | None = None) -> dict[str, Any]:
    """只要「生效值」的那一版；``keys`` 给了就只回这些槽，**缺的不补默认值**。

    不补默认值是刻意的：调用方要能区分「用户没设过」和「设成了这个值」，
    补默认值等于替用户做了决定（与项目里「只存用户真挑过的键」同一条纪律）。
    """
    merged = merge_slots(rows)
    if keys is None:
        return {k: v["value"] for k, v in merged.items()}
    wanted = [normalize_slot(k) for k in keys]
    return {k: merged[k]["value"] for k in wanted if k in merged}


__all__ = ["SLOT_PRIORITY", "merge_slots", "normalize_slot", "resolve_slots"]
