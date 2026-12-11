"""B3 Storyline MCP capability generation, live probe and coverage validation."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

from .registries.capability_registry import CapabilityRegistry
from .registries.contracts import CapabilitySpec
from .registries.gateway import (
    GatewayResult, GatewayTool, SystemToolGateway, canonical_digest,
    gateway_approval_key,
    install_global_readonly_gateway, use_gateway_approvals,
    use_gateway_call_id, use_gateway_run_state,
)
from .identity import use_identity
from .run_state import RunState
from .tool import ToolError, ToolRegistry, is_tool_error
from .tool_gateway_coverage import (
    CoverageError, DEFAULT_CAPABILITIES, DEFAULT_INVENTORY,
    _issue_from_error,
    capability_ids_for_tools,
)
from .tool_inventory import schema_digest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MCP_CAPABILITIES = BACKEND_ROOT / "config" / "mcp_capabilities.json"
DEFAULT_MCP_COVERAGE = BACKEND_ROOT / "config" / "tool_gateway_mcp_coverage.json"
MCP_SERVER_NAME = "storyline"
EXISTING_TOOL_CAPABILITIES = {
    "plan_short_film": "video.storyboard",
    "render_short_film": "film.render",
}
CONTROL_PLANE_TOOLS = frozenset({
    "read_node_history", "render_status", "dag_contract",
    "preview_voice", "preview_caption", "check_shot_code",
    "check_film", "preview_shot",
})
PREVIEW_TOOLS = frozenset({"preview_voice", "preview_caption"})
SYSTEM_ENDPOINT_TOOLS = PREVIEW_TOOLS | frozenset({
    "render_video", "render_status", "patch_video",
})
# Kept as a compatibility name for older imports. D057 removes the bypass:
# both preview endpoints now use a dedicated system Gateway.
DIRECT_ENDPOINT_BYPASS: frozenset[str] = frozenset()
SAFE_PROBES: dict[str, dict[str, Any]] = {
    "dag_contract": {},
    "check_film": {
        "shots": [
            {"id": "s01", "code": "<div/>", "text": "B3 check"},
        ],
    },
    "check_shot_code": {
        "code": "export default function Shot() { return <div/> }",
    },
    "patch_video": {},
    "render_status": {},
    "search_media": {"query": ""},
}

BUSINESS_PREDICATES: dict[str, str] = {
    "asr": "output.asr_segments is a non-empty list",
    "check_film": "verdict == green and shots > 0",
    "check_shot_code": "verdict == green",
    "correct_transcript": "output.corrected > 0 and output.asr_segments is non-empty",
    "dag_contract": "nodes is a non-empty object",
    "filter_clips": "output.clips is non-empty",
    "generate_ai_transition": "output.ai_transitions is non-empty",
    "generate_script": "output.group_scripts is non-empty and every raw_text is non-empty",
    "generate_voiceover": "output.voiceover is non-empty and every path is non-empty",
    "group_clips": "output.groups is non-empty",
    "load_media": "output.media and output.clips are non-empty",
    "patch_video": "render.status == done and output/url/object key is non-empty",
    "plan_short_film": "output.shots is non-empty and output.total_sec > 0",
    "plan_timeline": "output.timeline.events is non-empty and duration > 0",
    "plan_timeline_ai_transition": "output.timeline_ai.events is non-empty and duration > 0",
    "plan_timeline_pro": "output.timeline_pro.events is non-empty and duration > 0",
    "preview_caption": "output.stills is non-empty",
    "preview_shot": "output.ok == true and output.review is non-empty",
    "preview_voice": "output.ref or output.url is non-empty",
    "read_node_history": "output.payload is non-empty",
    "render_short_film": "status is successful and object key or playable URL is non-empty",
    "render_status": "render.status == done and object key or playable URL is non-empty",
    "render_video": "render.status == done and object key or playable URL is non-empty",
    "render_web": "object key or playable URL is non-empty",
    "script_template_rec": "output.templates is non-empty",
    "search_media": "output.found is non-empty",
    "select_BGM": "output.bgm is non-empty",
    "speech_rough_cut": "output.rough_clips is non-empty",
    "split_shots": "output.clips is non-empty",
    "text_rec": "output.text_effects is non-empty",
    "transition_rec": "output.transitions is non-empty",
    "understand_clips": "output.clip_captions is non-empty",
    "write_short_shots": "output.film_id is non-empty and output.shots > 0",
}

UNSAMPLED_BLOCKED_REASONS: dict[str, str] = {
    "generate_ai_transition": (
        "requires real adjacent rendered media and the xfade renderer; "
        "no production-render execution sample is claimed"
    ),
    "patch_video": (
        "requires a valid base film artifact and the production patch renderer; "
        "a failed patch must never count as business success"
    ),
    "render_short_film": (
        "requires a real short-film project plus the production frame/audio "
        "render pipeline; no fixture-only render is claimed"
    ),
    "render_video": (
        "requires a real timeline plus the production video renderer; dry-run "
        "or queued output is not business success"
    ),
    "render_web": (
        "requires the production Remotion web renderer and a real rendered "
        "object; transport success alone is not claimed"
    ),
    "write_short_shots": (
        "requires the multi-stage shot writer, rendered still review and a real "
        "editable film project; no fake project is claimed"
    ),
}


def _issue(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **details}


def _parse_inventory(path: str | Path = DEFAULT_INVENTORY) -> list[dict[str, Any]]:
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise CoverageError(
            "MCP inventory could not be parsed",
            issues=[_issue("mcp_inventory_parse_error", str(exc))],
        ) from exc
    rows = raw.get("tools") if isinstance(raw, Mapping) else None
    if not isinstance(rows, list):
        raise CoverageError(
            "MCP inventory must contain a tools list",
            issues=[_issue("mcp_inventory_shape_error", "tools must be a list")],
        )
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def selected_mcp_names(
    inventory_path: str | Path = DEFAULT_INVENTORY,
) -> list[str]:
    rows = _parse_inventory(inventory_path)
    names: list[str] = []
    seen: dict[str, int] = {}
    issues: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if row.get("source_type") != "mcp":
            continue
        name = str(row.get("canonical_name") or "").strip()
        if not name:
            issues.append(_issue(
                "mcp_selected_missing_name",
                "MCP inventory row has no canonical_name", index=index))
            continue
        if name in seen:
            issues.append(_issue(
                "duplicate_mcp_tool", f"duplicate MCP tool: {name}",
                first_index=seen[name], duplicate_index=index))
            continue
        seen[name] = index
        names.append(name)
    if issues:
        raise CoverageError(
            "MCP selection is invalid",
            issues=issues,
        )
    return sorted(names)


def _load_capability_rows(
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    mcp_capabilities_path: str | Path | None = DEFAULT_MCP_CAPABILITIES,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    paths = [Path(capabilities_path)]
    if mcp_capabilities_path is not None:
        paths.append(Path(mcp_capabilities_path))
    for path in paths:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise CoverageError(
                f"Capability JSON could not be parsed: {path}",
                issues=[_issue("capability_parse_error", str(exc), path=str(path))],
            ) from exc
        part = raw.get("capabilities") if isinstance(raw, Mapping) else raw
        if not isinstance(part, list):
            raise CoverageError(
                f"Capability file has no capabilities list: {path}",
                issues=[_issue(
                    "capability_shape_error", "capabilities must be a list",
                    path=str(path))],
            )
        rows.extend(dict(row) for row in part if isinstance(row, Mapping))
    return rows


def _surface_for(tool_name: str) -> str:
    return "system" if tool_name in CONTROL_PLANE_TOOLS else "stage"


def _execution_class(tool_name: str) -> str:
    return "safe_probe" if tool_name in SAFE_PROBES else "controlled"


MCP_TOOL_COPY: dict[str, tuple[str, str]] = {
    "asr": ("Transcribe media audio into timestamped ASR segments.",
            "Use when the selected workflow needs transcript text or spoken segments."),
    "check_film": ("Check a complete shot plan and report errors, warnings and undetermined facts.",
                   "Use as a system self-check before a film plan is accepted or rendered."),
    "check_shot_code": ("Validate one generated TSX shot before it is committed.",
                        "Use as a system preflight for import, purity and declared-field checks."),
    "correct_transcript": ("Correct ASR text while preserving segment ids and timestamps.",
                           "Use after ASR when transcript typos or names must be repaired."),
    "dag_contract": ("Return the Storyline node DAG, dependencies and merge semantics.",
                     "Use only for system discovery, diagnostics or contract validation."),
    "filter_clips": ("Filter analyzed clips against the user's content requirements.",
                     "Use when the workflow must select relevant clips before grouping."),
    "generate_ai_transition": ("Generate transition clips between adjacent groups.",
                               "Use before an AI-transition timeline render."),
    "generate_script": ("Generate narration and grouped script content from selected clips.",
                        "Use when a selected or supplied script is needed before voice or timeline."),
    "generate_voiceover": ("Generate narration audio for grouped script segments.",
                           "Use when the timeline needs synthesized voiceover audio."),
    "group_clips": ("Group selected clips into an ordered narrative structure.",
                    "Use when clips must be sequenced before script or timeline planning."),
    "load_media": ("Resolve material ids into media metadata and workspace references.",
                   "Use at the start of any material-based editing workflow."),
    "patch_video": ("Apply precise pointer-based edits to an existing rendered timeline.",
                    "Use for localized subtitle, clip, overlay or voice changes without a full rerender."),
    "plan_timeline": ("Plan a standard timeline from clips, script, voice and BGM.",
                      "Use for the base timeline path."),
    "plan_timeline_ai_transition": ("Plan a timeline that includes generated AI transitions.",
                                    "Use when AI transition clips are part of the approved edit."),
    "plan_timeline_pro": ("Plan a timeline with recommended transitions and caption styling.",
                          "Use when advanced timeline styling is requested."),
    "preview_caption": ("Render a caption-style preview image.",
                        "Use from the system preview endpoint, not as a general writing tool."),
    "preview_shot": ("Render representative still frames and describe their visible content.",
                     "Use as a system self-check before committing a generated shot."),
    "preview_voice": ("Synthesize a short voice sample for a selected voice profile.",
                      "Use from the system voice-preview endpoint."),
    "read_node_history": ("Read a previously materialized node artifact from the Storyline store.",
                          "Use only when a downstream workflow needs an existing upstream artifact."),
    "render_status": ("Read render job status, progress and final output references.",
                      "Use to poll long-running render jobs."),
    "render_video": ("Render an approved timeline into a playable video.",
                     "Use at the final material-video output stage."),
    "render_web": ("Render HTML, CSS, JavaScript or a URL into a video.",
                   "Use for standalone web or dashboard animation output."),
    "script_template_rec": ("Recommend narration structure templates from analyzed clips.",
                            "Use before script generation when a narrative template is needed."),
    "search_media": ("Search the material library by content, kind and user ownership.",
                     "Use when the user has not supplied all required material ids."),
    "select_BGM": ("Select background music matching the request and available material library.",
                   "Use before timeline planning when background music is required."),
    "speech_rough_cut": ("Build rough spoken-content clips from ASR segments.",
                         "Use after ASR when speech-driven rough cuts are required."),
    "split_shots": ("Split loaded media into scene or shot clips.",
                    "Use before clip understanding, filtering or grouping."),
    "text_rec": ("Recommend caption or text-effect styles for grouped clips.",
                 "Use before professional timeline planning when text styling decisions are needed."),
    "transition_rec": ("Recommend transition styles for grouped clips.",
                       "Use before professional timeline planning when transition decisions are needed."),
    "understand_clips": ("Analyze clips and produce visual/content captions.",
                         "Use after shot splitting and before filtering or grouping."),
    "write_short_shots": ("Write shot code, validate rendered stills and persist a short-film project.",
                          "Use only inside the atomic short-film system workflow."),
}


def build_mcp_capability_rows(
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
) -> list[dict[str, Any]]:
    """Generate B3 rows while leaving the two pre-existing mappings in place."""
    existing_rows = _load_capability_rows(
        capabilities_path=capabilities_path,
        mcp_capabilities_path=None,
    )
    existing_tools = {
        str(row.get("tool") or ""): str(row.get("id") or "")
        for row in existing_rows
        if str(row.get("id") or "").strip()
    }
    rows = _parse_inventory(inventory_path)
    generated: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: str(item.get("canonical_name") or "")):
        if row.get("source_type") != "mcp":
            continue
        tool_name = str(row.get("canonical_name") or "").strip()
        if not tool_name or tool_name in EXISTING_TOOL_CAPABILITIES:
            continue
        if tool_name in existing_tools:
            raise CoverageError(
                f"MCP tool already has Capability {existing_tools[tool_name]}: "
                f"{tool_name}",
                issues=[_issue(
                    "duplicate_mcp_capability_mapping",
                    "MCP tool is already mapped", tool=tool_name)],
            )
        surface = _surface_for(tool_name)
        description, use_when = MCP_TOOL_COPY.get(
            tool_name,
            (f"Storyline MCP tool: {tool_name}",
             "Use only when the selected workflow exposes this tool."),
        )
        generated.append({
            "id": f"storyline.{tool_name}",
            "tool": tool_name,
            "description": description,
            "use_when": [use_when],
            "avoid_when": [
                "The MCP server is disconnected or the tool is outside the "
                "selected Stage/tool surface.",
            ],
            "read_only": False,
            "deferred": True,
            "optional": True,
            "approval": "required",
            "surface": surface,
            "policy": {
                "scope": "mcp",
                "route_bound": surface == "stage",
                "side_effect": "write",
                "mcp_server": MCP_SERVER_NAME,
                "contract_read_only": False,
                "execution_class": _execution_class(tool_name),
                "direct_endpoint_bypass": False,
                "endpoint_gateway": (
                    "preview_system" if tool_name in PREVIEW_TOOLS else ""
                ),
            },
            "bindings": [{
                "kind": "mcp",
                "server": MCP_SERVER_NAME,
                "tool": tool_name,
                "priority": 100,
            }],
            "outputs": ["result"],
        })
    return generated


def write_mcp_capability_file(
    path: str | Path = DEFAULT_MCP_CAPABILITIES,
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
) -> dict[str, Any]:
    rows = build_mcp_capability_rows(inventory_path, capabilities_path)
    document = {
        "schema_version": 1,
        "source": "canonical Storyline MCP tools/list inventory",
        "capabilities": rows,
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return document


def _specs_by_tool(
    selected: Sequence[str],
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    mcp_capabilities_path: str | Path = DEFAULT_MCP_CAPABILITIES,
) -> tuple[dict[str, CapabilitySpec], list[dict[str, Any]]]:
    wanted = set(selected)
    by_tool: dict[str, list[CapabilitySpec]] = {}
    issues: list[dict[str, Any]] = []
    for index, row in enumerate(_load_capability_rows(
            capabilities_path, mcp_capabilities_path)):
        try:
            spec = CapabilitySpec.from_dict(row)
        except Exception as exc:  # noqa: BLE001
            issues.append(_issue(
                "mcp_capability_invalid", str(exc), index=index))
            continue
        names = {spec.tool}
        names.update(binding.tool for binding in spec.bindings)
        for name in names & wanted:
            by_tool.setdefault(name, []).append(spec)
    result: dict[str, CapabilitySpec] = {}
    for name in selected:
        specs = by_tool.get(name, [])
        if len(specs) != 1:
            issues.append(_issue(
                "mcp_capability_mapping_not_exact",
                f"{name} must map to exactly one Capability",
                tool=name, count=len(specs),
                capability_ids=sorted(spec.id for spec in specs),
            ))
            continue
        result[name] = specs[0]
    return result, issues


def install_b3_mcp_gateway(
    registry: ToolRegistry,
    capabilities: CapabilityRegistry,
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    system_audit_path: str | Path | None = None,
) -> dict[str, Any]:
    selected = selected_mcp_names(inventory_path)
    mapped = capability_ids_for_tools(capabilities, selected)
    wrapped_ids: list[str] = []
    for name in selected:
        for capability_id in mapped.get(name, ()):
            if capability_id not in wrapped_ids:
                wrapped_ids.append(capability_id)
    gateway, installed = install_global_readonly_gateway(
        registry, capabilities, wrapped_ids)
    preview_ids = [
        capability_id
        for name in sorted(SYSTEM_ENDPOINT_TOOLS)
        for capability_id in mapped.get(name, ())
    ]
    system_gateway = SystemToolGateway(
        master=registry,
        capabilities=capabilities,
        capability_ids=preview_ids,
        audit_path=system_audit_path,
        call_id_prefix="system",
    )
    approvals = set(registry.approvals())
    approvals.update(selected)
    registry.set_approval(approvals)
    return {
        "selected": tuple(selected),
        "capability_ids": tuple(wrapped_ids),
        "mapped": mapped,
        "installed": installed,
        "bypassed": (),
        "preview_gateway": system_gateway,
        "system_gateway": system_gateway,
        "gateway": gateway,
    }


def build_static_mcp_coverage(
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    mcp_capabilities_path: str | Path = DEFAULT_MCP_CAPABILITIES,
) -> dict[str, Any]:
    selected = selected_mcp_names(inventory_path)
    specs, issues = _specs_by_tool(
        selected, capabilities_path, mcp_capabilities_path)
    if issues:
        raise CoverageError(
            "MCP Capability mapping is invalid",
            issues=issues,
        )
    inventory = {
        str(row.get("canonical_name") or ""): dict(row)
        for row in _parse_inventory(inventory_path)
        if row.get("source_type") == "mcp"
    }
    entries: list[dict[str, Any]] = []
    for name in selected:
        spec = specs[name]
        binding = next(
            (item for item in spec.bindings if item.tool == name), None)
        inventory_row = inventory[name]
        entries.append({
            "canonical_name": name,
            "source_type": "mcp",
            "mcp_server": str(inventory_row.get("mcp_server") or ""),
            "mcp_tool": str(inventory_row.get("mcp_tool") or ""),
            "read_only": inventory_row.get("read_only"),
            "contract_read_only": inventory_row.get("read_only"),
            "input_schema_digest": inventory_row.get("input_schema_digest"),
            "capability_id": spec.id,
            "binding_kind": binding.kind if binding else None,
            "binding_server": binding.server if binding else "",
            "binding_tool": binding.tool if binding else "",
            "binding_priority": binding.priority if binding else None,
            "approval": spec.approval,
            "preconditions": list(spec.preconditions),
            "outputs": list(spec.outputs),
            "surface": spec.surface,
            "policy": dict(spec.policy),
            "deferred": bool(spec.deferred),
            "optional": bool(spec.optional),
            "gateway_installed": True,
            "endpoint_gateway": (
                "preview_system" if name in PREVIEW_TOOLS else ""
            ),
            "physical_requires_approval": False,
            "binding_resolved": False,
            "business_predicate": BUSINESS_PREDICATES[name],
            "transport_verified": False,
            "business_success": False,
            "execution_verified": False,
            "approval_denied": False,
            "approval_denied_physical_calls": 0,
            "replay_verified": False,
            "replay_physical_calls": 0,
            "structured_error_verified": False,
            "sample_status": (
                "pending_live_probe"
                if name in SAFE_PROBES else "binding_only"
            ),
            "physical_calls": 0,
            "blocked_reason": "",
            "not_fully_reason": "",
        })
    return {
        "schema_version": 1,
        "report_version": "b3-d059-2026-12-05",
        "generated_from_live": False,
        "inventory_path": str(Path(inventory_path)),
        "selected": selected,
        "selected_count": len(selected),
        "mapped_count": sum(bool(row["capability_id"]) for row in entries),
        "gateway_installed_count": sum(
            bool(row["gateway_installed"]) for row in entries),
        "direct_endpoint_bypass": [],
        "preview_system_gateway": sorted(PREVIEW_TOOLS),
        "system_endpoint_tools": sorted(SYSTEM_ENDPOINT_TOOLS),
        "system_gateway_policy": {
            "audit": "durable JSONL when audit_path is configured",
            "idempotency": "process-local system-only exception",
            "model_reachable": False,
        },
        "fully_migrated": [],
        "fully_migrated_count": 0,
        "entries": entries,
        "live_probe": None,
        "samples": [],
        "plan_short_film_decision": {
            "inventory_read_only": inventory["plan_short_film"]["read_only"],
            "capability_read_only": specs["plan_short_film"].read_only,
            "resolved": (
                inventory["plan_short_film"]["read_only"] is False
                and specs["plan_short_film"].read_only is False
            ),
        },
        "integrity": {
            "expected_total": 75,
            "canonical_total": 68,
            "mcp_selected": len(selected),
            "mcp_fully_migrated": 0,
            "fake_binding_used_for_completion": False,
        },
    }


def validate_mcp_coverage(
    report: Mapping[str, Any],
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    mcp_capabilities_path: str | Path = DEFAULT_MCP_CAPABILITIES,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(report, Mapping):
        return ["mcp_coverage_report_not_object"]
    if report.get("generated_from_live") is not True:
        errors.append("mcp_report_not_generated_from_live")
    expected = build_static_mcp_coverage(
        inventory_path=inventory_path,
        capabilities_path=capabilities_path,
        mcp_capabilities_path=mcp_capabilities_path,
    )
    selected = expected["selected"]
    selected_set = set(selected)
    if report.get("selected") != selected:
        errors.append("mcp_selected_exact_set_mismatch")
    if report.get("selected_count") != len(selected):
        errors.append("mcp_selected_count_mismatch")

    entries = report.get("entries")
    if not isinstance(entries, list):
        return [*errors, "mcp_entries_not_list"]
    expected_by_name = {
        row["canonical_name"]: row for row in expected["entries"]
    }
    names: list[str] = []
    evidence: dict[str, Mapping[str, Any]] = {}
    for index, row in enumerate(entries):
        if not isinstance(row, Mapping):
            errors.append(f"mcp_entry_not_object:{index}")
            continue
        name = str(row.get("canonical_name") or "").strip()
        if not name:
            errors.append(f"mcp_entry_missing_name:{index}")
            continue
        names.append(name)
        base = expected_by_name.get(name)
        if base is None:
            errors.append(f"mcp_entry_extra_or_wrong_name:{name}")
            continue
        for field in (
            "source_type", "mcp_server", "mcp_tool", "read_only",
            "contract_read_only", "input_schema_digest", "capability_id",
            "binding_kind", "binding_server", "binding_tool",
            "binding_priority", "approval", "preconditions", "outputs",
            "surface", "policy", "deferred", "optional",
            "business_predicate", "endpoint_gateway",
        ):
            if row.get(field) != base.get(field):
                errors.append(f"mcp_entry_field_mismatch:{name}:{field}")
        if row.get("physical_requires_approval") is not True:
            errors.append(f"mcp_physical_requires_approval_false:{name}")
        if row.get("gateway_installed") is not True:
            errors.append(f"mcp_gateway_installed_mismatch:{name}")
        if not isinstance(row.get("binding_resolved"), bool):
            errors.append(f"mcp_binding_resolved_not_bool:{name}")
        if row.get("binding_resolved") is not True:
            errors.append(f"mcp_binding_not_resolved:{name}")
        for field in (
            "transport_verified", "business_success", "approval_denied",
            "replay_verified",
        ):
            if not isinstance(row.get(field), bool):
                errors.append(f"mcp_{field}_not_bool:{name}")
        if not isinstance(row.get("execution_verified"), bool):
            errors.append(f"mcp_execution_verified_not_bool:{name}")
        if row.get("execution_verified") is True and not (
            row.get("transport_verified") is True
            and row.get("business_success") is True
            and row.get("sample_status") == "business_success"
            and row.get("physical_calls") == 1
            and row.get("approval_denied") is True
            and row.get("approval_denied_physical_calls") == 0
            and row.get("replay_verified") is True
            and row.get("replay_physical_calls") == 0
        ):
            errors.append(f"mcp_execution_evidence_incomplete:{name}")
        if row.get("runtime_schema_digest") != row.get("input_schema_digest"):
            errors.append(f"mcp_runtime_schema_digest_mismatch:{name}")
        if row.get("sample_status") in {
            "business_failure", "error", "undetermined", "transport_failure",
        } and not str(
            row.get("business_failure_reason")
            or row.get("blocked_reason")
            or row.get("not_fully_reason")
            or ""
        ).strip():
            errors.append(f"mcp_failed_sample_reason_missing:{name}")
        if row.get("sample_status") == "business_success" and (
            row.get("business_success") is not True
            or row.get("transport_verified") is not True
        ):
            errors.append(f"mcp_business_success_claim_incomplete:{name}")
        evidence[name] = row

    if len(names) != len(set(names)):
        errors.append("mcp_duplicate_entry_name")
    if set(names) != selected_set:
        errors.append("mcp_entry_exact_set_mismatch")
    if len(names) != len(selected):
        errors.append("mcp_entry_count_mismatch")

    fully = report.get("fully_migrated")
    if not isinstance(fully, list):
        errors.append("mcp_fully_migrated_not_list")
        fully = []
    fully_set = set(map(str, fully))
    if len(fully_set) != len(fully):
        errors.append("mcp_fully_migrated_duplicate")
    if not fully_set <= selected_set:
        errors.append("mcp_fully_migrated_unknown_name")
    derived_fully: set[str] = set()
    for name, row in evidence.items():
        if (row.get("gateway_installed") is True
                and row.get("binding_resolved") is True
                and row.get("transport_verified") is True
                and row.get("business_success") is True
                and row.get("execution_verified") is True
                and row.get("sample_status") == "business_success"
                and row.get("physical_calls") == 1):
            if not (
                row.get("approval_denied") is True
                and row.get("approval_denied_physical_calls") == 0
                and row.get("replay_verified") is True
                and row.get("replay_physical_calls") == 0
            ):
                errors.append(f"mcp_write_approval_replay_incomplete:{name}")
            else:
                derived_fully.add(name)
        elif not str(
            row.get("blocked_reason")
            or row.get("not_fully_reason")
            or row.get("business_failure_reason")
            or ""
        ).strip():
            errors.append(f"mcp_not_fully_reason_missing:{name}")
    if fully_set != derived_fully:
        errors.append("mcp_fully_migrated_not_source_derived")
    for name in fully_set:
        row = evidence.get(name) or {}
        if (row.get("gateway_installed") is not True
                or row.get("binding_resolved") is not True
                or row.get("transport_verified") is not True
                or row.get("business_success") is not True
                or row.get("execution_verified") is not True
                or row.get("sample_status") != "business_success"
                or row.get("physical_calls") != 1
                or row.get("approval_denied") is not True
                or row.get("approval_denied_physical_calls") != 0
                or row.get("replay_verified") is not True
                or row.get("replay_physical_calls") != 0):
            errors.append(f"mcp_fully_migrated_without_evidence:{name}")
    if report.get("fully_migrated_count") != len(fully_set):
        errors.append("mcp_fully_migrated_count_mismatch")
    if report.get("mapped_count") != len(selected):
        errors.append("mcp_mapped_count_mismatch")
    if report.get("gateway_installed_count") != len(selected):
        errors.append("mcp_gateway_installed_count_mismatch")
    if (report.get("direct_endpoint_bypass") or []) != []:
        errors.append("mcp_direct_endpoint_bypass_mismatch")
    if sorted(set(report.get("preview_system_gateway") or [])) != sorted(
            PREVIEW_TOOLS):
        errors.append("mcp_preview_system_gateway_mismatch")
    if sorted(set(report.get("system_endpoint_tools") or [])) != sorted(
            SYSTEM_ENDPOINT_TOOLS):
        errors.append("mcp_system_endpoint_tools_mismatch")
    system_policy = report.get("system_gateway_policy")
    if not isinstance(system_policy, Mapping) or (
        system_policy.get("idempotency")
        != "process-local system-only exception"
        or system_policy.get("model_reachable") is not False
    ):
        errors.append("mcp_system_gateway_policy_invalid")
    live = report.get("live_probe")
    if not isinstance(live, Mapping) or (
            live.get("tools_list_count") != len(selected)
            or live.get("registered_count") != len(selected)
            or live.get("binding_resolved_count") != len(selected)):
        errors.append("mcp_live_probe_incomplete")
    samples = report.get("samples")
    if not isinstance(samples, list):
        errors.append("mcp_samples_not_list")
        samples = []
    approval_sample = next((
        row for row in samples
        if isinstance(row, Mapping)
        and row.get("tool") == "check_film"
        and row.get("status") == "approval_required"
    ), None)
    if not isinstance(approval_sample, Mapping) or (
            approval_sample.get("structured") is not True
            or approval_sample.get("physical_calls") != 0):
        errors.append("mcp_approval_sample_invalid")
    error_sample = next((
        row for row in samples
        if isinstance(row, Mapping)
        and row.get("tool") == "read_node_history"
        and row.get("status") == "structured_error"
    ), None)
    if not isinstance(error_sample, Mapping) or (
            error_sample.get("structured") is not True):
        errors.append("mcp_error_normalization_sample_invalid")
    business_samples = {
        str(row.get("tool") or ""): row
        for row in samples
        if isinstance(row, Mapping)
        and row.get("status") == "business_success"
    }
    for name in fully_set:
        sample = business_samples.get(name)
        row = evidence.get(name) or {}
        receipt = sample.get("receipt") if isinstance(sample, Mapping) else None
        if not isinstance(sample, Mapping):
            errors.append(f"mcp_business_sample_missing:{name}")
            continue
        if not (
            sample.get("physical_calls") == 1
            and sample.get("approval_denied") is True
            and sample.get("approval_denied_physical_calls") == 0
            and sample.get("replay_verified") is True
            and sample.get("replay_physical_calls") == 0
            and sample.get("business_success") is True
            and sample.get("transport_verified") is True
            and sample.get("arguments_digest")
            and sample.get("result_digest")
            and sample.get("artifact_digest")
            and isinstance(receipt, Mapping)
            and receipt.get("capability_id") == row.get("capability_id")
            and receipt.get("physical_tool") == name
            and receipt.get("binding_kind") == "mcp"
            and receipt.get("result_digest") == sample.get("result_digest")
            and receipt.get("artifact_digest") == sample.get("artifact_digest")
        ):
            errors.append(f"mcp_business_sample_incomplete:{name}")

    decision = report.get("plan_short_film_decision")
    if not isinstance(decision, Mapping) or (
            decision.get("inventory_read_only") is not False
            or decision.get("capability_read_only") is not False
            or decision.get("resolved") is not True):
        errors.append("mcp_plan_short_film_decision_invalid")

    integrity = report.get("integrity")
    if not isinstance(integrity, Mapping) or (
            integrity.get("expected_total") != 75
            or integrity.get("canonical_total") != 68
            or integrity.get("mcp_selected") != len(selected)
            or integrity.get("mcp_fully_migrated") != len(fully_set)
            or integrity.get("fake_binding_used_for_completion") is not False):
        errors.append("mcp_integrity_mismatch")
    return errors


def _nonempty(value: Any) -> bool:
    return value not in (None, "", [], {})


def _sample_result_summary(
    name: str,
    result: Any,
    *,
    physical_calls: int = 0,
) -> dict[str, Any]:
    payload = str(result)
    parsed = None
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        pass
    receipt = getattr(result, "receipt", None)
    receipt_json = (
        receipt.to_json()
        if receipt is not None and hasattr(receipt, "to_json")
        else None
    )
    business_ok, business_reason = business_success(name, parsed)
    transport_ok = (
        type(result) is GatewayResult
        and parsed is not None
        and physical_calls == 1
    )
    return {
        "tool": name,
        "status": (
            "business_success"
            if transport_ok and business_ok
            else "business_failure"
            if transport_ok else "transport_failure"
        ),
        "result_type": type(result).__name__,
        "json_parse_ok": parsed is not None,
        "transport_verified": transport_ok,
        "business_success": business_ok,
        "business_reason": business_reason,
        "business_predicate": BUSINESS_PREDICATES.get(name, ""),
        "physical_calls": physical_calls,
        "result_preview": payload[:240],
        "capability_id": getattr(receipt, "capability_id", ""),
        "call_id": getattr(receipt, "call_id", ""),
        "result_digest": getattr(receipt, "result_digest", ""),
        "artifact_digest": getattr(receipt, "artifact_digest", ""),
        "receipt": receipt_json,
    }


def _nested_output(payload: Mapping[str, Any] | None) -> Any:
    if not isinstance(payload, Mapping):
        return None
    return payload.get("output")


def business_success(
    tool_name: str, payload: Any,
) -> tuple[bool, str]:
    """Evaluate a tool-specific business success predicate."""
    if not isinstance(payload, Mapping):
        return False, "payload_not_object"
    if payload.get("error"):
        return False, "payload_error"
    output = payload.get("output")
    nested = output if isinstance(output, Mapping) else {}
    if str(payload.get("status") or "").lower() in {
            "failed", "error", "undetermined", "none"}:
        return False, "status_not_success"
    if str(nested.get("status") or "").lower() in {
            "failed", "error", "undetermined", "none"}:
        return False, "output_status_not_success"
    render = payload.get("render")
    if isinstance(render, Mapping) and str(
            render.get("status") or "").lower() in {
                "failed", "error", "undetermined", "none", "queued"}:
        return False, "render_not_success"
    else:
        render = nested.get("render") if isinstance(
            nested.get("render"), Mapping) else render

    verdict = str(payload.get("verdict") or "").lower()
    if tool_name in {"check_film", "check_shot_code"}:
        if tool_name == "check_film":
            try:
                shots = int(payload.get("shots") or 0)
            except (TypeError, ValueError):
                shots = 0
            if shots <= 0:
                return False, "check_film_no_shots"
        return (
            (True, "verdict_green")
            if verdict == "green"
            else (False, f"verdict_{verdict or 'missing'}")
        )
    if tool_name == "dag_contract":
        nodes = payload.get("nodes")
        return (
            (True, "nodes_nonempty")
            if isinstance(nodes, Mapping) and nodes
            else (False, "nodes_empty")
        )
    if tool_name == "render_status":
        status = str((render or {}).get("status") or "").lower()
        return (
            (True, "render_done")
            if status == "done"
            else (False, f"render_{status or 'missing'}")
        )
    if tool_name == "patch_video":
        status = str((render or {}).get("status") or "").lower()
        output = _nested_output(payload)
        return (
            (True, "patch_done")
            if status == "done" and output not in (None, {}, [], "")
            else (False, "patch_not_done_or_empty")
        )
    if tool_name == "search_media":
        found = nested.get("found") if isinstance(nested, Mapping) else None
        return (
            (True, "search_found")
            if isinstance(found, list) and found
            else (False, "search_empty")
        )
    if tool_name == "read_node_history":
        history = nested.get("payload")
        if history is None:
            history = payload.get("payload")
        return (
            (True, "history_found")
            if _nonempty(history)
            else (False, "history_empty")
        )
    if tool_name == "preview_voice":
        ok = bool(
            nested.get("ref")
            or nested.get("url")
            or payload.get("ref")
            or payload.get("url")
        )
        return (
            (True, "voice_ref_present")
            if ok
            else (False, "voice_ref_missing")
        )
    if tool_name == "preview_caption":
        stills = nested.get("stills", payload.get("stills"))
        return (
            (True, "caption_stills_present")
            if isinstance(stills, list) and stills
            else (False, "caption_stills_empty")
        )
    if tool_name == "preview_shot":
        result = nested or payload
        return (
            (True, "preview_shot_reviewed")
            if result.get("ok") is True and _nonempty(result.get("review"))
            else (False, "preview_shot_undetermined")
        )
    if tool_name == "asr":
        return (
            (True, "asr_segments_present")
            if isinstance(nested.get("asr_segments"), list)
            and nested.get("asr_segments")
            else (False, "asr_segments_empty")
        )
    if tool_name == "correct_transcript":
        return (
            (True, "transcript_corrected")
            if int(nested.get("corrected") or 0) > 0
            and isinstance(nested.get("asr_segments"), list)
            and nested.get("asr_segments")
            else (False, "transcript_not_corrected")
        )
    if tool_name == "filter_clips":
        return (
            (True, "filtered_clips_present")
            if isinstance(nested.get("clips"), list) and nested.get("clips")
            else (False, "filtered_clips_empty")
        )
    if tool_name == "generate_ai_transition":
        return (
            (True, "ai_transitions_present")
            if isinstance(nested.get("ai_transitions"), list)
            and nested.get("ai_transitions")
            else (False, "ai_transitions_empty")
        )
    if tool_name == "generate_script":
        scripts = nested.get("group_scripts")
        ok = (
            isinstance(scripts, list)
            and bool(scripts)
            and all(
                isinstance(row, Mapping)
                and _nonempty(row.get("raw_text"))
                for row in scripts
            )
        )
        return (
            (True, "group_scripts_present")
            if ok
            else (False, "group_scripts_empty")
        )
    if tool_name == "generate_voiceover":
        rows = nested.get("voiceover")
        ok = (
            isinstance(rows, list)
            and bool(rows)
            and all(
                isinstance(row, Mapping) and _nonempty(row.get("path"))
                for row in rows
            )
        )
        return (
            (True, "voiceover_present")
            if ok
            else (False, "voiceover_empty")
        )
    if tool_name == "group_clips":
        return (
            (True, "groups_present")
            if isinstance(nested.get("groups"), list) and nested.get("groups")
            else (False, "groups_empty")
        )
    if tool_name == "load_media":
        ok = (
            isinstance(nested.get("media"), list)
            and nested.get("media")
            and isinstance(nested.get("clips"), list)
            and nested.get("clips")
        )
        return (
            (True, "media_and_clips_present")
            if ok
            else (False, "media_or_clips_empty")
        )
    if tool_name in {"patch_video", "render_status", "render_video"}:
        status = str((render or {}).get("status") or "").lower() if isinstance(
            render, Mapping) else ""
        found = (
            nested.get("object_key")
            or nested.get("video_object_key")
            or nested.get("video")
            or nested.get("url")
            or nested.get("mp4_url")
            or payload.get("video")
            or payload.get("object_key")
            or (render or {}).get("object_key")
            if isinstance(render, Mapping) else nested.get("object_key")
        )
        return (
            (True, f"{tool_name}_done")
            if status == "done" and _nonempty(found)
            else (False, f"{tool_name}_{status or 'missing'}_or_empty")
        )
    if tool_name == "render_short_film":
        status = str(nested.get("status") or "").lower()
        found = (
            nested.get("object_key")
            or nested.get("video_object_key")
            or nested.get("url")
            or nested.get("mp4_url")
        )
        return (
            (True, "short_film_rendered")
            if status not in {"failed", "error", "undetermined"}
            and _nonempty(found)
            else (False, "short_film_output_missing")
        )
    if tool_name == "render_web":
        found = (
            nested.get("object_key")
            or nested.get("video_object_key")
            or nested.get("url")
            or nested.get("video")
            or payload.get("video")
            or payload.get("object_key")
            or payload.get("url")
        )
        return (
            (True, "web_render_present")
            if _nonempty(found)
            else (False, "web_render_missing")
        )
    if tool_name == "plan_short_film":
        shots = nested.get("shots")
        if not shots and isinstance(nested.get("plan"), Mapping):
            shots = nested["plan"].get("shots")
        try:
            total = float(nested.get("total_sec") or 0)
        except (TypeError, ValueError):
            total = 0.0
        return (
            (True, "short_film_plan_present")
            if isinstance(shots, list) and shots and total > 0
            else (False, "short_film_plan_empty")
        )
    if tool_name in {
        "plan_timeline", "plan_timeline_ai_transition", "plan_timeline_pro",
    }:
        key = {
            "plan_timeline": "timeline",
            "plan_timeline_ai_transition": "timeline_ai",
            "plan_timeline_pro": "timeline_pro",
        }[tool_name]
        timeline = nested.get(key)
        try:
            duration = float(
                timeline.get("duration") or 0
                if isinstance(timeline, Mapping) else 0)
        except (TypeError, ValueError):
            duration = 0.0
        ok = (
            isinstance(timeline, Mapping)
            and isinstance(timeline.get("events"), list)
            and timeline.get("events")
            and duration > 0
        )
        return (
            (True, f"{key}_present")
            if ok
            else (False, f"{key}_empty")
        )
    if tool_name == "script_template_rec":
        return (
            (True, "templates_present")
            if isinstance(nested.get("templates"), list) and nested.get("templates")
            else (False, "templates_empty")
        )
    if tool_name == "select_BGM":
        return (
            (True, "bgm_selected")
            if _nonempty(nested.get("bgm"))
            else (False, "bgm_empty")
        )
    if tool_name == "speech_rough_cut":
        return (
            (True, "rough_clips_present")
            if isinstance(nested.get("rough_clips"), list)
            and nested.get("rough_clips")
            else (False, "rough_clips_empty")
        )
    if tool_name == "split_shots":
        return (
            (True, "shots_present")
            if isinstance(nested.get("clips"), list) and nested.get("clips")
            else (False, "shots_empty")
        )
    if tool_name == "text_rec":
        return (
            (True, "text_effects_present")
            if isinstance(nested.get("text_effects"), list)
            and nested.get("text_effects")
            else (False, "text_effects_empty")
        )
    if tool_name == "transition_rec":
        return (
            (True, "transitions_present")
            if isinstance(nested.get("transitions"), list)
            and nested.get("transitions")
            else (False, "transitions_empty")
        )
    if tool_name == "understand_clips":
        return (
            (True, "clip_captions_present")
            if isinstance(nested.get("clip_captions"), list)
            and nested.get("clip_captions")
            else (False, "clip_captions_empty")
        )
    if tool_name == "write_short_shots":
        try:
            shots = int(nested.get("shots") or 0)
        except (TypeError, ValueError):
            shots = 0
        return (
            (True, "short_film_written")
            if _nonempty(nested.get("film_id")) and shots > 0
            else (False, "short_film_write_empty")
        )
    return False, "predicate_missing"


async def probe_mcp_server(
    server_url: str,
    *,
    timeout: float = 60.0,
    sample_arguments: Mapping[str, Mapping[str, Any]] | None = None,
    sample_artifacts: Mapping[str, str] | None = None,
    sample_user_id: str = "b3",
    sample_conversation_id: str = "fixture",
    sample_artifact_id: str = "b3fixture",
    inventory_path: str | Path = DEFAULT_INVENTORY,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES,
    mcp_capabilities_path: str | Path = DEFAULT_MCP_CAPABILITIES,
) -> dict[str, Any]:
    from .tools.mcp import (
        MCPError, MCPServerConfig, connect_server, register_mcp_tools,
    )

    report = build_static_mcp_coverage(
        inventory_path=inventory_path,
        capabilities_path=capabilities_path,
        mcp_capabilities_path=mcp_capabilities_path,
    )
    selected = report["selected"]
    config = MCPServerConfig(
        name=MCP_SERVER_NAME,
        type="streamableHttp",
        url=server_url,
        enabled_tools=selected,
        tool_timeout=timeout,
    )
    client = await connect_server(config)
    try:
        calls: Counter[str] = Counter()
        original_call = client.call_tool

        async def _counted(
            name: str, arguments: dict[str, Any], call_timeout: float,
        ) -> Any:
            calls[name] += 1
            return await original_call(name, arguments, call_timeout)

        client.call_tool = _counted  # type: ignore[method-assign]
        definitions = await client.list_tools(timeout=timeout)
        live_names = sorted(
            str(item.get("name") or "") for item in definitions
            if isinstance(item, Mapping) and item.get("name")
        )
        if live_names != selected:
            raise CoverageError(
                "Live Storyline tools/list does not match canonical inventory",
                issues=[_issue(
                    "mcp_live_exact_set_mismatch",
                    "live tools/list and canonical inventory differ",
                    missing=sorted(set(selected) - set(live_names)),
                    extra=sorted(set(live_names) - set(selected)),
                )],
            )

        registry = ToolRegistry()
        registered = await register_mcp_tools(
            registry, client, config, name_prefix=False, timeout=timeout)
        if sorted(registered) != selected:
            raise CoverageError(
                "Registered Storyline MCP tools do not match selection",
                issues=[_issue(
                    "mcp_registration_exact_set_mismatch",
                    "registration differs",
                    registered=sorted(registered),
                )],
            )

        required_specs, issues = _specs_by_tool(
            selected, capabilities_path, mcp_capabilities_path)
        if issues:
            raise CoverageError(
                "MCP Capability mapping is invalid", issues=issues)
        capabilities = CapabilityRegistry(
            registry,
            {spec.id: spec for spec in required_specs.values()},
        )
        install = install_b3_mcp_gateway(
            registry, capabilities, inventory_path=inventory_path)
        gateway = install["gateway"]
        preview_gateway = install["preview_gateway"]

        entries_by_name = {
            row["canonical_name"]: row for row in report["entries"]
        }
        for name in selected:
            entry = entries_by_name[name]
            spec = capabilities.require(entry["capability_id"])
            resolved = gateway.resolve_binding(
                spec, None, preferred_tool=name)
            row = next(
                (row for row in definitions
                 if isinstance(row, Mapping) and row.get("name") == name),
                None,
            )
            physical = resolved[1] if resolved else None
            binding = resolved[0] if resolved else None
            schema_ok = (
                row is not None and physical is not None
                and schema_digest(dict(row.get("inputSchema") or {}))
                == entry["input_schema_digest"]
            )
            resolved_ok = bool(
                binding is not None
                and binding.kind == "mcp"
                and binding.server == MCP_SERVER_NAME
                and binding.tool == name
                and physical is not None
                and getattr(physical, "raw_name", "") == entry["mcp_tool"]
                and schema_ok
            )
            entry["binding_resolved"] = resolved_ok
            entry["physical_requires_approval"] = bool(
                registry.needs_approval(name))
            entry["runtime_schema_digest"] = (
                schema_digest(dict(row.get("inputSchema") or {}))
                if row is not None else None
            )

        state = RunState()

        async def flush() -> None:
            return None

        async def approved_call(
            name: str,
            params: dict[str, Any],
            call_id: str,
            artifact_id: str,
        ) -> Any:
            if name in PREVIEW_TOOLS:
                return await preview_gateway.execute(
                    name,
                    params,
                    user_id=sample_user_id,
                    conversation_id=sample_conversation_id,
                )
            tool = registry.get(name)
            if tool is None:
                raise RuntimeError(f"MCP Gateway tool not registered: {name}")
            _prepared, casted, prepare_error = registry.prepare_call(name, params)
            if prepare_error:
                raise RuntimeError(prepare_error)
            approval = gateway_approval_key(name, casted)
            with use_identity(
                sample_user_id,
                sample_conversation_id,
                artifact_id=artifact_id,
            ):
                with use_gateway_run_state(state, flush):
                    with use_gateway_call_id(call_id):
                        with use_gateway_approvals([approval]):
                            return await tool.execute(**params)

        samples: list[dict[str, Any]] = []
        denied_tool = registry.get("check_film")
        if denied_tool is None:
            raise RuntimeError("check_film is not registered")
        denied = await denied_tool.execute(**SAFE_PROBES["check_film"])
        samples.append({
            "tool": "check_film",
            "status": "approval_required",
            "structured": (
                is_tool_error(denied)
                and "APPROVAL_REQUIRED" in str(denied)
                and calls["check_film"] == 0
            ),
            "physical_calls": calls["check_film"],
        })

        probe_arguments = dict(sample_arguments or SAFE_PROBES)
        probe_artifacts = dict(sample_artifacts or {})
        for name, params in probe_arguments.items():
            if name not in selected:
                raise CoverageError(
                    "MCP sample names must belong to the canonical selection",
                    issues=[_issue(
                        "mcp_sample_unknown_tool",
                        "sample tool is not in the canonical selection",
                        tool=name,
                    )],
                )
            artifact_id = str(
                probe_artifacts.get(name, sample_artifact_id) or ""
            )
            before_denial = calls[name]
            denied_result = await registry.get(name).execute(**params)
            denied_physical = calls[name] - before_denial
            approval_denied = bool(
                is_tool_error(denied_result)
                and "APPROVAL_REQUIRED" in str(denied_result)
                and denied_physical == 0
            )
            before = calls[name]
            try:
                result = await approved_call(
                    name, params, f"b3-probe-{name}", artifact_id)
                physical_calls = calls[name] - before
                before_replay = calls[name]
                replay = await approved_call(
                    name,
                    params,
                    f"b3-probe-{name}-replay",
                    artifact_id,
                )
                replay_physical = calls[name] - before_replay
                replay_verified = bool(
                    type(replay) is GatewayResult
                    and replay_physical == 0
                    and getattr(replay, "receipt", None)
                    == getattr(result, "receipt", None)
                )
                sample = _sample_result_summary(
                    name, result, physical_calls=physical_calls)
                sample.update({
                    "server": MCP_SERVER_NAME,
                    "server_tool": entries_by_name[name]["mcp_tool"],
                    "arguments_digest": canonical_digest(dict(params)),
                    "approval_denied": approval_denied,
                    "approval_denied_physical_calls": denied_physical,
                    "replay_verified": replay_verified,
                    "replay_physical_calls": replay_physical,
                })
                samples.append(sample)
                entry = entries_by_name[name]
                entry["transport_verified"] = sample["transport_verified"]
                entry["business_success"] = sample["business_success"]
                entry["physical_calls"] = physical_calls
                entry["approval_denied"] = approval_denied
                entry["approval_denied_physical_calls"] = denied_physical
                entry["replay_verified"] = replay_verified
                entry["replay_physical_calls"] = replay_physical
                entry["execution_verified"] = bool(
                    sample["transport_verified"]
                    and sample["business_success"]
                    and physical_calls == 1
                    and approval_denied
                    and replay_verified
                )
                entry["sample_status"] = sample["status"]
                if not entry["business_success"]:
                    entry["business_failure_reason"] = sample["business_reason"]
                    entry["not_fully_reason"] = sample["business_reason"]
            except (MCPError, ToolError, RuntimeError) as exc:
                physical_calls = calls[name] - before
                sample = {
                    "tool": name,
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "structured": (
                        "MCP_CALL_FAILED" in str(exc)
                        or "GATEWAY_OUTCOME_UNKNOWN" in str(exc)
                    ),
                    "transport_verified": False,
                    "business_success": False,
                    "business_predicate": BUSINESS_PREDICATES.get(name, ""),
                    "physical_calls": physical_calls,
                    "approval_denied": approval_denied,
                    "approval_denied_physical_calls": denied_physical,
                    "replay_verified": False,
                    "replay_physical_calls": 0,
                    "result_preview": str(exc)[:240],
                    "server": MCP_SERVER_NAME,
                    "server_tool": entries_by_name[name]["mcp_tool"],
                    "arguments_digest": canonical_digest(dict(params)),
                }
                samples.append(sample)
                entry = entries_by_name[name]
                entry["transport_verified"] = False
                entry["business_success"] = False
                entry["execution_verified"] = False
                entry["physical_calls"] = physical_calls
                entry["approval_denied"] = approval_denied
                entry["approval_denied_physical_calls"] = denied_physical
                entry["replay_verified"] = False
                entry["replay_physical_calls"] = 0
                entry["sample_status"] = "error"
                entry["business_failure_reason"] = str(exc)[:240]
                entry["not_fully_reason"] = str(exc)[:240]

        error_params = {"key": "b3_missing_node_history"}
        error_result = await approved_call(
            "read_node_history",
            error_params,
            "b3-probe-read-error",
            sample_artifact_id,
        )
        structured_error = (
            is_tool_error(error_result)
            and "MCP_CALL_FAILED" in str(error_result)
            and "Traceback" not in str(error_result)
            and "http://" not in str(error_result)
            and "https://" not in str(error_result)
        )
        entries_by_name["read_node_history"][
            "structured_error_verified"] = structured_error
        samples.append({
            "tool": "read_node_history",
            "status": "structured_error" if structured_error else "error_leak",
            "structured": structured_error,
            "result_preview": str(error_result)[:240],
        })
    finally:
        await client.close()

    fully: list[str] = []
    for name in selected:
        entry = entries_by_name[name]
        if not entry["binding_resolved"]:
            entry["not_fully_reason"] = "live MCP binding resolution failed"
        elif not entry["execution_verified"]:
            reason = entry.get(
                "business_failure_reason")
            if not reason:
                reason = UNSAMPLED_BLOCKED_REASONS.get(
                    name,
                    "no qualified real business-success sample was executed "
                    "by the current isolated fixture",
                )
                entry["blocked_reason"] = reason
            entry["not_fully_reason"] = reason
        else:
            fully.append(name)
    report["generated_from_live"] = True
    report["live_probe"] = {
        "server_url": server_url,
        "tools_list_count": len(definitions),
        "registered_count": len(registered),
        "binding_resolved_count": sum(
            bool(row["binding_resolved"]) for row in report["entries"]),
        "execution_verified_count": sum(
            bool(row["execution_verified"]) for row in report["entries"]),
        "business_success_count": sum(
            bool(row["business_success"]) for row in report["entries"]),
        "sample_order": list(probe_arguments),
        "physical_calls_by_tool": dict(sorted(calls.items())),
    }
    report["samples"] = samples
    report["fully_migrated"] = sorted(fully)
    report["fully_migrated_count"] = len(fully)
    report["integrity"]["mcp_fully_migrated"] = len(fully)
    report["integrity"]["fake_binding_used_for_completion"] = False
    errors = validate_mcp_coverage(
        report,
        inventory_path=inventory_path,
        capabilities_path=capabilities_path,
        mcp_capabilities_path=mcp_capabilities_path,
    )
    if errors:
        raise CoverageError(
            "Generated MCP coverage is invalid",
            issues=[_issue_from_error(item) for item in errors],
        )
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

    cap = sub.add_parser("generate-capabilities")
    cap.add_argument("--inventory", default=str(DEFAULT_INVENTORY))
    cap.add_argument("--capabilities", default=str(DEFAULT_CAPABILITIES))
    cap.add_argument("--output", default=str(DEFAULT_MCP_CAPABILITIES))

    probe = sub.add_parser("probe")
    probe.add_argument("--server-url", required=True)
    probe.add_argument("--timeout", type=float, default=60.0)
    probe.add_argument("--inventory", default=str(DEFAULT_INVENTORY))
    probe.add_argument("--capabilities", default=str(DEFAULT_CAPABILITIES))
    probe.add_argument("--mcp-capabilities", default=str(DEFAULT_MCP_CAPABILITIES))
    probe.add_argument("--output", default=str(DEFAULT_MCP_COVERAGE))

    check = sub.add_parser("check")
    check.add_argument("--inventory", default=str(DEFAULT_INVENTORY))
    check.add_argument("--capabilities", default=str(DEFAULT_CAPABILITIES))
    check.add_argument("--mcp-capabilities", default=str(DEFAULT_MCP_CAPABILITIES))
    check.add_argument("--output", default=str(DEFAULT_MCP_COVERAGE))

    args = parser.parse_args(argv)
    try:
        if args.command == "generate-capabilities":
            document = write_mcp_capability_file(
                args.output,
                inventory_path=args.inventory,
                capabilities_path=args.capabilities,
            )
            print(json.dumps({
                "generated": len(document["capabilities"]),
                "output": str(Path(args.output)),
            }, ensure_ascii=False, indent=2))
            return 0

        if args.command == "probe":
            report = asyncio.run(probe_mcp_server(
                args.server_url,
                timeout=args.timeout,
                inventory_path=args.inventory,
                capabilities_path=args.capabilities,
                mcp_capabilities_path=args.mcp_capabilities,
            ))
            write_report(args.output, report)
            print(json.dumps({
                "selected": report["selected_count"],
                "binding_resolved": report["live_probe"][
                    "binding_resolved_count"],
                "fully_migrated": report["fully_migrated_count"],
                "samples": len(report["samples"]),
            }, ensure_ascii=False, indent=2))
            return 0

        path = Path(args.output)
        if not path.is_file():
            raise CoverageError(
                "MCP coverage report is missing",
                issues=[_issue(
                    "mcp_coverage_report_missing", str(path))],
            )
        report = json.loads(path.read_text(encoding="utf-8"))
        errors = validate_mcp_coverage(
            report,
            inventory_path=args.inventory,
            capabilities_path=args.capabilities,
            mcp_capabilities_path=args.mcp_capabilities,
        )
        if errors:
            raise CoverageError(
                "MCP coverage validation failed",
                issues=[_issue_from_error(item) for item in errors],
            )
        print(json.dumps({
            "selected": report["selected_count"],
            "binding_resolved": report["live_probe"][
                "binding_resolved_count"],
            "fully_migrated": report["fully_migrated_count"],
        }, ensure_ascii=False, indent=2))
        return 0
    except json.JSONDecodeError as exc:
        print(json.dumps({
            "ok": False,
            "error": "mcp_coverage_report_parse_error",
            "issues": [{
                "code": "mcp_coverage_report_parse_error",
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
