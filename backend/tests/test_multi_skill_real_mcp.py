# -*- coding: utf-8 -*-
"""D074 real FastMCP envelope and three-Skill golden-path verification."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, MultiSkillRuntime, SkillRouteStep, WorkflowRegistry,
)
from agent_framework.registries.contracts import WorkflowSpec  # noqa: E402
from agent_framework.registries.gateway import (  # noqa: E402
    gateway_approval_key, use_gateway_approvals, use_gateway_call_id,
)
from agent_framework.identity import use_identity  # noqa: E402
from agent_framework.skill import section_text  # noqa: E402
from agent_framework.tool import ToolRegistry, is_tool_error  # noqa: E402
from agent_framework.tool_gateway_mcp_coverage import (  # noqa: E402
    _specs_by_tool, install_b3_mcp_gateway, selected_mcp_names,
)
from agent_framework.tools.mcp import (  # noqa: E402
    MCPServerConfig, connect_server, register_mcp_tools,
)


BACKEND = Path(__file__).resolve().parents[1]
_checks = 0
_fails = 0
TEST_VERSION = "D082"
EXPECTED_CHECKS = 45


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


def _workflow_registry(capabilities: CapabilityRegistry) -> WorkflowRegistry:
    specs: dict[str, WorkflowSpec] = {}
    for folder in (
        "highlight_extraction",
        "subtitle_imitation",
        "default_editing_workflow",
    ):
        path = BACKEND / "examples" / "skills" / folder / "workflow.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        skill = str(raw["name"])
        version = int(raw.get("version") or 1)
        for workflow_id, row in raw["workflows"].items():
            spec = WorkflowSpec.from_dict(
                str(workflow_id), skill, row, version=version)
            WorkflowRegistry._validate_spec(spec, capabilities)
            specs[f"{skill}:{spec.id}"] = spec
    return WorkflowRegistry(specs)


def _sections() -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for skill, folder in (
        ("highlight_extraction_skill", "highlight_extraction"),
        ("subtitle_imitation_skill", "subtitle_imitation"),
        ("default_editing_workflow_skill", "default_editing_workflow"),
    ):
        body = (
            BACKEND / "examples" / "skills" / folder / "SKILL.md"
        ).read_text(encoding="utf-8")
        section = {
            "highlight_extraction_skill": "highlight-extraction",
            "subtitle_imitation_skill": "subtitle-imitation",
            "default_editing_workflow_skill": "default-editing",
        }[skill]
        text = section_text(body, section)
        if text is None:
            raise AssertionError(f"missing real skill section {skill}/{section}")
        result[skill] = {section: text}
    return result


async def _persist_noop() -> None:
    return None


async def _call(
    runtime: MultiSkillRuntime,
    master: ToolRegistry,
    name: str,
    params: dict,
    suffix: str,
    *,
    expect_advance: bool,
):
    registry = runtime.tool_registry(master, user_id="u")
    check(name in registry.tool_names,
          f"{runtime.current_skill} exposes {name}")
    registered = registry.get(name)
    capability_id = str(getattr(registered, "capability_id", "") or "")
    approval = gateway_approval_key(
        name, params, scope=runtime.gateway_scope,
        capability_id=capability_id,
    )
    call_id = f"real-{suffix}"
    with use_identity("b3", "fixture"):
        with use_gateway_approvals([approval]):
            with use_gateway_call_id(call_id):
                result = await registry.execute(name, params)
    check(not is_tool_error(result), f"{name} physical call succeeded: {result}")
    observation = runtime.observe(
        [SimpleNamespace(id=call_id, name=name, arguments=params)],
        {call_id: result},
    )
    check(
        observation.advanced is expect_advance,
        f"{name} advance={observation.advanced}, expected={expect_advance}",
    )
    return result


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    with tempfile.TemporaryDirectory(prefix="multi-skill-real-") as raw:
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
                print(log_path.read_text(encoding="utf-8", errors="replace"))
                return 1
            os.environ["NO_PROXY"] = (
                "127.0.0.1,localhost," + os.environ.get("NO_PROXY", ""))
            os.environ["no_proxy"] = os.environ["NO_PROXY"]
            os.environ["SIMPLE_OUT_DIR"] = str(root / "runtime" / "simple")
            server_url = f"http://127.0.0.1:{port}/mcp"
            selected = selected_mcp_names()
            config = MCPServerConfig(
                name="storyline",
                type="streamableHttp",
                url=server_url,
                enabled_tools=selected,
                tool_timeout=90,
            )
            client = await connect_server(config)
            master = ToolRegistry()
            await register_mcp_tools(
                master, client, config, name_prefix=False, timeout=90)
            specs, issues = _specs_by_tool(selected)
            check(not issues, f"real MCP capability specs resolved: {issues}")
            capabilities = CapabilityRegistry(
                master, {spec.id: spec for spec in specs.values()})
            install = install_b3_mcp_gateway(master, capabilities)
            check(
                install.get("installed_count") == 33
                or len(install.get("installed") or ()) == 33,
                "real MCP Gateway installed all 33 tools",
            )
            workflows = _workflow_registry(capabilities)
            steps = [
                SkillRouteStep(
                    "highlight_extraction_skill",
                    "highlight_extraction", 1),
                SkillRouteStep(
                    "subtitle_imitation_skill",
                    "subtitle_imitation", 1),
                SkillRouteStep(
                    "default_editing_workflow_skill",
                    "default_editing", 1),
            ]
            runtime = MultiSkillRuntime(
                steps=steps,
                workflows=workflows,
                capabilities=capabilities,
                sections_by_skill=_sections(),
                snapshot_hash="real-mcp-test",
                confidence=0.95,
            )
            runtime.persist_callback = _persist_noop

            load_result = await _call(
                runtime, master, "load_media",
                {"material_ids": ["matb3vid"]}, "ingest",
                expect_advance=True,
            )
            envelope = json.loads(str(load_result))
            check(
                set(envelope) == {"artifact_id", "node", "output"}
                and envelope.get("node") == "load_media"
                and isinstance((envelope.get("output") or {}).get("clips"), list)
                and bool((envelope.get("output") or {}).get("clips")),
                f"real load_media returns the expected envelope: {envelope}",
            )

            await _call(
                runtime, master, "asr", {}, "asr", expect_advance=True)
            await _call(
                runtime, master, "speech_rough_cut", {}, "rough",
                expect_advance=True)
            check(
                runtime.current_skill == "subtitle_imitation_skill"
                and "rough_clips" in runtime.instruction()
                and "artifact_id" in runtime.instruction()
                and "digest" in runtime.instruction(),
                "real Skill A artifact handoff is visible to Skill B",
            )
            handoff_match = re.search(
                r"<handoff_artifacts[^>]*>\s*(.*?)\s*</handoff_artifacts>",
                runtime.instruction(),
                re.S,
            )
            handoff_payload = (
                json.loads(handoff_match.group(1))
                if handoff_match is not None else None)
            check(
                isinstance(handoff_payload, list)
                and len(handoff_payload) == 1
                and handoff_payload[0].get("name") == "highlight_result"
                and handoff_payload[0].get("source_path")
                == "output.rough_clips",
                "real B instruction contains a stable ordered handoff array",
            )

            await _call(
                runtime, master, "split_shots", {},
                "split", expect_advance=False)
            await _call(
                runtime, master, "understand_clips", {},
                "understand", expect_advance=False)
            await _call(
                runtime, master, "filter_clips",
                {"keep_clips": ["m0_s0"]}, "filter", expect_advance=False)
            await _call(
                runtime, master, "group_clips", {
                    "custom_groups": [{
                        "group_id": "group_0001",
                        "clips": ["m0_s0"],
                        "summary": "fixture group",
                    }],
                },
                "group", expect_advance=True,
            )
            await _call(
                runtime, master, "script_template_rec",
                {"template_id": "tpl_vlog_3act"}, "template",
                expect_advance=False,
            )
            await _call(
                runtime, master, "generate_script", {
                    "custom_script": {
                        "title": "fixture script",
                        "group_scripts": [{
                            "group_id": "group_0001",
                            "raw_text": "第一句测试文案。第二句测试文案。",
                        }],
                    },
                },
                "script", expect_advance=True,
            )
            check(
                runtime.current_skill == "default_editing_workflow_skill"
                and "script_result" in runtime.handoff_artifacts,
                "real Skill B script artifact is handed to Skill C",
            )

            await _call(
                runtime, master, "plan_timeline", {},
                "timeline", expect_advance=True)
            await _call(
                runtime, master, "render_video", {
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
                "render", expect_advance=True,
            )
            verify_result = await _call(
                runtime, master, "render_status", {},
                "verify", expect_advance=True,
            )
            verify_envelope = json.loads(str(verify_result))
            verify_render = (
                verify_envelope.get("render")
                or (verify_envelope.get("output") or {}).get("render")
                or {}
            )
            check(
                verify_render.get("status") == "done",
                "real render_status returns terminal done in envelope",
            )
            check(
                runtime.all_done
                and runtime.completed_skills == [
                    "highlight_extraction_skill",
                    "subtitle_imitation_skill",
                    "default_editing_workflow_skill",
                ],
                "real three-Skill golden path reaches verify done",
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

    print(
        f"\ntest_version={TEST_VERSION} path={Path(__file__).resolve()} "
        f"checks={_checks} passed={_checks - _fails}")
    if _checks != EXPECTED_CHECKS:
        print(f"XX expected_checks={EXPECTED_CHECKS} actual={_checks}")
        return 1
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
