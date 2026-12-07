"""指代消解的别名匹配（纯函数，不碰库）。

规则：**精确命中 > 别名被包含在用户原话里 > 用户原话被别名包含（原话够长才算）**。

为什么分数要卡阈值：错解一次（把「那条片子」解到上一部的头上）比不解更糟——
不解时调用方还能回问用户，错解会把参数/素材套到错误对象上，而且事后很难归因。
所以低于 ``min_confidence`` 一律返回 ``None``，由调用方走「回问」这条路。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

#: 归一要去掉的标点（中英文常见那些，含中文书名号/角括号各种写法）。
_PUNCT = "，。,.!?！？、;；:：\"'“”‘’()（）[]【】《》<>「」『』〔〕〈〉〖〗…—-"
#: 任意位置的标点都删（translate 表），不只是首尾。
_DROP = {ord(ch): None for ch in _PUNCT}
_SPACE = re.compile(r"[\s\u3000]+")


def normalize_alias(text: str) -> str:
    """别名归一：小写 → 去空白（含全角）→ 去**任意位置**的标点与括号。

    只 strip 首尾是不够的：「上次那条「蓝天」片子」中间夹着书名号，与
    「上次那条蓝天片子」是同一个指代；只去首尾会让该命中的没命中（P0 单测实测）。
    """
    s = _SPACE.sub("", (text or "").lower())
    return s.translate(_DROP).strip()


def match_alias(text: str, rows: Iterable[Mapping[str, Any]], *,
                min_confidence: float = 0.6,
                entity_type: str | None = None
                ) -> tuple[str, str, float] | None:
    """在别名行里找最匹配的一条 → ``(entity_type, entity_id, score)``；不自信就不猜。"""
    q = normalize_alias(text)
    if not q:
        return None
    best: tuple[float, Mapping[str, Any]] | None = None
    for row in rows:
        if entity_type and str(row.get("entity_type")) != entity_type:
            continue
        alias = normalize_alias(str(row.get("alias") or ""))
        conf = float(row.get("confidence") or 0.0)
        if not alias or conf < min_confidence:
            continue
        if alias == q:
            score = 1.0
        elif alias in q:
            # 别名越贴近原话越可信：「蓝天片子」命中「上次那条蓝天片子」比单字命中可靠。
            score = min(0.95, 0.5 + 0.5 * len(alias) / max(len(q), 1))
        elif q in alias and len(q) >= 3:
            score = min(0.9, 0.4 + 0.5 * len(q) / max(len(alias), 1))
        else:
            continue
        score *= min(1.0, conf)          # 登记时的置信度参与折算
        if score < min_confidence:
            continue
        if best is None or score > best[0]:
            best = (score, row)
    if best is None:
        return None
    score, row = best
    return str(row.get("entity_type")), str(row.get("entity_id")), round(score, 3)


__all__ = ["match_alias", "normalize_alias"]
