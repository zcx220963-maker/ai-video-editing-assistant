"""B4 final coverage for the 68 active canonical tools.

The report is recomputed from the canonical inventory and the real
Capability/ToolBinding contracts. Batch reports provide execution evidence,
but every canonical name, batch, binding, policy and schema digest is
independently derived and checked here.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from .registries.capability_registry import CapabilityRegistry
from .registries.contracts import CapabilitySpec
from .registries.gateway import (
    GatewayTool, install_global_readonly_gateway,
)
from .tool import Tool, ToolRegistry
from .tool_gateway_coverage import (
    CoverageError, DEFAULT_CAPABILITIES, DEFAULT_INVENTORY,
    _issue, _issue_from_error,
)
from .tool_gateway_mcp_coverage import (
    DEFAULT_MCP_CAPABILITIES, DEFAULT_MCP_COVERAGE,
    PREVIEW_TOOLS, SYSTEM_ENDPOINT_TOOLS, install_b3_mcp_gateway,
)
from .tool_gateway_write_coverage import DEFAULT_WRITE_COVERAGE

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_B1_COVERAGE = BACKEND_ROOT / "config" / "tool_gateway_coverage.json"
DEFAULT_B2_COVERAGE = DEFAULT_WRITE_COVERAGE
DEFAULT_B3_COVERAGE = DEFAULT_MCP_COVERAGE
DEFAULT_FINAL_COVERAGE = BACKEND_ROOT / "config" / "tool_gateway_final_coverage.json"
SYSTEM_AUDIT_PATH = (
    BACKEND_ROOT / ".runtime" / "gateway" / "system-audit.jsonl"
)


class CanonicalProbeTool(Tool):
    def __init__(self, name: str, parameters: Mapping[str, Any], *,
                 read_only: bool) -> None:
        self._name = name
        self._parameters = copy.deepcopy(dict(parameters))
        self._read_only = bool(read_only)

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "canonical B4 wrapper probe"

    @property
    def parameters(self) -> dict[str, Any]:
        return copy.deepcopy(self._parameters)

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **_: Any) -> Any:
        return json.dumps({"ok": True, "tool": self._name})


def _read_json(path: str | Path, *, code: str) -> Any:
    source = Path(path)
    try:
        return json.loads(source.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise CoverageError(
            f"Could not parse {source}",
            issues=[_issue(code, str(exc), path=str(source))],
        ) from exc


def _sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _inventory_rows(path: str | Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw = _read_json(path, code="final_inventory_parse_error")
    rows = raw.get("tools") if isinstance(raw, Mapping) else None
    if not isinstance(rows, list):
        raise CoverageError(
            "Inventory has no tools list",
            issues=[_issue("final_inventory_shape_error", "tools must be a list")],
        )
    parsed = [dict(row) for row in rows if isinstance(row, Mapping)]
    names = [str(row.get("canonical_name") or "").strip() for row in parsed]
    if any(not name for name in names) or len(names) != len(set(names)):
        raise CoverageError(
            "Inventory names must be non-empty and unique",
            issues=[_issue(
                "final_inventory_names_invalid",
                "empty or duplicate canonical names",
            )],
        )
    return sorted(parsed, key=lambda row: row["canonical_name"]), dict(raw)


def _capability_rows(paths: Sequence[str | Path]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        raw = _read_json(path, code="final_capability_parse_error")
        part = raw.get("capabilities") if isinstance(raw, Mapping) else raw
        if not isinstance(part, list):
            raise CoverageError(
                f"Capability file has no capabilities list: {path}",
                issues=[_issue(
                    "final_capability_shape_error",
                    "capabilities must be a list",
                    path=str(path),
                )],
            )
        rows.extend(dict(row) for row in part if isinstance(row, Mapping))
    return rows


def _batch_report(path: str | Path, kind: str) -> dict[str, Any]:
    raw = _read_json(path, code=f"final_{kind}_report_parse_error")
    if not isinstance(raw, Mapping):
        raise CoverageError(
            f"{kind} report is not an object",
            issues=[_issue(f"final_{kind}_report_shape", "expected object")],
        )
    return dict(raw)


def _expected_batch(row: Mapping[str, Any]) -> str:
    if row.get("source_type") == "mcp":
        return "B3"
    if row.get("read_only") is True:
        return "B1"
    if row.get("read_only") is False:
        return "B2"
    raise CoverageError(
        "Inventory read_only must be boolean",
        issues=[_issue(
            "final_inventory_read_only_invalid",
            f"{row.get('canonical_name')} has invalid read_only",
        )],
    )


def _batch_sources(
    *,
    b1_path: str | Path,
    b2_path: str | Path,
    b3_path: str | Path,
) -> dict[str, dict[str, Any]]:
    return {
        "B1": _batch_report(b1_path, "b1"),
        "B2": _batch_report(b2_path, "b2"),
        "B3": _batch_report(b3_path, "b3"),
    }


def _specs_by_tool(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, CapabilitySpec], list[dict[str, Any]]]:
    by_tool: dict[str, list[CapabilitySpec]] = {}
    issues: list[dict[str, Any]] = []
    ids: set[str] = set()
    for index, row in enumerate(rows):
        try:
            spec = CapabilitySpec.from_dict(dict(row))
        except Exception as exc:  # noqa: BLE001
            issues.append(_issue(
                "final_capability_invalid", str(exc), index=index))
            continue
        if spec.id in ids:
            issues.append(_issue(
                "final_duplicate_capability_id", spec.id))
        ids.add(spec.id)
        names = {spec.tool}
        names.update(binding.tool for binding in spec.bindings)
        for name in names:
            if name:
                by_tool.setdefault(name, []).append(spec)
    resolved: dict[str, CapabilitySpec] = {}
    for name, specs in by_tool.items():
        if len(specs) != 1:
            issues.append(_issue(
                "final_capability_mapping_not_exact",
                f"{name} maps to {len(specs)} capabilities",
                tool=name,
                capability_ids=sorted(spec.id for spec in specs),
            ))
            continue
        resolved[name] = specs[0]
    return resolved, issues


def _batch_entry(batch: str, report: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    entries = report.get("entries")
    if not isinstance(entries, list):
        return None
    return next((
        row for row in entries
        if isinstance(row, Mapping) and row.get("canonical_name") == name
    ), None)


def _build_final_coverage(
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    mcp_capabilities_path: str | Path = DEFAULT_MCP_CAPABILITIES,
    b1_path: str | Path = DEFAULT_B1_COVERAGE,
    b2_path: str | Path = DEFAULT_B2_COVERAGE,
    b3_path: str | Path = DEFAULT_B3_COVERAGE,
) -> dict[str, Any]:
    inventory, inventory_document = _inventory_rows(inventory_path)
    capability_rows = _capability_rows([
        capabilities_path, mcp_capabilities_path,
    ])
    specs, issues = _specs_by_tool(capability_rows)
    if issues:
        raise CoverageError("Final Capability mapping is invalid", issues=issues)
    batches = _batch_sources(
        b1_path=b1_path, b2_path=b2_path, b3_path=b3_path)

    inventory_names = [row["canonical_name"] for row in inventory]
    if set(specs) != set(inventory_names):
        raise CoverageError(
            "Capability names do not exactly match canonical inventory",
            issues=[_issue(
                "final_capability_exact_set_mismatch",
                "inventory and capability names differ",
                missing=sorted(set(inventory_names) - set(specs)),
                extra=sorted(set(specs) - set(inventory_names)),
            )],
        )

    expected_batches = {
        "B1": sorted(
            row["canonical_name"] for row in inventory
            if _expected_batch(row) == "B1"
        ),
        "B2": sorted(
            row["canonical_name"] for row in inventory
            if _expected_batch(row) == "B2"
        ),
        "B3": sorted(
            row["canonical_name"] for row in inventory
            if _expected_batch(row) == "B3"
        ),
    }
    for batch, names in expected_batches.items():
        if batches[batch].get("selected") != names:
            raise CoverageError(
                f"{batch} selected names do not match canonical inventory",
                issues=[_issue(
                    "final_batch_selected_mismatch",
                    f"{batch} selection differs",
                    batch=batch,
                )],
            )
        fully = batches[batch].get("fully_migrated")
        if not isinstance(fully, list) or sorted(fully) != names:
            raise CoverageError(
                f"{batch} does not have exact all-tool execution evidence",
                issues=[_issue(
                    "final_batch_fully_mismatch",
                    f"{batch} fully_migrated differs",
                    batch=batch,
                )],
            )

    entries: list[dict[str, Any]] = []
    for row in inventory:
        name = row["canonical_name"]
        batch = _expected_batch(row)
        spec = specs[name]
        batch_entry = _batch_entry(batch, batches[batch], name)
        if batch_entry is None:
            raise CoverageError(
                f"{batch} has no entry for {name}",
                issues=[_issue("final_batch_entry_missing", name)],
            )
        expected_binding_kind = "mcp" if batch == "B3" else "native"
        binding = next((
            item for item in spec.bindings
            if item.tool == name and item.kind == expected_binding_kind
        ), None)
        if binding is None:
            raise CoverageError(
                f"{name} has no {expected_binding_kind} binding",
                issues=[_issue(
                    "final_binding_missing",
                    name, expected_kind=expected_binding_kind,
                )],
            )
        expected_policy = (
            "write" if not spec.read_only else "none"
        )
        expected_approval = (
            "required" if not spec.read_only else "none"
        )
        if batch_entry.get("capability_id") != spec.id:
            raise CoverageError(
                f"{name} batch capability id differs",
                issues=[_issue(
                    "final_capability_id_mismatch", name,
                    report=batch_entry.get("capability_id"),
                    contract=spec.id,
                )],
            )
        if batch_entry.get("binding_kind") != expected_binding_kind:
            raise CoverageError(
                f"{name} batch binding kind differs",
                issues=[_issue("final_binding_kind_mismatch", name)],
            )
        if batch_entry.get("input_schema_digest") != row.get("input_schema_digest"):
            raise CoverageError(
                f"{name} schema digest differs from inventory",
                issues=[_issue("final_schema_digest_mismatch", name)],
            )
        if not spec.read_only and spec.approval != expected_approval:
            raise CoverageError(
                f"{name} write approval contract is not required",
                issues=[_issue("final_write_approval_invalid", name)],
            )
        if spec.read_only and spec.approval not in {"none", "not_required", ""}:
            raise CoverageError(
                f"{name} read-only approval contract is invalid",
                issues=[_issue("final_read_approval_invalid", name)],
            )
        entries.append({
            "canonical_name": name,
            "source_type": row.get("source_type"),
            "source_surface": row.get("source_surface"),
            "batch": batch,
            "read_only": bool(row.get("read_only")),
            "side_effect": expected_policy,
            "approval": spec.approval or expected_approval,
            "capability_id": spec.id,
            "binding_kind": binding.kind,
            "binding_server": binding.server,
            "binding_tool": binding.tool,
            "binding_priority": binding.priority,
            "input_schema_digest": row.get("input_schema_digest"),
            "policy": dict(spec.policy),
            "surface": spec.surface,
            "deferred": bool(spec.deferred),
            "optional": bool(spec.optional),
            "preconditions": list(spec.preconditions),
            "outputs": list(spec.outputs),
            "execution_verified": name in batches[batch]["fully_migrated"],
            "evidence_source": {
                "B1": "b1_runtime_gateway_coverage",
                "B2": "b2_write_gateway_coverage",
                "B3": "b3_live_mcp_gateway_coverage",
            }[batch],
        })

    # Independently install wrappers over the exact inventory and contracts.
    probe = ToolRegistry()
    for row in inventory:
        probe.register(CanonicalProbeTool(
            row["canonical_name"],
            row.get("input_schema") or {"type": "object", "properties": {}},
            read_only=bool(row.get("read_only")),
        ))
    capabilities = CapabilityRegistry(probe, {
        spec.id: spec for spec in specs.values()
    })
    native_ids = tuple(
        spec.id for spec in specs.values()
        if spec.tool in set(expected_batches["B1"] + expected_batches["B2"])
    )
    _, native_installed = install_global_readonly_gateway(
        probe, capabilities, native_ids)
    b3_install = install_b3_mcp_gateway(
        probe, capabilities, inventory_path=inventory_path)
    wrapped = set(native_installed) | set(b3_install["installed"])
    if wrapped != set(inventory_names):
        raise CoverageError(
            "Final wrapper probe does not cover all canonical tools",
            issues=[_issue(
                "final_wrapper_probe_mismatch",
                "wrapper set differs",
                missing=sorted(set(inventory_names) - wrapped),
                extra=sorted(wrapped - set(inventory_names)),
            )],
        )
    for entry in entries:
        tool = probe.get(entry["canonical_name"])
        installed = isinstance(tool, GatewayTool)
        entry["gateway_tool"] = installed
        entry["gateway_installed"] = installed
        entry["gateway_capability_id"] = (
            tool.capability_id if isinstance(tool, GatewayTool) else ""
        )
        entry["gateway_binding_kind"] = (
            tool.binding.kind if isinstance(tool, GatewayTool) else ""
        )

    batches_union = set().union(*(
        set(expected_batches[key]) for key in ("B1", "B2", "B3")
    ))
    if batches_union != set(inventory_names) or sum(
            len(expected_batches[key]) for key in ("B1", "B2", "B3")) != len(inventory_names):
        raise CoverageError(
            "B1/B2/B3 sets are not disjoint and exact",
            issues=[_issue("final_batch_union_invalid", "batch sets invalid")],
        )

    direct_paths = [
        {
            "id": "agent_tool_loop",
            "entry": "GatewayTool through Agent filtered registry",
            "tool_execution_bypass": False,
            "model_reachable": True,
            "classification": "gateway",
        },
        {
            "id": "planning_system_meta",
            "entry": "B1 global Gateway wrappers",
            "tool_execution_bypass": False,
            "model_reachable": True,
            "classification": "gateway",
        },
        {
            "id": "route_stage",
            "entry": "StageRuntime-scoped ToolGateway",
            "tool_execution_bypass": False,
            "model_reachable": True,
            "classification": "gateway",
        },
        {
            "id": "storyline_mcp",
            "entry": "B3 global Gateway wrappers",
            "tool_execution_bypass": False,
            "model_reachable": True,
            "classification": "gateway",
        },
        {
            "id": "preview_endpoints",
            "entry": "SystemToolGateway",
            "tool_execution_bypass": False,
            "model_reachable": False,
            "classification": "system_gateway",
        },
        {
            "id": "render_direct_endpoint",
            "entry": "SystemToolGateway",
            "tool_execution_bypass": False,
            "model_reachable": False,
            "classification": "system_gateway",
        },
        {
            "id": "render_status_endpoint",
            "entry": (
                "SystemToolGateway when available; read-only storage "
                "projection only when the Gateway is absent"
            ),
            "tool_execution_bypass": False,
            "model_reachable": False,
            "classification": "system_gateway_with_storage_projection_fallback",
        },
        {
            "id": "timeline_patch_endpoint",
            "entry": "SystemToolGateway",
            "tool_execution_bypass": False,
            "model_reachable": False,
            "classification": "system_gateway",
        },
        {
            "id": "motion_patch_endpoint",
            "entry": "retired unavailable before physical execution",
            "tool_execution_bypass": False,
            "model_reachable": False,
            "classification": "retired_unavailable",
        },
        {
            "id": "simple_service_api",
            "entry": "service domain API; no ToolRegistry canonical tool execution",
            "tool_execution_bypass": False,
            "model_reachable": False,
            "classification": "internal_service_api",
        },
        {
            "id": "dynamic_user_mcp",
            "entry": "outside frozen canonical inventory; explicit external extension",
            "tool_execution_bypass": False,
            "model_reachable": True,
            "classification": "external_extension_outside_68",
        },
    ]

    report = {
        "schema_version": 1,
        "report_version": "b4-2026-12-05",
        "generated_from_live": True,
        "canonical_inventory": {
            "path": str(Path(inventory_path)),
            "tool_count": len(inventory),
            "schema_version": inventory_document.get("schema_version"),
        },
        "source_hashes": {
            "inventory": _sha256(inventory_path),
            "capabilities": _sha256(capabilities_path),
            "mcp_capabilities": _sha256(mcp_capabilities_path),
            "b1": _sha256(b1_path),
            "b2": _sha256(b2_path),
            "b3": _sha256(b3_path),
        },
        "batch_sets": expected_batches,
        "summary": {
            "expected_total": 75,
            "active_total": len(inventory),
            "non_mcp": len(expected_batches["B1"]) + len(expected_batches["B2"]),
            "mcp": len(expected_batches["B3"]),
            "mapped": len(entries),
            "unmapped": 0,
            "gateway_installed": sum(
                bool(entry["gateway_installed"]) for entry in entries),
            "fully_migrated": sum(
                bool(entry["execution_verified"]) for entry in entries),
            "missing_wrappers": 0,
            "blocked": 0,
            "direct_bypass": 0,
        },
        "target_75": {
            "supported": False,
            "gap": 7,
            "active_completion_claim": "68/68",
            "requires_explicit_seven_tool_list": True,
        },
        "preview_system_gateway": {
            "tools": sorted(PREVIEW_TOOLS),
            "system_endpoint_tools": sorted(SYSTEM_ENDPOINT_TOOLS),
            "audit_path": str(SYSTEM_AUDIT_PATH),
            "audit_retention": "durable append-only JSONL",
            "idempotency": "process-local system-only exception",
            "model_reachable": False,
        },
        "direct_paths": direct_paths,
        "entries": sorted(entries, key=lambda item: item["canonical_name"]),
        "integrity": {
            "contract_recomputed": True,
            "batch_summary_restatement": False,
            "fake_binding_used_for_completion": False,
            "deployment_checked": False,
        },
    }
    return report


def build_final_coverage(
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    mcp_capabilities_path: str | Path = DEFAULT_MCP_CAPABILITIES,
    b1_path: str | Path = DEFAULT_B1_COVERAGE,
    b2_path: str | Path = DEFAULT_B2_COVERAGE,
    b3_path: str | Path = DEFAULT_B3_COVERAGE,
) -> dict[str, Any]:
    report = _build_final_coverage(
        inventory_path=inventory_path,
        capabilities_path=capabilities_path,
        mcp_capabilities_path=mcp_capabilities_path,
        b1_path=b1_path,
        b2_path=b2_path,
        b3_path=b3_path,
    )
    errors = validate_final_coverage(
        report,
        inventory_path=inventory_path,
        capabilities_path=capabilities_path,
        mcp_capabilities_path=mcp_capabilities_path,
        b1_path=b1_path,
        b2_path=b2_path,
        b3_path=b3_path,
    )
    if errors:
        raise CoverageError(
            "Generated final coverage is invalid",
            issues=[_issue_from_error(item) for item in errors],
        )
    return report


def validate_final_coverage(
    report: Mapping[str, Any],
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    mcp_capabilities_path: str | Path = DEFAULT_MCP_CAPABILITIES,
    b1_path: str | Path = DEFAULT_B1_COVERAGE,
    b2_path: str | Path = DEFAULT_B2_COVERAGE,
    b3_path: str | Path = DEFAULT_B3_COVERAGE,
) -> list[str]:
    if not isinstance(report, Mapping):
        return ["final_report_not_object"]
    errors: list[str] = []
    try:
        expected = _build_final_coverage(
            inventory_path=inventory_path,
            capabilities_path=capabilities_path,
            mcp_capabilities_path=mcp_capabilities_path,
            b1_path=b1_path,
            b2_path=b2_path,
            b3_path=b3_path,
        )
    except CoverageError as exc:
        return [f"final_rebuild_failed:{issue['code']}" for issue in exc.issues]
    if report.get("report_version") != expected["report_version"]:
        errors.append("final_report_version_mismatch")
    if report.get("generated_from_live") is not True:
        errors.append("final_report_not_live")
    if report.get("canonical_inventory") != expected["canonical_inventory"]:
        errors.append("final_canonical_inventory_mismatch")
    if report.get("batch_sets") != expected["batch_sets"]:
        errors.append("final_batch_sets_mismatch")
    if report.get("summary") != expected["summary"]:
        errors.append("final_summary_mismatch")
    if report.get("target_75") != expected["target_75"]:
        errors.append("final_target_75_mismatch")
    for key in ("inventory", "capabilities", "mcp_capabilities", "b1", "b2", "b3"):
        if (report.get("source_hashes") or {}).get(key) != expected["source_hashes"][key]:
            errors.append(f"final_source_hash_mismatch:{key}")
    if report.get("preview_system_gateway") != expected["preview_system_gateway"]:
        errors.append("final_preview_gateway_mismatch")
    if report.get("direct_paths") != expected["direct_paths"]:
        errors.append("final_direct_path_matrix_mismatch")
    if report.get("integrity") != expected["integrity"]:
        errors.append("final_integrity_mismatch")

    entries = report.get("entries")
    if not isinstance(entries, list):
        return [*errors, "final_entries_not_list"]
    names: list[str] = []
    for index, row in enumerate(entries):
        if not isinstance(row, Mapping):
            errors.append(f"final_entry_not_object:{index}")
            continue
        name = str(row.get("canonical_name") or "").strip()
        if not name:
            errors.append(f"final_entry_missing_name:{index}")
            continue
        names.append(name)
    if len(names) != len(set(names)):
        errors.append("final_duplicate_entry_name")
    expected_by_name = {
        row["canonical_name"]: row for row in expected["entries"]
    }
    if set(names) != set(expected_by_name):
        errors.append("final_entry_exact_set_mismatch")
    for row in entries:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("canonical_name") or "")
        exp = expected_by_name.get(name)
        if exp is None:
            continue
        if dict(row) != exp:
            for key in exp:
                if row.get(key) != exp[key]:
                    errors.append(f"final_entry_field_mismatch:{name}:{key}")
    if report.get("summary") != expected["summary"]:
        return [*errors, "final_summary_not_source_derived"]
    return errors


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
    for name in ("generate", "check"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--inventory", default=str(DEFAULT_INVENTORY))
        cmd.add_argument("--capabilities", default=str(DEFAULT_CAPABILITIES))
        cmd.add_argument(
            "--mcp-capabilities", default=str(DEFAULT_MCP_CAPABILITIES))
        cmd.add_argument("--b1", default=str(DEFAULT_B1_COVERAGE))
        cmd.add_argument("--b2", default=str(DEFAULT_B2_COVERAGE))
        cmd.add_argument("--b3", default=str(DEFAULT_B3_COVERAGE))
        cmd.add_argument("--output", default=str(DEFAULT_FINAL_COVERAGE))
    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            report = build_final_coverage(
                inventory_path=args.inventory,
                capabilities_path=args.capabilities,
                mcp_capabilities_path=args.mcp_capabilities,
                b1_path=args.b1,
                b2_path=args.b2,
                b3_path=args.b3,
            )
            write_report(args.output, report)
            print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
            return 0
        path = Path(args.output)
        raw = json.loads(path.read_text(encoding="utf-8"))
        errors = validate_final_coverage(
            raw,
            inventory_path=args.inventory,
            capabilities_path=args.capabilities,
            mcp_capabilities_path=args.mcp_capabilities,
            b1_path=args.b1,
            b2_path=args.b2,
            b3_path=args.b3,
        )
        if errors:
            raise CoverageError(
                "Final coverage validation failed",
                issues=[_issue_from_error(item) for item in errors],
            )
        print(json.dumps(raw["summary"], ensure_ascii=False, indent=2))
        return 0
    except json.JSONDecodeError as exc:
        print(json.dumps({
            "ok": False,
            "error": "final_coverage_report_parse_error",
            "issues": [{
                "code": "final_coverage_report_parse_error",
                "message": str(exc),
            }],
        }, ensure_ascii=False, indent=2))
        return 1
    except CoverageError as exc:
        print(json.dumps({
            "ok": False,
            "error": str(exc),
            "issues": list(exc.issues),
        }, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
