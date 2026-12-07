"""Canonical ToolGateway inventory generation and validation.

B0 deliberately inventories the runtime instead of migrating it. The source of
truth is the production assembly (`run_server.build_runtime`) plus the live
Storyline MCP `tools/list` response. Planning-only tools are collected from the
real planning tool classes.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .registries.capability_registry import CapabilityRegistry
from .registries.contracts import CapabilitySpec, ToolBinding
from .registries.route_registry import RouteRegistry
from .registries.workflow_registry import WorkflowRegistry
from .tool import Tool, ToolRegistry

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CAPABILITIES = BACKEND_ROOT / "config" / "capabilities.json"
DEFAULT_ROUTES = BACKEND_ROOT / "config" / "routes.json"
DEFAULT_SKILLS = BACKEND_ROOT / "examples" / "skills"
DEFAULT_STORYLINE_CONFIG = (
    BACKEND_ROOT / "examples" / "storyline" / "config.toml"
)
DEFAULT_OUTPUT = BACKEND_ROOT / "config" / "tool_inventory.json"

SCHEMA_VERSION = 1
EXPECTED_TOTAL = 75
EXPECTED_NON_MCP = 42
EXPECTED_MCP = 33
PILOT_CAPABILITIES = frozenset({
    "film.list", "film.inspect", "film.replace_bgm",
})
B0_CAPABILITY_IDS = frozenset({
    "film.list",
    "film.inspect",
    "video.storyboard",
    "video.search",
    "video.create",
    "film.reshoot",
    "film.render",
    "film.export",
    "film.replace_bgm",
    "film.voiceover",
})
B0_BINDING_SNAPSHOT = {
    "film.list": ({"kind": "native", "tool": "list_short_films", "priority": 100},),
    "film.inspect": ({"kind": "native", "tool": "read_short_film", "priority": 100},),
    "film.replace_bgm": ({"kind": "native", "tool": "set_film_bgm", "priority": 100},),
}
SOURCE_TYPES = frozenset({"native", "mcp", "system", "meta"})
MIGRATION_BATCHES = frozenset({
    "read-only native", "write native", "mcp", "integration",
})
_PLANNING_META_NAMES = frozenset({"submit_plan", "confirm_plan"})
_META_NAMES = frozenset({"ask_user"}) | _PLANNING_META_NAMES
_SYSTEM_MODULE_PREFIXES = (
    "agent_framework.memory",
    "agent_framework.skill",
    "agent_framework.team_tools",
    "agent_framework.message_center",
    "agent_framework.subagent",
    "agent_framework.tools.cron",
    "agent_framework.graph_memory",
)


class InventoryError(RuntimeError):
    """The inventory cannot be represented without hiding a source conflict."""


@dataclass(frozen=True)
class ToolSnapshot:
    name: str
    source_type: str
    surface: str
    read_only: bool
    parameters: dict[str, Any]
    tool_module: str
    description: str = ""
    mcp_server: str = ""
    mcp_tool: str = ""


class _SnapshotTool(Tool):
    """Schema-only tool double used to load Capability/Workflow registries."""

    def __init__(self, snapshot: ToolSnapshot) -> None:
        self._snapshot = snapshot

    @property
    def name(self) -> str:
        return self._snapshot.name

    @property
    def display_name(self) -> str:
        return self._snapshot.name

    @property
    def description(self) -> str:
        return self._snapshot.description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._snapshot.parameters

    @property
    def read_only(self) -> bool:
        return self._snapshot.read_only

    async def execute(self, **_kwargs: Any) -> str:
        return "Error: inventory-only tool is not executable"


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    )


def schema_digest(schema: Mapping[str, Any] | None) -> str:
    payload = dict(schema or {"type": "object", "properties": {}})
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _classify_local_tool(tool: Tool) -> str:
    name = str(tool.name or "")
    module = str(type(tool).__module__ or "")
    if name in _META_NAMES or module == "agent_framework.plan.tools":
        return "meta"
    if module == "agent_framework.ask_user":
        return "meta"
    if module.startswith(_SYSTEM_MODULE_PREFIXES):
        return "system"
    return "native"


def _snapshot_from_tool(
    tool: Tool,
    *,
    surface: str,
    source_type: str | None = None,
    mcp_server: str = "",
    mcp_tool: str = "",
) -> ToolSnapshot:
    return ToolSnapshot(
        name=str(tool.name),
        source_type=source_type or _classify_local_tool(tool),
        surface=surface,
        read_only=bool(tool.read_only),
        parameters=dict(tool.parameters or {}),
        tool_module=str(type(tool).__module__ or ""),
        description=str(tool.description or ""),
        mcp_server=mcp_server,
        mcp_tool=mcp_tool,
    )


def collect_runtime_snapshots(
    *,
    skills_dir: str | Path = DEFAULT_SKILLS,
) -> list[ToolSnapshot]:
    """Read the same in-process production assembly used by run_server.

    External startup is intentionally not called. The resulting registry contains
    the complete local runtime surface and planning-only tools.
    """
    from run_server import build_runtime
    from .llm import ScriptedLLM
    from .plan.tools import ConfirmPlanTool, SubmitPlanTool

    with tempfile.TemporaryDirectory(prefix="tool-inventory-") as raw:
        root = Path(raw)
        runtime = build_runtime(
            llm=ScriptedLLM([]),
            mq_backend="memory",
            storage_backend="memory",
            workspace_root=root / "workspace",
            cache_root=root / "cache",
            cron_store="file",
            cron_root=root / "cron",
            team_store="file",
            team_root=root / "team",
            skills_dir=Path(skills_dir),
            prompts_dir=False,
            use_memory=True,
            use_checkpoint=False,
            mcp_config=False,
            storyline_config=False,
            auto_resume=False,
            observability=False,
            max_context_tokens=0,
        )
        snapshots = [
            _snapshot_from_tool(
                getattr(
                    runtime.registry.get(name, user_id=None),
                    "_gateway_inner_tool",
                    runtime.registry.get(name, user_id=None),
                ),
                surface="main_runtime",
            )
            for name in sorted(runtime.registry.tool_names)
            if runtime.registry.get(name, user_id=None) is not None
        ]
        planning = (
            SubmitPlanTool(runtime.plan_gate),
            ConfirmPlanTool(),
        )
        snapshots.extend(
            _snapshot_from_tool(tool, surface="planning_round")
            for tool in planning
        )
        return snapshots


async def collect_storyline_snapshots(
    config_path: str | Path = DEFAULT_STORYLINE_CONFIG,
) -> list[ToolSnapshot]:
    """Connect to the real configured MCP server and read its tools/list result."""
    from .tool import ToolRegistry
    from .tools.mcp import (
        MCPServerConfig,
        connect_server,
        register_mcp_tools,
    )
    from .video_editing import (
        load_storyline_config,
        open_storyline_url,
        storyline_available_nodes,
    )

    config = load_storyline_config(config_path)
    server_config = MCPServerConfig(
        name="storyline",
        type="streamableHttp",
        url=open_storyline_url(config),
        enabled_tools=storyline_available_nodes(config) or ["*"],
        tool_timeout=min(
            int(config.get("local_mcp_server", {}).get("timeout", 600)),
            120,
        ),
    )
    client = await connect_server(server_config)
    try:
        scratch = ToolRegistry()
        names = await register_mcp_tools(
            scratch, client, server_config, name_prefix=False,
        )
        snapshots: list[ToolSnapshot] = []
        for name in sorted(names):
            tool = scratch.get(name)
            if tool is None:
                continue
            snapshots.append(_snapshot_from_tool(
                tool,
                surface="main_runtime",
                source_type="mcp",
                mcp_server=server_config.name,
                mcp_tool=str(getattr(tool, "raw_name", name)),
            ))
        return snapshots
    finally:
        await client.close()


def _dedupe_snapshots(
    groups: Mapping[str, Sequence[ToolSnapshot]],
) -> tuple[list[ToolSnapshot], list[dict[str, Any]], list[dict[str, Any]]]:
    seen: dict[str, tuple[str, ToolSnapshot]] = {}
    ordered: list[ToolSnapshot] = []
    duplicates: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for group, snapshots in groups.items():
        for snapshot in snapshots:
            name = snapshot.name.strip()
            if not name:
                raise InventoryError(f"Empty tool name in source {group}")
            previous = seen.get(name)
            if previous is not None:
                previous_group, previous_snapshot = previous
                row = {
                    "name": name,
                    "sources": [previous_group, group],
                }
                duplicates.append(row)
                if (
                    previous_snapshot.source_type != snapshot.source_type
                    or previous_snapshot.read_only != snapshot.read_only
                    or schema_digest(previous_snapshot.parameters)
                    != schema_digest(snapshot.parameters)
                ):
                    conflicts.append({
                        **row,
                        "source_types": [
                            previous_snapshot.source_type,
                            snapshot.source_type,
                        ],
                    })
                continue
            seen[name] = (group, snapshot)
            ordered.append(snapshot)
    if duplicates:
        raise InventoryError(
            "Duplicate canonical tool names: " + _canonical_json(duplicates)
        )
    return ordered, duplicates, conflicts


def _load_registries(
    snapshots: Sequence[ToolSnapshot],
    *,
    capabilities_path: str | Path,
    routes_path: str | Path,
    skills_dir: str | Path,
) -> tuple[
    CapabilityRegistry,
    WorkflowRegistry,
    RouteRegistry,
    list[dict[str, Any]],
]:
    tool_registry = ToolRegistry()
    for snapshot in snapshots:
        tool_registry.register(_SnapshotTool(snapshot))
    capability_sources = [Path(capabilities_path)]
    mcp_path = Path(capabilities_path).with_name("mcp_capabilities.json")
    if mcp_path.is_file():
        capability_sources.append(mcp_path)
    rows: list[Any] = []
    for source in capability_sources:
        raw = json.loads(source.read_text(encoding="utf-8"))
        part = raw.get("capabilities") if isinstance(raw, Mapping) else raw
        rows.extend(part or [])
    specs: dict[str, CapabilitySpec] = {}
    contract_conflicts: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        spec = CapabilitySpec.from_dict(row)
        specs[spec.id] = spec
        tool = tool_registry.get(spec.tool)
        if tool is None and not spec.deferred:
            contract_conflicts.append({
                "capability_id": spec.id,
                "tool": spec.tool,
                "kind": "missing_capability_tool",
            })
        elif (
            tool is not None
            and spec.read_only is not None
            and bool(spec.read_only) != bool(tool.read_only)
        ):
            contract_conflicts.append({
                "capability_id": spec.id,
                "tool": spec.tool,
                "kind": "read_only_mismatch",
                "declared": bool(spec.read_only),
                "actual": bool(tool.read_only),
            })
        for binding in spec.bindings:
            if tool_registry.get(binding.tool) is None and not spec.deferred:
                contract_conflicts.append({
                    "capability_id": spec.id,
                    "tool": binding.tool,
                    "kind": "missing_binding_tool",
                    "binding_kind": binding.kind,
                })
    capabilities = CapabilityRegistry(tool_registry, specs)
    workflows = WorkflowRegistry.load_dir(skills_dir, capabilities)
    routes = RouteRegistry.load(routes_path, workflows)
    return capabilities, workflows, routes, contract_conflicts


def _route_stage_index(
    routes: RouteRegistry,
    workflows: WorkflowRegistry,
) -> tuple[
    dict[str, list[dict[str, str]]],
    list[dict[str, str]],
]:
    by_capability: dict[str, list[dict[str, str]]] = defaultdict(list)
    all_entries: list[dict[str, str]] = []
    for route in routes.all():
        workflow = workflows.find_for_route(route.workflow, route.intent)
        if workflow is None:
            continue
        for stage in workflow.stages:
            row = {
                "route_id": route.id,
                "workflow_id": f"{workflow.skill}:{workflow.id}",
                "stage_id": stage.id,
            }
            all_entries.append(row)
            for capability_id in stage.capabilities:
                by_capability[capability_id].append(dict(row))
    for rows in by_capability.values():
        rows.sort(key=lambda row: (
            row["route_id"], row["workflow_id"], row["stage_id"],
        ))
    all_entries.sort(key=lambda row: (
        row["route_id"], row["workflow_id"], row["stage_id"],
    ))
    return dict(by_capability), all_entries


def _capability_mapping(
    capabilities: CapabilityRegistry,
) -> dict[str, list[dict[str, Any]]]:
    by_tool: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for spec in capabilities.all():
        if spec.id not in B0_CAPABILITY_IDS:
            continue
        b0_bindings = tuple(
            ToolBinding(
                kind=str(row["kind"]),
                tool=str(row["tool"]),
                priority=int(row.get("priority", 100)),
            )
            for row in B0_BINDING_SNAPSHOT.get(spec.id, ())
        )
        roles: list[str] = []
        if spec.tool:
            roles.append("primary")
        for binding in b0_bindings:
            if binding.tool == spec.tool:
                roles.append("binding")
            if binding.tool and binding.tool != spec.tool:
                by_tool[binding.tool].append({
                    "capability_id": spec.id,
                    "roles": ["binding"],
                    "approval": spec.approval,
                    "preconditions": list(spec.preconditions),
                    "outputs": list(spec.outputs),
                    "bindings": [
                        {
                            "kind": item.kind,
                            "tool": item.tool,
                            "server": item.server,
                            "priority": item.priority,
                        }
                        for item in b0_bindings
                    ],
                })
        if spec.tool:
            by_tool[spec.tool].append({
                "capability_id": spec.id,
                "roles": sorted(set(roles)) or ["primary"],
                "approval": spec.approval,
                "preconditions": list(spec.preconditions),
                "outputs": list(spec.outputs),
                    "bindings": [
                    {
                        "kind": item.kind,
                        "tool": item.tool,
                        "server": item.server,
                        "priority": item.priority,
                    }
                        for item in b0_bindings
                ],
            })
    for rows in by_tool.values():
        rows.sort(key=lambda row: str(row["capability_id"]))
    return dict(by_tool)


def _migration_batch(snapshot: ToolSnapshot) -> str:
    if snapshot.source_type == "mcp":
        return "mcp"
    if snapshot.source_type in ("system", "meta"):
        return "integration"
    return "read-only native" if snapshot.read_only else "write native"


def _contract_gaps(
    snapshot: ToolSnapshot,
    mappings: Sequence[Mapping[str, Any]],
    exposure: Sequence[Mapping[str, str]],
) -> list[str]:
    if not mappings:
        gaps = ["capability_mapping", "gateway_binding", "gateway_execution"]
        if snapshot.source_type in ("system", "meta"):
            gaps.append("system_side_effect_approval_contract")
        return sorted(gaps)
    capability_ids = {
        str(row.get("capability_id") or "") for row in mappings
    }
    gaps: list[str] = []
    if not capability_ids.issubset(PILOT_CAPABILITIES):
        gaps.extend(("gateway_execution", "artifact_contract"))
    if any(
        not row.get("bindings")
        for row in mappings
        if row.get("capability_id") in PILOT_CAPABILITIES
    ):
        gaps.append("explicit_tool_binding")
    if snapshot.source_type == "mcp":
        gaps.append("real_mcp_gateway_execution_sample")
    if any(row.get("route_id") != "audio_bgm_edit" for row in exposure):
        gaps.append("gateway_route_scope")
    return sorted(set(gaps))


def _unmapped_reason(
    snapshot: ToolSnapshot,
    mappings: Sequence[Mapping[str, Any]],
) -> str:
    if mappings:
        return ""
    if snapshot.source_type == "meta":
        return (
            "Planning/confirmation meta tool; it belongs to the planning round "
            "and has no domain Capability/Route/Workflow contract."
        )
    if snapshot.source_type == "system":
        return (
            "Runtime system/lifecycle tool; it is not represented by a domain "
            "Capability contract."
        )
    if snapshot.source_type == "mcp":
        return (
            "Live MCP tool is registered but has no Capability mapping in "
            "backend/config/capabilities.json."
        )
    return (
        "Native runtime tool is registered but has no Capability mapping in "
        "backend/config/capabilities.json."
    )


def _inventory_entry(
    snapshot: ToolSnapshot,
    *,
    mappings: Sequence[Mapping[str, Any]],
    stage_by_capability: Mapping[str, Sequence[dict[str, str]]],
    all_stage_entries: Sequence[Mapping[str, str]],
) -> dict[str, Any]:
    exposure: list[dict[str, str]] = []
    for mapping in mappings:
        capability_id = str(mapping.get("capability_id") or "")
        exposure.extend(stage_by_capability.get(capability_id, ()))
    exposure = sorted(
        {
            (row["route_id"], row["workflow_id"], row["stage_id"]): dict(row)
            for row in exposure
        }.values(),
        key=lambda row: (
            row["route_id"], row["workflow_id"], row["stage_id"],
        ),
    )
    if snapshot.name == "ask_user":
        exposure = [dict(row) for row in all_stage_entries]
        scope = "all_stage_meta"
    elif snapshot.surface == "planning_round":
        scope = "planning_round"
    elif exposure:
        scope = "capability_stage"
    else:
        scope = "global_runtime"

    pilot_covered = bool(mappings) and all(
        str(row.get("capability_id") or "") in PILOT_CAPABILITIES
        for row in mappings
    )
    return {
        "canonical_name": snapshot.name,
        "source_type": snapshot.source_type,
        "source_surface": snapshot.surface,
        "mcp_server": snapshot.mcp_server,
        "mcp_tool": snapshot.mcp_tool,
        "read_only": snapshot.read_only,
        "input_schema_digest": schema_digest(snapshot.parameters),
        "input_schema_ref": (
            f"{snapshot.surface}:{snapshot.name}:parameters"
        ),
        "capability_mapping": [dict(row) for row in mappings],
        "stage_exposure": exposure,
        "exposure_scope": scope,
        "migration": {
            "batch": _migration_batch(snapshot),
            "gateway_status": (
                "pilot_partial" if pilot_covered else "not_started"
            ),
            "fully_migrated": False,
            "contract_gaps": _contract_gaps(
                snapshot, mappings, exposure,
            ),
        },
        "unmapped_reason": _unmapped_reason(snapshot, mappings),
    }


def assemble_inventory(
    runtime_snapshots: Sequence[ToolSnapshot],
    mcp_snapshots: Sequence[ToolSnapshot],
    *,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    routes_path: str | Path = DEFAULT_ROUTES,
    skills_dir: str | Path = DEFAULT_SKILLS,
    tools_endpoint_names: Sequence[str] | None = None,
    tools_endpoint_source: str = "runtime_registry_projection",
    storyline_config: str | Path = DEFAULT_STORYLINE_CONFIG,
) -> dict[str, Any]:
    snapshots, duplicates, conflicts = _dedupe_snapshots({
        "runtime": runtime_snapshots,
        "live_mcp": mcp_snapshots,
    })
    (
        capabilities,
        workflows,
        routes,
        contract_conflicts,
    ) = _load_registries(
        snapshots,
        capabilities_path=capabilities_path,
        routes_path=routes_path,
        skills_dir=skills_dir,
    )
    mappings = _capability_mapping(capabilities)
    stage_by_capability, all_stage_entries = _route_stage_index(
        routes, workflows,
    )
    entries = [
        _inventory_entry(
            snapshot,
            mappings=mappings.get(snapshot.name, ()),
            stage_by_capability=stage_by_capability,
            all_stage_entries=all_stage_entries,
        )
        for snapshot in sorted(snapshots, key=lambda item: item.name)
    ]

    source_counts = Counter(item["source_type"] for item in entries)
    total = len(entries)
    mcp_count = source_counts.get("mcp", 0)
    non_mcp = total - mcp_count
    mapped_count = sum(bool(item["capability_mapping"]) for item in entries)
    unmapped_count = total - mapped_count

    main_runtime = sorted(
        item["canonical_name"] for item in entries
        if item["source_surface"] == "main_runtime"
    )
    planning = sorted(
        item["canonical_name"] for item in entries
        if item["source_surface"] == "planning_round"
    )
    storyline = sorted(
        item["canonical_name"] for item in entries
        if item["source_type"] == "mcp"
    )
    endpoint = sorted(set(tools_endpoint_names or main_runtime))
    canonical_names = {item["canonical_name"] for item in entries}
    endpoint_only = sorted(set(endpoint) - canonical_names)
    canonical_main_not_endpoint = sorted(set(main_runtime) - set(endpoint))
    missing_planning = sorted(set(planning) - set(endpoint))

    return {
        "schema_version": SCHEMA_VERSION,
        "inventory_version": "b0-2026-12-05",
        "scope": (
            "canonical runtime inventory only; no ToolGateway migration"
        ),
        "expected": {
            "total": EXPECTED_TOTAL,
            "non_mcp": EXPECTED_NON_MCP,
            "mcp": EXPECTED_MCP,
        },
        "actual": {
            "total": total,
            "non_mcp": non_mcp,
            "mcp": mcp_count,
            "source_types": {
                key: int(source_counts.get(key, 0))
                for key in sorted(SOURCE_TYPES)
            },
            "source_surfaces": {
                "main_runtime": len(main_runtime),
                "planning_round": len(planning),
            },
            "mapped": mapped_count,
            "unmapped": unmapped_count,
        },
        "difference": {
            "actual_minus_expected": {
                "total": total - EXPECTED_TOTAL,
                "non_mcp": non_mcp - EXPECTED_NON_MCP,
                "mcp": mcp_count - EXPECTED_MCP,
            },
            "unaccounted_expected_non_mcp": EXPECTED_NON_MCP - non_mcp,
            "explanation": [
                (
                    f"Runtime assembly yielded {len(main_runtime)} main-registry "
                    f"tools and {len(planning)} planning-only meta tools."
                ),
                (
                    f"Live Storyline MCP tools/list yielded {len(storyline)} tools."
                ),
                (
                    "The expected non-MCP total is 42; only "
                    f"{non_mcp} non-MCP tools have live registered evidence. "
                    "The missing expectation is not padded."
                ),
                (
                    "The main /tools projection contains "
                    f"{len(endpoint)} unique tools; planning-only tools are "
                    "not part of that registry projection."
                ),
            ],
        },
        "source_inventory": {
            "main_runtime": main_runtime,
            "planning_round": planning,
            "storyline_mcp": storyline,
            "tools_endpoint_unique": endpoint,
            "tools_endpoint_source": tools_endpoint_source,
            "storyline_config": str(storyline_config),
        },
        "endpoint_crosscheck": {
            "tools_endpoint_unique_count": len(endpoint),
            "endpoint_only": endpoint_only,
            "canonical_main_not_endpoint": canonical_main_not_endpoint,
            "planning_only_not_endpoint": missing_planning,
        },
        "source_limitations": [
            (
                "Storyline is enumerated through the live MCP tools/list "
                "response; B0 does not execute tools/call MCP samples."
            ),
            (
                "Dynamic user/system MCP servers are not guessed from code. "
                "A live /tools snapshot may be supplied for cross-checking; "
                "any endpoint-only name fails validation rather than being "
                "silently omitted. The current 8003 startup evidence records "
                "only Storyline MCP as connected."
            ),
        ],
        "integrity": {
            "duplicates": duplicates,
            "conflicts": conflicts + contract_conflicts,
            "aliases_counted_as_tools": False,
            "canonical_unique_count": len(canonical_names),
        },
        "tools": entries,
    }


def validate_inventory(document: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if document.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version mismatch")
    expected = document.get("expected")
    if not isinstance(expected, Mapping):
        errors.append("expected block missing")
    else:
        if expected.get("total") != EXPECTED_TOTAL:
            errors.append("expected.total is not 75")
        if expected.get("non_mcp") != EXPECTED_NON_MCP:
            errors.append("expected.non_mcp is not 42")
        if expected.get("mcp") != EXPECTED_MCP:
            errors.append("expected.mcp is not 33")

    tools = document.get("tools")
    if not isinstance(tools, list):
        return errors + ["tools must be a list"]
    names = [
        str(row.get("canonical_name") or "")
        for row in tools if isinstance(row, Mapping)
    ]
    if any(not name for name in names):
        errors.append("empty canonical_name")
    if len(names) != len(set(names)):
        errors.append("canonical_name is not unique")

    actual = document.get("actual")
    if isinstance(actual, Mapping) and actual.get("total") != len(tools):
        errors.append("actual.total does not equal len(tools)")
    if isinstance(actual, Mapping):
        source_types = Counter(
            str(row.get("source_type") or "") for row in tools
        )
        if actual.get("mcp") != sum(
            row.get("source_type") == "mcp" for row in tools
        ):
            errors.append("actual.mcp does not match entries")
        if actual.get("non_mcp") != len(tools) - int(actual.get("mcp") or 0):
            errors.append("actual.non_mcp does not match total minus MCP")
        if actual.get("source_types") != {
            key: int(source_types.get(key, 0))
            for key in sorted(SOURCE_TYPES)
        }:
            errors.append("actual.source_types does not match entries")
        if actual.get("mapped") != sum(
            bool(row.get("capability_mapping")) for row in tools
        ):
            errors.append("actual.mapped does not match entries")
        if actual.get("unmapped") != sum(
            not row.get("capability_mapping") for row in tools
        ):
            errors.append("actual.unmapped does not match entries")
    difference = document.get("difference")
    if isinstance(difference, Mapping) and isinstance(actual, Mapping):
        compare = difference.get("actual_minus_expected")
        if not isinstance(compare, Mapping):
            errors.append("difference.actual_minus_expected missing")
        else:
            expected_total = int((expected or {}).get("total") or 0)
            expected_non_mcp = int((expected or {}).get("non_mcp") or 0)
            expected_mcp = int((expected or {}).get("mcp") or 0)
            if compare.get("total") != len(tools) - expected_total:
                errors.append("difference.total is inconsistent")
            if compare.get("non_mcp") != (
                int(actual.get("non_mcp") or 0) - expected_non_mcp
            ):
                errors.append("difference.non_mcp is inconsistent")
            if compare.get("mcp") != (
                int(actual.get("mcp") or 0) - expected_mcp
            ):
                errors.append("difference.mcp is inconsistent")

    for row in tools:
        if not isinstance(row, Mapping):
            errors.append("tool entry is not an object")
            continue
        name = str(row.get("canonical_name") or "")
        source_type = str(row.get("source_type") or "")
        if source_type not in SOURCE_TYPES:
            errors.append(f"{name}: invalid source_type {source_type!r}")
        if not isinstance(row.get("read_only"), bool):
            errors.append(f"{name}: read_only must be boolean")
        digest = str(row.get("input_schema_digest") or "")
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            errors.append(f"{name}: invalid input_schema_digest")
        if source_type == "mcp" and (
            not row.get("mcp_server") or not row.get("mcp_tool")
        ):
            errors.append(f"{name}: MCP source missing server/tool")
        migration = row.get("migration")
        if not isinstance(migration, Mapping):
            errors.append(f"{name}: migration missing")
            continue
        batch = str(migration.get("batch") or "")
        if batch not in MIGRATION_BATCHES:
            errors.append(f"{name}: invalid migration batch {batch!r}")
        if migration.get("fully_migrated") is not False:
            errors.append(f"{name}: B0 cannot claim fully_migrated")
        if (
            not row.get("capability_mapping")
            and not str(row.get("unmapped_reason") or "").strip()
        ):
            errors.append(f"{name}: unmapped tool has no reason")
        if source_type == "mcp" and batch != "mcp":
            errors.append(f"{name}: MCP source must use MCP batch")
        if (
            source_type == "native"
            and batch not in ("read-only native", "write native")
        ):
            errors.append(f"{name}: native source has wrong batch")
        if source_type in ("system", "meta") and batch != "integration":
            errors.append(f"{name}: system/meta source must use integration")

    source_inventory = document.get("source_inventory")
    if not isinstance(source_inventory, Mapping):
        errors.append("source_inventory missing")
    else:
        declared: set[str] = set()
        for key in ("main_runtime", "planning_round", "storyline_mcp"):
            values = source_inventory.get(key)
            if not isinstance(values, list):
                errors.append(f"source_inventory.{key} must be a list")
                continue
            if len(values) != len(set(values)):
                errors.append(f"source_inventory.{key} has duplicates")
            declared.update(str(value) for value in values)
        if declared != set(names):
            errors.append("source_inventory union does not match canonical tools")
        endpoint = source_inventory.get("tools_endpoint_unique")
        if not isinstance(endpoint, list):
            errors.append("source_inventory.tools_endpoint_unique must be a list")
        elif set(map(str, endpoint)) - set(names):
            errors.append("/tools endpoint contains names absent from inventory")

    return errors


def _load_tools_snapshot(path: str | Path) -> list[str]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    rows: list[Any] = []
    if isinstance(payload, Mapping) and isinstance(payload.get("groups"), Mapping):
        for group in payload["groups"].values():
            if isinstance(group, list):
                rows.extend(group)
    elif isinstance(payload, list):
        rows = payload
    elif isinstance(payload, Mapping) and isinstance(payload.get("tools"), list):
        rows = payload["tools"]
    names: list[str] = []
    for row in rows:
        name = (
            row.get("name") if isinstance(row, Mapping)
            else (row if isinstance(row, str) else None)
        )
        if name and str(name) not in names:
            names.append(str(name))
    if not names:
        raise InventoryError(f"No tool names found in snapshot: {path}")
    return names


async def generate_inventory(
    *,
    skills_dir: str | Path = DEFAULT_SKILLS,
    storyline_config: str | Path = DEFAULT_STORYLINE_CONFIG,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    routes_path: str | Path = DEFAULT_ROUTES,
    tools_snapshot: str | Path | None = None,
) -> dict[str, Any]:
    runtime = collect_runtime_snapshots(skills_dir=skills_dir)
    live_mcp = await collect_storyline_snapshots(storyline_config)
    endpoint = _load_tools_snapshot(tools_snapshot) if tools_snapshot else None
    document = assemble_inventory(
        runtime,
        live_mcp,
        capabilities_path=capabilities_path,
        routes_path=routes_path,
        skills_dir=skills_dir,
        tools_endpoint_names=endpoint,
        tools_endpoint_source=(
            f"snapshot:{Path(tools_snapshot)}"
            if tools_snapshot else "runtime_registry_projection"
        ),
        storyline_config=storyline_config,
    )
    errors = validate_inventory(document)
    if errors:
        raise InventoryError("; ".join(errors))
    return document


def _write_inventory(path: str | Path, document: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _summary(document: Mapping[str, Any]) -> dict[str, Any]:
    actual = document.get("actual") or {}
    return {
        "actual": actual,
        "difference": document.get("difference"),
        "tools": len(document.get("tools") or []),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("generate", "check"):
        command = sub.add_parser(name)
        command.add_argument("--output", default=str(DEFAULT_OUTPUT))
        command.add_argument("--skills-dir", default=str(DEFAULT_SKILLS))
        command.add_argument(
            "--storyline-config", default=str(DEFAULT_STORYLINE_CONFIG),
        )
        command.add_argument(
            "--capabilities", default=str(DEFAULT_CAPABILITIES),
        )
        command.add_argument("--routes", default=str(DEFAULT_ROUTES))
        command.add_argument("--tools-snapshot", default="")
    return parser


async def _run_cli(args: argparse.Namespace) -> int:
    document = await generate_inventory(
        skills_dir=args.skills_dir,
        storyline_config=args.storyline_config,
        capabilities_path=args.capabilities,
        routes_path=args.routes,
        tools_snapshot=args.tools_snapshot or None,
    )
    output = Path(args.output)
    if args.command == "generate":
        _write_inventory(output, document)
    else:
        if not output.is_file():
            raise InventoryError(f"Inventory file missing: {output}")
        expected = json.loads(output.read_text(encoding="utf-8"))
        if _canonical_json(expected) != _canonical_json(document):
            raise InventoryError(
                f"Inventory drift detected: {output}"
            )
    print(json.dumps(_summary(document), ensure_ascii=False, indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
