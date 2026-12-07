# -*- coding: utf-8 -*-
"""Structured short-video brief coverage gates."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from open_storyline.simple.content_contract import (  # noqa: E402
    contract_problems,
    materialize_user_sources,
    numbered_requirements,
    prompt_contract_block,
)
from open_storyline.simple.showrunner import normalize  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def main() -> int:
    prompt = (
        "【三个信息点】信息点不等于镜头数。\n"
        "1 第一句话。\n"
        "2 第二句话。\n"
        "3 第三句话。\n"
        "【硬事实必须画在画面上】三张对照卡。\n"
        "Libet 1983 的 350 毫秒结论至今有争议。\n"
    )
    rows = numbered_requirements(prompt)
    check([r["point"] for r in rows] == [1, 2, 3],
          "编号信息点按 1..N 完整提取")
    check("coverage" in prompt_contract_block(prompt)
          and "3. 第三句话。" in prompt_contract_block(prompt),
          "规划提示带上逐项覆盖表说明")

    missing = contract_problems({"shots": [{"text": "a", "plan": "b"}]}, prompt)
    check(any("覆盖表缺项" in x and "1、2、3" in x for x in missing),
          "没有 coverage 时硬拦，并一次列出全部缺项")

    plan = {
        "title": "测试",
        "tone": "对照卡视觉",
        "coverage": [
            {"point": 1, "shots": [1]},
            {"point": 2, "shots": [2]},
            {"point": 3, "shots": [3]},
        ],
        "sources": [{"claim": "350 毫秒结论", "source": "Libet 1983", "url": ""}],
        "shots": [
            {"text": "第一句", "plan": "SVG 对照卡一"},
            {"text": "350 毫秒", "plan": "SVG 对照卡二"},
            {"text": "结论至今有争议", "plan": "SVG 对照卡三"},
        ],
    }
    check(contract_problems(plan, prompt) == [],
          "覆盖、数字出处、争议限定和对照卡齐备时通过")

    no_source = {**plan, "sources": []}
    check(any("没有 sources 覆盖" in x
              for x in contract_problems(no_source, prompt)),
          "硬事实数字没出处时在分镜阶段打回")
    materialized = materialize_user_sources(
        {**plan, "sources": [],
         "coverage": [{"point": 1, "shots": [1]},
                      {"point": 2, "shots": [2]},
                      {"point": 3, "shots": [3]}]},
        "Libet 1983 给出 350 毫秒；Nature 1994 给出 80 毫秒。硬事实按原文使用。",
    )
    check(any(row["source"].startswith("用户提供原文")
              for row in materialized["sources"])
          and not any("没有 sources 覆盖" in x for x in contract_problems(
              materialized,
              "Libet 1983 给出 350 毫秒；Nature 1994 给出 80 毫秒。硬事实按原文使用。")),
          "用户原文已有的数字和出处会确定性进入 sources，避免同题反复重试")
    no_debate = {
        **plan,
        "shots": [*plan["shots"][:2], {"text": "结论已确定", "plan": "SVG 对照卡三"}],
    }
    check(any("至今有争议" in x for x in contract_problems(no_debate, prompt)),
          "用户要求保留争议时不许写成定论")

    sixteen = (
        "【十六个信息点】\n"
        + "\n".join(f"{i} 第 {i} 条。" for i in range(1, 17))
        + "\n【下一节】\n"
    )
    check(len(numbered_requirements(sixteen)) == 16,
          "中文数字“十六个信息点”能解析为 16")
    check(numbered_requirements(sixteen + "17. 伪造条目\n")[0]["point"] == 1,
          "超出声明数量的条目不会被吞进覆盖表")

    normalized = normalize(plan)
    check(normalized["coverage"] == plan["coverage"],
          "规划白名单保留 coverage，后续重试和回执不丢")

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
