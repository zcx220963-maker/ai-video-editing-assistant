"""B1A reconciliation for the difference between the 75-tool plan and B0.

The plan's 42-native figure is an assertion without an attached tool-name
inventory. This module records every source we could inspect, classifies the
historical/conditional candidates, and refuses to turn an unexplained count
into fabricated tools.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INVENTORY = BACKEND_ROOT / "config" / "tool_inventory.json"
DEFAULT_GAP_REPORT = BACKEND_ROOT / "config" / "tool_inventory_gap.json"
REPORT_VERSION = "b1a-2026-12-05"
PLAN_REFERENCE = (
    "codex-attachment:03d77ddd-0ece-4845-9031-9e00f0218b3d/"
    "Pasted text.txt:87"
)
PLAN_REFERENCE_SHA256 = (
    "30A438AE0C3B0FEBA0F28B8BCA6006240847E44964BE930392C5374DCC2E7A59"
)
EXPECTED_TOTAL = 75
EXPECTED_NON_MCP = 42
EXPECTED_MCP = 33
CLASSIFICATIONS = frozenset({
    "existing-unregistered",
    "conditional",
    "moved-to-MCP",
    "retired",
    "renamed",
    "never-existed",
    "count-source-error",
})


class GapReportError(RuntimeError):
    """The gap report is not consistent with the frozen B0 inventory."""


def _evidence(
    kind: str,
    ref: str,
    text: str,
) -> dict[str, str]:
    return {"kind": kind, "ref": ref, "text": text}


_GAP_ENTRIES = [
    {
        "slot": 1,
        "candidate_name": "recall_graph_memory",
        "classification": "conditional",
        "current_canonical_present": False,
        "count_effect": (
            "Not in the current B0 inventory because graph memory is off. "
            "It would be added only when GRAPH_MEMORY_MODE enables context "
            "injection and a writer exists."
        ),
        "should_restore": False,
        "evidence": [
            _evidence(
                "code",
                "backend/run_server.py:484-487",
                "RecallGraphMemoryTool is registered only after "
                "graph_memory.config.injects_context and graph_memory.writer "
                "are true.",
            ),
            _evidence(
                "code",
                "backend/agent_framework/graph_memory/tools.py:11",
                "RecallGraphMemoryTool.name returns recall_graph_memory.",
            ),
            _evidence(
                "runtime",
                "backend/config/tool_inventory.json",
                "The current canonical inventory has no recall_graph_memory.",
            ),
        ],
    },
    {
        "slot": 2,
        "candidate_name": "style_look",
        "classification": "retired",
        "current_canonical_present": False,
        "count_effect": (
            "A historical native tool removed from the production registry "
            "when the style-channel refactor landed."
        ),
        "should_restore": False,
        "evidence": [
            _evidence(
                "git",
                "commit 5266ec4:backend/agent_framework/tools/style.py",
                "StyleLookTool.name returned style_look and "
                "register_style_tools registered it.",
            ),
            _evidence(
                "git",
                "commit d467454",
                "The style-channel refactor removed register_style_tools "
                "from backend/run_server.py.",
            ),
            _evidence(
                "current",
                "backend/agent_framework/tools/style.py",
                "The file is absent from the current tree.",
            ),
        ],
    },
    {
        "slot": 3,
        "candidate_name": "plan_short_film",
        "classification": "moved-to-MCP",
        "current_canonical_present": True,
        "count_effect": (
            "The name is present exactly once in the current canonical "
            "inventory as a Storyline MCP tool. The old local class must not "
            "be counted again as a native tool."
        ),
        "should_restore": False,
        "evidence": [
            _evidence(
                "code",
                "backend/agent_framework/tools/short_video.py",
                "PlanShortFilmTool remains as an offline/local class, but "
                "the production assembly does not register it as native.",
            ),
            _evidence(
                "config",
                "backend/examples/storyline/config.toml:73-76",
                "The simple-video line is exposed as plan_short_film through "
                "the Storyline MCP whitelist.",
            ),
            _evidence(
                "inventory",
                "backend/config/tool_inventory.json",
                "plan_short_film is present once with source_type=mcp.",
            ),
        ],
    },
    {
        "slot": 4,
        "candidate_name": "render_short_film",
        "classification": "moved-to-MCP",
        "current_canonical_present": True,
        "count_effect": (
            "The name is present exactly once as a live Storyline MCP tool; "
            "the local class is not a second canonical tool."
        ),
        "should_restore": False,
        "evidence": [
            _evidence(
                "code",
                "backend/agent_framework/tools/short_video.py",
                "RenderShortFilmTool remains as an offline/local class.",
            ),
            _evidence(
                "config",
                "backend/examples/storyline/config.toml:73-76",
                "render_short_film is in the Storyline MCP whitelist.",
            ),
            _evidence(
                "inventory",
                "backend/config/tool_inventory.json",
                "render_short_film is present once with source_type=mcp.",
            ),
        ],
    },
    {
        "slot": 5,
        "candidate_name": "read_node_history",
        "classification": "moved-to-MCP",
        "current_canonical_present": True,
        "count_effect": (
            "The historical local ReadNodeHistoryTool is now represented by "
            "the live Storyline MCP name, not an additional native tool."
        ),
        "should_restore": False,
        "evidence": [
            _evidence(
                "code",
                "backend/agent_framework/video_editing.py",
                "ReadNodeHistoryTool.name returns read_node_history in the "
                "local/offline implementation.",
            ),
            _evidence(
                "config",
                "backend/examples/storyline/config.toml:56-60",
                "read_node_history is listed as a Storyline control tool.",
            ),
            _evidence(
                "inventory",
                "backend/config/tool_inventory.json",
                "read_node_history is present once with source_type=mcp.",
            ),
        ],
    },
    {
        "slot": 6,
        "candidate_name": "simple_film",
        "classification": "renamed",
        "current_canonical_present": False,
        "count_effect": (
            "Replaced by the three atomic nodes plan_short_film, "
            "write_short_shots, and render_short_film; simple_film itself "
            "must not be restored as a fourth tool."
        ),
        "should_restore": False,
        "evidence": [
            _evidence(
                "git",
                "commit 70f2cbd",
                "The commit explicitly replaces the black-box simple_film "
                "node with the three atomic simple-video nodes.",
            ),
            _evidence(
                "config",
                "backend/examples/storyline/config.toml:73-76",
                "The current whitelist names the three replacements and not "
                "simple_film.",
            ),
        ],
    },
    {
        "slot": 7,
        "candidate_name": "plan_motion",
        "classification": "retired",
        "current_canonical_present": False,
        "count_effect": (
            "The motion-chain names are explicitly retired from the live "
            "Storyline whitelist. They are not evidence for restoring seven "
            "native tools."
        ),
        "should_restore": False,
        "evidence": [
            _evidence(
                "config",
                "backend/examples/storyline/config.toml:42-47",
                "The current comments state plan_motion, render_motion_code, "
                "and patch_motion_code were removed from the whitelist.",
            ),
            _evidence(
                "git",
                "commit 5adfcfe",
                "The motion-chain removal commit records the deletion of the "
                "old motion path.",
            ),
        ],
    },
]

_ADDITIONAL_HISTORICAL_CANDIDATES = [
    {
        "name": "render_motion_code",
        "classification": "retired",
        "evidence": "backend/examples/storyline/config.toml:42-47",
    },
    {
        "name": "patch_motion_code",
        "classification": "retired",
        "evidence": "backend/examples/storyline/config.toml:42-47",
    },
    {
        "name": "search_illustration",
        "classification": "retired",
        "evidence": "backend/examples/storyline/config.toml:48-52",
    },
    {
        "name": "select_illustration",
        "classification": "retired",
        "evidence": "backend/examples/storyline/config.toml:48-52",
    },
    {
        "name": "imagegen",
        "classification": "retired",
        "evidence": "backend/examples/storyline/config.toml:48-52",
    },
]


def _inventory_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _inventory_ref(path: str | Path) -> str:
    source = Path(path)
    root = BACKEND_ROOT.parent
    try:
        return source.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return source.as_posix()


def build_gap_report(
    inventory: Mapping[str, Any],
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    plan_reference: str = PLAN_REFERENCE,
) -> dict[str, Any]:
    actual = inventory.get("actual")
    if not isinstance(actual, Mapping):
        raise GapReportError("B0 inventory has no actual block")
    total = int(actual.get("total") or 0)
    non_mcp = int(actual.get("non_mcp") or 0)
    mcp = int(actual.get("mcp") or 0)
    if total != len(inventory.get("tools") or []):
        raise GapReportError("B0 actual.total does not match tools")

    gaps = []
    for row in _GAP_ENTRIES:
        entry = dict(row)
        entry["evidence"] = [dict(item) for item in row["evidence"]]
        gaps.append(entry)

    return {
        "schema_version": 1,
        "report_version": REPORT_VERSION,
        "source_inventory": {
            "path": _inventory_ref(inventory_path),
            "sha256": _inventory_hash(Path(inventory_path)),
            "expected": inventory.get("expected"),
            "actual": dict(actual),
            "known_conflict": (
                (inventory.get("integrity") or {}).get("conflicts") or []
            ),
        },
        "count_contract": {
            "expected_total": EXPECTED_TOTAL,
            "actual_total": total,
            "expected_non_mcp": EXPECTED_NON_MCP,
            "actual_non_mcp": non_mcp,
            "expected_mcp": EXPECTED_MCP,
            "actual_mcp": mcp,
            "difference": {
                "total": total - EXPECTED_TOTAL,
                "non_mcp": non_mcp - EXPECTED_NON_MCP,
                "mcp": mcp - EXPECTED_MCP,
            },
            "plan_reference": plan_reference,
            "plan_reference_sha256": PLAN_REFERENCE_SHA256,
            "plan_reference_is_name_inventory": False,
            "plan_reference_note": (
                "The plan contains only the arithmetic 75 = 42 native + 33 "
                "MCP. It does not enumerate the 42 names."
            ),
        },
        "gap_entries": gaps,
        "additional_historical_candidates": [
            dict(row) for row in _ADDITIONAL_HISTORICAL_CANDIDATES
        ],
        "source_checks": {
            "current_canonical_total": total,
            "main_runtime_count": int(
                (inventory.get("actual") or {}).get("source_surfaces", {})
                .get("main_runtime", 0)
            ),
            "planning_round_count": int(
                (inventory.get("actual") or {}).get("source_surfaces", {})
                .get("planning_round", 0)
            ),
            "live_storyline_mcp_count": mcp,
            "tools_endpoint_unique_count": int(
                (inventory.get("endpoint_crosscheck") or {}).get(
                    "tools_endpoint_unique_count", 0
                )
            ),
            "startup_log_68_tool_line": (
                ".runtime/logs/8003-deploy-20261205-012052.stdout.log"
            ),
            "current_runtime_registration_source": (
                "backend/run_server.py; build_runtime path"
            ),
            "current_live_mcp_source": (
                "Storyline MCP tools/list via tool_inventory.collect_storyline_snapshots"
            ),
            "dynamic_mcp_status": (
                "not enumerated in B0; current startup evidence reports only "
                "Storyline connected"
            ),
        },
        "conclusion": {
            "recommended_baseline_total": total,
            "recommended_baseline_non_mcp": non_mcp,
            "recommended_baseline_mcp": mcp,
            "baseline_status": "candidate_for_decision_approval",
            "reason": (
                "No seven distinct current non-MCP tool names can be produced "
                "from code, registration paths, live MCP data, startup logs, "
                "or the supplied plan. Historical names are moved, renamed, "
                "retired, or conditional and must not be re-added as a "
                "fabricated count."
            ),
            "requires_tool_restoration": False,
            "unexplained_gap_count": 6,
            "named_conditional_count": 1,
            "target_75_must_not_be_claimed_complete": True,
        },
    }


def validate_gap_report(
    report: Mapping[str, Any],
    inventory: Mapping[str, Any],
) -> list[str]:
    errors: list[str] = []
    if report.get("schema_version") != 1:
        errors.append("gap schema_version must be 1")
    count_contract = report.get("count_contract")
    if not isinstance(count_contract, Mapping):
        return errors + ["count_contract missing"]
    actual = inventory.get("actual") or {}
    expected = inventory.get("expected") or {}
    if count_contract.get("expected_total") != expected.get("total"):
        errors.append("gap expected_total does not match inventory")
    if count_contract.get("actual_total") != actual.get("total"):
        errors.append("gap actual_total does not match inventory")
    if count_contract.get("expected_non_mcp") != expected.get("non_mcp"):
        errors.append("gap expected_non_mcp does not match inventory")
    if count_contract.get("actual_non_mcp") != actual.get("non_mcp"):
        errors.append("gap actual_non_mcp does not match inventory")
    if count_contract.get("expected_mcp") != expected.get("mcp"):
        errors.append("gap expected_mcp does not match inventory")
    if count_contract.get("actual_mcp") != actual.get("mcp"):
        errors.append("gap actual_mcp does not match inventory")
    difference = count_contract.get("difference") or {}
    if difference.get("total") != (
        int(actual.get("total") or 0) - int(expected.get("total") or 0)
    ):
        errors.append("gap total difference is incorrect")
    if difference.get("non_mcp") != (
        int(actual.get("non_mcp") or 0) - int(expected.get("non_mcp") or 0)
    ):
        errors.append("gap non-MCP difference is incorrect")
    if difference.get("mcp") != (
        int(actual.get("mcp") or 0) - int(expected.get("mcp") or 0)
    ):
        errors.append("gap MCP difference is incorrect")
    if count_contract.get("plan_reference_is_name_inventory") is not False:
        errors.append("plan reference must not claim a name inventory")

    gaps = report.get("gap_entries")
    if not isinstance(gaps, list) or len(gaps) != 7:
        errors.append("gap_entries must contain exactly seven slots")
        gaps = gaps if isinstance(gaps, list) else []
    names: list[str] = []
    for row in gaps:
        if not isinstance(row, Mapping):
            errors.append("gap entry is not an object")
            continue
        name = str(row.get("candidate_name") or "")
        names.append(name)
        if row.get("classification") not in CLASSIFICATIONS:
            errors.append(f"{name}: invalid classification")
        if row.get("should_restore") is not False:
            errors.append(f"{name}: B1A must not restore a tool")
        if not row.get("evidence"):
            errors.append(f"{name}: evidence missing")
    if len(names) != len(set(names)):
        errors.append("gap candidate names are not unique")

    conclusion = report.get("conclusion")
    if not isinstance(conclusion, Mapping):
        errors.append("conclusion missing")
    else:
        if conclusion.get("recommended_baseline_total") != actual.get("total"):
            errors.append("recommended baseline total does not match B0")
        if conclusion.get("recommended_baseline_non_mcp") != actual.get("non_mcp"):
            errors.append("recommended baseline non-MCP does not match B0")
        if conclusion.get("recommended_baseline_mcp") != actual.get("mcp"):
            errors.append("recommended baseline MCP does not match B0")
        if conclusion.get("requires_tool_restoration") is not False:
            errors.append("gap conclusion claims tool restoration")
        if conclusion.get("target_75_must_not_be_claimed_complete") is not True:
            errors.append("gap conclusion incorrectly claims 75 complete")
    return errors


def _canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    )


def generate_report(
    inventory_path: str | Path = DEFAULT_INVENTORY,
) -> dict[str, Any]:
    source = Path(inventory_path)
    inventory = json.loads(source.read_text(encoding="utf-8"))
    report = build_gap_report(inventory, inventory_path=source)
    errors = validate_gap_report(report, inventory)
    if errors:
        raise GapReportError("; ".join(errors))
    return report


def write_report(path: str | Path, report: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("generate", "check"):
        item = sub.add_parser(command)
        item.add_argument("--inventory", default=str(DEFAULT_INVENTORY))
        item.add_argument("--output", default=str(DEFAULT_GAP_REPORT))
    args = parser.parse_args(argv)
    report = generate_report(args.inventory)
    output = Path(args.output)
    if args.command == "generate":
        write_report(output, report)
    else:
        if not output.is_file():
            raise GapReportError(f"gap report missing: {output}")
        expected = json.loads(output.read_text(encoding="utf-8"))
        if _canonical(expected) != _canonical(report):
            raise GapReportError(f"gap report drift detected: {output}")
    print(json.dumps({
        "actual": report["count_contract"]["actual_total"],
        "non_mcp": report["count_contract"]["actual_non_mcp"],
        "mcp": report["count_contract"]["actual_mcp"],
        "recommended_baseline": report["conclusion"]["recommended_baseline_total"],
        "unexplained_gap_count": report["conclusion"]["unexplained_gap_count"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
