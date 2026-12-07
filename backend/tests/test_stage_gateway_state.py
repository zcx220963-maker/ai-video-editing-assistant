# -*- coding: utf-8 -*-
"""D053 Stage-scoped Gateway state and write-Route recovery tests."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, GatewayResult, GatewayTool, StageRuntime,
    WorkflowRegistry,
)
from agent_framework.registries.gateway import (  # noqa: E402
    gateway_approval_key, use_gateway_approvals, use_gateway_call_id,
)
from agent_framework.run_state import RunState  # noqa: E402
from agent_framework.tool import Tool, ToolError, ToolRegistry, is_tool_error  # noqa: E402
from agent_framework.tool_gateway_coverage import (  # noqa: E402
    install_b1_readonly_gateway, install_b2_write_gateway,
)

BACKEND = Path(__file__).resolve().parents[1]
_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


class SimulatedCrash(BaseException):
    pass


class TrackingTool(Tool):
    def __init__(self, name: str, *, read_only: bool) -> None:
        self._name = name
        self._read_only = read_only
        self.calls = 0
        self.fail_after_effect = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def parameters(self) -> dict:
        properties = {
            "film_id": {"type": "string"},
            "shot": {"type": "integer"},
            "note": {"type": "string"},
            "bgm": {"type": "string"},
            "prompt": {"type": "string"},
            "scenes": {"type": "object"},
            "title": {"type": "string"},
            "options": {"type": "array"},
        }
        required = {
            "reshoot_shot": ["film_id", "shot", "note"],
            "export_film_project": ["film_id"],
            "set_film_bgm": ["film_id", "bgm"],
            "voice_short_film": ["film_id"],
            "make_short_video": ["prompt"],
            "read_short_film": ["film_id"],
            "ask_user": [],
        }.get(self.name, [])
        return {
            "type": "object",
            "properties": properties if required else {},
            "required": required,
        }

    async def execute(self, **_: object) -> str:
        self.calls += 1
        if self.fail_after_effect:
            raise RuntimeError("transport lost after write")
        data = {"ok": True}
        if self.name == "make_short_video":
            data.update({
                "film_id": "film-new",
                "video": "simple/new.mp4",
                "media_url": "http://media/new.mp4",
            })
        elif self.name == "reshoot_shot":
            data.update({
                "film_id": "film-1", "shot": 1, "stills": ["s01.png"],
            })
        elif self.name == "export_film_project":
            data.update({"film_id": "film-1", "zip_url": "exports/film.zip"})
        elif self.name == "set_film_bgm":
            data.update({
                "video_object_key": "simple/new.mp4",
                "bgm_metadata": {"filename": "bgm.m4a"},
            })
        elif self.name == "voice_short_film":
            data.update({
                "video_object_key": "simple/new.mp4",
                "voice_profile": "zh-CN-YunxiNeural",
            })
        elif self.name == "read_short_film":
            data.update({
                "film_id": "film-1",
                "verified_result": {"film_id": "film-1"},
            })
        elif self.name == "ask_user":
            data.update({"asked": True})
        return json.dumps(data, ensure_ascii=False)


def _parameters(name: str) -> dict:
    return {
        "make_short_video": {"prompt": "one minute film"},
        "reshoot_shot": {
            "film_id": "film-1", "shot": 1, "note": "shorter subtitle",
        },
        "export_film_project": {"film_id": "film-1"},
        "set_film_bgm": {"film_id": "film-1", "bgm": "mat-1"},
        "voice_short_film": {"film_id": "film-1"},
    }[name]


def _build_runtime() -> tuple[
    ToolRegistry, CapabilityRegistry, WorkflowRegistry, dict[str, TrackingTool],
]:
    tools = ToolRegistry()
    physical: dict[str, TrackingTool] = {}
    for name in (
        "ask_user", "list_short_films", "read_short_film", "web_search",
    ):
        tool = TrackingTool(name, read_only=True)
        physical[name] = tool
        tools.register(tool)
    for name in (
        "plan_short_film", "make_short_video", "reshoot_shot",
        "render_short_film",
        "export_film_project", "set_film_bgm", "voice_short_film",
    ):
        tool = TrackingTool(name, read_only=False)
        physical[name] = tool
        tools.register(tool)

    loaded = CapabilityRegistry.load(
        tools, BACKEND / "config" / "capabilities.json")
    # D053 isolates Stage/RunState state ownership. Production preconditions
    # are covered by test_tool_gateway and test_route_skills.
    specs = {
        spec.id: replace(spec, preconditions=())
        for spec in loaded.all()
    }
    capabilities = CapabilityRegistry(tools, specs)
    workflows = WorkflowRegistry.load_dir(
        BACKEND / "examples" / "skills", capabilities)

    install_b1_readonly_gateway(tools, capabilities)
    install_b2_write_gateway(tools, capabilities)
    return tools, capabilities, workflows, physical


CASES = (
    ("video_create_direct", "video_create_direct", "create",
     "make_short_video", "video.create"),
    ("video_create_planned", "video_create_planned", "create",
     "make_short_video", "video.create"),
    ("video_edit", "video_edit", "edit_shot",
     "reshoot_shot", "film.reshoot"),
    ("video_export", "video_export", "export",
     "export_film_project", "film.export"),
    ("audio_edit", "audio_edit", "replace_bgm",
     "set_film_bgm", "film.replace_bgm"),
    ("audio_edit", "audio_edit", "generate_voice",
     "voice_short_film", "film.voiceover"),
    ("audio_voice_edit", "voice_edit", "generate_voice",
     "voice_short_film", "film.voiceover"),
    ("audio_bgm_edit", "bgm_edit", "apply_bgm",
     "set_film_bgm", "film.replace_bgm"),
)


def _stage_at(
    route_id: str,
    workflow,
    capabilities: CapabilityRegistry,
    stage_id: str,
    *,
    stores: RunState | None = None,
) -> StageRuntime:
    index = next(
        i for i, stage in enumerate(workflow.stages)
        if stage.id == stage_id
    )
    return StageRuntime(
        route_id=route_id,
        workflow=workflow,
        capabilities=capabilities,
        sections={},
        stage_id=stage_id,
        completed_stages=[stage.id for stage in workflow.stages[:index]],
        gateway_artifacts=stores.gateway_artifacts if stores else {},
        gateway_idempotency=stores.gateway_idempotency if stores else {},
        gateway_receipts=stores.gateway_receipts if stores else {},
        snapshot_hash="stage-gateway-test",
    )


def _approval_key(registry: ToolRegistry, name: str, params: dict) -> str:
    _tool, casted, error = registry.prepare_call(name, params)
    return gateway_approval_key(name, params if error else casted)


async def _execute_completed(
    stage: StageRuntime,
    registry: ToolRegistry,
    name: str,
    params: dict,
    call_id: str,
) -> tuple[GatewayResult, dict]:
    durable: dict = {}

    async def persist() -> None:
        state = RunState()
        stage.apply_state(state)
        durable.clear()
        durable.update(state.to_json())

    stage.persist_callback = persist
    denied = await registry.execute(name, params)
    physical_before = registry.get(name)._gateway_inner_tool.calls
    approval = _approval_key(registry, name, params)
    with use_gateway_call_id(call_id):
        with use_gateway_approvals([approval]):
            result = await registry.execute(name, params)
    call = SimpleNamespace(id=call_id, name=name)
    observation = stage.observe([call], {call_id: result})
    stage.apply_state(RunState.from_json(durable))
    state = RunState.from_json(durable)
    stage.apply_state(state)
    durable.clear()
    durable.update(state.to_json())
    return result, {
        "denied": denied,
        "physical_before": physical_before,
        "observation": observation,
        "durable": durable,
    }


async def _case_tests() -> None:
    tools, capabilities, workflows, physical = _build_runtime()

    # MCP/deferred stages remain outside this batch.
    render_stage = StageRuntime(
        route_id="video_render",
        workflow=workflows.get("short_video_skill", "video_render"),
        capabilities=capabilities,
        sections={},
        stage_id="render",
        completed_stages=["resolve_film"],
    )
    planned_plan = StageRuntime(
        route_id="video_create_planned",
        workflow=workflows.get("short_video_skill", "video_create_planned"),
        capabilities=capabilities,
        sections={},
    )
    render_registry = render_stage.tool_registry(tools, user_id="u")
    storyboard_registry = planned_plan.tool_registry(tools, user_id="u")
    check(render_stage.stage_uses_gateway()
          and isinstance(render_registry.get("render_short_film"), GatewayTool),
          "MCP render Stage uses the unified Gateway after B3")
    check(planned_plan.stage_uses_gateway()
          and isinstance(storyboard_registry.get("plan_short_film"), GatewayTool),
          "MCP storyboard Stage uses the unified Gateway after B3")

    for route_id, workflow_id, stage_id, tool_name, capability_id in CASES:
        workflow = workflows.get("short_video_skill", workflow_id)
        stage = _stage_at(
            route_id, workflow, capabilities, stage_id)
        registry = stage.tool_registry(tools, user_id="u")
        tool = registry.get(tool_name)
        physical_tool = physical[tool_name]
        no_double = (
            isinstance(tool, GatewayTool)
            and type(tool._gateway_inner_tool) is TrackingTool
            and tool._gateway_inner_tool is physical_tool
        )
        check(stage.stage_uses_gateway() and no_double,
              f"{route_id}:{stage_id} uses one Stage Gateway and one physical tool")

        physical_tool.calls = 0
        params = _parameters(tool_name)
        result, evidence = await _execute_completed(
            stage, registry, tool_name, params, f"{route_id}-{stage_id}-call")
        check(is_tool_error(evidence["denied"])
              and "APPROVAL_REQUIRED" in str(evidence["denied"])
              and evidence["physical_before"] == 0,
              f"{route_id}:{stage_id} approval is mandatory before execution")
        check(type(result) is GatewayResult
              and result.receipt.capability_id == capability_id
              and result.receipt.stage_id == stage_id
              and physical_tool.calls == 1
              and evidence["observation"].advanced,
              f"{route_id}:{stage_id} approved once and advanced the Stage")

        restored = StageRuntime.restore(
            RunState.from_json(evidence["durable"]),
            capabilities=capabilities,
            workflows=workflows,
            sections={},
            snapshot_hash="stage-gateway-test",
        )
        retained = (
            restored is not None
            and bool(restored.gateway_artifacts)
            and bool(restored.gateway_idempotency)
            and bool(restored.gateway_receipts)
        )
        check(retained,
              f"{route_id}:{stage_id} keeps artifacts/idempotency/receipts after restore")

        adopting = _stage_at(
            route_id, workflow, capabilities, stage_id)
        adopting.apply_state(RunState.from_json(evidence["durable"]))
        check(
            bool(adopting.gateway_artifacts)
            and bool(adopting.gateway_idempotency)
            and bool(adopting.gateway_receipts),
            f"{route_id}:{stage_id} apply_state adopts stores instead of erasing them",
        )

        rewound = _stage_at(
            route_id, workflow, capabilities, stage_id,
            stores=RunState.from_json(evidence["durable"]))
        replay = await rewound.tool_registry(
            tools, user_id="u").execute(tool_name, params)
        check(isinstance(replay, GatewayResult)
              and replay.receipt == result.receipt
              and physical_tool.calls == 1,
              f"{route_id}:{stage_id} canonical replay after restore is cached")

        # Claim persisted, crash before physical call.
        claim_stage = _stage_at(
            route_id, workflow, capabilities, stage_id)
        claim_registry = claim_stage.tool_registry(tools, user_id="u")
        physical_tool.calls = 0
        saved_claim: dict = {}

        async def crash_claim() -> None:
            state = RunState()
            claim_stage.apply_state(state)
            saved_claim.clear()
            saved_claim.update(state.to_json())
            raise SimulatedCrash("claim-before-physical")

        claim_stage.persist_callback = crash_claim
        approval = _approval_key(claim_registry, tool_name, params)
        try:
            with use_gateway_call_id(f"{route_id}-{stage_id}-claim"):
                with use_gateway_approvals([approval]):
                    await claim_registry.execute(tool_name, params)
            crashed = False
        except SimulatedCrash:
            crashed = True
        claim_restored = StageRuntime.restore(
            RunState.from_json(saved_claim),
            capabilities=capabilities,
            workflows=workflows,
            sections={},
            snapshot_hash="stage-gateway-test",
        )
        async def noop() -> None:
            return None
        claim_restored.persist_callback = noop
        claim_replay = await claim_restored.tool_registry(
            tools, user_id="u").execute(tool_name, params)
        check(crashed and is_tool_error(claim_replay)
              and "GATEWAY_OUTCOME_UNKNOWN" in str(claim_replay)
              and physical_tool.calls == 0,
              f"{route_id}:{stage_id} claimed crash never executes twice")

        # Physical effect happened, completed state did not persist.
        effect_stage = _stage_at(
            route_id, workflow, capabilities, stage_id)
        effect_registry = effect_stage.tool_registry(tools, user_id="u")
        physical_tool.calls = 0
        saved_effect: dict = {}
        flush_n = {"n": 0}

        async def crash_effect() -> None:
            flush_n["n"] += 1
            if flush_n["n"] == 1:
                state = RunState()
                effect_stage.apply_state(state)
                saved_effect.clear()
                saved_effect.update(state.to_json())
                return
            raise SimulatedCrash("side-effect-before-complete")

        effect_stage.persist_callback = crash_effect
        approval = _approval_key(effect_registry, tool_name, params)
        try:
            with use_gateway_call_id(f"{route_id}-{stage_id}-effect"):
                with use_gateway_approvals([approval]):
                    await effect_registry.execute(tool_name, params)
            crashed = False
        except SimulatedCrash:
            crashed = True
        effect_restored = StageRuntime.restore(
            RunState.from_json(saved_effect),
            capabilities=capabilities,
            workflows=workflows,
            sections={},
            snapshot_hash="stage-gateway-test",
        )
        effect_restored.persist_callback = noop
        effect_replay = await effect_restored.tool_registry(
            tools, user_id="u").execute(tool_name, params)
        check(crashed and is_tool_error(effect_replay)
              and "GATEWAY_OUTCOME_UNKNOWN" in str(effect_replay)
              and physical_tool.calls == 1,
              f"{route_id}:{stage_id} side-effect crash stays at-most-once")

        # Result and artifact tampering fail closed.
        tamper_state = RunState.from_json(evidence["durable"])
        tamper_stage = _stage_at(
            route_id, workflow, capabilities, stage_id, stores=tamper_state)
        tamper_stage.gateway_artifacts[
            result.receipt.artifact_id]["data"]["tampered"] = True
        tamper_obs = tamper_stage.observe(
            [SimpleNamespace(id=result.receipt.call_id, name=tool_name)],
            {result.receipt.call_id: result},
        )

        payload = json.loads(str(result))
        payload["tampered"] = True
        payload_stage = _stage_at(
            route_id, workflow, capabilities, stage_id,
            stores=RunState.from_json(evidence["durable"]))
        payload_obs = payload_stage.observe(
            [SimpleNamespace(id=result.receipt.call_id, name=tool_name)],
            {result.receipt.call_id: GatewayResult(
                json.dumps(payload), receipt=result.receipt)},
        )
        check(not tamper_obs.advanced and not payload_obs.advanced,
              f"{route_id}:{stage_id} receipt/result/artifact tamper blocks advance")


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="stage-gateway-state-"):
        await _case_tests()
    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
