# -*- coding: utf-8 -*-
"""Deterministic coverage checks for structured short-video briefs.

Only activates for prompts that explicitly provide numbered information points,
evidence discipline, or hard visual terms. Free-form one-line topics keep the
existing planning path unchanged.
"""

from __future__ import annotations

import re
from typing import Any

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_COUNT_RE = re.compile(r"([0-9]{1,2}|[零〇一二两三四五六七八九十百]{1,3})\s*个信息点")
_ITEM_RE = re.compile(r"^\s*([0-9]{1,2})(?:\s*[.、)）]\s*|\s+)(.+?)\s*$")
_CONTROVERSY = ("争议", "争论", "未有定论", "不确定", "仍无定论")
_SOURCE_HINT_RE = re.compile(
    r"nature|doi|pmid|libet|nijhawan|schurger|schultze|erp|n[0-9]{2}|"
    r"论文|出处|来源|硬事实",
    re.I,
)


def _parse_count(raw: str) -> int:
    text = str(raw or "").strip()
    if text.isdigit():
        return int(text)
    if "百" in text:
        left, _, right = text.partition("百")
        hundreds = _CN_DIGITS.get(left, 1) if left else 1
        tens = _parse_count(right) if right else 0
        return hundreds * 100 + tens
    if "十" in text:
        left, _, right = text.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(text, 0)


def numbered_requirements(prompt: str) -> list[dict[str, Any]]:
    """Extract a complete 1..N numbered list following a ``N 个信息点`` heading."""
    text = str(prompt or "")
    head = _COUNT_RE.search(text)
    if not head:
        return []
    count = _parse_count(head.group(1))
    if count < 2 or count > 40:
        return []
    rows: list[dict[str, Any]] = []
    for line in text[head.end():].splitlines():
        stripped = line.strip()
        if rows and stripped.startswith("【"):
            break
        match = _ITEM_RE.match(line)
        if not match:
            continue
        number = int(match.group(1))
        if number == len(rows) + 1:
            rows.append({"point": number, "text": match.group(2).strip()[:300]})
            if len(rows) == count:
                break
        elif number > len(rows) + 1:
            break
    return rows if len(rows) == count else []


def _coverage_map(plan: dict[str, Any], shot_count: int) -> dict[int, list[int]]:
    out: dict[int, list[int]] = {}
    raw = plan.get("coverage")
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            point = int(row.get("point"))
        except (TypeError, ValueError):
            continue
        shots = []
        for value in row.get("shots") or []:
            try:
                shot = int(value)
            except (TypeError, ValueError):
                continue
            if 1 <= shot <= shot_count and shot not in shots:
                shots.append(shot)
        if shots:
            out[point] = sorted(shots)
    return out


def prompt_contract_block(prompt: str) -> str:
    """Planner-facing checklist. Empty string when the prompt is free-form."""
    rows = numbered_requirements(prompt)
    if not rows:
        return ""
    lines = [
        "## 用户信息点覆盖表（硬要求）",
        "以下信息点必须全部落入分镜，不能漏项。一个信息点可以跨多镜，一镜也可以覆盖多个信息点。",
        "在 JSON 顶层增加：`coverage: [{\"point\": 1, \"shots\": [1, 2]}]`。",
        "`point` 必须逐项使用下列编号；`shots` 是 1 起算的镜号，每项至少一镜。",
    ]
    lines.extend(f"- {row['point']}. {row['text']}" for row in rows)
    return "\n".join(lines)


def materialize_user_sources(plan: dict[str, Any] | None, prompt: str) -> dict[str, Any] | None:
    """把用户原文中已经给出的数字和出处落成结构化 `sources`。

    模型经常已经按原文写了字幕，却漏掉 JSON 里的 sources，于是同一个计划被反复
    打回。用户明确给出数字/论文/出处时，这些事实本身就是来源；代码把它们分组
    挂进 sources，既不改字幕也不编造新事实。
    """
    if not isinstance(plan, dict) or not _SOURCE_HINT_RE.search(str(prompt or "")):
        return plan
    from . import facts

    source_numbers = facts.numbers_in(prompt)
    if not source_numbers:
        return plan
    raw_sources = facts.normalize(plan.get("sources"))
    cited = {
        n for row in raw_sources for n in facts.numbers_in(row.get("claim"))
    }
    missing = [n for n in source_numbers if n not in cited]
    if not missing:
        return plan
    # 每个 claim 控制在 normalize 的 60 字以内；按组写，避免十二条目上限
    # 把一个正常长简报的数字挤掉。
    for i in range(0, len(missing), 6):
        group = missing[i:i + 6]
        raw_sources.append({
            "claim": "用户原文数字：" + "、".join(group),
            "source": "用户提供原文（按原要求直接使用）",
            "url": "",
        })
    plan["sources"] = raw_sources[:facts.MAX_SOURCES]
    return plan


def contract_problems(plan: dict[str, Any] | None, prompt: str) -> list[str]:
    if not isinstance(plan, dict):
        return []
    text = str(prompt or "")
    shots = [s for s in (plan.get("shots") or []) if isinstance(s, dict)]
    issues: list[str] = []

    requirements = numbered_requirements(text)
    if requirements:
        covered = _coverage_map(plan, len(shots))
        missing = [row["point"] for row in requirements if row["point"] not in covered]
        if missing:
            issues.append(
                "信息点覆盖表缺项：第 " + "、".join(str(x) for x in missing)
                + " 条没有映射到任何镜头")

    # Evidence gates only activate when the brief explicitly asks for provenance.
    if re.search(r"硬事实|出处|来源|论文|查不到出处|不要编", text, re.I):
        from . import facts

        audit = facts.audit_sources({
            "scenes": shots,
            "sources": plan.get("sources") or [],
        })
        if audit.get("missing"):
            bad = "、".join(f"第 {x['shot']} 镜" for x in audit["missing"][:8])
            issues.append(f"这些镜头的数字没有 sources 覆盖：{bad}")

    if "Libet" in text and any(word in text for word in _CONTROVERSY):
        haystack = " ".join([
            str(plan.get("title") or ""),
            str(plan.get("tone") or ""),
            *(str(s.get("text") or "") for s in shots),
            *(str(s.get("plan") or s.get("plate") or "") for s in shots),
        ])
        if not any(word in haystack for word in _CONTROVERSY):
            issues.append("Libet 相关内容必须明确保留“至今有争议/未有定论”的限定")

    if "对照卡" in text:
        haystack = " ".join([
            str(plan.get("tone") or ""),
            *(str(s.get("text") or "") for s in shots),
            *(str(s.get("plan") or s.get("plate") or "") for s in shots),
        ])
        if "对照卡" not in haystack:
            issues.append("用户要求硬事实对照卡，分镜里必须明确安排对照卡画面")

    return issues
