# -*- coding: utf-8 -*-
"""Ordered multi-Skill routing and the real three-Skill golden path."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.agent import Agent  # noqa: E402
from agent_framework.intent_router import (  # noqa: E402
    IntentDecision, LLMIntentClassifier, looks_like_multi_skill_request,
)
from agent_framework.llm import ScriptedLLM  # noqa: E402
from agent_framework.messages import ToolCall  # noqa: E402
from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, MULTI_SKILL_ROUTE_ID, MultiSkillRuntime, RouteRegistry,
    SkillRouteStep, StageRuntime, WorkflowRegistry,
)
from agent_framework.registries.contracts import CapabilitySpec  # noqa: E402
from agent_framework.registries.gateway import (  # noqa: E402
    canonical_digest, gateway_approval_key, use_gateway_approvals,
    use_gateway_call_id,
)
from agent_framework.run_state import RunState  # noqa: E402
from agent_framework.session import Session  # noqa: E402
from agent_framework.skill import section_text  # noqa: E402
from agent_framework.tool import Tool, ToolRegistry  # noqa: E402
from agent_framework.tool_gateway_mcp_coverage import BUSINESS_PREDICATES  # noqa: E402
import agent_framework.registries.multi_skill_runtime as multi_runtime_module  # noqa: E402


_checks = 0
_fails = 0
TEST_VERSION = "D101"
EXPECTED_CHECKS = 157


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def _instruction_handoff_raw(instruction: str) -> str:
    match = re.search(
        r"<handoff_artifacts[^>]*>\s*(.*?)\s*</handoff_artifacts>",
        instruction,
        re.S,
    )
    if match is None:
        raise AssertionError("instruction has no handoff_artifacts payload")
    return match.group(1)


def _instruction_handoff_payload(instruction: str) -> list[dict]:
    payload = json.loads(_instruction_handoff_raw(instruction))
    if not isinstance(payload, list):
        raise AssertionError("handoff_artifacts payload must be a JSON array")
    return payload


class FakeCapabilityTool(Tool):
    calls: dict[str, int] = {}

    def __init__(self, name: str, *, read_only: bool) -> None:
        self._name = name
        self._read_only = read_only

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"fixture {self._name}"

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        }

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **_kwargs) -> str:
        count = int(type(self).calls.get(self._name, 0)) + 1
        type(self).calls[self._name] = count
        payloads = {
            "load_media": {
                "media": [{"material_id": "m1"}],
                "clips": [{"clip": "c1"}],
            },
            "asr": {"asr_segments": [{"id": "asr-1", "text": "hi"}]},
            "correct_transcript": {
                "corrected": 1,
                "asr_segments": [{"id": "asr-1", "text": "hi"}],
            },
            "speech_rough_cut": {"rough_clips": [{"clip": "c1"}]},
            "read_node_history": {"payload": {"call": count}},
            "understand_clips": {
                "clip_captions": [{"clip": "c1", "caption": "person"}],
            },
            "group_clips": {
                "groups": [{"group_id": "g1", "clips": ["c1"]}],
            },
            "generate_script": {
                "group_scripts": [{"group_id": "g1", "raw_text": "hello"}],
            },
            "plan_timeline": {
                "timeline": {
                    "events": [{"clip": "c1"}],
                    "duration": 1.0,
                },
            },
            "render_video": {
                "render": {"status": "done"},
                "video": "renders/out.mp4",
                "object_key": "renders/out.mp4",
            },
            "render_status": {
                "render": {"status": "done"},
                "video": "renders/out.mp4",
                "object_key": "renders/out.mp4",
            },
        }
        payload = payloads.get(self._name, {"ok": True, "call": count})
        envelope = {
            "artifact_id": f"fixture-{self._name}",
            "node": self._name,
            "output": payload,
        }
        if isinstance(payload, dict) and "render" in payload:
            envelope["render"] = payload["render"]
        return json.dumps(envelope)


class FixedSessions:
    def __init__(self, session: Session) -> None:
        self.session = session

    async def get_or_create(self, _user_id: str, _conversation_id: str) -> Session:
        return self.session


class CaptureRunner:
    checkpoint = None

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry
        self.seen: list[str] = []
        self.stage_runtime: MultiSkillRuntime | None = None

    async def run(self, _session, _message, **kwargs):
        self.seen = list(kwargs["registry"].tool_names)
        self.stage_runtime = kwargs.get("stage_runtime")
        return "captured"


class SequenceClassifier:
    def __init__(self, steps: list[SkillRouteStep]) -> None:
        self.steps = tuple(steps)
        self.catalog: list[dict] = []

    async def classify(
        self,
        _message,
        *,
        history=(),
        fallback,
        catalog=(),
    ):
        self.catalog = list(catalog)
        return IntentDecision(
            "multi_skill", "multi_skill", False,
            "test ordered decomposition", 0.95, self.steps,
        )


def _config_rows(root: Path) -> list[dict]:
    rows: list[dict] = []
    for name in ("capabilities.json", "mcp_capabilities.json"):
        raw = json.loads((root / "config" / name).read_text(encoding="utf-8"))
        part = raw.get("capabilities") if isinstance(raw, dict) else raw
        rows.extend(dict(row) for row in (part or []) if isinstance(row, dict))
    return rows


def _tool_registry(rows: list[dict]) -> ToolRegistry:
    tools = ToolRegistry()
    primary = {
        str(row.get("tool") or ""): bool(row.get("read_only"))
        for row in rows
        if str(row.get("tool") or "")
    }
    all_names: set[str] = set(primary)
    for row in rows:
        for binding in (row.get("bindings") or []):
            name = str(binding.get("tool") or "")
            if name:
                all_names.add(name)
    for name in sorted(all_names):
        tools.register(FakeCapabilityTool(
            name, read_only=bool(primary.get(name, False))))
    return tools


def _build_runtime(
    root: Path, steps: list[SkillRouteStep],
) -> tuple[MultiSkillRuntime, ToolRegistry, CapabilityRegistry, WorkflowRegistry]:
    rows = _config_rows(root)
    tools = _tool_registry(rows)
    caps = CapabilityRegistry.load(
        tools, root / "config" / "capabilities.json")
    workflows = WorkflowRegistry.load_dir(
        root / "examples" / "skills", caps)
    sections_by_skill: dict[str, dict[str, str]] = {}
    for step in steps:
        workflow = workflows.get(step.skill, step.workflow)
        skill_file = root / "examples" / "skills"
        source_name = {
            "highlight_extraction_skill": "highlight_extraction",
            "subtitle_imitation_skill": "subtitle_imitation",
            "default_editing_workflow_skill": "default_editing_workflow",
        }[step.skill]
        body = (skill_file / source_name / "SKILL.md").read_text(
            encoding="utf-8")
        sections: dict[str, str] = {}
        for stage in workflow.stages:
            text = section_text(body, stage.section)
            if text is None:
                raise AssertionError(
                    f"missing section {stage.section} in {source_name}")
            sections[stage.section] = text
        sections_by_skill[step.skill] = sections
    runtime = MultiSkillRuntime(
        steps=steps,
        workflows=workflows,
        capabilities=caps,
        sections_by_skill=sections_by_skill,
        snapshot_hash="test-snapshot",
    )
    return runtime, tools, caps, workflows


async def _persist_noop() -> None:
    return None


async def _execute_stage(
    runtime: MultiSkillRuntime,
    tools: ToolRegistry,
    name: str,
    suffix: str,
    *,
    expect_advance: bool = True,
    params: dict | None = None,
):
    params = dict(params or {})
    registry = runtime.tool_registry(tools, user_id="u")
    check(name in registry.tool_names,
          f"{runtime.current_skill} exposes {name}: {registry.tool_names}")
    registered = registry.get(name)
    capability_id = str(getattr(registered, "capability_id", "") or "")
    approval = gateway_approval_key(
        name, params, scope=runtime.gateway_scope,
        capability_id=capability_id)
    call_id = f"call-{suffix}"
    with use_gateway_approvals([approval]):
        with use_gateway_call_id(call_id):
            result = await registry.execute(name, params)
    observation = runtime.observe(
        [ToolCall(call_id, name, params)], {call_id: result})
    check(
        observation.advanced is expect_advance,
        f"{name} advance={observation.advanced}, expected={expect_advance}",
    )
    return result


def _catalog() -> list[dict]:
    return [
        {
            "skill": "highlight_extraction_skill",
            "workflow": "highlight_extraction",
            "workflow_version": 1,
            "description": "extract highlights",
            "inputs": [],
            "outputs": ["highlight_result"],
        },
        {
            "skill": "subtitle_imitation_skill",
            "workflow": "subtitle_imitation",
            "workflow_version": 1,
            "description": "imitate style",
            "inputs": ["highlight_result"],
            "outputs": ["script_result"],
        },
        {
            "skill": "default_editing_workflow_skill",
            "workflow": "default_editing",
            "workflow_version": 1,
            "description": "edit and render",
            "inputs": ["script_result"],
            "outputs": ["video_result", "verified_result"],
        },
    ]


def _valid_sequence() -> str:
    return json.dumps({
        "skills": [
            {
                "skill": "highlight_extraction_skill",
                "workflow": "highlight_extraction",
            },
            {
                "skill": "subtitle_imitation_skill",
                "workflow": "subtitle_imitation",
            },
            {
                "skill": "default_editing_workflow_skill",
                "workflow": "default_editing",
            },
        ],
        "intent": "multi_skill",
        "confidence": 0.94,
        "reason": "the request has three dependent stages",
    })


async def main() -> int:
    root = Path(__file__).resolve().parents[1]
    steps = [
        SkillRouteStep(
            "highlight_extraction_skill", "highlight_extraction", 1),
        SkillRouteStep(
            "subtitle_imitation_skill", "subtitle_imitation", 1),
        SkillRouteStep(
            "default_editing_workflow_skill", "default_editing", 1),
    ]

    check(
        looks_like_multi_skill_request(
            "先提取高光，然后仿写脚本，最后剪辑出片"),
        "multi-action request enters LLM decomposition",
    )
    check(
        not looks_like_multi_skill_request("给这个视频换 BGM"),
        "single-action request keeps the fast path",
    )

    fallback = IntentDecision(
        "ambiguous", "read_only", True, "safe fallback", 0.4)
    llm = ScriptedLLM([("answer", _valid_sequence())])
    selected = await LLMIntentClassifier(llm).classify(
        "先提取高光，然后仿写脚本，最后剪辑出片",
        fallback=fallback,
        catalog=_catalog(),
    )
    check(
        [(s.skill, s.workflow) for s in selected.skill_sequence]
        == [
            ("highlight_extraction_skill", "highlight_extraction"),
            ("subtitle_imitation_skill", "subtitle_imitation"),
            ("default_editing_workflow_skill", "default_editing"),
        ],
        f"classifier preserves ordered Skill sequence: {selected}",
    )
    check(llm.tools_seen[-1] == [], "classifier receives no tools")
    prompt_text = "\n".join(
        str(row.get("content") or "") for row in llm.calls[-1])
    check(
        "load_media" not in prompt_text
        and "storyline" not in prompt_text
        and "http://" not in prompt_text,
        "catalog prompt contains no tools, MCP server or URL",
    )

    invalid_payloads = [
        ("unknown", json.dumps({
            "skills": [{"skill": "unknown", "workflow": "unknown"}],
            "confidence": 0.99,
        })),
        ("duplicate", json.dumps({
            "skills": [
                {"skill": "highlight_extraction_skill",
                 "workflow": "highlight_extraction"},
                {"skill": "highlight_extraction_skill",
                 "workflow": "highlight_extraction"},
            ],
            "confidence": 0.99,
        })),
        ("missing-workflow", json.dumps({
            "skills": [{"skill": "highlight_extraction_skill"}],
            "confidence": 0.99,
        })),
        ("tool-expansion", json.dumps({
            "skills": [{
                "skill": "highlight_extraction_skill",
                "workflow": "highlight_extraction",
                "tool": "read_file",
            }],
            "confidence": 0.99,
        })),
        ("low-confidence", json.dumps({
            "skills": [{
                "skill": "highlight_extraction_skill",
                "workflow": "highlight_extraction",
            }],
            "confidence": 0.3,
        })),
        ("nan-confidence", json.dumps({
            "skills": [{
                "skill": "highlight_extraction_skill",
                "workflow": "highlight_extraction",
            }],
            "confidence": float("nan"),
        })),
        ("infinite-confidence", json.dumps({
            "skills": [{
                "skill": "highlight_extraction_skill",
                "workflow": "highlight_extraction",
            }],
            "confidence": float("inf"),
        })),
        ("string-confidence", json.dumps({
            "skills": [{
                "skill": "highlight_extraction_skill",
                "workflow": "highlight_extraction",
            }],
            "confidence": "0.99",
        })),
        ("boolean-confidence", json.dumps({
            "skills": [{
                "skill": "highlight_extraction_skill",
                "workflow": "highlight_extraction",
            }],
            "confidence": True,
        })),
        ("malformed", "{not-json"),
    ]
    for label, payload in invalid_payloads:
        rejected = await LLMIntentClassifier(
            ScriptedLLM([("answer", payload)])).classify(
                "multi task", fallback=fallback, catalog=_catalog())
        check(rejected == fallback, f"classifier rejects {label}")

    too_many_catalog = _catalog() + [
        {"skill": f"extra_{i}", "workflow": f"extra_{i}",
         "workflow_version": 1}
        for i in range(3)
    ]
    too_many = json.dumps({
        "skills": [
            {"skill": f"extra_{i}", "workflow": f"extra_{i}"}
            for i in range(3)
        ] + [
            {"skill": "highlight_extraction_skill",
             "workflow": "highlight_extraction"},
            {"skill": "subtitle_imitation_skill",
             "workflow": "subtitle_imitation"},
        ],
        "confidence": 0.99,
    })
    rejected = await LLMIntentClassifier(
        ScriptedLLM([("answer", too_many)])).classify(
            "too many", fallback=fallback, catalog=too_many_catalog)
    check(rejected == fallback, "classifier rejects more than four Skills")

    runtime, tools, caps, workflows = _build_runtime(root, steps)
    runtime.persist_callback = _persist_noop
    check(
        set(workflows.get(step.skill, step.workflow).id for step in steps)
        == {"highlight_extraction", "subtitle_imitation", "default_editing"},
        "real workflows load from the production skill tree",
    )
    for step in steps:
        workflow = workflows.get(step.skill, step.workflow)
        for stage in workflow.stages:
            tool = caps.require(stage.completion_tool).tool
            predicate = BUSINESS_PREDICATES.get(tool, "")
            for logical, source in stage.artifact_map.items():
                predicate_field = source.removeprefix("output.")
                check(
                    predicate_field in predicate,
                    f"{tool} artifact map {logical}->{source} matches "
                    "the real business predicate",
                )
    verify_workflow = workflows.get(
        "default_editing_workflow_skill", "default_editing")
    verify_stage = verify_workflow.stage_map["verify"]
    verify_runtime = StageRuntime(
        route_id="verify-test",
        workflow=verify_workflow,
        capabilities=caps,
        sections={verify_stage.section: "verify"},
        stage_id="verify",
    )
    queued_observation = verify_runtime._complete_stage(
        verify_stage, {
            "artifact_id": "verify-artifact",
            "node": "render_status",
            "output": {},
            "render": {"status": "running"},
        })
    check(
        not queued_observation.advanced
        and bool(queued_observation.failed_checks),
        "final verify rejects a non-terminal render status",
    )
    load_workflow = workflows.get(
        "highlight_extraction_skill", "highlight_extraction")
    load_stage = load_workflow.stage_map["ingest"]
    load_runtime = StageRuntime(
        route_id="load-test",
        workflow=load_workflow,
        capabilities=caps,
        sections={load_stage.section: "load"},
        stage_id="ingest",
    )
    empty_observation = load_runtime._complete_stage(load_stage, {
        "artifact_id": "load-artifact",
        "node": "load_media",
        "output": {"clips": []},
    })
    check(
        not empty_observation.advanced
        and bool(empty_observation.failed_checks),
        "artifact completion rejects an empty required collection",
    )
    wrong_type_observation = load_runtime._complete_stage(load_stage, {
        "artifact_id": "load-artifact",
        "node": "load_media",
        "output": {"clips": "not-a-list"},
    })
    missing_envelope_observation = load_runtime._complete_stage(
        load_stage, {"clips": [{"clip": "c1"}]})
    check(
        not wrong_type_observation.advanced
        and bool(wrong_type_observation.failed_checks),
        "artifact completion rejects a wrong collection type",
    )
    check(
        not missing_envelope_observation.advanced
        and missing_envelope_observation.missing_outputs == ("media_loaded",),
        "artifact completion requires the real output envelope",
    )

    initial = runtime.tool_registry(tools, user_id="u").tool_names
    check(
        "load_media" in initial and "asr" not in initial
        and "generate_script" not in initial,
        f"Skill A stage excludes future Skills: {initial}",
    )
    await _execute_stage(runtime, tools, "load_media", "a1")
    check(runtime.current_skill == "highlight_extraction_skill",
          "Skill A remains active across its own Stages")
    shared_read_binding = runtime.tool_registry(tools).get(
        "read_node_history")._tool
    check(
        shared_read_binding is tools.get("read_node_history"),
        "Skill A reuses the shared physical MCP-binding object",
    )
    await _execute_stage(
        runtime, tools, "read_node_history", "a-read",
        expect_advance=False)
    await _execute_stage(runtime, tools, "asr", "a2")
    check(
        "read_node_history" in runtime.tool_registry(tools).tool_names
        and "generate_script" not in runtime.tool_registry(tools).tool_names,
        "Skill A select Stage exposes only A tools",
    )
    await _execute_stage(runtime, tools, "speech_rough_cut", "a3")
    check(
        runtime.completed_skills == ["highlight_extraction_skill"]
        and runtime.current_skill == "subtitle_imitation_skill",
        "Skill A completes before Skill B activates",
    )
    check(
        "highlight_result" in runtime.handoff_artifacts,
        "Skill A artifact is handed to Skill B",
    )
    skill_b_tools = runtime.tool_registry(tools).tool_names
    check(
        "understand_clips" in skill_b_tools
        and "group_clips" in skill_b_tools
        and "load_media" not in skill_b_tools
        and "render_video" not in skill_b_tools,
        f"Skill B cannot see A/C tools: {skill_b_tools}",
    )
    handoff = runtime.handoff_artifacts.get("highlight_result") or {}
    handoff_instruction = runtime.instruction()
    serialized_handoff = _instruction_handoff_payload(handoff_instruction)
    check(
        isinstance(handoff, dict)
        and handoff.get("value") == [{"clip": "c1"}]
        and str(handoff.get("artifact_id") or "").startswith("gw-")
        and len(str(handoff.get("digest") or "")) == 64,
        "handoff artifact stores value, artifact_id and digest",
    )
    check(
        "rough_clips" in handoff_instruction
        and "c1" in handoff_instruction
        and str(handoff.get("artifact_id")) in handoff_instruction
        and str(handoff.get("digest")) in handoff_instruction,
        "next Skill instruction injects bounded structured handoff",
    )
    check(
        len(serialized_handoff) == 1
        and serialized_handoff[0].get("name") == "highlight_result"
        and serialized_handoff[0].get("value") == [{"clip": "c1"}]
        and serialized_handoff[0].get("artifact_id") == handoff.get("artifact_id")
        and serialized_handoff[0].get("digest") == handoff.get("digest"),
        "parsed instruction payload is an ordered structured JSON array",
    )
    untouched_handoff = copy.deepcopy(runtime.handoff_artifacts["highlight_result"])
    tampered_live = copy.deepcopy(untouched_handoff)
    tampered_live["value"] = {"evil": True}
    runtime.handoff_artifacts["highlight_result"] = tampered_live
    try:
        runtime.instruction()
    except ValueError:
        check(True, "declared handoff tamper blocks instruction generation")
    else:
        check(False, "declared handoff tamper blocks instruction generation")
    runtime.handoff_artifacts["highlight_result"] = untouched_handoff
    runtime.handoff_artifacts["unauthorized_artifact"] = {
        "value": {"secret": "must-not-leak"},
        "artifact_id": "unauthorized-id",
        "digest": "unauthorized-digest",
        "source_skill": "unknown",
        "source_stage": "unknown",
    }
    filtered_instruction = runtime.instruction()
    filtered_payload = _instruction_handoff_payload(filtered_instruction)
    check(
        "unauthorized_artifact" not in filtered_instruction
        and "must-not-leak" not in filtered_instruction
        and [item.get("name") for item in filtered_payload]
        == ["highlight_result"],
        "instruction excludes undeclared handoff artifacts",
    )
    del runtime.handoff_artifacts["unauthorized_artifact"]
    original_handoff = copy.deepcopy(handoff)
    artifact_id = str(handoff["artifact_id"])
    original_artifact = copy.deepcopy(
        runtime.gateway_artifacts[artifact_id])

    def use_handoff_value(value) -> str:
        record = copy.deepcopy(original_handoff)
        record["value"] = value
        record["digest"] = canonical_digest(value)
        runtime.gateway_artifacts[artifact_id]["data"]["output"][
            "rough_clips"] = value
        runtime.handoff_artifacts["highlight_result"] = record
        return runtime.instruction()

    use_handoff_value("")
    baseline_bytes = len(
        _instruction_handoff_raw(runtime.instruction()).encode("utf-8"))
    for target_bytes in (3999, 4000):
        use_handoff_value("x" * (target_bytes - baseline_bytes))
        raw = _instruction_handoff_raw(runtime.instruction())
        payload = json.loads(raw)
        check(
            len(raw.encode("utf-8")) == target_bytes
            and "value" in payload[0]
            and "value_preview" not in payload[0],
            f"UTF-8 full payload boundary {target_bytes} bytes is preserved",
        )
    use_handoff_value("x" * (4001 - baseline_bytes))
    raw_4001 = _instruction_handoff_raw(runtime.instruction())
    payload_4001 = json.loads(raw_4001)
    check(
        len(raw_4001.encode("utf-8")) <= 4000
        and payload_4001[0].get("value_truncated") is True,
        "UTF-8 4001-byte full payload falls back to bounded compact array",
    )

    chinese_value = "中" * 1500
    use_handoff_value(chinese_value)
    chinese_raw = _instruction_handoff_raw(runtime.instruction())
    chinese_payload = json.loads(chinese_raw)
    chinese_preview = str(chinese_payload[0].get("value_preview") or "")
    expected_chinese_preview = multi_runtime_module._truncate_utf8_bytes(
        json.dumps(
            chinese_value, ensure_ascii=False, separators=(",", ":")),
        400,
    )
    check(
        len(chinese_raw.encode("utf-8")) <= 4000
        and chinese_payload[0].get("value_truncated") is True
        and chinese_preview == expected_chinese_preview
        and "\ufffd" not in chinese_preview,
        "1500 Chinese characters use UTF-8-safe preview truncation",
    )

    mixed_value = "🙂a" * 1000
    use_handoff_value(mixed_value)
    mixed_raw = _instruction_handoff_raw(runtime.instruction())
    mixed_payload = json.loads(mixed_raw)
    mixed_preview = str(mixed_payload[0].get("value_preview") or "")
    expected_mixed_preview = multi_runtime_module._truncate_utf8_bytes(
        json.dumps(
            mixed_value, ensure_ascii=False, separators=(",", ":")),
        400,
    )
    check(
        len(mixed_raw.encode("utf-8")) <= 4000
        and mixed_preview == expected_mixed_preview
        and mixed_payload[0].get("value_truncated") is True
        and "\ufffd" not in mixed_preview,
        "mixed emoji/ASCII preview is UTF-8-safe and accurate",
    )

    old_limit = multi_runtime_module.HANDOFF_JSON_LIMIT
    try:
        multi_runtime_module.HANDOFF_JSON_LIMIT = 20
        try:
            runtime.instruction()
        except ValueError:
            check(True, "uncompressible payload fails closed at byte limit")
        else:
            check(False, "uncompressible payload fails closed at byte limit")
    finally:
        multi_runtime_module.HANDOFF_JSON_LIMIT = old_limit
    runtime.handoff_artifacts["highlight_result"] = original_handoff
    runtime.gateway_artifacts[artifact_id] = original_artifact

    state_a = RunState()
    runtime.apply_state(state_a)
    state_a_data = state_a.to_json()

    def expect_restore_error(label: str, mutate) -> None:
        raw = copy.deepcopy(state_a_data)
        mutate(raw)
        malformed = SimpleNamespace(**raw)
        try:
            MultiSkillRuntime.restore(
                malformed,
                workflows=workflows,
                capabilities=caps,
                sections_by_skill=runtime.sections_by_skill,
                snapshot_hash="test-snapshot",
            )
        except (KeyError, ValueError):
            check(True, f"restore fails closed for {label}")
        else:
            check(False, f"restore fails closed for {label}")

    expect_restore_error(
        "skill_index=-1", lambda row: row.__setitem__("skill_index", -1))
    expect_restore_error(
        "skill_index=99", lambda row: row.__setitem__("skill_index", 99))
    expect_restore_error(
        "missing skill_index", lambda row: row.pop("skill_index"))
    expect_restore_error(
        "current_skill mismatch",
        lambda row: row.__setitem__(
            "current_skill", "default_editing_workflow_skill"))
    expect_restore_error(
        "missing current_skill", lambda row: row.pop("current_skill"))
    expect_restore_error(
        "current_workflow mismatch",
        lambda row: row.__setitem__("current_workflow", "default_editing"))
    expect_restore_error(
        "current_skill_stage mismatch",
        lambda row: row.__setitem__("current_skill_stage", "render"))
    expect_restore_error(
        "completed missing",
        lambda row: row.__setitem__("completed_skills", []))
    expect_restore_error(
        "completed extra",
        lambda row: row.__setitem__(
            "completed_skills",
            ["highlight_extraction_skill", "subtitle_imitation_skill"]))
    expect_restore_error(
        "completed out of order",
        lambda row: row.__setitem__(
            "completed_skills", ["subtitle_imitation_skill"]))
    expect_restore_error(
        "missing completed_skills",
        lambda row: row.pop("completed_skills"))
    expect_restore_error(
        "route suffix",
        lambda row: row.__setitem__(
            "route_id", "multi_skill:highlight_extraction_skill"))
    expect_restore_error(
        "non-finite confidence",
        lambda row: row.__setitem__(
            "skill_selection_confidence", float("nan")))
    expect_restore_error(
        "empty sequence",
        lambda row: row.__setitem__("skill_sequence", []))
    expect_restore_error(
        "malformed sequence row",
        lambda row: row.__setitem__("skill_sequence", ["not-an-object"]))
    expect_restore_error(
        "duplicate sequence skill",
        lambda row: row.__setitem__(
            "skill_sequence",
            [row["skill_sequence"][0], row["skill_sequence"][0]]))
    restored = MultiSkillRuntime.restore(
        RunState.from_json(state_a_data),
        workflows=workflows,
        capabilities=caps,
        sections_by_skill=runtime.sections_by_skill,
        snapshot_hash="test-snapshot",
    )
    runtime = restored
    runtime.persist_callback = _persist_noop
    check(runtime.route_id == "multi_skill",
          "checkpoint restores the stable multi_skill route root")
    calls_before = dict(FakeCapabilityTool.calls)
    check(
        runtime.current_skill == "subtitle_imitation_skill"
        and runtime.completed_skills == ["highlight_extraction_skill"],
        "checkpoint at Skill A/B boundary restores Skill B",
    )
    check(
        dict(FakeCapabilityTool.calls) == calls_before,
        "restoring the boundary does not rerun Skill A writes",
    )
    replay_state = RunState()
    runtime.apply_state(replay_state)
    runtime = MultiSkillRuntime.restore(
        RunState.from_json(replay_state.to_json()),
        workflows=workflows,
        capabilities=caps,
        sections_by_skill=runtime.sections_by_skill,
        snapshot_hash="test-snapshot",
    )
    runtime.persist_callback = _persist_noop
    check(
        runtime.route_id == "multi_skill"
        and runtime.current_skill == "subtitle_imitation_skill",
        "repeated restore keeps route_id stable without skill suffix",
    )

    await _execute_stage(
        runtime, tools, "split_shots", "b-split", expect_advance=False)
    await _execute_stage(
        runtime, tools, "understand_clips", "b-understand",
        expect_advance=False)
    await _execute_stage(
        runtime, tools, "filter_clips", "b-filter", expect_advance=False)
    await _execute_stage(runtime, tools, "group_clips", "b1")
    state_b = RunState()
    runtime.apply_state(state_b)
    runtime = MultiSkillRuntime.restore(
        RunState.from_json(state_b.to_json()),
        workflows=workflows,
        capabilities=caps,
        sections_by_skill=runtime.sections_by_skill,
        snapshot_hash="test-snapshot",
    )
    runtime.persist_callback = _persist_noop
    check(
        runtime.current_skill == "subtitle_imitation_skill"
        and runtime.active_runtime is not None
        and runtime.active_runtime.stage_id == "generate_script",
        "checkpoint inside Skill B restores its current Stage",
    )
    await _execute_stage(runtime, tools, "generate_script", "b2")
    check(
        runtime.current_skill == "default_editing_workflow_skill"
        and "script_result" in runtime.handoff_artifacts,
        "Skill B artifact is handed to Skill C",
    )
    state_bc = RunState()
    runtime.apply_state(state_bc)
    calls_before_bc = dict(FakeCapabilityTool.calls)
    runtime = MultiSkillRuntime.restore(
        RunState.from_json(state_bc.to_json()),
        workflows=workflows,
        capabilities=caps,
        sections_by_skill=runtime.sections_by_skill,
        snapshot_hash="test-snapshot",
    )
    runtime.persist_callback = _persist_noop
    check(
        runtime.current_skill == "default_editing_workflow_skill"
        and dict(FakeCapabilityTool.calls) == calls_before_bc,
        "checkpoint at Skill B/C boundary does not rerun A/B writes",
    )
    skill_c_tools = runtime.tool_registry(tools).tool_names
    shared_read_c = runtime.tool_registry(tools).get(
        "read_node_history")._tool
    check(
        shared_read_c is shared_read_binding
        and shared_read_c is tools.get("read_node_history"),
        "Skill C reuses the same MCP binding without a private client/tool",
    )
    check(
        "plan_timeline" in skill_c_tools
        and "understand_clips" not in skill_c_tools
        and "load_media" not in skill_c_tools,
        f"Skill C cannot see A/B tools: {skill_c_tools}",
    )

    await _execute_stage(
        runtime, tools, "read_node_history", "c-read",
        expect_advance=False)
    await _execute_stage(runtime, tools, "plan_timeline", "c1")
    await _execute_stage(runtime, tools, "render_video", "c2")
    await _execute_stage(runtime, tools, "render_status", "c3")
    check(runtime.all_done, "three-Skill golden path reaches done")
    check(runtime.tool_registry(tools).tool_names == [],
          "multi-Skill completion closes the entire tool surface")
    final_state = RunState()
    runtime.apply_state(final_state)
    reordered_final = final_state.to_json()
    reordered_final["handoff_artifacts"] = dict(sorted(
        reordered_final["handoff_artifacts"].items(),
        key=lambda item: (len(item[0]), item[0]),
    ))
    reordered_runtime = MultiSkillRuntime.restore(
        SimpleNamespace(**reordered_final),
        workflows=workflows,
        capabilities=caps,
        sections_by_skill=runtime.sections_by_skill,
        snapshot_hash="test-snapshot",
    )
    expected_injection_order = [
        "highlight_result",
        "script_result",
        "video_result",
        "verified_result",
    ]
    check(
        reordered_runtime.all_done
        and reordered_runtime._ordered_handoff_keys(
            set(expected_injection_order)) == expected_injection_order,
        "JSONB-like handoff key reorder restores and keeps sequence order",
    )
    multi_input_workflows = WorkflowRegistry({
        f"{workflow.skill}:{workflow.id}": (
            replace(
                workflow,
                inputs=("video_result", "verified_result"),
            )
            if workflow.skill == "default_editing_workflow_skill" else workflow
        )
        for workflow in workflows.all()
    })
    multi_input_runtime = MultiSkillRuntime(
        steps=steps,
        workflows=multi_input_workflows,
        capabilities=caps,
        sections_by_skill=runtime.sections_by_skill,
        snapshot_hash="test-snapshot",
        confidence=0.95,
        skill_index=2,
        completed_skills=[
            "highlight_extraction_skill",
            "subtitle_imitation_skill",
        ],
        handoff_artifacts=reordered_runtime.handoff_artifacts,
        gateway_artifacts=reordered_runtime.gateway_artifacts,
        gateway_idempotency=reordered_runtime.gateway_idempotency,
        gateway_receipts=reordered_runtime.gateway_receipts,
    )
    multi_input_payload = _instruction_handoff_payload(
        multi_input_runtime.instruction())
    check(
        [item.get("name") for item in multi_input_payload]
        == ["video_result", "verified_result"],
        "real serialized instruction keeps multi-input array order",
    )
    incomplete_final = final_state.to_json()
    incomplete_final["completed_skills"] = (
        incomplete_final["completed_skills"][:-1])
    try:
        MultiSkillRuntime.restore(
            SimpleNamespace(**incomplete_final),
            workflows=workflows,
            capabilities=caps,
            sections_by_skill=runtime.sections_by_skill,
            snapshot_hash="test-snapshot",
        )
    except (KeyError, ValueError):
        check(True, "completed restore rejects a missing final Skill")
    else:
        check(False, "completed restore rejects a missing final Skill")
    check(
        runtime.completed_skills
        == [
            "highlight_extraction_skill",
            "subtitle_imitation_skill",
            "default_editing_workflow_skill",
        ],
        "completed Skills preserve the selected order",
    )
    check(
        {"video_result", "verified_result"} <= set(runtime.handoff_artifacts),
        "final render artifacts are persisted",
    )
    read_entries = [
        value for value in runtime.gateway_idempotency.values()
        if value.get("tool") == "read_node_history"
        and value.get("status") == "completed"
    ]
    check(
        len(read_entries) == 2
        and FakeCapabilityTool.calls.get("read_node_history") == 2,
        "same tool in Skills A/C uses separate idempotency keys",
    )
    read_keys = [
        key for key, value in runtime.gateway_idempotency.items()
        if value.get("tool") == "read_node_history"
    ]
    check(len(read_keys) == len(set(read_keys)) == 2,
          "cross-Skill idempotency keys are distinct")
    check(
        gateway_approval_key(
            "read_node_history", {}, scope="s:stage",
            capability_id="storyline.read_node_history")
        != gateway_approval_key(
            "read_node_history", {}, scope="s:stage",
            capability_id="storyline.other"),
        "Skill-scoped idempotency key includes capability identity",
    )

    missing_runtime, missing_tools, _, _ = _build_runtime(root, [steps[1]])
    missing_registry = missing_runtime.tool_registry(missing_tools)
    check(
        missing_registry.tool_names == ["ask_user"]
        and "highlight_result" in missing_runtime.instruction(),
        "missing upstream artifact pauses with ask_user only",
    )
    missing_observation = missing_runtime.observe([], {})
    check(not missing_observation.advanced and not missing_runtime.all_done,
          "missing upstream artifact does not skip the Skill")

    single_runtime, single_tools, _, _ = _build_runtime(root, [steps[0]])
    single_runtime.persist_callback = _persist_noop
    check(
        "load_media" in single_runtime.tool_registry(single_tools).tool_names,
        "single selected Skill uses the same current-Stage tool surface",
    )
    await _execute_stage(single_runtime, single_tools, "load_media", "single")
    check(single_runtime.current_skill == "highlight_extraction_skill",
          "single Skill remains at its next Stage without route drift")

    agent = Agent.__new__(Agent)
    agent.runner = SimpleNamespace(registry=tools)
    agent.workflows = workflows
    agent.capabilities = caps
    agent.routes = RouteRegistry({})
    agent.skill_loader = None
    runtime_from_agent = await agent._stage_runtime_for_intent(
        IntentDecision(
            "multi_skill", "multi_skill", False, "test", 0.9,
            tuple(steps),
        ),
        Session(user_id="u", conversation_id="c"),
    )
    check(
        isinstance(runtime_from_agent, MultiSkillRuntime)
        and runtime_from_agent.current_skill == "highlight_extraction_skill",
        "Agent resolves an ordered Skill selection into MultiSkillRuntime",
    )
    for label, malformed_state in (
        ("None", None),
        ("string", "not-an-object"),
        ("list", [{"skill": "highlight_extraction_skill"}]),
        ("int", 1),
        ("bool", True),
    ):
        try:
            await agent._stage_runtime_for_checkpoint(
                SimpleNamespace(
                    plan={"state": malformed_state},
                    scope={"route_id": MULTI_SKILL_ROUTE_ID},
                ),
                Session(user_id="u", conversation_id="c"),
            )
        except RuntimeError as exc:
            check(
                str(exc).startswith(
                    "MULTI_SKILL_CHECKPOINT_STATE_INVALID:"),
                f"malformed {label} raw state is explicitly rejected",
            )
        else:
            check(False, f"malformed {label} raw state does not fall back")
    agent_state_data = copy.deepcopy(state_a_data)
    agent_state_data["registry_snapshot"] = agent._registry_snapshot()
    valid_raw = json.loads(json.dumps(
        {"state": agent_state_data}, ensure_ascii=False))
    restored_from_raw = await agent._stage_runtime_for_checkpoint(
        SimpleNamespace(plan=valid_raw),
        Session(user_id="u", conversation_id="c"),
    )
    check(
        isinstance(restored_from_raw, MultiSkillRuntime)
        and restored_from_raw.current_skill == "subtitle_imitation_skill",
        "Agent restores a valid multi-Skill raw JSON checkpoint",
    )
    agent_reordered_final = copy.deepcopy(reordered_final)
    agent_reordered_final["registry_snapshot"] = agent._registry_snapshot()
    restored_reordered = await agent._stage_runtime_for_checkpoint(
        SimpleNamespace(plan=json.loads(json.dumps(
            {"state": agent_reordered_final}, ensure_ascii=False))),
        Session(user_id="u", conversation_id="c"),
    )
    check(
        isinstance(restored_reordered, MultiSkillRuntime)
        and restored_reordered.all_done,
        "Agent restores JSONB-reordered final checkpoint JSON",
    )

    async def expect_raw_checkpoint_error(label: str, mutate) -> None:
        raw = copy.deepcopy(agent_state_data)
        mutate(raw)
        checkpoint = SimpleNamespace(plan=json.loads(json.dumps(
            {"state": raw}, ensure_ascii=False)))
        try:
            await agent._stage_runtime_for_checkpoint(
                checkpoint, Session(user_id="u", conversation_id="c"))
        except (KeyError, RuntimeError, ValueError):
            check(True, f"raw checkpoint rejects {label}")
        else:
            check(False, f"raw checkpoint rejects {label}")

    await expect_raw_checkpoint_error(
        "bool skill_index",
        lambda row: row.__setitem__("skill_index", True))
    await expect_raw_checkpoint_error(
        "string skill_index",
        lambda row: row.__setitem__("skill_index", "1"))
    await expect_raw_checkpoint_error(
        "float skill_index",
        lambda row: row.__setitem__("skill_index", 1.0))
    await expect_raw_checkpoint_error(
        "negative skill_index",
        lambda row: row.__setitem__("skill_index", -1))
    await expect_raw_checkpoint_error(
        "out-of-range skill_index",
        lambda row: row.__setitem__("skill_index", 99))
    await expect_raw_checkpoint_error(
        "string confidence",
        lambda row: row.__setitem__(
            "skill_selection_confidence", "0.95"))
    await expect_raw_checkpoint_error(
        "NaN confidence",
        lambda row: row.__setitem__(
            "skill_selection_confidence", float("nan")))
    await expect_raw_checkpoint_error(
        "malformed raw sequence row",
        lambda row: row.__setitem__("skill_sequence", ["bad"]))
    await expect_raw_checkpoint_error(
        "reordered skill_sequence",
        lambda row: row.__setitem__(
            "skill_sequence",
            [row["skill_sequence"][1], row["skill_sequence"][0],
             row["skill_sequence"][2]]))
    await expect_raw_checkpoint_error(
        "missing skill_states key",
        lambda row: row["skill_states"].pop("default_editing_workflow_skill"))
    await expect_raw_checkpoint_error(
        "invalid skill state stage",
        lambda row: row["skill_states"]["subtitle_imitation_skill"]
        .__setitem__("stage_id", "not-a-stage"))
    await expect_raw_checkpoint_error(
        "current skill mismatch",
        lambda row: row.__setitem__(
            "current_skill", "default_editing_workflow_skill"))
    await expect_raw_checkpoint_error(
        "current stage mismatch",
        lambda row: row.__setitem__("current_skill_stage", "verify"))
    await expect_raw_checkpoint_error(
        "completed Skills missing",
        lambda row: row.__setitem__("completed_skills", []))
    await expect_raw_checkpoint_error(
        "completed Skills out of order",
        lambda row: row.__setitem__(
            "completed_skills", ["subtitle_imitation_skill"]))

    legacy_workflow = SimpleNamespace(
        id="video_create_planned",
        stages=(
            SimpleNamespace(id="plan_storyboard"),
            SimpleNamespace(id="confirm_storyboard"),
            SimpleNamespace(id="create"),
        ),
    )
    legacy_workflows = SimpleNamespace(
        get=lambda _skill, _workflow: legacy_workflow)
    legacy_step = SkillRouteStep(
        "short_video_skill", "video_create_planned", 3)
    plan_value = {"title": "legacy", "shots": [{"sec": 3, "text": "x"}]}
    legacy_plan_hash = canonical_digest(plan_value)
    legacy_state = {
        "short_video_skill": {
            "skill": "short_video_skill",
            "workflow": "video_create_planned",
            "workflow_version": 3,
            "stage_id": "create",
            "completed_stages": ["plan_storyboard", "confirm_storyboard"],
            "stage_outputs": {
                "plan": plan_value,
                "plan_hash": legacy_plan_hash,
                "approved_plan_hash": legacy_plan_hash,
            },
            "stage_records": {
                "plan_storyboard": {
                    "plan": plan_value,
                    "plan_hash": legacy_plan_hash,
                },
            },
        },
    }
    repaired = MultiSkillRuntime._normalize_legacy_confirmation_record(
        legacy_state, steps=(legacy_step,), workflows=legacy_workflows)
    check(
        "confirm_storyboard"
        in repaired["short_video_skill"]["stage_records"],
        "legacy approved storyboard gate gets a recoverable record",
    )
    check(
        repaired["short_video_skill"]["stage_outputs"]["approved_plan_hash"]
        == legacy_plan_hash,
        "legacy repair preserves the approved plan hash",
    )
    tampered = copy.deepcopy(legacy_state)
    tampered["short_video_skill"]["stage_outputs"]["approved_plan_hash"] = "bad"
    unrepaired = MultiSkillRuntime._normalize_legacy_confirmation_record(
        tampered, steps=(legacy_step,), workflows=legacy_workflows)
    check(
        "confirm_storyboard"
        not in unrepaired["short_video_skill"]["stage_records"],
        "legacy repair rejects mismatched approved plan hash",
    )
    check(
        canonical_digest(plan_value) == legacy_plan_hash,
        "legacy plan hash fixture is deterministic",
    )
    real_workflow = workflows.get(
        "short_video_skill", "video_create_planned")
    check(
        real_workflow.stage_map["verify"].artifact_map.get("verified_result")
        == "verified_result",
        "short-video verify exposes an explicit verified_result artifact path",
    )
    raw_legacy_state = {
        "route_id": "multi_skill",
        "skill_sequence": [{
            "skill": "short_video_skill",
            "workflow": "video_create_planned",
            "workflow_version": real_workflow.version,
        }],
        "skill_index": 0,
        "skill_selection_confidence": 0.95,
        "completed_skills": [],
        "current_skill": "short_video_skill",
        "current_workflow": "video_create_planned",
        "current_skill_stage": "create",
        "handoff_artifacts": {},
        "gateway_artifacts": {},
        "skill_states": legacy_state,
    }
    try:
        MultiSkillRuntime.validate_raw_checkpoint(
            raw_legacy_state, workflows=workflows)
    except Exception as exc:  # noqa: BLE001
        check(False, f"raw legacy checkpoint recovery failed: {exc}")
    else:
        check(True, "raw legacy checkpoint accepts a verified gate repair")

    await expect_raw_checkpoint_error(
        "handoff value tamper",
        lambda row: row["handoff_artifacts"]["highlight_result"]
        .__setitem__("value", {"evil": True}))
    check("evil" not in runtime.instruction(),
          "rejected handoff tamper never enters Skill B instruction")
    await expect_raw_checkpoint_error(
        "handoff fake artifact_id",
        lambda row: row["handoff_artifacts"]["highlight_result"]
        .__setitem__("artifact_id", "fake-id"))
    await expect_raw_checkpoint_error(
        "handoff digest tamper",
        lambda row: row["handoff_artifacts"]["highlight_result"]
        .__setitem__("digest", "0" * 64))
    await expect_raw_checkpoint_error(
        "handoff source skill tamper",
        lambda row: row["handoff_artifacts"]["highlight_result"]
        .__setitem__("source_skill", "default_editing_workflow_skill"))
    await expect_raw_checkpoint_error(
        "handoff source stage tamper",
        lambda row: row["handoff_artifacts"]["highlight_result"]
        .__setitem__("source_stage", "verify"))
    await expect_raw_checkpoint_error(
        "handoff source path tamper",
        lambda row: row["handoff_artifacts"]["highlight_result"]
        .__setitem__("source_path", "output.other"))
    await expect_raw_checkpoint_error(
        "extra handoff artifact",
        lambda row: row["handoff_artifacts"].__setitem__(
            "unauthorized",
            copy.deepcopy(row["handoff_artifacts"]["highlight_result"])))
    await expect_raw_checkpoint_error(
        "extra handoff field",
        lambda row: row["handoff_artifacts"]["highlight_result"]
        .__setitem__("extra", True))
    malformed_saved = RunState()
    malformed_saved.route_id = "multi_skill"
    malformed_saved.skill_sequence = []
    malformed_saved.registry_snapshot = agent._registry_snapshot()
    malformed_cp = SimpleNamespace(plan={"state": malformed_saved.to_json()})
    try:
        await agent._stage_runtime_for_checkpoint(
            malformed_cp, Session(user_id="u", conversation_id="c"))
    except RuntimeError as exc:
        check(
            str(exc).startswith("MULTI_SKILL_CHECKPOINT_INVALID:"),
            "Agent checkpoint restore rejects missing sequence",
        )
    else:
        check(False, "Agent checkpoint restore rejects missing sequence")

    session = Session(user_id="u", conversation_id="c-multi")
    capture = CaptureRunner(tools)
    classifier = SequenceClassifier(steps)
    routed_agent = Agent.__new__(Agent)
    routed_agent.runner = capture
    routed_agent.session_manager = FixedSessions(session)
    routed_agent._locks = {}
    routed_agent.workflows = workflows
    routed_agent.capabilities = caps
    routed_agent.routes = RouteRegistry({})
    routed_agent.skill_loader = None
    routed_agent.intent_classifier = classifier
    await routed_agent.handle(
        "u", "c-multi", "先提取高光，然后仿写脚本，最后剪辑出片")
    check(
        capture.seen == ["load_media"],
        f"Agent.handle exposes only the first current Stage: {capture.seen}",
    )
    check(
        isinstance(capture.stage_runtime, MultiSkillRuntime)
        and capture.stage_runtime.current_skill
        == "highlight_extraction_skill",
        "Agent.handle activates the classifier's first ordered Skill",
    )
    check(
        bool(classifier.catalog)
        and all(
            "tool" not in row
            and "server" not in row
            and "url" not in row
            for row in classifier.catalog
        ),
        "Agent gives the classifier a tool-free installed Skill catalog",
    )
    serialized_catalog = json.dumps(
        classifier.catalog, ensure_ascii=False).lower()
    check(
        all(str(name).lower() not in serialized_catalog
            for name in tools.tool_names),
        "Agent catalog strips every registered physical tool name",
    )

    print(
        f"\ntest_version={TEST_VERSION} path={Path(__file__).resolve()} "
        f"checks={_checks} passed={_checks - _fails}")
    if _checks != EXPECTED_CHECKS:
        print(f"XX expected_checks={EXPECTED_CHECKS} actual={_checks}")
        return 1
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
