# -*- coding: utf-8 -*-
"""D091 real storyboard envelope and Stage fail-closed verification."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.agent import AgentConfig, AgentOnceRun  # noqa: E402
from agent_framework.checkpoint import (  # noqa: E402
    CheckpointManager, STATUS_FAILED,
)
from agent_framework.context import ContextBuilder  # noqa: E402
from agent_framework.hooks import CompositeHook  # noqa: E402
from agent_framework.identity import use_identity  # noqa: E402
from agent_framework.llm import ScriptedLLM  # noqa: E402
from agent_framework.messages import ToolCall  # noqa: E402
from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, StageRuntime, WorkflowRegistry,
)
from agent_framework.registries.contracts import (  # noqa: E402
    CapabilitySpec, StageSpec, WorkflowSpec,
)
from agent_framework.registries.gateway import (  # noqa: E402
    GatewayResult, GatewayTool, gateway_approval_key,
    use_gateway_approvals, use_gateway_call_id,
)
from agent_framework.run_state import RunState  # noqa: E402
from agent_framework.session import Session  # noqa: E402
from agent_framework.storage import build_storage  # noqa: E402
from agent_framework.tool import Tool, ToolRegistry  # noqa: E402
from agent_framework.tool_gateway_mcp_coverage import (  # noqa: E402
    _specs_by_tool, install_b3_mcp_gateway, selected_mcp_names,
)
from agent_framework.tools.mcp import (  # noqa: E402
    MCPServerConfig, connect_server, register_mcp_tools,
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
    for _ in range(120):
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


def _short_video_workflow(capabilities: CapabilityRegistry):
    path = BACKEND / "examples" / "skills" / "short_video" / "workflow.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    skill = str(raw["name"])
    version = int(raw.get("version") or 1)
    workflow_id = "video_create_planned"
    spec = WorkflowSpec.from_dict(
        workflow_id, skill, raw["workflows"][workflow_id], version=version)
    WorkflowRegistry._validate_spec(spec, capabilities)
    specs = {f"{skill}:{spec.id}": spec}
    return WorkflowRegistry(specs)


async def _persist_noop() -> None:
    return None


async def _real_storyboard_envelope_check() -> None:
    with tempfile.TemporaryDirectory(prefix="d091-storyboard-") as raw:
        root = Path(raw)
        port = _free_port()
        config_path = _write_server_config(root, port)
        log_path = root / "storyline.log"
        log_file = log_path.open("w", encoding="utf-8", errors="replace")
        process = subprocess.Popen(
            [
                sys.executable,
                str(BACKEND / "tests" / "b3_storyline_fixture.py"),
                "--config",
                str(config_path),
            ],
            cwd=BACKEND,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        client = None
        try:
            ready = await _wait_port(port, process)
            check(ready, "isolated real Storyline FastMCP server is ready")
            if not ready:
                log_file.flush()
                print(log_path.read_text(encoding="utf-8", errors="replace"))
                return

            os.environ["NO_PROXY"] = (
                "127.0.0.1,localhost," + os.environ.get("NO_PROXY", ""))
            os.environ["no_proxy"] = os.environ["NO_PROXY"]
            os.environ["SIMPLE_OUT_DIR"] = str(root / "runtime" / "simple")
            selected = selected_mcp_names()
            config = MCPServerConfig(
                name="storyline",
                type="streamableHttp",
                url=f"http://127.0.0.1:{port}/mcp",
                enabled_tools=selected,
                tool_timeout=90,
            )
            client = await connect_server(config)
            master = ToolRegistry()
            await register_mcp_tools(
                master, client, config, name_prefix=False, timeout=90)
            specs, issues = _specs_by_tool(selected)
            check(not issues, f"real MCP capability specs resolved: {issues}")
            capability_map = {
                spec.id: spec for spec in specs.values()
            }
            # The focused test only enters plan_storyboard. These specs satisfy
            # the real workflow graph; their later-stage tools are not exposed.
            capability_map.update({
                "video.search": CapabilitySpec(
                    "video.search", "web_search", read_only=True),
                "video.create": CapabilitySpec(
                    "video.create", "make_short_video", read_only=False),
                "film.inspect": CapabilitySpec(
                    "film.inspect", "read_short_film", read_only=True),
            })
            capabilities = CapabilityRegistry(master, capability_map)
            install = install_b3_mcp_gateway(master, capabilities)
            check(
                len(install.get("installed") or ()) == 33,
                "real MCP Gateway installed all 33 Storyline tools",
            )
            workflows = _short_video_workflow(capabilities)
            workflow = workflows.get(
                "short_video_skill", "video_create_planned")
            stage = StageRuntime(
                route_id="video_create_planned",
                workflow=workflow,
                capabilities=capabilities,
                sections={},
                stage_id="plan_storyboard",
                snapshot_hash="d091-storyboard",
            )
            stage.persist_callback = _persist_noop
            registry = stage.tool_registry(master, user_id="d091")
            wrapped = registry.get("plan_short_film")
            check(
                isinstance(wrapped, GatewayTool)
                and wrapped.capability_id == "video.storyboard",
                "real plan_short_film is exposed through the video.storyboard Gateway",
            )

            params = {
                "prompt": "十秒测试分镜",
                "seconds": 3,
                "aspect": "landscape",
            }
            approval = gateway_approval_key(
                "plan_short_film",
                params,
                scope=stage.gateway_scope,
                capability_id="video.storyboard",
            )
            call_id = "d091-real-storyboard"
            with use_identity("d091", "storyboard"):
                with use_gateway_approvals([approval]):
                    with use_gateway_call_id(call_id):
                        result = await registry.execute(
                            "plan_short_film", params)
            check(
                type(result) is GatewayResult and not isinstance(result, dict),
                f"real plan_short_film returns a Gateway completion: {type(result)}",
            )
            payload = json.loads(str(result))
            output = payload.get("output")
            check(
                set(payload) == {"node", "artifact_id", "output"}
                and payload.get("node") == "plan_short_film"
                and isinstance(output, dict)
                and isinstance(output.get("shots"), list)
                and bool(output.get("shots")),
                f"real plan_short_film keeps the MCP envelope and non-empty shots: {payload}",
            )
            check(
                "plan" not in payload,
                "real MCP envelope is not masked by a fake top-level plan",
            )
            observation = stage.observe(
                [SimpleNamespace(
                    id=call_id,
                    name="plan_short_film",
                    arguments=params,
                )],
                {call_id: result},
            )
            check(
                observation.advanced
                and not observation.missing_outputs
                and not observation.failed_checks,
                f"real storyboard completes plan_storyboard: {observation}",
            )
            check(
                stage.stage_id == "confirm_storyboard",
                f"real storyboard advances to confirmation: {stage.stage_id}",
            )
            check(
                stage.stage_outputs.get("plan") == output
                and isinstance(stage.stage_outputs.get("plan_hash"), str)
                and len(stage.stage_outputs["plan_hash"]) == 64,
                "real output is mapped to plan and plan_hash is recorded",
            )
            artifact = stage.gateway_artifacts.get(result.receipt.artifact_id)
            check(
                isinstance(artifact, dict)
                and artifact.get("data") == payload
                and artifact.get("capability_id") == "video.storyboard",
                "Gateway artifact preserves the real storyboard envelope",
            )
        finally:
            if client is not None:
                await client.close()
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            log_file.close()


class StoryboardTool(Tool):
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls = 0

    @property
    def name(self) -> str:
        return "plan_short_film"

    @property
    def description(self) -> str:
        return "D091 storyboard contract fixture"

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {"prompt": {"type": "string"}},
            "required": [],
        }

    async def execute(self, **_kwargs) -> str:
        self.calls += 1
        return json.dumps(self.payload, ensure_ascii=False)


def _failure_workflow(artifact_map: dict[str, str]) -> WorkflowSpec:
    return WorkflowSpec(
        id="video_create_planned",
        skill="short_video_skill",
        version=1,
        stages=(
            StageSpec(
                "plan_storyboard",
                "plan",
                capabilities=("video.storyboard",),
                requires=("user_request",),
                produces=("plan",),
                artifact_map=artifact_map,
                completion_when={
                    "output.shots": "__nonempty_list__",
                },
                completion_tool="video.storyboard",
            ),
        ),
    )


async def _run_failure_case(
    label: str,
    payload: dict,
    artifact_map: dict[str, str],
) -> None:
    tool = StoryboardTool(payload)
    tools = ToolRegistry()
    tools.register(tool)
    # The test isolates the Stage contract. Production keeps video.storyboard
    # approval=required; this fixture has no human-approval interruption.
    spec = CapabilitySpec(
        "video.storyboard",
        "plan_short_film",
        read_only=False,
        approval="none",
        outputs=("output", "plan"),
        bindings=(),
    )
    capabilities = CapabilityRegistry(tools, {spec.id: spec})
    stage = StageRuntime(
        route_id="video_create_planned",
        workflow=_failure_workflow(artifact_map),
        capabilities=capabilities,
        sections={"plan": "fixture"},
    )
    storage = build_storage("memory")
    cp_mgr = CheckpointManager(storage)
    session = Session(user_id="d091", conversation_id=f"fail-{label}")
    llm = ScriptedLLM([
        ("tool", "plan_short_film", {"prompt": "fixture"}),
    ])
    once = AgentOnceRun(
        llm,
        tools,
        context_builder=ContextBuilder("BASE"),
        hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=4),
        checkpoint=cp_mgr,
    )
    out = await once.run(
        session,
        "我想让你帮我做一个10s的视频，速度要快，你有什么推荐的吗",
        registry=stage.tool_registry(tools, user_id="d091"),
        stage_runtime=stage,
        inquiry_read_only=False,
    )
    cp = await cp_mgr.awaiting_approval_for_session(session.session_id)
    if cp is None:
        rows = await cp_mgr.list_for_session(session.session_id)
        cp = await cp_mgr.load(rows[0]["run_id"]) if rows else None
    check(
        "ROUTE_STAGE_ARTIFACT_CONTRACT_FAILED" in out,
        f"{label}: returns a stable fail-closed error",
    )
    check(
        len(llm.calls) == 1,
        f"{label}: stops after one LLM round ({len(llm.calls)})",
    )
    check(
        tool.calls == 1,
        f"{label}: physical completion tool is called once ({tool.calls})",
    )
    check(
        stage.stage_id == "plan_storyboard"
        and not stage.completed_stages
        and not stage.stage_records,
        f"{label}: Stage does not advance or write a false completion record",
    )
    check(
        cp is not None and cp.status == STATUS_FAILED,
        f"{label}: checkpoint is failed ({getattr(cp, 'status', None)})",
    )


async def _fail_closed_contract_checks() -> None:
    valid_plan = {
        "title": "fixture",
        "shots": [{"sec": 1, "text": "one"}],
    }
    common = {
        "node": "plan_short_film",
        "artifact_id": "fixture-storyboard",
    }
    await _run_failure_case(
        "missing-plan",
        {
            **common,
            "output": {
                "shots": [{"id": "s1", "sec": 1}],
            },
        },
        {"plan": "output.plan"},
    )
    await _run_failure_case(
        "bad-shots",
        {
            **common,
            "output": {
                "plan": valid_plan,
                "shots": "not-a-list",
            },
        },
        {"plan": "output.plan"},
    )
    await _run_failure_case(
        "empty-shots",
        {
            **common,
            "output": {
                "plan": valid_plan,
                "shots": [],
            },
        },
        {"plan": "output.plan"},
    )
    await _run_failure_case(
        "mismatched-map",
        {
            **common,
            "output": {
                "plan": valid_plan,
                "shots": [{"id": "s1", "sec": 1}],
            },
        },
        {"plan": "output.not_the_plan"},
    )


async def _completed_receipt_recovery_check() -> None:
    payload = {
        "node": "plan_short_film",
        "artifact_id": "fixture-storyboard",
        "output": {
            "plan": {
                "title": "fixture",
                "shots": [{"sec": 1, "text": "one"}],
            },
            "shots": [],
        },
    }
    tool = StoryboardTool(payload)
    tools = ToolRegistry()
    tools.register(tool)
    spec = CapabilitySpec(
        "video.storyboard",
        "plan_short_film",
        read_only=False,
        approval="none",
        outputs=("output", "plan"),
        bindings=(),
    )
    capabilities = CapabilityRegistry(tools, {spec.id: spec})
    stage = StageRuntime(
        route_id="video_create_planned",
        workflow=_failure_workflow({"plan": "output.plan"}),
        capabilities=capabilities,
        sections={"plan": "fixture"},
    )
    stage.persist_callback = _persist_noop
    registry = stage.tool_registry(tools, user_id="d091")
    params = {"prompt": "fixture"}
    approval = gateway_approval_key(
        "plan_short_film",
        params,
        scope=stage.gateway_scope,
        capability_id=spec.id,
    )
    call_id = "d091-completed-before-observe"
    with use_gateway_approvals([approval]):
        with use_gateway_call_id(call_id):
            completed = await registry.execute("plan_short_film", params)
    check(
        type(completed) is GatewayResult and tool.calls == 1,
        "recovery fixture has one completed Gateway physical call",
    )
    state = RunState()
    stage.apply_state(state)
    check(
        bool(state.gateway_receipts)
        and bool(state.gateway_idempotency)
        and bool(state.gateway_artifacts),
        "completed receipt, idempotency and artifact survive before observe",
    )

    storage = build_storage("memory")
    cp_mgr = CheckpointManager(storage)
    session = Session(user_id="d091", conversation_id="d091-recovery")
    llm = ScriptedLLM([
        ("tool", "plan_short_film", params),
        ("answer", "THIS MUST NOT RUN"),
    ])
    once = AgentOnceRun(
        llm,
        tools,
        context_builder=ContextBuilder("BASE"),
        hooks=CompositeHook([]),
        config=AgentConfig(max_iterations=4),
        checkpoint=cp_mgr,
    )
    out = await once.run(
        session,
        "继续这条已完成的视频创作",
        registry=stage.tool_registry(tools, user_id="d091"),
        stage_runtime=stage,
        inquiry_read_only=False,
    )
    rows = await cp_mgr.list_for_session(session.session_id)
    cp = await cp_mgr.load(rows[0]["run_id"]) if rows else None
    check(
        "ROUTE_STAGE_ARTIFACT_CONTRACT_FAILED" in out,
        "completed receipt recovery fails closed on the Stage contract",
    )
    check(
        len(llm.calls) == 0 and tool.calls == 1,
        f"recovery never re-runs the model or physical tool "
        f"(llm={len(llm.calls)}, physical={tool.calls})",
    )
    check(
        cp is not None and cp.status == STATUS_FAILED,
        f"recovered checkpoint is failed ({getattr(cp, 'status', None)})",
    )


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print("=== D091 real FastMCP storyboard envelope ===")
    await _real_storyboard_envelope_check()
    print("\n=== D091 Stage contract failure is fail-closed ===")
    await _fail_closed_contract_checks()
    print("\n=== D091 completed receipt recovery is fail-closed ===")
    await _completed_receipt_recovery_check()
    print(f"\n{_checks - _fails}/{_checks} passed")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
