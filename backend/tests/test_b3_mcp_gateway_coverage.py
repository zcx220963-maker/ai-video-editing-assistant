# -*- coding: utf-8 -*-
"""D055 B3 real Storyline MCP coverage and Stage Gateway tests."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.agent import Agent, AgentConfig  # noqa: E402
from agent_framework.context import ContextBuilder, DEFAULT_SYSTEM_PROMPT  # noqa: E402
from agent_framework.identity import use_identity  # noqa: E402
from agent_framework.llm import ScriptedLLM  # noqa: E402
from agent_framework.mq import InMemoryMessageQueue  # noqa: E402
from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, GatewayTool, StageRuntime, WorkflowRegistry,
)
from agent_framework.registries.contracts import (  # noqa: E402
    StageSpec, WorkflowSpec,
)
from agent_framework.registries.gateway import (  # noqa: E402
    GatewayResult, PreviewSystemGateway, gateway_approval_key, use_gateway_approvals,
    use_gateway_call_id, use_gateway_run_state,
)
from agent_framework.run_state import RunState  # noqa: E402
from agent_framework.server import create_app  # noqa: E402
from agent_framework.session import SessionManager  # noqa: E402
from agent_framework.storage import build_storage, ref_key  # noqa: E402
from agent_framework.tool import ToolError, ToolRegistry, is_tool_error  # noqa: E402
from agent_framework.tool_gateway_mcp_coverage import (  # noqa: E402
    BUSINESS_PREDICATES, DEFAULT_MCP_CAPABILITIES, DEFAULT_MCP_COVERAGE,
    PREVIEW_TOOLS, SAFE_PROBES, _specs_by_tool, build_static_mcp_coverage,
    business_success, install_b3_mcp_gateway, probe_mcp_server,
    selected_mcp_names, validate_mcp_coverage, write_mcp_capability_file,
    write_report,
)
from agent_framework.tools.mcp import (  # noqa: E402
    MCPServerConfig, connect_server, register_mcp_tools,
)

BACKEND = Path(__file__).resolve().parents[1]
_checks = 0
_fails = 0

CONTROLLED_PROBES: dict[str, dict[str, Any]] = {
    "load_media": {"material_ids": ["matb3vid"]},
    "split_shots": {},
    "understand_clips": {},
    "asr": {},
    "correct_transcript": {
        "corrections": [{"id": "asr-0", "text": "修正后的测试字幕"}],
    },
    "speech_rough_cut": {},
    "filter_clips": {"keep_clips": ["m0_s0"]},
    "group_clips": {
        "custom_groups": [{
            "group_id": "group_0001",
            "clips": ["m0_s0"],
            "summary": "fixture group",
        }],
    },
    "generate_ai_transition": {"styles": ["fade"]},
    "script_template_rec": {"template_id": "tpl_vlog_3act"},
    "generate_script": {
        "custom_script": {
            "title": "fixture script",
            "group_scripts": [{
                "group_id": "group_0001",
                "raw_text": "第一句测试文案。第二句测试文案。",
            }],
        },
    },
    "generate_voiceover": {},
    "transition_rec": {
        "custom_transitions": [{"group_id": "group_0001", "style": "fade"}],
    },
    "text_rec": {
        "custom_styles": [{"group_id": "group_0001", "style": "subtitle_clean"}],
    },
    "select_BGM": {"query": "fixture"},
    "plan_timeline": {},
    "plan_timeline_pro": {},
    "plan_timeline_ai_transition": {},
    "plan_short_film": {
        "prompt": "fixture short film topic",
        "seconds": 3,
        "aspect": "landscape",
    },
    "write_short_shots": {
        "scenes": {
            "title": "fixture short",
            "tone": (
                "near-black #0b1620 background, cool white and cyan, "
                "off-center instrument composition, vector strokes"
            ),
            "motif": "clock",
            "motif_bridge": False,
            "caption": {
                "size": 0.045,
                "at": "lower",
                "color": "#F2F5F8",
                "scrim": 0,
            },
            "fx": ["grain"],
            "shots": [
                {
                    "sec": 1.0,
                    "text": "fixture one",
                    "plate": "draw a vector clock",
                    "transition": "cut",
                },
                {
                    "sec": 1.0,
                    "text": "fixture two",
                    "plate": "draw a vector waveform",
                    "transition": "cut",
                },
                {
                    "sec": 1.0,
                    "text": "fixture three",
                    "plate": "draw a vector dot",
                    "transition": "cut",
                },
            ],
            "coverage": [],
        },
        "seconds": 3,
        "voice": False,
        "preview": False,
    },
    "render_short_film": {"film_id": "b3shortfilm"},
    "render_video": {
        "timeline": {
            "width": 320,
            "height": 180,
            "fps": 10,
            "duration": 0.8,
            "events": [{
                "path": "obj:fixture/media.mp4",
                "start": 0.0,
                "end": 0.8,
                "src_start": 0.0,
                "src_end": 0.8,
            }],
            "audio_events": [],
            "subtitles": [{
                "text": "base subtitle",
                "start": 0.0,
                "end": 0.8,
                "style": "subtitle_clean",
            }],
        },
        "render_mode": "ffmpeg",
        "wait_sec": 30,
    },
    "patch_video": {
        "base_artifact_id": "b3renderbase",
        "edits": [{
            "pointer": "/subtitles/0/text",
            "value": "patched subtitle",
        }],
    },
    "render_web": {
        "url": "__B3_WEB_URL__",
        "duration_sec": 0.5,
        "fps": 2,
        "width": 320,
        "height": 180,
        "title": "fixture web",
    },
    "search_media": {"query": ""},
    "dag_contract": {},
    "read_node_history": {"key": "fixture_note"},
    "render_status": {},
    "check_film": {
        "shots": [{
            "id": "s01",
            "code": (
                'export default () => <AbsoluteFill '
                'style={{backgroundColor:"#0b1620",color:"#ffffff"}}>'
                "<svg/><div>fixture</div></AbsoluteFill>"
            ),
            "text": "fixture 2026",
            "subject": "fixture clock",
            "subject_channel": "vector",
        }],
    },
    "check_shot_code": {
        "code": (
            'export default () => <AbsoluteFill '
            'style={{backgroundColor:"#0b1620",color:"#ffffff"}}>'
            "<svg/><div>fixture</div></AbsoluteFill>"
        ),
    },
    "preview_shot": {
        "code": (
            'export default () => <AbsoluteFill '
            'style={{backgroundColor:"#0b1620",color:"#ffffff"}}>'
            "<svg/><div>fixture</div></AbsoluteFill>"
        ),
    },
    "preview_voice": {
        "voice": "zh-CN-XiaoxiaoNeural",
        "rate": "+0%",
    },
    "preview_caption": {},
}

CONTROLLED_ARTIFACTS: dict[str, str] = {
    "generate_ai_transition": "b3transition",
    "write_short_shots": "b3short",
    "render_short_film": "b3short",
    "render_video": "b3renderbase",
    "patch_video": "b3patch",
    "render_web": "b3web",
}


def _controlled_probes(web_url: str) -> dict[str, dict[str, Any]]:
    probes = copy.deepcopy(CONTROLLED_PROBES)
    probes["render_web"]["url"] = web_url
    return probes


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def _has(errors: list[str], code: str) -> bool:
    return any(str(item).startswith(code) or f": {code}" in str(item)
               for item in errors)


def _free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _write_server_config(root: Path, port: int) -> Path:
    path = root / "storyline.toml"
    path.write_text(
        f"""
[local_mcp_server]
server_name = "storyline"
port = {port}
path = "/mcp"
json_response = true
stateless_http = false
timeout = 120

[storage]
backend = "memory"
workspace_root = "{(root / 'workspace').as_posix()}"
cache_root = "{(root / 'cache').as_posix()}"
""",
        encoding="utf-8",
    )
    return path


async def _wait_port(port: int, process: subprocess.Popen) -> bool:
    for _ in range(100):
        if process.poll() is not None:
            return False
        sock = socket.socket()
        sock.settimeout(0.2)
        try:
            sock.connect(("127.0.0.1", port))
            return True
        except OSError:
            await asyncio.sleep(0.2)
        finally:
            sock.close()
    return False


async def _stage_receipt_proof(server_url: str) -> None:
    config = MCPServerConfig(
        name="storyline", type="streamableHttp", url=server_url,
        enabled_tools=["search_media"], tool_timeout=30,
    )
    client = await connect_server(config)
    calls = {"n": 0}
    original = client.call_tool

    async def counted(name, arguments, timeout):
        calls["n"] += 1
        return await original(name, arguments, timeout)

    client.call_tool = counted  # type: ignore[method-assign]
    try:
        registry = ToolRegistry()
        await register_mcp_tools(
            registry, client, config, name_prefix=False, timeout=30)
        selected = selected_mcp_names()
        specs, issues = _specs_by_tool(selected)
        check(not issues, "MCP Capability catalog maps every selected tool once")
        capabilities = CapabilityRegistry(
            registry, {spec.id: spec for spec in specs.values()})
        install = install_b3_mcp_gateway(registry, capabilities)
        check("search_media" in install["installed"],
              "real search_media binding is wrapped by B3 Gateway")

        workflow = WorkflowSpec(
            id="b3_stage_probe", skill="short_video_skill", version=1,
            stages=(StageSpec(
                id="probe", section="probe",
                capabilities=("storyline.search_media",),
                produces=("output",),
                completion_tool="storyline.search_media",
            ),),
        )
        stage = StageRuntime(
            route_id="b3_probe", workflow=workflow,
            capabilities=capabilities, sections={"probe": "probe"},
        )
        tool_registry = stage.tool_registry(registry, user_id="u")
        tool = tool_registry.get("search_media")
        check(isinstance(tool, GatewayTool), "MCP Stage exposes GatewayTool")

        denied = await tool.execute(query="")
        check(is_tool_error(denied)
              and "APPROVAL_REQUIRED" in str(denied)
              and calls["n"] == 0,
              "MCP Stage write approval rejects before physical call")

        state = RunState()

        async def persist() -> None:
            stage.apply_state(state)
            state.to_json()

        stage.persist_callback = persist
        params = {"query": ""}
        approval = gateway_approval_key("search_media", params)
        with use_gateway_run_state(state, persist):
            with use_gateway_call_id("b3-stage-call"):
                with use_gateway_approvals([approval]):
                    result = await tool_registry.execute("search_media", params)
        observation = stage.observe(
            [SimpleNamespace(id="b3-stage-call", name="search_media")],
            {"b3-stage-call": result},
        )
        stage.apply_state(state)
        check(type(result) is GatewayResult
              and result.receipt.capability_id == "storyline.search_media"
              and result.receipt.result_digest
              and result.receipt.artifact_digest
              and observation.advanced
              and calls["n"] == 1,
              "MCP Stage completion uses receipt/result/artifact digests")

        restored = StageRuntime.restore(
            RunState.from_json(state.to_json()),
            capabilities=capabilities,
            workflows=WorkflowRegistry({
                "short_video_skill:b3_stage_probe": workflow}),
            sections={"probe": "probe"},
            snapshot_hash="b3",
        )
        replay_stage = StageRuntime(
            route_id="b3_probe", workflow=workflow,
            capabilities=capabilities, sections={"probe": "probe"},
            gateway_artifacts=restored.gateway_artifacts,
            gateway_idempotency=restored.gateway_idempotency,
            gateway_receipts=restored.gateway_receipts,
        )
        replay = await replay_stage.tool_registry(
            registry, user_id="u").execute("search_media", params)
        check(isinstance(replay, GatewayResult)
              and replay.receipt == result.receipt
              and calls["n"] == 1,
              "restored MCP Stage replays from receipt without second physical call")

    finally:
        await client.close()


async def _put_bytes(storage, key: str, data: bytes, content_type: str) -> None:
    async def chunks():
        yield data

    await storage.objects.put(key, chunks(), content_type=content_type)


async def _preview_gateway_proof(
    server_url: str,
    root: Path,
) -> None:
    config = MCPServerConfig(
        name="storyline",
        type="streamableHttp",
        url=server_url,
        enabled_tools=selected_mcp_names(),
        tool_timeout=90,
    )
    client = await connect_server(config)
    calls: dict[str, int] = {"preview_voice": 0, "preview_caption": 0}
    original = client.call_tool

    async def counted(name, arguments, timeout):
        if name in calls:
            calls[name] += 1
        return await original(name, arguments, timeout)

    client.call_tool = counted  # type: ignore[method-assign]
    try:
        registry = ToolRegistry()
        await register_mcp_tools(
            registry, client, config, name_prefix=False, timeout=90)
        selected = selected_mcp_names()
        specs, issues = _specs_by_tool(selected)
        check(not issues, "preview proof maps every MCP Capability")
        capabilities = CapabilityRegistry(
            registry, {spec.id: spec for spec in specs.values()})
        audit_path = root / "system-gateway-audit.jsonl"
        install = install_b3_mcp_gateway(
            registry,
            capabilities,
            system_audit_path=audit_path,
        )
        check(
            all(isinstance(registry.get(name), GatewayTool)
                for name in PREVIEW_TOOLS),
            "both preview tools are wrapped for the Agent path",
        )

        storage = build_storage(
            "memory",
            cache_root=root / "preview-cache",
            workspace_root=root / "preview-ws",
        )
        agent = Agent(
            llm=ScriptedLLM(steps=[("answer", "ok")]),
            registry=registry,
            context_builder=ContextBuilder(DEFAULT_SYSTEM_PROMPT),
            config=AgentConfig(max_iterations=1),
            session_manager=SessionManager(storage),
            storage=storage,
        )
        agent.b3_preview_gateway = install["preview_gateway"]

        voice_tool = registry.get("preview_voice")
        caption_tool = registry.get("preview_caption")
        before_voice = calls["preview_voice"]
        denied_voice = await voice_tool.execute(
            voice="zh-CN-XiaoxiaoNeural", rate="+0%")
        check(
            is_tool_error(denied_voice)
            and "APPROVAL_REQUIRED" in str(denied_voice)
            and calls["preview_voice"] == before_voice,
            "Agent preview_voice path requires approval before physical call",
        )
        before_caption = calls["preview_caption"]
        denied_caption = await caption_tool.execute()
        check(
            is_tool_error(denied_caption)
            and "APPROVAL_REQUIRED" in str(denied_caption)
            and calls["preview_caption"] == before_caption,
            "Agent preview_caption path requires approval before physical call",
        )

        state = RunState()

        async def flush() -> None:
            return None

        voice_params = {
            "voice": "zh-CN-XiaoxiaoNeural",
            "rate": "+0%",
        }
        caption_params = {}
        voice_approval = gateway_approval_key("preview_voice", voice_params)
        caption_approval = gateway_approval_key("preview_caption", caption_params)
        with use_identity("agent-user", "agent-conv"):
            with use_gateway_run_state(state, flush):
                with use_gateway_call_id("preview-agent-voice"):
                    with use_gateway_approvals([voice_approval]):
                        voice_result = await voice_tool.execute(**voice_params)
                with use_gateway_call_id("preview-agent-caption"):
                    with use_gateway_approvals([caption_approval]):
                        caption_result = await caption_tool.execute()
        check(
            isinstance(voice_result, GatewayResult)
            and isinstance(caption_result, GatewayResult)
            and calls["preview_voice"] == before_voice + 1
            and calls["preview_caption"] == before_caption + 1,
            "approved Agent preview calls execute once through Gateway",
        )

        voice_payload = json.loads(str(voice_result))
        caption_payload = json.loads(str(caption_result))
        voice_key = ref_key(voice_payload.get("ref"))
        caption_key = ref_key(
            (caption_payload.get("stills") or [{}])[0].get("ref"))
        check(bool(voice_key and caption_key),
              "real MCP preview receipts contain auditable object references")
        await _put_bytes(
            storage, voice_key, b"fixture-voice", "audio/mpeg")
        await _put_bytes(
            storage, caption_key, b"fixture-caption", "image/jpeg")

        app = create_app(agent, InMemoryMessageQueue(), storage=storage)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test",
            ) as http:
                registered = (
                    await http.post("/register", json={})
                ).json()
                headers = {
                    "Authorization": f"Bearer {registered['token']}",
                }
                voice_response = await http.get(
                    "/tts/preview",
                    params={
                        "voice": "zh-CN-XiaoxiaoNeural",
                        "rate": "+0%",
                    },
                    headers=headers,
                )
                caption_response = await http.get(
                    "/motion/caption-preview",
                    headers=headers,
                )
        check(
            voice_response.status_code == 200
            and voice_response.json().get("gateway_receipt", {}).get(
                "capability_id") == "storyline.preview_voice",
            f"preview_voice endpoint returns audited Gateway receipt: "
            f"{voice_response.status_code} {voice_response.text[:180]}",
        )
        check(
            caption_response.status_code == 200
            and caption_response.json().get("gateway_receipt", {}).get(
                "capability_id") == "storyline.preview_caption",
            f"preview_caption endpoint returns audited Gateway receipt: "
            f"{caption_response.status_code} {caption_response.text[:180]}",
        )
        check(
            calls["preview_voice"] == before_voice + 2
            and calls["preview_caption"] == before_caption + 2,
            "UI endpoints execute once through the system Gateway",
        )
        check(
            audit_path.is_file()
            and len(audit_path.read_text(encoding="utf-8").splitlines()) >= 2,
            "system Gateway writes durable audit records",
        )
        audit_snapshot = install["system_gateway"].audit_snapshot(
            user_id=registered["user_id"],
            conversation_id="__preview__",
        )
        check(
            audit_snapshot["audit_durable"] is True
            and audit_snapshot["idempotency_durable"] is False
            and audit_snapshot["policy"]
            == "system-only; process-local idempotency",
            "system Gateway declares durable audit and process-local idempotency",
        )
    finally:
        await client.close()


def _negative_tests(report: dict) -> None:
    def errors_for(mutator) -> list[str]:
        document = copy.deepcopy(report)
        mutator(document)
        return validate_mcp_coverage(document)

    baseline_errors = validate_mcp_coverage(report)
    check(baseline_errors == [], f"committed B3 report validates: {baseline_errors}")

    fully_names = set(report["fully_migrated"])
    first_fully_name = next(
        (row["canonical_name"] for row in report["entries"]
         if row["canonical_name"] in fully_names),
        report["entries"][0]["canonical_name"],
    )

    def fully_row(document: dict) -> dict:
        return next(
            row for row in document["entries"]
            if row["canonical_name"] == first_fully_name
        )

    def fully_sample(document: dict) -> dict:
        return next(
            row for row in document["samples"]
            if row.get("tool") == first_fully_name
            and row.get("status") == "business_success"
        )

    cases = {
        "missing": lambda d: d["entries"].pop(),
        "extra": lambda d: d["entries"].append({
            **copy.deepcopy(d["entries"][0]),
            "canonical_name": "native_impostor",
        }),
        "duplicate": lambda d: d["entries"].__setitem__(
            -1, copy.deepcopy(d["entries"][0])),
        "wrong_binding_server": lambda d: d["entries"][0].__setitem__(
            "binding_server", "other"),
        "wrong_binding_tool": lambda d: d["entries"][0].__setitem__(
            "binding_tool", "other_tool"),
        "wrong_schema": lambda d: d["entries"][0].__setitem__(
            "input_schema_digest", "0" * 64),
        "wrong_policy": lambda d: d["entries"][0].__setitem__(
            "policy", {"scope": "wrong"}),
        "wrong_read_only": lambda d: d["entries"][0].__setitem__(
            "read_only", True),
        "wrong_approval": lambda d: d["entries"][0].__setitem__(
            "approval", "none"),
        "wrong_business_predicate": lambda d: d["entries"][0].__setitem__(
            "business_predicate", "not the contract"),
        "native_replacement": lambda d: d["entries"][0].update({
            "source_type": "native", "mcp_server": "", "mcp_tool": "",
            "binding_kind": "native"}),
        "malformed_row": lambda d: d["entries"].append("bad-row"),
        "forged_fully_preview": lambda d: (
            d["fully_migrated"].append("preview_voice"),
            d.__setitem__("fully_migrated_count",
                          len(d["fully_migrated"])),
        ),
        "forged_fully_count": lambda d: d.__setitem__(
            "fully_migrated_count", 32),
        "forged_mapped_count": lambda d: d.__setitem__("mapped_count", 66),
        "forged_installed_count": lambda d: d.__setitem__(
            "gateway_installed_count", 32),
        "preview_unwrapped": lambda d: next(
            row for row in d["entries"]
            if row["canonical_name"] == "preview_voice"
        ).__setitem__("gateway_installed", False),
        "preview_gateway_missing": lambda d: d.__setitem__(
            "preview_system_gateway", []),
        "system_endpoint_tools_missing": lambda d: d.__setitem__(
            "system_endpoint_tools", []),
        "system_gateway_policy_tamper": lambda d: d[
            "system_gateway_policy"].__setitem__("idempotency", "durable"),
        "binding_unresolved": lambda d: d["entries"][0].__setitem__(
            "binding_resolved", False),
        "not_live": lambda d: d.__setitem__("generated_from_live", False),
        "live_count_forged": lambda d: d["live_probe"].__setitem__(
            "binding_resolved_count", 0),
        "approval_sample_missing": lambda d: d.__setitem__("samples", []),
        "transport_false_but_executed": lambda d: fully_row(d).__setitem__(
            "transport_verified", False),
        "business_false_but_fully": lambda d: fully_row(d).__setitem__(
            "business_success", False),
        "business_success_without_transport": lambda d: fully_row(d).update({
            "transport_verified": False,
            "business_success": True,
            "sample_status": "business_success",
        }),
        "zero_physical_but_executed": lambda d: fully_row(d).__setitem__(
            "physical_calls", 0),
        "failed_sample_claimed_success": lambda d: fully_row(d).__setitem__(
            "sample_status", "business_failure"),
        "approval_not_denied": lambda d: fully_row(d).__setitem__(
            "approval_denied", False),
        "approval_denied_physical_nonzero": lambda d: fully_row(d).__setitem__(
            "approval_denied_physical_calls", 1),
        "replay_not_verified": lambda d: fully_row(d).__setitem__(
            "replay_verified", False),
        "replay_physical_nonzero": lambda d: fully_row(d).__setitem__(
            "replay_physical_calls", 1),
        "sample_receipt_missing": lambda d: fully_sample(d).__setitem__(
            "receipt", None),
        "sample_result_digest_missing": lambda d: fully_sample(d).__setitem__(
            "result_digest", ""),
        "sample_artifact_digest_mismatch": lambda d: fully_sample(d).__setitem__(
            "artifact_digest", "0" * 64),
    }
    for label, mutator in cases.items():
        errors = errors_for(mutator)
        check(bool(errors), f"coverage negative rejects {label}")

    no_object = validate_mcp_coverage([])
    check(_has(no_object, "mcp_coverage_report_not_object"),
          "non-object MCP report is rejected without traceback")


def _business_predicate_tests() -> None:
    selected = selected_mcp_names()
    check(set(BUSINESS_PREDICATES) == set(selected),
          "every canonical MCP tool has one explicit business predicate")
    cases = [
        ("check_film", {"verdict": "undetermined", "shots": 1}),
        ("check_film", {"verdict": "green", "shots": 0}),
        ("check_shot_code", {"verdict": "undetermined"}),
        ("patch_video", {"render": {"status": "failed"}, "output": None}),
        ("render_status", {"render": {"status": "none"}}),
        ("search_media", {"output": {"found": []}}),
        ("preview_voice", {"ref": ""}),
        ("preview_caption", {"stills": []}),
        ("read_node_history", {"payload": {}}),
        ("asr", {"output": {"asr_segments": []}}),
    ]
    for tool, payload in cases:
        ok, reason = business_success(tool, payload)
        check(not ok and bool(reason),
              f"business predicate rejects non-success: {tool}/{reason}")

    positives = [
        ("check_film", {"verdict": "green", "shots": 1}),
        ("check_shot_code", {"verdict": "green"}),
        ("patch_video", {
            "render": {"status": "done", "object_key": "obj:renders/a.mp4"},
            "output": {"ok": True},
        }),
        ("render_status", {
            "render": {"status": "done", "object_key": "obj:renders/a.mp4"},
        }),
        ("search_media", {"output": {"found": [{"material_id": "m1"}]}}),
        ("preview_voice", {"ref": "obj:voice/a.mp3"}),
        ("preview_caption", {"stills": [{"ref": "obj:caption/a.jpg"}]}),
        ("read_node_history", {"payload": {"ok": True}}),
    ]
    for tool, payload in positives:
        ok, reason = business_success(tool, payload)
        check(ok and bool(reason),
              f"business predicate accepts qualified success: {tool}/{reason}")


def _cli_check(path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [
            sys.executable, "-m",
            "agent_framework.tool_gateway_mcp_coverage",
            "check", "--output", str(path),
        ],
        cwd=BACKEND, env=env, text=True, capture_output=True, check=False,
    )


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    with tempfile.TemporaryDirectory(prefix="b3-mcp-") as raw:
        root = Path(raw)
        generated_path = root / "mcp_capabilities.json"
        write_mcp_capability_file(generated_path)
        first = generated_path.read_text(encoding="utf-8")
        write_mcp_capability_file(generated_path)
        second = generated_path.read_text(encoding="utf-8")
        committed = DEFAULT_MCP_CAPABILITIES.read_text(encoding="utf-8")
        check(first == second,
              "MCP capability generation is idempotent")
        check(first == committed,
              "committed MCP capability catalog matches generator")
        catalog = json.loads(first)
        generic = [
            row.get("id") for row in catalog.get("capabilities", [])
            if str(row.get("description") or "").startswith(
                "Storyline MCP capability:")
        ]
        check(not generic,
              f"MCP capabilities use task-specific descriptions（generic={generic}）")
        static = build_static_mcp_coverage()
        check(static["selected_count"] == 33
              and all(row["read_only"] is False
                      for row in static["entries"]),
              "static catalog selects 33 conservative MCP write contracts")

        port = _free_port()
        config = _write_server_config(root, port)
        log_path = root / "storyline.log"
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).with_name("b3_storyline_fixture.py")),
                    "--config",
                    str(config),
                ],
                cwd=BACKEND, stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                ready = await _wait_port(port, process)
                check(ready, "isolated real Storyline MCP server is listening")
                if not ready:
                    return 1
                server_url = f"http://127.0.0.1:{port}/mcp"
                web_url_file = root / "fixture_web_url.txt"
                if not web_url_file.is_file():
                    raise RuntimeError("B3 fixture web URL was not published")
                probes = _controlled_probes(
                    web_url_file.read_text(encoding="utf-8").strip()
                )
                simple_out = root / "runtime" / "simple"
                simple_out.mkdir(parents=True, exist_ok=True)
                os.environ["SIMPLE_OUT_DIR"] = str(simple_out)
                report = await probe_mcp_server(
                    server_url,
                    timeout=90,
                    sample_arguments=probes,
                    sample_artifacts=CONTROLLED_ARTIFACTS,
                )
                server_log_dump = os.environ.get(
                    "B3_DUMP_SERVER_LOG", "").strip()
                if server_log_dump:
                    shutil.copyfile(log_path, server_log_dump)
                dump = os.environ.get("B3_DUMP_REPORT", "").strip()
                if dump:
                    write_report(dump, report)
                check(report["selected_count"] == 33
                      and report["live_probe"]["tools_list_count"] == 33,
                      "real MCP tools/list exactly matches 33 canonical tools")
                check(report["live_probe"]["binding_resolved_count"] == 33
                      and all(row["binding_resolved"]
                              for row in report["entries"]),
                      "all 33 MCP tools resolve a real server/tool binding")
                check(report["gateway_installed_count"] == 33
                      and report["direct_endpoint_bypass"] == []
                      and set(report["preview_system_gateway"])
                      == set(PREVIEW_TOOLS),
                      "33 tools use B3 Gateway; previews use the system Gateway")
                check(all(row["physical_requires_approval"] is True
                          for row in report["entries"]),
                      "all 33 physical MCP tools remain approval-gated for Agent calls")
                blocked = {
                    row["canonical_name"] for row in report["entries"]
                    if not row["execution_verified"]
                }
                check(
                    set(report["fully_migrated"]) == set(CONTROLLED_PROBES),
                    "only qualified business-success samples are fully migrated",
                )
                check(
                    blocked == set(),
                    "no MCP tool remains blocked after the six real fixtures",
                )
                check(
                    all(
                        row["business_predicate"]
                        and row["transport_verified"]
                        and row["business_success"]
                        and row["execution_verified"]
                        and row["physical_calls"] == 1
                        and row["approval_denied"]
                        and row["approval_denied_physical_calls"] == 0
                        and row["replay_verified"]
                        and row["replay_physical_calls"] == 0
                        for row in report["entries"]
                        if row["canonical_name"] in CONTROLLED_PROBES
                    ),
                    "every fully migrated tool has transport, business and "
                    "physical-call evidence",
                )
                check(report["plan_short_film_decision"]["resolved"] is True
                      and report["plan_short_film_decision"][
                          "capability_read_only"] is False,
                      "plan_short_film B0 conflict follows real MCP contract")
                denied = next(
                    row for row in report["samples"]
                    if row["tool"] == "check_film"
                    and row["status"] == "approval_required")
                check(denied["structured"] is True
                      and denied["physical_calls"] == 0,
                      "controlled MCP write is denied before physical call")
                error_sample = next(
                    row for row in report["samples"]
                    if row["tool"] == "read_node_history"
                    and row["status"] == "structured_error")
                check(error_sample["structured"] is True,
                      "real MCP error maps to structured failure without leaks")

                report_path = root / "mcp-coverage.json"
                write_report(report_path, report)
                cli_ok = _cli_check(report_path)
                check(cli_ok.returncode == 0 and cli_ok.stderr == "",
                      f"live B3 report passes CLI check: {cli_ok.stdout[:100]}")
                _negative_tests(report)
                _business_predicate_tests()

                bad_json = root / "bad.json"
                bad_json.write_text("{bad-json", encoding="utf-8")
                bad_cli = _cli_check(bad_json)
                try:
                    bad_payload = json.loads(bad_cli.stdout)
                except ValueError:
                    bad_payload = {}
                check(bad_cli.returncode == 1
                      and bad_cli.stderr == ""
                      and bool(bad_payload.get("issues"))
                      and "Traceback" not in bad_cli.stdout,
                      "malformed B3 report JSON fails closed with issues")

                await _stage_receipt_proof(server_url)
                await _preview_gateway_proof(server_url, root)

                if os.environ.get("B3_WRITE_COMMITTED") == "1":
                    write_report(DEFAULT_MCP_COVERAGE, report)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
