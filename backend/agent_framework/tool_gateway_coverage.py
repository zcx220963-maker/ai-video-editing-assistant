"""Inventory-driven B1/B2 Gateway coverage helpers."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .registries.capability_registry import CapabilityRegistry
from .registries.contracts import CapabilitySpec
from .registries.gateway import (
    GatewayTool, artifact_contract_for_spec, install_global_readonly_gateway,
)
from .tool_inventory import schema_digest
from .tool import ToolRegistry

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INVENTORY = BACKEND_ROOT / "config" / "tool_inventory.json"
DEFAULT_CAPABILITIES = BACKEND_ROOT / "config" / "capabilities.json"
DEFAULT_SKILLS = BACKEND_ROOT / "examples" / "skills"
DEFAULT_COVERAGE = BACKEND_ROOT / "config" / "tool_gateway_coverage.json"
DEFAULT_WRITE_COVERAGE = BACKEND_ROOT / "config" / "tool_gateway_write_coverage.json"
B1_CAPABILITY_IDS = frozenset({
    "film.list", "film.inspect", "video.storyboard", "video.search",
    "video.create", "film.reshoot", "film.render", "film.export",
    "film.replace_bgm", "film.voiceover", "file.read", "file.grep",
    "web.fetch", "skill.find", "skill.load", "memory.read",
    "team.tasks.list", "team.status", "cron.list", "interaction.ask_user",
    "plan.submit", "plan.confirm",
})


class CoverageError(RuntimeError):
    def __init__(self, message: str, *, issues: Sequence[Mapping[str, Any]] = ()) -> None:
        super().__init__(message)
        self.issues = tuple(dict(item) for item in issues)


def _issue(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **details}


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _parse_inventory(
    inventory_path: str | Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    source = Path(inventory_path)
    issues: list[dict[str, Any]] = []
    if not source.is_file():
        return [], [_issue("inventory_missing", "inventory file is missing")]
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - malformed input is validation data
        return [], [_issue(
            "inventory_parse_error",
            f"inventory JSON could not be parsed: {exc}",
        )]
    if not isinstance(raw, Mapping) or not isinstance(raw.get("tools"), list):
        return [], [_issue(
            "inventory_shape_error",
            "inventory must be an object with a tools list",
        )]
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(raw["tools"]):
        if not isinstance(item, Mapping):
            issues.append(_issue(
                "inventory_row_not_object",
                "inventory tool row is not an object",
                index=index,
            ))
            continue
        name = str(item.get("canonical_name") or "").strip()
        if not name:
            issues.append(_issue(
                "inventory_row_missing_name",
                "inventory tool row has no canonical_name",
                index=index,
            ))
            continue
        rows.append(dict(item))
    return rows, issues


def _select_readonly(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    names: list[str] = []
    selected_rows: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for index, row in enumerate(rows):
        if row.get("source_type") == "mcp" or row.get("read_only") is not True:
            continue
        name = str(row.get("canonical_name") or "").strip()
        if name in seen:
            issues.append(_issue(
                "duplicate_selected_name",
                f"duplicate selected canonical_name: {name}",
                name=name,
                first_index=seen[name],
                duplicate_index=index,
            ))
            continue
        seen[name] = index
        names.append(name)
        selected_rows.append(dict(row))
    return names, selected_rows, issues


def _select_write(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    names: list[str] = []
    selected_rows: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for index, row in enumerate(rows):
        if row.get("source_type") == "mcp" or row.get("read_only") is not False:
            continue
        name = str(row.get("canonical_name") or "").strip()
        if name in seen:
            issues.append(_issue(
                "duplicate_write_name",
                f"duplicate write canonical_name: {name}",
                name=name,
                first_index=seen[name],
                duplicate_index=index,
            ))
            continue
        seen[name] = index
        names.append(name)
        selected_rows.append(dict(row))
    return names, selected_rows, issues


def selected_readonly_non_mcp_names(
    inventory_path: str | Path = DEFAULT_INVENTORY,
) -> list[str]:
    rows, issues = _parse_inventory(inventory_path)
    names, _selected_rows, select_issues = _select_readonly(rows)
    issues.extend(select_issues)
    if issues:
        raise CoverageError(
            "read-only selection is invalid: " + json.dumps(
                issues, ensure_ascii=False, default=str),
            issues=issues,
        )
    return sorted(names)


def selected_write_non_mcp_names(
    inventory_path: str | Path = DEFAULT_INVENTORY,
) -> list[str]:
    rows, issues = _parse_inventory(inventory_path)
    names, _selected_rows, select_issues = _select_write(rows)
    issues.extend(select_issues)
    if issues:
        raise CoverageError(
            "write selection is invalid: " + json.dumps(
                issues, ensure_ascii=False, default=str),
            issues=issues,
        )
    return sorted(names)


def capability_ids_for_tools(
    capabilities: CapabilityRegistry,
    names: Iterable[str],
) -> dict[str, list[str]]:
    wanted = set(names)
    result: dict[str, list[str]] = {}
    for spec in capabilities.all():
        physical_names = {spec.tool}
        physical_names.update(item.tool for item in spec.bindings)
        matched = sorted(physical_names & wanted)
        for name in matched:
            result.setdefault(name, []).append(spec.id)
    return {
        name: sorted(ids)
        for name, ids in result.items()
    }


def install_b1_readonly_gateway(
    registry: ToolRegistry,
    capabilities: CapabilityRegistry,
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
) -> dict[str, Any]:
    selected = selected_readonly_non_mcp_names(inventory_path)
    mapped = capability_ids_for_tools(capabilities, selected)
    capability_ids: list[str] = []
    for name in selected:
        for capability_id in mapped.get(name, ()):
            if capability_id not in capability_ids:
                capability_ids.append(capability_id)
    gateway, installed = install_global_readonly_gateway(
        registry,
        capabilities,
        capability_ids,
    )
    return {
        "selected": tuple(selected),
        "capability_ids": tuple(capability_ids),
        "mapped": mapped,
        "installed": installed,
        "gateway": gateway,
    }


def install_b2_write_gateway(
    registry: ToolRegistry,
    capabilities: CapabilityRegistry,
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
) -> dict[str, Any]:
    selected = selected_write_non_mcp_names(inventory_path)
    mapped = capability_ids_for_tools(capabilities, selected)
    capability_ids: list[str] = []
    for name in selected:
        for capability_id in mapped.get(name, ()):
            if capability_id not in capability_ids:
                capability_ids.append(capability_id)
    gateway, installed = install_global_readonly_gateway(
        registry,
        capabilities,
        capability_ids,
    )
    return {
        "selected": tuple(selected),
        "capability_ids": tuple(capability_ids),
        "mapped": mapped,
        "installed": installed,
        "gateway": gateway,
    }


def build_runtime_write_coverage(
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    skills_dir: str | Path = DEFAULT_SKILLS,
) -> dict[str, Any]:
    from run_server import build_runtime
    from .llm import ScriptedLLM
    from .registries.gateway import GatewayTool

    with tempfile.TemporaryDirectory(prefix="b2-write-coverage-") as raw:
        root = Path(raw)
        runtime = build_runtime(
            llm=ScriptedLLM([]),
            mq_backend="memory",
            storage_backend="memory",
            skills_dir=skills_dir,
            prompts_dir=False,
            team=True,
            team_store="file",
            team_root=root / "team",
            use_memory=True,
            use_checkpoint=False,
            mcp_config=False,
            storyline_config=False,
            auto_resume=False,
            workspace_root=root / "workspace",
            cache_root=root / "cache",
            cron_store="file",
            cron_root=root / "cron",
        )
        selected = selected_write_non_mcp_names(inventory_path)
        rows, _issues = _parse_inventory(inventory_path)
        rows_by_name = {
            str(row.get("canonical_name") or ""): row for row in rows
        }
        mapped = capability_ids_for_tools(
            runtime.agent.capabilities, selected,
        )
        entries = []
        for name in selected:
            tool = runtime.registry.get(name)
            primary_id = (mapped.get(name) or [""])[0]
            spec = (
                runtime.agent.capabilities.get(primary_id)
                if primary_id else None
            )
            binding = spec.bindings[0] if spec and spec.bindings else None
            artifact_contract = (
                artifact_contract_for_spec(spec) if spec is not None else None
            )
            physical = getattr(tool, "_gateway_inner_tool", tool)
            row = rows_by_name.get(name, {})
            entries.append({
                "canonical_name": name,
                "source_type": row.get("source_type"),
                "read_only": row.get("read_only"),
                "capability_ids": mapped.get(name, []),
                "capability_id": (
                    tool.capability_id if isinstance(tool, GatewayTool) else None
                ),
                "gateway_tool": isinstance(tool, GatewayTool),
                "side_effect": (
                    tool.side_effect if isinstance(tool, GatewayTool) else None
                ),
                "approval": spec.approval if spec else None,
                "requires_approval": (
                    bool(tool.requires_approval)
                    if isinstance(tool, GatewayTool) else None
                ),
                "use_when": list(spec.use_when) if spec else [],
                "avoid_when": list(spec.avoid_when) if spec else [],
                "preconditions": list(spec.preconditions) if spec else [],
                "outputs": list(spec.outputs) if spec else [],
                "artifact_contract": (
                    {
                        "kind": artifact_contract.kind,
                        "required_fields": list(
                            artifact_contract.required_fields),
                    }
                    if artifact_contract is not None else None
                ),
                "surface": spec.surface if spec else None,
                "policy": dict(spec.policy) if spec else {},
                "optional": spec.optional if spec else None,
                "binding_kind": binding.kind if binding else "native",
                "binding_tool": binding.tool if binding else name,
                "binding_priority": binding.priority if binding else 100,
                "input_schema_digest": row.get("input_schema_digest"),
                "runtime_schema_digest": (
                    schema_digest(physical.parameters)
                    if physical is not None else None
                ),
            })
        expected_mapped, _mapped_issues = _mapped_inventory_names(
            rows, DEFAULT_CAPABILITIES,
        )
        fully = sorted(
            row["canonical_name"] for row in entries
            if row["gateway_tool"] and row["side_effect"] == "write"
            and row["requires_approval"] is True
            and row["approval"] == "required"
            and row["source_type"] != "mcp"
            and row["read_only"] is False
            and row["binding_kind"] == "native"
            and row["capability_id"] in row["capability_ids"]
            and row["input_schema_digest"] == row["runtime_schema_digest"]
            and row["policy"].get("side_effect") == "write"
            and row["artifact_contract"] is not None
        )
        b1_names, _b1_rows, _b1_issues = _select_readonly(rows)
        missing = sorted(
            name for name in selected
            if runtime.registry.get(name) is None
            or not isinstance(runtime.registry.get(name), GatewayTool)
        )
        mapped_names = sorted(
            row["canonical_name"] for row in entries
            if row["capability_ids"]
        )
        return {
            "schema_version": 1,
            "report_version": "b2-2026-12-05",
            "inventory_path": _relative_ref(inventory_path),
            "selected": selected,
            "selected_count": len(selected),
            "write_selected": selected,
            "read_only_selected": [],
            "mapped_names": mapped_names,
            "mapped_count": len(mapped_names),
            "fully_migrated": fully,
            "fully_migrated_count": len(fully),
            "inventory_total": len(rows),
            "mapped_total": len(expected_mapped),
            "unmapped_total": len(rows) - len(expected_mapped),
            "fully_migrated_total": len(fully),
            "mapped_not_fully_migrated_total": len(
                expected_mapped - set(b1_names) - set(fully)
            ),
            "missing_gateway_wrappers": missing,
            "entries": entries,
        }


def validate_write_coverage(
    report: Mapping[str, Any],
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(report, Mapping):
        return ["write_coverage_report_not_object"]
    rows, inventory_issues = _parse_inventory(inventory_path)
    selected, _selected_rows, selection_issues = _select_write(rows)
    for issue in [*inventory_issues, *selection_issues]:
        errors.append(f"{issue['code']}: {issue['message']}")
    rows_by_name = {
        str(row.get("canonical_name") or ""): row for row in rows
    }
    expected, contract_issues = _expected_contracts(selected, capabilities_path)
    for issue in contract_issues:
        errors.append(f"{issue['code']}: {issue['message']}")
    expected_mapped, mapped_issues = _mapped_inventory_names(
        rows, capabilities_path,
    )
    for issue in mapped_issues:
        errors.append(f"{issue['code']}: {issue['message']}")

    selected_set = set(selected)
    if report.get("selected") != selected:
        errors.append("write_selected_exact_set_mismatch")
    if report.get("selected_count") != len(selected):
        errors.append("write_selected_count_mismatch")
    if report.get("write_selected") != selected:
        errors.append("write_selected_list_mismatch")
    if report.get("read_only_selected") != []:
        errors.append("read_only_tool_in_write_batch")
    if report.get("fully_migrated") != selected:
        errors.append("write_fully_migrated_exact_set_mismatch")
    if report.get("missing_gateway_wrappers") != []:
        errors.append("write_missing_gateway_wrappers")

    entries = report.get("entries")
    names: list[str] = []
    if not isinstance(entries, list):
        errors.append("write_entries_not_list")
        entries = []
    for index, row in enumerate(entries):
        if not isinstance(row, Mapping):
            errors.append(f"write_entry_not_object: {index}")
            continue
        name = str(row.get("canonical_name") or "").strip()
        if not name:
            errors.append(f"write_entry_missing_name: {index}")
            continue
        names.append(name)
        expected_row = rows_by_name.get(name)
        contract = expected.get(name)
        if name not in selected_set or expected_row is None:
            errors.append(f"write_entry_extra_or_wrong_name: {name}")
            continue
        if contract is None:
            errors.append(f"write_entry_missing_capability: {name}")
            continue
        if row.get("source_type") != expected_row.get("source_type"):
            errors.append(f"write_source_type_mismatch: {name}")
        if row.get("read_only") is not False or expected_row.get("read_only") is not False:
            errors.append(f"write_read_only_mismatch: {name}")
        if row.get("gateway_tool") is not True:
            errors.append(f"write_gateway_wrapper_missing: {name}")
        if row.get("side_effect") != "write":
            errors.append(f"write_side_effect_mismatch: {name}")
        if row.get("approval") != "required" or row.get("requires_approval") is not True:
            errors.append(f"write_approval_mismatch: {name}")
        if row.get("use_when") != contract["use_when"]:
            errors.append(f"write_use_when_mismatch: {name}")
        if row.get("avoid_when") != contract["avoid_when"]:
            errors.append(f"write_avoid_when_mismatch: {name}")
        if row.get("preconditions") != contract["preconditions"]:
            errors.append(f"write_preconditions_mismatch: {name}")
        if row.get("outputs") != contract["outputs"]:
            errors.append(f"write_outputs_mismatch: {name}")
        if row.get("artifact_contract") != contract["artifact_contract"]:
            errors.append(f"write_artifact_contract_mismatch: {name}")
        if row.get("surface") != contract["surface"]:
            errors.append(f"write_surface_mismatch: {name}")
        if row.get("policy") != contract["policy"]:
            errors.append(f"write_policy_mismatch: {name}")
        if (
            not isinstance(row.get("policy"), Mapping)
            or row["policy"].get("side_effect") != "write"
        ):
            errors.append(f"write_policy_side_effect_mismatch: {name}")
        if row.get("optional") != contract["optional"]:
            errors.append(f"write_optional_mismatch: {name}")
        if row.get("capability_id") != contract["capability_id"]:
            errors.append(f"write_capability_id_mismatch: {name}")
        if row.get("capability_ids") != contract["capability_ids"]:
            errors.append(f"write_capability_ids_mismatch: {name}")
        if row.get("binding_kind") != contract["binding_kind"]:
            errors.append(f"write_binding_kind_mismatch: {name}")
        if row.get("binding_tool") != contract["binding_tool"]:
            errors.append(f"write_binding_tool_mismatch: {name}")
        if row.get("binding_priority") != contract["binding_priority"]:
            errors.append(f"write_binding_priority_mismatch: {name}")
        if row.get("input_schema_digest") != expected_row.get("input_schema_digest"):
            errors.append(f"write_input_schema_digest_mismatch: {name}")
        if row.get("runtime_schema_digest") != row.get("input_schema_digest"):
            errors.append(f"write_runtime_schema_digest_mismatch: {name}")

    if len(names) != len(set(names)):
        errors.append("write_duplicate_entry_name")
    if set(names) != selected_set:
        errors.append("write_entry_exact_set_mismatch")
    if len(names) != len(selected):
        errors.append("write_entry_count_mismatch")
    reported_mapped = report.get("mapped_names")
    if (not isinstance(reported_mapped, list)
            or len(reported_mapped) != len(selected)
            or set(map(str, reported_mapped)) != selected_set):
        errors.append("write_mapped_names_exact_set_mismatch")
    if report.get("mapped_count") != len(selected):
        errors.append("write_mapped_count_mismatch")
    if report.get("fully_migrated_count") != len(selected):
        errors.append("write_fully_migrated_count_mismatch")
    if report.get("fully_migrated_total") != len(selected):
        errors.append("write_fully_migrated_total_mismatch")
    if report.get("inventory_total") != len(rows):
        errors.append("write_inventory_total_mismatch")
    if report.get("mapped_total") != len(expected_mapped):
        errors.append("write_mapped_total_mismatch")
    if report.get("unmapped_total") != len(rows) - len(expected_mapped):
        errors.append("write_unmapped_total_mismatch")
    b1_names, _b1_rows, _b1_issues = _select_readonly(rows)
    b1_fully = len(b1_names)
    expected_not_fully = len(
        expected_mapped - set(b1_names) - selected_set
    )
    if report.get("mapped_not_fully_migrated_total") != expected_not_fully:
        errors.append("write_mapped_not_fully_migrated_total_mismatch")
    return errors


def build_runtime_coverage(
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    skills_dir: str | Path = DEFAULT_SKILLS,
) -> dict[str, Any]:
    """Build the real local runtime and prove every B1 selection is wrapped."""
    from run_server import build_runtime
    from .llm import ScriptedLLM

    with tempfile.TemporaryDirectory(prefix="b1-coverage-") as raw:
        root = Path(raw)
        runtime = build_runtime(
            llm=ScriptedLLM([]),
            mq_backend="memory",
            storage_backend="memory",
            skills_dir=skills_dir,
            prompts_dir=False,
            team=True,
            team_store="file",
            team_root=root / "team",
            use_memory=True,
            use_checkpoint=False,
            mcp_config=False,
            storyline_config=False,
            auto_resume=False,
            workspace_root=root / "workspace",
            cache_root=root / "cache",
            cron_store="file",
            cron_root=root / "cron",
        )
        selected = selected_readonly_non_mcp_names(inventory_path)
        inventory_rows_by_name = {
            str(row.get("canonical_name") or ""): row
            for row in _inventory_rows(inventory_path)
        }
        mapped = capability_ids_for_tools(
            runtime.agent.capabilities, selected,
        )
        main_registry = runtime.registry
        planning = runtime.agent._planning_registry(runtime.plan_gate)
        entries = []
        for name in selected:
            tool = main_registry.get(name)
            if name in ("submit_plan", "confirm_plan"):
                tool = planning.get(name)
            primary_id = (mapped.get(name) or [""])[0]
            primary_spec = (
                runtime.agent.capabilities.get(primary_id)
                if primary_id else None
            )
            physical = getattr(tool, "_gateway_inner_tool", tool)
            primary_binding = (
                primary_spec.bindings[0]
                if primary_spec is not None and primary_spec.bindings
                else None
            )
            inventory_row = inventory_rows_by_name.get(name, {})
            entries.append({
                "canonical_name": name,
                "source_type": inventory_row.get("source_type"),
                "read_only": inventory_row.get("read_only"),
                "capability_ids": mapped.get(name, []),
                "gateway_tool": isinstance(tool, GatewayTool),
                "side_effect": (
                    tool.side_effect if isinstance(tool, GatewayTool) else None
                ),
                "capability_id": (
                    tool.capability_id if isinstance(tool, GatewayTool) else None
                ),
                "surface": (
                    primary_spec.surface if primary_spec is not None else None
                ),
                "policy": (
                    dict(primary_spec.policy) if primary_spec is not None else {}
                ),
            "optional": (
                primary_spec.optional if primary_spec is not None else None
            ),
                "approval": (
                    primary_spec.approval if primary_spec is not None else None
                ),
                "binding_kind": (
                    primary_binding.kind
                    if primary_binding is not None else "native"
                ),
                "binding_tool": (
                    primary_binding.tool
                    if primary_binding is not None else name
                ),
                "input_schema_digest": (
                    inventory_row.get("input_schema_digest")
                ),
                "runtime_schema_digest": (
                    schema_digest(physical.parameters)
                    if physical is not None else None
                ),
            })
        fully = sorted(
            row["canonical_name"] for row in entries
            if row["gateway_tool"] and row["side_effect"] == "none"
        )
        missing = sorted(
            row["canonical_name"] for row in entries
            if not row["gateway_tool"]
        )
        mapped_names = sorted(
            row["canonical_name"] for row in entries
            if row["capability_ids"]
        )
        # get_definitions returns function envelopes; the authoritative name
        # list is the registry itself.
        all_names = set(main_registry.tool_names) | set(planning.tool_names)
        inventory_rows = _inventory_rows(inventory_path)
        inventory_names = {
            str(row.get("canonical_name") or "")
            for row in inventory_rows
        }
        capability_physical_names: set[str] = set()
        for spec in runtime.agent.capabilities.all():
            if spec.id not in B1_CAPABILITY_IDS:
                continue
            if spec.tool:
                capability_physical_names.add(spec.tool)
            capability_physical_names.update(
                binding.tool for binding in spec.bindings if binding.tool
            )
        mapped_total = len(inventory_names & capability_physical_names)
        mapped_inventory_names = sorted(
            inventory_names & capability_physical_names
        )
        inventory_total = len(inventory_names)
        return {
            "schema_version": 1,
            "report_version": "b1-2026-12-05",
            "inventory_path": _relative_ref(inventory_path),
            "selected": selected,
            "selected_count": len(selected),
            "mapped_names": mapped_names,
            "mapped_count": len(mapped_names),
            "mapped_inventory_names": mapped_inventory_names,
            "fully_migrated": fully,
            "fully_migrated_count": len(fully),
            "inventory_total": inventory_total,
            "mapped_total": mapped_total,
            "unmapped_total": inventory_total - mapped_total,
            "fully_migrated_total": len(fully),
            "mapped_not_fully_migrated_total": mapped_total - len(fully),
            "missing_gateway_wrappers": missing,
            "unmapped_selected": sorted(set(selected) - set(mapped_names)),
            "write_selected": [
                row["canonical_name"] for row in _inventory_rows(inventory_path)
                if row.get("source_type") != "mcp"
                and row.get("read_only") is False
                and row.get("canonical_name") in selected
            ],
            "mcp_selected": [
                row["canonical_name"] for row in _inventory_rows(inventory_path)
                if row.get("source_type") == "mcp"
                and row.get("canonical_name") in selected
            ],
            "entries": entries,
            "runtime_local_tool_count": len(main_registry.tool_names),
            "planning_tool_count": len(planning.tool_names),
            "all_canonical_names_count": len(all_names),
        }


def _inventory_rows(path: str | Path) -> list[dict[str, Any]]:
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    return [
        dict(row) for row in document.get("tools", ())
        if isinstance(row, Mapping)
    ]


def _relative_ref(path: str | Path) -> str:
    source = Path(path)
    try:
        return source.resolve().relative_to(
            BACKEND_ROOT.parent.resolve()).as_posix()
    except ValueError:
        return source.as_posix()


def _expected_contracts(
    names: Sequence[str],
    capabilities_path: str | Path,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    source = Path(capabilities_path)
    issues: list[dict[str, Any]] = []
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {}, [_issue(
            "capabilities_parse_error",
            f"capabilities JSON could not be parsed: {exc}",
        )]
    rows = raw.get("capabilities") if isinstance(raw, Mapping) else raw
    if not isinstance(rows, list):
        return {}, [_issue(
            "capabilities_shape_error",
            "capabilities must contain a capabilities list",
        )]
    wanted = set(names)
    by_name: dict[str, list[CapabilitySpec]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            issues.append(_issue(
                "capability_row_not_object",
                "capability row is not an object",
                index=index,
            ))
            continue
        try:
            spec = CapabilitySpec.from_dict(row)
        except Exception as exc:  # noqa: BLE001
            issues.append(_issue(
                "capability_row_invalid",
                f"capability row could not be parsed: {exc}",
                index=index,
            ))
            continue
        physical_names = {spec.tool}
        physical_names.update(binding.tool for binding in spec.bindings)
        for name in physical_names & wanted:
            by_name.setdefault(name, []).append(spec)
    result: dict[str, dict[str, Any]] = {}
    for name in names:
        specs = by_name.get(name, [])
        if not specs:
            issues.append(_issue(
                "missing_capability_mapping",
                f"no CapabilitySpec maps to {name}",
                name=name,
            ))
            continue
        primary = specs[0]
        binding = primary.bindings[0] if primary.bindings else None
        artifact_contract = artifact_contract_for_spec(primary)
        result[name] = {
            "capability_ids": sorted(spec.id for spec in specs),
            "capability_id": primary.id,
            "use_when": list(primary.use_when),
            "avoid_when": list(primary.avoid_when),
            "preconditions": list(primary.preconditions),
            "outputs": list(primary.outputs),
            "artifact_contract": (
                {
                    "kind": artifact_contract.kind,
                    "required_fields": list(artifact_contract.required_fields),
                }
                if artifact_contract is not None else None
            ),
            "surface": primary.surface,
            "policy": dict(primary.policy),
            "optional": primary.optional,
            "approval": primary.approval,
            "binding_kind": binding.kind if binding is not None else "native",
            "binding_tool": binding.tool if binding is not None else name,
            "binding_priority": (
                binding.priority if binding is not None else 100
            ),
        }
    return result, issues


def _mapped_inventory_names(
    inventory_rows: Sequence[Mapping[str, Any]],
    capabilities_path: str | Path,
    *,
    allowed_ids: frozenset[str] | None = None,
) -> tuple[set[str], list[dict[str, Any]]]:
    source = Path(capabilities_path)
    issues: list[dict[str, Any]] = []
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return set(), [_issue(
            "capabilities_parse_error",
            f"capabilities JSON could not be parsed: {exc}",
        )]
    rows = raw.get("capabilities") if isinstance(raw, Mapping) else raw
    if not isinstance(rows, list):
        return set(), [_issue(
            "capabilities_shape_error",
            "capabilities must contain a capabilities list",
        )]
    inventory_names = {
        str(row.get("canonical_name") or "")
        for row in inventory_rows
        if str(row.get("canonical_name") or "").strip()
    }
    physical_names: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            issues.append(_issue(
                "capability_row_not_object",
                "capability row is not an object",
                index=index,
            ))
            continue
        try:
            spec = CapabilitySpec.from_dict(row)
        except Exception as exc:  # noqa: BLE001
            issues.append(_issue(
                "capability_row_invalid",
                f"capability row could not be parsed: {exc}",
                index=index,
            ))
            continue
        if allowed_ids is not None and spec.id not in allowed_ids:
            continue
        if spec.tool:
            physical_names.add(spec.tool)
        physical_names.update(
            binding.tool for binding in spec.bindings if binding.tool
        )
    return inventory_names & physical_names, issues


def validate_coverage(
    report: Mapping[str, Any],
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(report, Mapping):
        return ["coverage_report_not_object: coverage report is not an object"]

    rows, inventory_issues = _parse_inventory(inventory_path)
    selected, selected_rows, selection_issues = _select_readonly(rows)
    for issue in [*inventory_issues, *selection_issues]:
        errors.append(f"{issue['code']}: {issue['message']}")
    rows_by_name = {
        str(row.get("canonical_name") or ""): row
        for row in rows
    }
    expected_contracts, contract_issues = _expected_contracts(
        selected, capabilities_path,
    )
    for issue in contract_issues:
        errors.append(f"{issue['code']}: {issue['message']}")
    expected_mapped, mapped_contract_issues = _mapped_inventory_names(
        rows, capabilities_path, allowed_ids=B1_CAPABILITY_IDS,
    )
    for issue in mapped_contract_issues:
        errors.append(f"{issue['code']}: {issue['message']}")
    expected_mapped_selected = expected_mapped & set(selected)

    selected_set = set(selected)
    reported_selected = report.get("selected")
    if (not isinstance(reported_selected, list)
            or len(reported_selected) != len(selected)
            or set(map(str, reported_selected)) != selected_set):
        errors.append("selected_exact_set_mismatch: selected names differ")
    if report.get("selected_count") != len(selected):
        errors.append("selected_count_mismatch: selected_count is not exact")
    reported_fully = report.get("fully_migrated")
    if (not isinstance(reported_fully, list)
            or len(reported_fully) != len(selected)
            or set(map(str, reported_fully)) != selected_set):
        errors.append("fully_migrated_exact_set_mismatch")
    if report.get("missing_gateway_wrappers"):
        errors.append("missing_gateway_wrappers: coverage has missing wrappers")
    if report.get("write_selected"):
        errors.append("write_selected: write tool included in B1")
    if report.get("mcp_selected"):
        errors.append("mcp_selected: MCP tool included in B1")
    if any(row.get("source_type") == "mcp" for row in selected_rows):
        errors.append("inventory_selection_mcp: selected inventory contains MCP")
    if any(row.get("read_only") is not True for row in selected_rows):
        errors.append("inventory_selection_write: selected inventory is not read-only")

    entries = report.get("entries")
    entry_names: list[str] = []
    if not isinstance(entries, list):
        errors.append("entries_not_list: coverage entries must be a list")
        entries = []
    for index, row in enumerate(entries):
        if not isinstance(row, Mapping):
            errors.append(
                f"entry_not_object: entry {index} is not an object")
            continue
        name = str(row.get("canonical_name") or "").strip()
        if not name:
            errors.append(f"entry_missing_name: entry {index} has no name")
            continue
        entry_names.append(name)
        expected = rows_by_name.get(name)
        if name not in selected_set or expected is None:
            errors.append(f"entry_extra_or_wrong_name: {name}")
            continue
        contract = expected_contracts.get(name)
        if contract is None:
            errors.append(f"entry_missing_capability: {name}")
            continue
        if row.get("source_type") != expected.get("source_type"):
            errors.append(f"source_type_mismatch: {name}")
        if row.get("read_only") is not True or expected.get("read_only") is not True:
            errors.append(f"read_only_mismatch: {name}")
        if row.get("gateway_tool") is not True:
            errors.append(f"gateway_wrapper_missing: {name}")
        if row.get("side_effect") != "none":
            errors.append(f"side_effect_mismatch: {name}")
        if row.get("approval") != contract["approval"]:
            errors.append(f"approval_mismatch: {name}")
        if row.get("surface") != contract["surface"]:
            errors.append(f"surface_mismatch: {name}")
        if row.get("policy") != contract["policy"]:
            errors.append(f"policy_mismatch: {name}")
        if row.get("optional") != contract["optional"]:
            errors.append(f"optional_mismatch: {name}")
        if row.get("capability_id") != contract["capability_id"]:
            errors.append(f"capability_id_mismatch: {name}")
        if row.get("capability_ids") != contract["capability_ids"]:
            errors.append(f"capability_ids_mismatch: {name}")
        if row.get("binding_kind") != contract["binding_kind"]:
            errors.append(f"binding_kind_mismatch: {name}")
        if row.get("binding_tool") != contract["binding_tool"]:
            errors.append(f"binding_tool_mismatch: {name}")
        if row.get("input_schema_digest") != expected.get("input_schema_digest"):
            errors.append(f"input_schema_digest_mismatch: {name}")
        if row.get("runtime_schema_digest") != row.get("input_schema_digest"):
            errors.append(f"runtime_schema_digest_mismatch: {name}")

    if len(entry_names) != len(set(entry_names)):
        errors.append("duplicate_entry_name: coverage contains duplicate names")
    if set(entry_names) != selected_set:
        errors.append("entry_exact_set_mismatch: coverage names differ from selection")
    if len(entry_names) != len(selected):
        errors.append("entry_count_mismatch: coverage entry count differs")
    if report.get("fully_migrated_count") != len(selected):
        errors.append("fully_migrated_count_mismatch")
    if report.get("fully_migrated_total") != len(selected):
        errors.append("fully_migrated_total_mismatch")
    if report.get("inventory_total") != len(rows):
        errors.append("inventory_total_mismatch")
    mapped_inventory_names = report.get("mapped_inventory_names")
    if (not isinstance(mapped_inventory_names, list)
            or len(mapped_inventory_names) != len(expected_mapped)
            or set(map(str, mapped_inventory_names)) != expected_mapped):
        errors.append("mapped_inventory_names_mismatch")
    if report.get("mapped_total") != len(expected_mapped):
        errors.append("mapped_total_mismatch")
    expected_unmapped = {
        str(row.get("canonical_name") or "") for row in rows
    } - expected_mapped
    if report.get("unmapped_total") != len(expected_unmapped):
        errors.append("unmapped_total_mismatch")
    if report.get("mapped_names") is None or (
            not isinstance(report.get("mapped_names"), list)
            or len(report["mapped_names"]) != len(expected_mapped_selected)
            or set(map(str, report["mapped_names"]))
            != expected_mapped_selected):
        errors.append("mapped_names_mismatch")
    if report.get("mapped_count") != len(expected_mapped_selected):
        errors.append("mapped_count_mismatch")
    expected_unmapped_selected = set(selected) - expected_mapped_selected
    reported_unmapped_selected = report.get("unmapped_selected")
    if (not isinstance(reported_unmapped_selected, list)
            or len(reported_unmapped_selected) != len(expected_unmapped_selected)
            or set(map(str, reported_unmapped_selected))
            != expected_unmapped_selected):
        errors.append("unmapped_selected_mismatch")
    expected_mapped_not_fully = expected_mapped - set(selected)
    if report.get("mapped_not_fully_migrated_total") != (
            len(expected_mapped_not_fully)):
        errors.append("mapped_not_fully_migrated_total_mismatch")
    return errors


def generate_coverage_report(
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    skills_dir: str | Path = DEFAULT_SKILLS,
) -> dict[str, Any]:
    report = build_runtime_coverage(
        inventory_path=inventory_path, skills_dir=skills_dir,
    )
    errors = validate_coverage(report, inventory_path)
    if errors:
        raise CoverageError("; ".join(errors))
    return report


def write_coverage_report(
    path: str | Path, report: Mapping[str, Any],
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    )


def _issue_from_error(error: str) -> dict[str, str]:
    code, _, message = str(error).partition(":")
    return {
        "code": code.strip() or "coverage_validation_error",
        "message": message.strip() or str(error),
    }


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("generate", "check"):
        item = sub.add_parser(command)
        item.add_argument("--inventory", default=str(DEFAULT_INVENTORY))
        item.add_argument("--skills-dir", default=str(DEFAULT_SKILLS))
        item.add_argument("--output", default=str(DEFAULT_COVERAGE))
    args = parser.parse_args(argv)
    try:
        current: dict[str, Any] | None = None
        if args.command == "check":
            report_path = Path(args.output)
            if not report_path.is_file():
                raise CoverageError(
                    f"coverage report missing: {report_path}",
                    issues=[{
                        "code": "coverage_report_missing",
                        "message": str(report_path),
                    }],
                )
            current = json.loads(report_path.read_text(encoding="utf-8"))
            validation_errors = validate_coverage(current, args.inventory)
            if validation_errors:
                issues = [_issue_from_error(item) for item in validation_errors]
                raise CoverageError(
                    "committed coverage report validation failed",
                    issues=issues,
                )
        report = generate_coverage_report(
            inventory_path=args.inventory, skills_dir=args.skills_dir,
        )
        if args.command == "generate":
            write_coverage_report(args.output, report)
        else:
            if _canonical(current) != _canonical(report):
                raise CoverageError(
                    f"coverage report drift: {args.output}",
                    issues=[{
                        "code": "coverage_report_drift",
                        "message": (
                            "committed report is semantically valid but differs "
                            "from the generated canonical report"
                        ),
                    }],
                )
        print(json.dumps({
            "selected": report["selected_count"],
            "fully_migrated": report["fully_migrated_count"],
            "missing": report["missing_gateway_wrappers"],
        }, ensure_ascii=False, indent=2))
        return 0
    except json.JSONDecodeError as exc:
        print(json.dumps({
            "ok": False,
            "error": "coverage_report_parse_error",
            "issues": [{
                "code": "coverage_report_parse_error",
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
