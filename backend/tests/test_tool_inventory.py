# -*- coding: utf-8 -*-
"""B0 canonical runtime tool inventory regression."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from agent_framework.tool_inventory import (  # noqa: E402
    InventoryError,
    ToolSnapshot,
    _dedupe_snapshots,
    collect_runtime_snapshots,
    schema_digest,
    validate_inventory,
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


def tool_by_name(document: dict, name: str) -> dict:
    return next(
        row for row in document["tools"]
        if row["canonical_name"] == name
    )


def main() -> int:
    path = BACKEND / "config" / "tool_inventory.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    errors = validate_inventory(document)
    check(not errors, f"inventory schema validation: {errors}")

    actual = document["actual"]
    check(document["expected"] == {
        "total": 75, "non_mcp": 42, "mcp": 33,
    }, "expected target is fixed at 75 = 42 non-MCP + 33 MCP")
    check(actual["total"] == 68, f"actual total is 68: {actual}")
    check(actual["non_mcp"] == 35, "actual non-MCP is 35")
    check(actual["mcp"] == 33, "actual live Storyline MCP is 33")
    check(actual["source_types"] == {
        "mcp": 33, "meta": 3, "native": 16, "system": 16,
    }, f"source type breakdown: {actual['source_types']}")
    check(actual["source_surfaces"] == {
        "main_runtime": 66, "planning_round": 2,
    }, "main runtime plus planning-only surface is 66 + 2")
    check(document["difference"]["actual_minus_expected"] == {
        "total": -7, "non_mcp": -7, "mcp": 0,
    }, "expected/actual difference is -7 non-MCP")
    check(document["difference"]["unaccounted_expected_non_mcp"] == 7,
          "seven non-MCP tools are not invented")

    names = [row["canonical_name"] for row in document["tools"]]
    check(len(names) == len(set(names)) == 68,
          "canonical names are de-duplicated by actual registered name")
    check(not document["integrity"]["duplicates"],
          "no duplicate tool names across runtime and live MCP")
    check(document["integrity"]["aliases_counted_as_tools"] is False,
          "aliases are not counted as additional tools")
    conflicts = document["integrity"]["conflicts"]
    check(conflicts == [],
          f"plan_short_film read_only conflict is resolved: {conflicts}")

    mapped = {
        row["canonical_name"] for row in document["tools"]
        if row["capability_mapping"]
    }
    check(mapped == {
        "list_short_films", "read_short_film", "plan_short_film",
        "web_search", "make_short_video", "reshoot_shot",
        "render_short_film", "export_film_project", "set_film_bgm",
        "voice_short_film",
    }, f"current Capability mappings: {sorted(mapped)}")
    check(actual["mapped"] == 10 and actual["unmapped"] == 58,
          "ten tools mapped; fifty-eight explicitly unmapped")
    check(all(
        row["unmapped_reason"] for row in document["tools"]
        if not row["capability_mapping"]
    ), "every unmapped tool has an explicit reason")

    set_bgm = tool_by_name(document, "set_film_bgm")
    check(set_bgm["capability_mapping"][0]["capability_id"]
          == "film.replace_bgm", "set_film_bgm maps to film.replace_bgm")
    check({
        (row["route_id"], row["stage_id"])
        for row in set_bgm["stage_exposure"]
    } == {
        ("audio_bgm_edit", "apply_bgm"),
        ("audio_edit", "replace_bgm"),
    }, "set_film_bgm route/stage exposure is current")
    check(set_bgm["migration"]["gateway_status"] == "pilot_partial"
          and set_bgm["migration"]["fully_migrated"] is False,
          "Gate A pilot is not overstated as full migration")

    plan_short = tool_by_name(document, "plan_short_film")
    check(plan_short["source_type"] == "mcp"
          and plan_short["mcp_server"] == "storyline"
          and plan_short["mcp_tool"] == "plan_short_film"
          and plan_short["capability_mapping"][0]["approval"] == "required",
          "plan_short_film uses live MCP identity and contract-derived approval")
    check(plan_short["migration"]["batch"] == "mcp",
          "MCP tool is assigned to MCP batch")
    submit_plan = tool_by_name(document, "submit_plan")
    check(submit_plan["source_type"] == "meta"
          and submit_plan["source_surface"] == "planning_round"
          and submit_plan["migration"]["batch"] == "integration",
          "planning round meta tool is inventoried separately")
    write_file = tool_by_name(document, "write_file")
    check(write_file["migration"]["batch"] == "write native"
          and write_file["migration"]["fully_migrated"] is False,
          "unmapped native write tool remains explicitly pending")

    endpoint = set(document["source_inventory"]["tools_endpoint_unique"])
    check(len(endpoint) == 66,
          f"/tools projection has 66 unique tools: {len(endpoint)}")
    check("submit_plan" not in endpoint and "confirm_plan" not in endpoint,
          "planning-only tools are not falsely counted in /tools")
    check(all(
        len(row["input_schema_digest"]) == 64
        and row["input_schema_ref"].endswith(":parameters")
        for row in document["tools"]
    ), "every entry has a canonical schema digest/reference")

    check(schema_digest({"b": 2, "a": 1})
          == schema_digest({"a": 1, "b": 2}),
          "schema digest is independent of object key order")

    os.environ["GRAPH_MEMORY_MODE"] = "off"
    runtime_snapshots = collect_runtime_snapshots()
    runtime_names = {
        row.name for row in runtime_snapshots
        if row.surface == "main_runtime"
    }
    inventory_main_runtime = set(document["source_inventory"]["main_runtime"])
    inventory_mcp = set(document["source_inventory"]["storyline_mcp"])
    check(runtime_names == inventory_main_runtime - inventory_mcp,
          "committed non-MCP main runtime names match the real assembly")
    check({
        row.name for row in runtime_snapshots
        if row.surface == "planning_round"
    } == {"confirm_plan", "submit_plan"},
          "committed planning tools match the real planning classes")

    duplicate = ToolSnapshot(
        name="same_tool", source_type="native", surface="main_runtime",
        read_only=True, parameters={"type": "object", "properties": {}},
        tool_module="test",
    )
    try:
        _dedupe_snapshots({
            "runtime": [duplicate],
            "live_mcp": [duplicate],
        })
        duplicate_rejected = False
    except InventoryError:
        duplicate_rejected = True
    check(duplicate_rejected, "duplicate registered names fail the generator")

    print(f"\n{_pass} passed / {_fail} failed")
    return 1 if _fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
