# -*- coding: utf-8 -*-
"""B1A target-gap reconciliation regression."""

from __future__ import annotations

import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from agent_framework.tool_inventory_gap import (  # noqa: E402
    build_gap_report,
    validate_gap_report,
)

_pass = 0
_fail = 0


def check(ok: bool, label: str) -> None:
    global _pass, _fail
    if ok:
        _pass += 1
        print(f"  ok   {label}")
    else:
        _fail += 1
        print(f"  XX   {label}")


def main() -> int:
    inventory_path = BACKEND / "config" / "tool_inventory.json"
    report_path = BACKEND / "config" / "tool_inventory_gap.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    errors = validate_gap_report(report, inventory)
    check(not errors, f"gap report validation: {errors}")

    contract = report["count_contract"]
    check(contract["expected_total"] == 75
          and contract["actual_total"] == 68,
          "gap report preserves expected 75 vs actual 68")
    check(contract["expected_non_mcp"] == 42
          and contract["actual_non_mcp"] == 35,
          "gap report preserves non-MCP 42 vs 35")
    check(contract["difference"] == {
        "total": -7, "non_mcp": -7, "mcp": 0,
    }, "gap arithmetic is explicit and nonzero")
    check(contract["plan_reference_is_name_inventory"] is False,
          "plan arithmetic is not mistaken for a tool-name inventory")
    check("only the arithmetic" in contract["plan_reference_note"],
          "plan reference limitation is recorded")

    gaps = report["gap_entries"]
    check(len(gaps) == 7, "seven gap slots are present")
    check({row["candidate_name"] for row in gaps} == {
        "recall_graph_memory", "style_look", "plan_short_film",
        "render_short_film", "read_node_history", "simple_film",
        "plan_motion",
    }, "gap candidates are explicitly named")
    check({row["classification"] for row in gaps} <= {
        "conditional", "retired", "moved-to-MCP", "renamed",
    }, "gap candidates use approved classifications")
    check(all(row["should_restore"] is False for row in gaps),
          "B1A does not restore any candidate")

    by_name = {row["candidate_name"]: row for row in gaps}
    check(by_name["recall_graph_memory"]["classification"] == "conditional"
          and by_name["recall_graph_memory"]["current_canonical_present"] is False,
          "recall_graph_memory is conditional, not a live default tool")
    check(by_name["plan_short_film"]["classification"] == "moved-to-MCP"
          and by_name["plan_short_film"]["current_canonical_present"] is True,
          "plan_short_film is one MCP name, not a second native tool")
    check(by_name["render_short_film"]["current_canonical_present"] is True
          and by_name["read_node_history"]["current_canonical_present"] is True,
          "other local/MCP overlaps are marked moved-to-MCP")
    check(by_name["style_look"]["classification"] == "retired"
          and by_name["simple_film"]["classification"] == "renamed"
          and by_name["plan_motion"]["classification"] == "retired",
          "historical removals are classified without restoration")

    additional = {
        row["name"] for row in report["additional_historical_candidates"]
    }
    check(additional == {
        "render_motion_code", "patch_motion_code", "search_illustration",
        "select_illustration", "imagegen",
    }, "additional historical names remain visible")

    current_names = {
        row["canonical_name"] for row in inventory["tools"]
    }
    check({
        "plan_short_film", "render_short_film", "read_node_history",
    } <= current_names,
          "moved names remain in the canonical inventory")
    check(not ({
        "style_look", "simple_film", "plan_motion",
    } & current_names),
          "retired/renamed names are not counted as current tools")
    check("recall_graph_memory" not in current_names,
          "conditional graph memory is not silently counted")

    reparsed = build_gap_report(
        inventory, inventory_path=inventory_path,
    )
    check(json.dumps(reparsed, sort_keys=True, ensure_ascii=False)
          == json.dumps(report, sort_keys=True, ensure_ascii=False),
          "gap report is deterministic from the B0 inventory")

    conclusion = report["conclusion"]
    check(conclusion["recommended_baseline_total"] == 68
          and conclusion["recommended_baseline_non_mcp"] == 35
          and conclusion["recommended_baseline_mcp"] == 33,
          "recommended candidate baseline is the real runtime baseline")
    check(conclusion["baseline_status"] == "candidate_for_decision_approval"
          and conclusion["requires_tool_restoration"] is False
          and conclusion["target_75_must_not_be_claimed_complete"] is True,
          "gap report does not self-accept or fabricate completion")
    check(conclusion["unexplained_gap_count"] == 6,
          "six unexplained slots remain explicit for decision handling")

    print(f"\n{_pass} passed / {_fail} failed")
    return 1 if _fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
