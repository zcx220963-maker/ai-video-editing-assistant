"""分层记忆的结构化门面（P0：落表 + 模块，**不接主流程**）。

分工：
* ``memories`` 表（旧）继续管「每个用户每类一整块正文」，召回层按行拆条目；
* 这里管**结构化**那部分：条目元数据（来源 run / 置信度 / 过期）、参数槽（继承）、
  实体别名（指代消解）、审计（谁在什么时候写了什么）。

所有 SQL 走 storage 层的 ``db``（表名列名来自 ``schema.sql`` 白名单），门面不拼 SQL、
不碰连接池——PG 与内存引擎同一套代码都能跑。P0 阶段没有任何调用点，单测直接构造。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from .aliases import match_alias, normalize_alias
from .slots import merge_slots, normalize_slot

#: 条目分类白名单（PG 侧 memory_entries.category 有同名 CHECK）。
ENTRY_CATEGORIES: tuple[str, ...] = ("preference", "task", "entity", "tool_lesson")
#: 条目作用域：用户级 / 会话级（run 级只用于参数槽，记忆条目不按 run 存）。
ENTRY_SCOPES: tuple[str, ...] = ("user", "session")
#: 参数槽作用域（与 slots.SLOT_PRIORITY 同源）。
SLOT_SCOPES: tuple[str, ...] = ("user", "session", "run")
#: 实体类型（指代消解的目标）。
ENTITY_TYPES: tuple[str, ...] = ("film", "material", "style", "conversation")
#: 审计操作（PG 侧 memory_audit.op 有同名 CHECK）。
AUDIT_OPS: tuple[str, ...] = ("write", "recall", "resolve", "inherit", "forget")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class MemoryEntry:
    """一条结构化记忆。``source_run_id`` 是「它为什么会出现」的唯一凭据。"""

    id: str
    user_id: str
    category: str
    content: str
    scope: str = "user"
    scope_key: str = ""
    source_kind: str = "agent"
    source_run_id: str | None = None
    confidence: float = 1.0

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "MemoryEntry":
        return cls(
            id=str(row.get("id") or ""),
            user_id=str(row.get("user_id") or ""),
            category=str(row.get("category") or ""),
            content=str(row.get("content") or ""),
            scope=str(row.get("scope") or "user"),
            scope_key=str(row.get("scope_key") or ""),
            source_kind=str(row.get("source_kind") or "agent"),
            source_run_id=row.get("source_run_id"),
            confidence=float(row.get("confidence") or 1.0),
        )


@dataclass(frozen=True)
class ParamSlot:
    """一个参数槽。``value`` 是原始 JSON 值（布尔/数字/字符串都合法）。"""

    user_id: str
    slot_key: str
    value: Any
    scope: str = "user"
    scope_key: str = ""
    source_run_id: str | None = None


@dataclass(frozen=True)
class EntityAlias:
    """一个实体别名（指代消解用）。"""

    user_id: str
    alias: str
    entity_type: str
    entity_id: str
    confidence: float = 1.0


class MemoryLayer:
    """四张表的读写门面。构造只要一个 ``db``（``storage.db.Datastore`` 实例）。"""

    def __init__(self, db: Any) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # 条目（偏好 / 任务摘要 / 实体 / 工具教训）
    # ------------------------------------------------------------------

    async def remember(self, user_id: str, category: str, content: str, *,
                       scope: str = "user", scope_key: str = "",
                       source_kind: str = "agent", source_run_id: str | None = None,
                       confidence: float = 1.0,
                       expires_at: datetime | None = None) -> str:
        """写一条记忆，返回它的 id。分类/作用域走白名单，非法值直接抛（不静默降级）。"""
        if category not in ENTRY_CATEGORIES:
            raise ValueError(f"未知记忆分类 {category!r}，仅支持：{list(ENTRY_CATEGORIES)}")
        if scope not in ENTRY_SCOPES:
            raise ValueError(f"未知作用域 {scope!r}，仅支持：{list(ENTRY_SCOPES)}")
        if scope == "session" and not scope_key:
            raise ValueError("session 作用域的条目必须给 scope_key（{user}:{conv}）")
        entry_id = _new_id("mem")
        await self.db.insert("memory_entries", {
            "id": entry_id,
            "user_id": user_id,
            "category": category,
            "content": (content or "").strip(),
            "scope": scope,
            "scope_key": scope_key,
            "source_kind": source_kind,
            "source_run_id": source_run_id,
            "confidence": float(confidence),
            "expires_at": expires_at,
        })
        await self.audit(user_id, "write", "memory_entries", entry_id,
                         run_id=source_run_id,
                         detail={"category": category, "scope": scope})
        return entry_id

    async def entries(self, user_id: str, *, category: str | None = None,
                      scope: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """按用户读条目（新→旧）。分类/作用域可选过滤；不做语义排序（那是召回层的事）。"""
        where: dict[str, Any] = {"user_id": user_id}
        if category:
            where["category"] = category
        if scope:
            where["scope"] = scope
        return await self.db.select("memory_entries", where=where,
                                    order_by=["-updated_at"], limit=limit)

    async def forget(self, user_id: str, entry_id: str) -> int:
        """删一条（带 user_id 条件，删不到别人头上）。返回删除行数。"""
        n = await self.db.delete("memory_entries",
                                 where={"id": entry_id, "user_id": user_id})
        if n:
            await self.audit(user_id, "forget", "memory_entries", entry_id)
        return n

    # ------------------------------------------------------------------
    # 参数槽（继承）
    # ------------------------------------------------------------------

    async def set_slot(self, user_id: str, slot_key: str, value: Any, *,
                       scope: str = "user", scope_key: str = "",
                       run_id: str | None = None) -> None:
        """写一个槽（同键覆盖）。``scope='run'`` 时 ``scope_key`` 必填 run_id。"""
        key = normalize_slot(slot_key)
        if not key:
            raise ValueError("slot_key 不能为空")
        if scope not in SLOT_SCOPES:
            raise ValueError(f"未知槽作用域 {scope!r}，仅支持：{list(SLOT_SCOPES)}")
        if scope != "user" and not scope_key:
            raise ValueError(f"{scope} 作用域的槽必须给 scope_key")
        # 值统一存 JSON 文本（见 schema.sql 里 param_slots 那段注释）：两个引擎读出来
        # 由 ``slots()`` 解回原类型，槽值因此可以是布尔/数字/字符串/对象任意一种。
        encoded = json.dumps(value, ensure_ascii=False)
        await self.db.upsert("param_slots", {
            "user_id": user_id,
            "scope": scope,
            "scope_key": scope_key,
            "slot_key": key,
            "value": encoded,
            "source_run_id": run_id,
            "updated_at": _utcnow(),
        }, update_values={"value": encoded, "updated_at": _utcnow(),
                          "source_run_id": run_id})
        await self.audit(user_id, "write", "param_slots",
                         f"{scope}:{scope_key}:{key}", run_id=run_id,
                         detail={"value": value})

    async def slots(self, user_id: str) -> list[dict[str, Any]]:
        """读该用户的全部槽；``value`` 解回原始 Python 值（布尔/数字/字符串/对象）。"""
        rows = await self.db.select("param_slots", where={"user_id": user_id})
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw = item.get("value")
            if isinstance(raw, str):
                try:
                    item["value"] = json.loads(raw)
                except json.JSONDecodeError:
                    item["value"] = raw      # 坏值原样返回，别让一行坏数据炸整张表
            out.append(item)
        return out

    async def resolve(self, user_id: str, *, session_key: str = "",
                      run_id: str = "", keys: Iterable[str] | None = None
                      ) -> dict[str, Any]:
        """解析生效参数：只取与本会话/本 run 匹配的槽，按 run > session > user 合并。

        为什么要按 key 过滤而不是把全部槽丢给 ``merge_slots``：同一个用户可能同时有
        多条会话的 session 槽，不过滤就会把**别的会话**的值继承过来。
        """
        rows = await self.slots(user_id)
        kept: list[Mapping[str, Any]] = []
        for row in rows:
            scope = str(row.get("scope") or "")
            key = str(row.get("scope_key") or "")
            if scope == "user":
                kept.append(row)
            elif scope == "session" and session_key and key == session_key:
                kept.append(row)
            elif scope == "run" and run_id and key == run_id:
                kept.append(row)
        merged = merge_slots(kept)
        await self.audit(user_id, "inherit", "param_slots", user_id, run_id=run_id,
                         detail={"session_key": session_key, "slots": sorted(merged)})
        if keys is None:
            return {k: v["value"] for k, v in merged.items()}
        return {normalize_slot(k): merged[normalize_slot(k)]["value"]
                for k in keys if normalize_slot(k) in merged}

    # ------------------------------------------------------------------
    # 实体别名（指代消解）
    # ------------------------------------------------------------------

    async def record_alias(self, user_id: str, alias: str, entity_type: str,
                           entity_id: str, *, confidence: float = 1.0,
                           run_id: str | None = None) -> str:
        """登记一个别名（同用户同别名同类型覆盖）。返回归一后的别名。"""
        if entity_type not in ENTITY_TYPES:
            raise ValueError(f"未知实体类型 {entity_type!r}，仅支持：{list(ENTITY_TYPES)}")
        norm = normalize_alias(alias)
        if not norm:
            raise ValueError("alias 归一后为空")
        if not entity_id:
            raise ValueError("entity_id 不能为空")
        await self.db.upsert("entity_alias", {
            "user_id": user_id,
            "alias": norm,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "confidence": float(confidence),
            "source_run_id": run_id,
        }, update_values={"entity_id": entity_id, "confidence": float(confidence),
                          "source_run_id": run_id})
        await self.audit(user_id, "write", "entity_alias", f"{entity_type}:{norm}",
                         run_id=run_id, detail={"entity_id": entity_id})
        return norm

    async def aliases(self, user_id: str, *,
                      entity_type: str | None = None) -> list[dict[str, Any]]:
        where: dict[str, Any] = {"user_id": user_id}
        if entity_type:
            where["entity_type"] = entity_type
        return await self.db.select("entity_alias", where=where)

    async def resolve_ref(self, user_id: str, text: str, *,
                          entity_type: str | None = None,
                          min_confidence: float = 0.6
                          ) -> tuple[str, str, float] | None:
        """把一句指代（「上次那条蓝天片子」）解析成实体；不自信返回 None（由调用方回问）。"""
        rows = await self.aliases(user_id, entity_type=entity_type)
        got = match_alias(text, rows, min_confidence=min_confidence,
                          entity_type=entity_type)
        await self.audit(user_id, "resolve", "entity_alias", text[:120],
                         detail={"text": text[:200], "hit": bool(got),
                                 "entity_id": got[1] if got else None})
        return got

    # ------------------------------------------------------------------
    # 审计
    # ------------------------------------------------------------------

    async def audit(self, user_id: str, op: str, table_name: str, row_key: str, *,
                    run_id: str | None = None,
                    detail: Mapping[str, Any] | None = None) -> str:
        """记一笔审计。op 走白名单；写不进库只是少一笔账，不应打断主流程（调用方自行 try）。"""
        if op not in AUDIT_OPS:
            raise ValueError(f"未知审计操作 {op!r}，仅支持：{list(AUDIT_OPS)}")
        audit_id = _new_id("audit")
        await self.db.insert("memory_audit", {
            "id": audit_id,
            "user_id": user_id,
            "run_id": run_id,
            "op": op,
            "table_name": table_name,
            "row_key": row_key[:400],
            "detail": dict(detail or {}),
        })
        return audit_id

    async def audit_log(self, user_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return await self.db.select("memory_audit", where={"user_id": user_id},
                                    order_by=["-created_at"], limit=limit)


__all__ = [
    "AUDIT_OPS", "ENTITY_TYPES", "ENTRY_CATEGORIES", "ENTRY_SCOPES", "SLOT_SCOPES",
    "EntityAlias", "MemoryEntry", "MemoryLayer", "ParamSlot",
]
