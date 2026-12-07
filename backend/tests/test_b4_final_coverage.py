"""D061 B4 final 68-tool coverage and bypass tests."""

from __future__ import annotations

import copy
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from agent_framework.agent import Agent, AgentConfig  # noqa: E402
from agent_framework.context import ContextBuilder, DEFAULT_SYSTEM_PROMPT  # noqa: E402
from agent_framework.identity import storyline_session_id  # noqa: E402
from agent_framework.llm import ScriptedLLM  # noqa: E402
from agent_framework.mq import InMemoryMessageQueue  # noqa: E402
from agent_framework.registries import GatewayTool  # noqa: E402
from agent_framework.registries.capability_registry import CapabilityRegistry  # noqa: E402
from agent_framework.registries.contracts import CapabilitySpec  # noqa: E402
from agent_framework.registries.gateway import SystemToolGateway  # noqa: E402
from agent_framework.server import create_app  # noqa: E402
from agent_framework.session import SessionManager  # noqa: E402
from agent_framework.storage import build_storage  # noqa: E402
from agent_framework.tool import Tool, ToolRegistry  # noqa: E402
from agent_framework.tool_gateway_final_coverage import (  # noqa: E402
    DEFAULT_B1_COVERAGE, DEFAULT_B2_COVERAGE, DEFAULT_B3_COVERAGE,
    DEFAULT_FINAL_COVERAGE, DEFAULT_INVENTORY, SYSTEM_ENDPOINT_TOOLS,
    build_final_coverage, validate_final_coverage, write_report,
)
from agent_framework.tool_gateway_mcp_coverage import PREVIEW_TOOLS  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def _has(errors: list[str], code: str) -> bool:
    return any(str(item).startswith(code) or f": {code}" in str(item)
               for item in errors)


def _cli_check(path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [
            sys.executable, "-m",
            "agent_framework.tool_gateway_final_coverage",
            "check", "--output", str(path),
        ],
        cwd=BACKEND,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def _negative_tests(report: dict) -> None:
    def errors_for(mutator) -> list[str]:
        document = copy.deepcopy(report)
        mutator(document)
        return validate_final_coverage(document)

    first = report["entries"][0]
    cases = {
        "missing": lambda d: d["entries"].pop(),
        "extra": lambda d: d["entries"].append({
            **copy.deepcopy(first),
            "canonical_name": "impostor_tool",
        }),
        "duplicate": lambda d: d["entries"].__setitem__(
            -1, copy.deepcopy(d["entries"][0])),
        "wrong_batch": lambda d: d["entries"][0].__setitem__(
            "batch", "B3" if d["entries"][0]["batch"] != "B3" else "B1"),
        "wrong_capability": lambda d: d["entries"][0].__setitem__(
            "capability_id", "wrong.capability"),
        "native_mcp_swap": lambda d: d["entries"][0].update({
            "binding_kind": "mcp" if d["entries"][0]["binding_kind"] == "native"
            else "native",
        }),
        "wrong_binding_tool": lambda d: d["entries"][0].__setitem__(
            "binding_tool", "impostor_tool"),
        "wrong_schema": lambda d: d["entries"][0].__setitem__(
            "input_schema_digest", "0" * 64),
        "wrong_policy": lambda d: d["entries"][0].__setitem__(
            "policy", {"scope": "wrong"}),
        "wrong_approval": lambda d: d["entries"][0].__setitem__(
            "approval", "wrong"),
        "wrong_side_effect": lambda d: d["entries"][0].__setitem__(
            "side_effect", "none" if d["entries"][0]["side_effect"] == "write"
            else "write"),
        "gateway_missing": lambda d: d["entries"][0].__setitem__(
            "gateway_installed", False),
        "fake_sample": lambda d: d["entries"][0].__setitem__(
            "execution_verified", False),
        "forged_active_total": lambda d: d["summary"].__setitem__(
            "active_total", 67),
        "forged_fully_total": lambda d: d["summary"].__setitem__(
            "fully_migrated", 67),
        "forged_unmapped": lambda d: d["summary"].__setitem__(
            "unmapped", 1),
        "forged_bypass": lambda d: d["summary"].__setitem__(
            "direct_bypass", 1),
        "malformed_row": lambda d: d["entries"].append("bad-row"),
        "target_75_claim": lambda d: d["target_75"].__setitem__(
            "supported", True),
        "preview_policy_tamper": lambda d: d["preview_system_gateway"].__setitem__(
            "idempotency", "durable"),
        "source_hash_tamper": lambda d: d["source_hashes"].__setitem__(
            "b3", "0" * 64),
        "canonical_inventory_tamper": lambda d: d[
            "canonical_inventory"].__setitem__("tool_count", 67),
    }
    for label, mutator in cases.items():
        errors = errors_for(mutator)
        check(bool(errors), f"negative rejects {label}")
    check(_has(validate_final_coverage([]), "final_report_not_object"),
          "non-object report is rejected without traceback")


def _actual_runtime_wrappers(root: Path, report: dict) -> None:
    from agent_framework.llm import ScriptedLLM
    from run_server import build_runtime

    runtime = build_runtime(
        llm=ScriptedLLM([]),
        mq_backend="memory",
        storage_backend="memory",
        skills_dir=BACKEND / "examples" / "skills",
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
    inventory = json.loads(DEFAULT_INVENTORY.read_text(encoding="utf-8"))
    non_mcp_main = {
        row["canonical_name"] for row in inventory["tools"]
        if row.get("source_type") != "mcp"
        and row.get("source_surface") == "main_runtime"
    }
    actual = set(runtime.registry.tool_names)
    check(
        actual == non_mcp_main,
        f"real runtime non-MCP names match canonical inventory: "
        f"{len(actual)} vs {len(non_mcp_main)}",
    )
    wrapped = {
        name for name in non_mcp_main
        if isinstance(runtime.registry.get(name), GatewayTool)
    }
    check(
        wrapped == non_mcp_main,
        "real runtime installs B1/B2 Gateway on every non-MCP main tool",
    )
    b1_names = set(report["batch_sets"]["B1"])
    b2_names = set(report["batch_sets"]["B2"])
    check(
        wrapped == (b1_names | b2_names) & non_mcp_main,
        "real runtime wrappers match final B1/B2 contract sets",
    )


def _direct_path_checks(report: dict) -> None:
    source = (
        BACKEND / "agent_framework" / "server.py"
    ).read_text(encoding="utf-8")
    run_source = (BACKEND / "run_server.py").read_text(encoding="utf-8")
    check(
        "await reg.execute(\"render_video\"" not in source
        and "await reg.execute(node" not in source,
        "server has no direct render_video/node ToolRegistry execution",
    )
    check(
        source.count("system_tool_gateway") >= 3
        and 'gateway.execute(\n                "render_video"' in source
        and 'gateway.execute(\n                node' in source,
        "render and patch endpoints use SystemToolGateway",
    )
    check(
        "SYSTEM_GATEWAY_AUDIT_PATH" in run_source
        and "system_audit_path=SYSTEM_GATEWAY_AUDIT_PATH" in run_source
        and "agent.system_tool_gateway" in run_source,
        "production assembly wires the durable system audit path",
    )
    matrix = {row["id"]: row for row in report["direct_paths"]}
    check(
        all(row["tool_execution_bypass"] is False
            for row in matrix.values()),
        "all direct-path classifications report zero tool-execution bypass",
    )
    check(
        matrix["preview_endpoints"]["classification"] == "system_gateway"
        and matrix["render_direct_endpoint"]["classification"]
        == "system_gateway"
        and matrix["render_status_endpoint"]["classification"]
        == "system_gateway_with_storage_projection_fallback"
        and matrix["timeline_patch_endpoint"]["classification"]
        == "system_gateway"
        and matrix["motion_patch_endpoint"]["classification"]
        == "retired_unavailable",
        "preview/render/status/patch/bypass classifications are exact",
    )
    check(
        report["preview_system_gateway"]["idempotency"]
        == "process-local system-only exception"
        and report["preview_system_gateway"]["audit_retention"]
        == "durable append-only JSONL"
        and set(report["preview_system_gateway"]["system_endpoint_tools"])
        == set(SYSTEM_ENDPOINT_TOOLS)
        and set(report["preview_system_gateway"]["tools"]) == set(PREVIEW_TOOLS),
        "system Gateway has explicit durable-audit/process-local policy",
    )


class _FakeSystemTool(Tool):
    def __init__(self, name: str, parameters: dict, result: dict) -> None:
        self._name = name
        self._parameters = copy.deepcopy(parameters)
        self._result = copy.deepcopy(result)
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"fake system tool {self._name}"

    @property
    def parameters(self) -> dict:
        return copy.deepcopy(self._parameters)

    @property
    def read_only(self) -> bool:
        return False

    async def execute(self, **_: object) -> str:
        self.calls += 1
        return json.dumps(self._result, ensure_ascii=False)


async def _system_endpoint_proof(root: Path) -> None:
    inventory = json.loads(DEFAULT_INVENTORY.read_text(encoding="utf-8"))["tools"]
    capability_rows: list[dict] = []
    for path in (
        BACKEND / "config" / "capabilities.json",
        BACKEND / "config" / "mcp_capabilities.json",
    ):
        capability_rows.extend(
            json.loads(path.read_text(encoding="utf-8"))["capabilities"])
    wanted = {"render_video", "render_status", "patch_video"}
    specs: dict[str, CapabilitySpec] = {}
    for row in capability_rows:
        spec = CapabilitySpec.from_dict(row)
        names = {spec.tool}
        names.update(binding.tool for binding in spec.bindings)
        if names & wanted:
            specs[spec.id] = spec

    results = {
        "render_video": {
            "status": "queued",
            "artifact_id": "direct-art",
            "render": {"status": "queued"},
        },
        "render_status": {
            "node": "render_status",
            "artifact_id": "art-1",
            "output": {"ok": True},
            "render": {"status": "done"},
        },
        "patch_video": {
            "status": "done",
            "artifact_id": "patched-art",
            "video": "renders/patched.mp4",
            "render": {"status": "done"},
        },
    }
    parameter_schemas = {
        "render_video": {
            "type": "object",
            "properties": {
                "timeline": {"type": "object"},
                "artifact_id": {"type": "string"},
                "user_id": {"type": "string"},
                "conversation_id": {"type": "string"},
                "wait_sec": {"type": "number"},
                "dry_run": {"type": "boolean"},
            },
        },
        "render_status": {
            "type": "object",
            "properties": {
                "artifact_id": {"type": "string"},
                "user_id": {"type": "string"},
                "conversation_id": {"type": "string"},
            },
        },
        "patch_video": {
            "type": "object",
            "properties": {
                "base_artifact_id": {"type": "string"},
                "edits": {"type": "array"},
                "artifact_id": {"type": "string"},
                "user_id": {"type": "string"},
                "conversation_id": {"type": "string"},
                "wait_sec": {"type": "number"},
            },
        },
    }
    registry = ToolRegistry()
    fakes: dict[str, _FakeSystemTool] = {}
    for name in sorted(wanted):
        fake = _FakeSystemTool(
            name,
            parameter_schemas[name],
            results[name],
        )
        fakes[name] = fake
        registry.register(fake)
    capabilities = CapabilityRegistry(registry, specs)
    audit_path = root / "system-endpoints-audit.jsonl"
    system_gateway = SystemToolGateway(
        master=registry,
        capabilities=capabilities,
        capability_ids=tuple(specs),
        audit_path=audit_path,
        call_id_prefix="system",
    )
    storage = build_storage(
        "memory",
        cache_root=root / "system-endpoints-cache",
        workspace_root=root / "system-endpoints-ws",
    )
    agent = Agent(
        llm=ScriptedLLM(steps=[("answer", "ok")]),
        registry=registry,
        context_builder=ContextBuilder(DEFAULT_SYSTEM_PROMPT),
        config=AgentConfig(max_iterations=1),
        session_manager=SessionManager(storage),
        storage=storage,
    )
    agent.system_tool_gateway = system_gateway
    app = create_app(agent, InMemoryMessageQueue(), storage=storage)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test",
        ) as http:
            registered = (await http.post("/register", json={})).json()
            headers = {"Authorization": f"Bearer {registered['token']}"}
            uid = registered["user_id"]
            session_id = storyline_session_id(uid, "c1")
            async def chunks():
                yield b"system-video"
            await storage.objects.put(
                "renders/system/test.mp4", chunks(),
                content_type="video/mp4")
            job = await storage.render_jobs.open(session_id, "art-1")
            await storage.render_jobs.succeed(
                session_id,
                "art-1",
                "renders/system/test.mp4",
                2.0,
                result={"video": "renders/system/test.mp4"},
                attempt=str(job.get("attempt") or ""),
            )

            direct = await http.post(
                "/render_direct",
                json={
                    "conv_id": "c1",
                    "timeline": {
                        "duration": 1.0,
                        "events": [],
                        "audio_events": [],
                        "subtitles": [],
                    },
                },
                headers=headers,
            )
            status = await http.get(
                "/render_status",
                params={"artifact_id": "art-1", "conv_id": "c1"},
                headers=headers,
            )
            patch = await http.post(
                "/timeline/patch",
                json={
                    "conv_id": "c1",
                    "base_artifact_id": "art-1",
                    "edits": [],
                },
                headers=headers,
            )
    check(
        direct.status_code == 200
        and direct.json().get("gateway_receipt", {}).get("capability_id")
        == "storyline.render_video",
        f"/render_direct uses audited SystemToolGateway: "
        f"{direct.status_code} {direct.text[:160]}",
    )
    check(
        status.status_code == 200
        and status.json().get("gateway_receipt", {}).get("capability_id")
        == "storyline.render_status",
        f"/render_status uses audited SystemToolGateway: "
        f"{status.status_code} {status.text[:160]}",
    )
    check(
        patch.status_code == 200
        and patch.json().get("gateway_receipt", {}).get("capability_id")
        == "storyline.patch_video",
        f"/timeline/patch uses audited SystemToolGateway: "
        f"{patch.status_code} {patch.text[:160]}",
    )
    check(
        all(fake.calls == 1 for fake in fakes.values())
        and audit_path.is_file()
        and len(audit_path.read_text(encoding="utf-8").splitlines()) == 3,
        "system endpoints execute once and persist one audit record each",
    )


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    with tempfile.TemporaryDirectory(prefix="b4-final-") as raw:
        root = Path(raw)
        report = build_final_coverage()
        target = root / "tool_gateway_final_coverage.json"
        write_report(target, report)
        check(validate_final_coverage(report) == [],
              "generated final coverage validates from source contracts")
        check(
            report["summary"]["active_total"] == 68
            and report["summary"]["non_mcp"] == 35
            and report["summary"]["mcp"] == 33
            and report["summary"]["fully_migrated"] == 68
            and report["summary"]["unmapped"] == 0
            and report["summary"]["missing_wrappers"] == 0
            and report["summary"]["blocked"] == 0
            and report["summary"]["direct_bypass"] == 0,
            "final summary is 68/68 with zero gap/block/bypass",
        )
        b1 = set(report["batch_sets"]["B1"])
        b2 = set(report["batch_sets"]["B2"])
        b3 = set(report["batch_sets"]["B3"])
        check(
            len(b1) == 15 and len(b2) == 20 and len(b3) == 33
            and not (b1 & b2 or b1 & b3 or b2 & b3)
            and (b1 | b2 | b3) == {
                row["canonical_name"] for row in report["entries"]
            },
            "B1/B2/B3 are disjoint exact 15/20/33 sets",
        )
        check(
            report["target_75"]["supported"] is False
            and report["target_75"]["gap"] == 7
            and report["target_75"]["active_completion_claim"] == "68/68",
            "68/68 is claimed without falsely claiming 75/75",
        )
        check(
            all(row["gateway_installed"] and row["execution_verified"]
                and row["gateway_capability_id"] == row["capability_id"]
                and row["gateway_binding_kind"] == row["binding_kind"]
                for row in report["entries"]),
            "all 68 independently probed wrappers bind exact Capabilities",
        )
        _actual_runtime_wrappers(root, report)
        _direct_path_checks(report)
        asyncio.run(_system_endpoint_proof(root / "system-endpoints"))
        _negative_tests(report)

        cli_ok = _cli_check(target)
        check(
            cli_ok.returncode == 0 and cli_ok.stderr == "",
            f"final CLI check passes: {cli_ok.stdout[:100]}",
        )
        bad = root / "bad.json"
        bad.write_text("{bad-json", encoding="utf-8")
        bad_cli = _cli_check(bad)
        try:
            bad_payload = json.loads(bad_cli.stdout)
        except ValueError:
            bad_payload = {}
        check(
            bad_cli.returncode == 1
            and bad_cli.stderr == ""
            and bool(bad_payload.get("issues"))
            and "Traceback" not in bad_cli.stdout,
            "malformed final JSON fails closed with structured issues",
        )

        if os.environ.get("B4_WRITE_COMMITTED") == "1":
            write_report(DEFAULT_FINAL_COVERAGE, report)

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
