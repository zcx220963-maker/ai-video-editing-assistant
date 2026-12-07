"""分层记忆（P0）：结构化记忆的四件套。

* ``slots``   —— 参数槽解析（run > session > user），纯函数；
* ``aliases`` —— 指代消解的别名匹配，纯函数；
* ``records`` —— 四张表的读写门面（``memory_entries`` / ``param_slots`` /
  ``entity_alias`` / ``memory_audit``）。

**与 ``agent_framework.memory`` 模块（单文件）的分工**：那个管「每类一整块正文」的
长期偏好/教训与按条召回注入，是既有能力；本包补结构化那层，一个字段都不与之重叠。
P0 只落表 + 模块，**不接主流程**——先跑通单测，再决定挂哪个 hook。

用法（还没接线时）：

    from agent_framework.memory import MemoryLayer
    layer = MemoryLayer(storage.db)
    await layer.set_slot(user_id, "aspect", "竖屏")
    await layer.resolve(user_id, session_key=f"{uid}:{conv}")
"""

from __future__ import annotations

from .aliases import match_alias, normalize_alias
from .records import (
    AUDIT_OPS,
    ENTITY_TYPES,
    ENTRY_CATEGORIES,
    ENTRY_SCOPES,
    SLOT_SCOPES,
    EntityAlias,
    MemoryEntry,
    MemoryLayer,
    ParamSlot,
)
from .slots import SLOT_PRIORITY, merge_slots, normalize_slot, resolve_slots

__all__ = [
    "AUDIT_OPS", "ENTITY_TYPES", "ENTRY_CATEGORIES", "ENTRY_SCOPES", "SLOT_PRIORITY",
    "SLOT_SCOPES", "EntityAlias", "MemoryEntry", "MemoryLayer", "ParamSlot",
    "match_alias", "merge_slots", "normalize_alias", "normalize_slot", "resolve_slots",
]
