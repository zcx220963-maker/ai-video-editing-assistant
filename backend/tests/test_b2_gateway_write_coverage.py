# -*- coding: utf-8 -*-
"""D051 B2 write-native Gateway coverage and durability tests."""

from __future__ import annotations

import asyncio
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, GatewayTool,
)
from agent_framework.registries.gateway import (  # noqa: E402
    GatewayResult, gateway_approval_key, install_global_readonly_gateway,
    use_gateway_approvals, use_gateway_call_id, use_gateway_run_state,
)
from agent_framework.run_state import RunState  # noqa: E402
from agent_framework.tool import Tool, ToolError, ToolRegistry, is_tool_error  # noqa: E402
from agent_framework.tool_gateway_coverage import (  # noqa: E402
    CoverageError, DEFAULT_CAPABILITIES, DEFAULT_INVENTORY,
    build_runtime_write_coverage, capability_ids_for_tools,
    selected_readonly_non_mcp_names, selected_write_non_mcp_names,
    validate_write_coverage,
)

BACKEND = Path(__file__).resolve().parents[1]
WRITE_REPORT = BACKEND / "config" / "tool_gateway_write_coverage.json"

EXPECTED_WRITE_TOOLS = (
    "claim_task",
    "complete_task",
    "create_cron_job",
    "delete_cron_job",
    "edit_file",
    "export_film_project",
    "fetch_media",
    "make_short_video",
    "plan_editing_team",
    "read_inbox",
    "rerun_from",
    "reshoot_shot",
    "run",
    "send_message",
    "set_film_bgm",
    "spawn_subagent",
    "start_subagent",
    "update_memory",
    "voice_short_film",
    "write_file",
)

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


def _load_inventory() -> dict:
    return json.loads(DEFAULT_INVENTORY.read_text(encoding="utf-8"))


def _load_capabilities() -> dict:
    return json.loads(DEFAULT_CAPABILITIES.read_text(encoding="utf-8"))


def _required_params(schema: dict) -> dict:
    props = schema.get("properties") or {}
    params: dict = {}
    for name in schema.get("required") or []:
        spec = props.get(name) or {}
        enum = spec.get("enum")
        if isinstance(enum, list) and enum:
            params[name] = enum[0]
            continue
        kind = spec.get("type")
        if isinstance(kind, list):
            kind = next((item for item in kind if item != "null"), "string")
        if kind == "integer":
            params[name] = 1
        elif kind == "number":
            params[name] = 1.0
        elif kind == "boolean":
            params[name] = False
        elif kind == "array":
            params[name] = []
        elif kind == "object":
            params[name] = {}
        else:
            params[name] = {
                "film_id": "film-1",
                "path": "drafts/note.txt",
                "content": "test",
                "url": "https://example.com/media.mp4",
                "command": "python --version",
                "task": "short task",
                "prompt": "short task",
                "name": "worker",
                "owner": "tester",
                "to": "main_agent",
                "node": "plan_timeline",
            }.get(name, f"value-{name}")
    return params


class FakeWriteTool(Tool):
    def __init__(
        self, name: str, parameters: dict, *, mode: str = "ok",
    ) -> None:
        self._name = name
        self._parameters = copy.deepcopy(parameters)
        self.mode = mode
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"fake write tool {self._name}"

    @property
    def parameters(self) -> dict:
        return self._parameters

    @property
    def read_only(self) -> bool:
        return False

    async def execute(self, **_: object) -> object:
        self.calls += 1
        if self.mode == "raise":
            raise RuntimeError("transport lost after write")
        if self.mode == "tool_error":
            raise ToolError(self._name, "write failed after side effect")
        if self.mode == "error_string":
            return f"Error: {self._name} failed after side effect"
        if self.mode == "none":
            return None
        return json.dumps({
            "ok": True,
            "tool": self._name,
            "film_id": "film-1",
            "films": [],
            "verified_result": {"ok": True},
            "video_object_key": f"renders/{self._name}.mp4",
            "bgm_metadata": {"source": "fake"},
        })


class SimulatedCrash(BaseException):
    pass


def _build_real_runtime(root: Path):
    from run_server import build_runtime
    from agent_framework.llm import ScriptedLLM

    return build_runtime(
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


def _fake_registry_from_runtime(real_runtime, *, mode_map: dict | None = None):
    selected = selected_write_non_mcp_names()
    fake_registry = ToolRegistry()
    fakes: dict[str, FakeWriteTool] = {}
    for name in selected:
        wrapped = real_runtime.registry.get(name)
        physical = getattr(wrapped, "_gateway_inner_tool", wrapped)
        fake = FakeWriteTool(
            name, physical.parameters,
            mode=(mode_map or {}).get(name, "ok"),
        )
        fakes[name] = fake
        fake_registry.register(fake)

    selected_set = set(selected)
    specs = {}
    for spec in real_runtime.agent.capabilities.all():
        physical_names = {spec.tool}
        physical_names.update(item.tool for item in spec.bindings)
        if physical_names & selected_set:
            # The production contracts and their real preconditions are checked
            # separately against the runtime. This matrix isolates Gateway write
            # mechanics while preserving approval, policy, aliases and bindings.
            specs[spec.id] = replace(spec, preconditions=())
    capabilities = CapabilityRegistry(fake_registry, specs)
    gateway, installed = install_global_readonly_gateway(
        fake_registry,
        capabilities,
        tuple(spec.id for spec in specs.values()),
    )
    return fake_registry, capabilities, gateway, fakes, tuple(installed)


def _write_negative_tests(valid_report: dict) -> None:
    def errors_for(mutator) -> list[str]:
        document = copy.deepcopy(valid_report)
        mutator(document)
        return validate_write_coverage(
            document, DEFAULT_INVENTORY, DEFAULT_CAPABILITIES,
        )

    duplicate_errors = errors_for(
        lambda doc: doc["entries"].__setitem__(-1, copy.deepcopy(doc["entries"][0]))
    )
    check(_has(duplicate_errors, "write_duplicate_entry_name"),
          "duplicate same-length B2 entry is rejected")

    missing_errors = errors_for(lambda doc: doc["entries"].pop())
    check(_has(missing_errors, "write_entry_exact_set_mismatch"),
          "missing B2 entry is rejected")

    extra_errors = errors_for(
        lambda doc: doc["entries"].append({
            **copy.deepcopy(doc["entries"][0]),
            "canonical_name": "analyze_shots",
        })
    )
    check(_has(extra_errors, "write_entry_extra_or_wrong_name"),
          "extra B2 entry is rejected")

    wrong_name_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__("canonical_name", "analyze_shots")
    )
    check(_has(wrong_name_errors, "write_entry_extra_or_wrong_name"),
          "wrong canonical name is rejected")

    readonly_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__("read_only", True)
    )
    check(_has(readonly_errors, "write_read_only_mismatch"),
          "read-only replacement is rejected")

    mcp_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__("source_type", "mcp")
    )
    check(_has(mcp_errors, "write_source_type_mismatch"),
          "MCP replacement is rejected")

    approval_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__("approval", "none")
    )
    check(_has(approval_errors, "write_approval_mismatch"),
          "wrong approval policy is rejected")

    binding_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__("binding_kind", "mcp")
    )
    check(_has(binding_errors, "write_binding_kind_mismatch"),
          "wrong binding kind is rejected")

    policy_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__(
            "policy", {"scope": "definitely_wrong"})
    )
    check(_has(policy_errors, "write_policy_mismatch"),
          "wrong nested policy is rejected")

    preconditions_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__("preconditions", ["fake"])
    )
    check(_has(preconditions_errors, "write_preconditions_mismatch"),
          "wrong precondition contract is rejected")

    outputs_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__("outputs", ["forged"])
    )
    check(_has(outputs_errors, "write_outputs_mismatch"),
          "wrong output contract is rejected")

    artifact_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__(
            "artifact_contract", {"kind": "none", "required_fields": []})
    )
    check(_has(artifact_errors, "write_artifact_contract_mismatch"),
          "wrong artifact contract is rejected")

    priority_errors = errors_for(
        lambda doc: doc["entries"][0].__setitem__("binding_priority", 999)
    )
    check(_has(priority_errors, "write_binding_priority_mismatch"),
          "wrong binding priority is rejected")

    wrong_mapped_errors = errors_for(
        lambda doc: doc.__setitem__("mapped_names", ["write_file"])
    )
    check(_has(wrong_mapped_errors, "write_mapped_names_exact_set_mismatch"),
          "forged mapped_names is rejected")

    missing_read_only_errors = errors_for(
        lambda doc: doc.pop("read_only_selected")
    )
    check(_has(missing_read_only_errors, "read_only_tool_in_write_batch"),
          "missing read_only_selected is rejected")

    missing_wrapper_errors = errors_for(
        lambda doc: doc.pop("missing_gateway_wrappers")
    )
    check(_has(missing_wrapper_errors, "write_missing_gateway_wrappers"),
          "missing missing_gateway_wrappers is rejected")

    for field in (
        "mapped_count",
        "fully_migrated_count",
        "inventory_total",
        "mapped_total",
        "unmapped_total",
        "fully_migrated_total",
        "mapped_not_fully_migrated_total",
    ):
        forged_errors = errors_for(
            lambda doc, key=field: doc.__setitem__(key, 999)
        )
        check(bool(forged_errors), f"forged {field} is rejected")

    malformed_errors = errors_for(
        lambda doc: doc["entries"].append("not-an-object")
    )
    check(_has(malformed_errors, "write_entry_not_object"),
          "malformed entry returns structured error")

    non_object_errors = validate_write_coverage([], DEFAULT_INVENTORY)
    check(_has(non_object_errors, "write_coverage_report_not_object"),
          "non-object report is rejected without traceback")


def _run_cli_check(report_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_framework.tool_gateway_write_coverage",
            "check",
            "--output",
            str(report_path),
        ],
        cwd=BACKEND,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


async def _focused_async_tests(valid_report: dict) -> None:
    with tempfile.TemporaryDirectory(prefix="b2-gateway-") as raw:
        root = Path(raw)
        real_runtime = _build_real_runtime(root)
        selected = selected_write_non_mcp_names()
        inventory_rows = {
            row["canonical_name"]: row
            for row in _load_inventory()["tools"]
        }
        mapped = capability_ids_for_tools(
            real_runtime.agent.capabilities, selected,
        )

        runtime_ok = True
        for name in selected:
            tool = real_runtime.registry.get(name)
            wrapped = isinstance(tool, GatewayTool)
            physical = getattr(tool, "_gateway_inner_tool", tool)
            runtime_ok = runtime_ok and wrapped
            runtime_ok = runtime_ok and getattr(tool, "read_only", True) is False
            runtime_ok = runtime_ok and getattr(tool, "side_effect", "") == "write"
            runtime_ok = runtime_ok and getattr(tool, "requires_approval", False) is True
            runtime_ok = runtime_ok and bool(mapped.get(name))
            runtime_ok = runtime_ok and inventory_rows[name]["read_only"] is False
            runtime_ok = runtime_ok and inventory_rows[name]["source_type"] != "mcp"
            runtime_ok = runtime_ok and (
                physical is not None and tool.parameters == physical.parameters
            )
        check(runtime_ok, "all 20 selected writes are wrapped and preserve schemas")
        check(len(mapped) == len(EXPECTED_WRITE_TOOLS),
              "all 20 selected writes have real production capabilities")

        readonly = selected_readonly_non_mcp_names()
        check(len(readonly) == 15 and not (set(readonly) & set(selected)),
              "B1 remains exactly 15 read-only tools and B1/B2 do not overlap")

        report = build_runtime_write_coverage()
        check(report["selected"] == list(EXPECTED_WRITE_TOOLS),
              "runtime coverage selects exact B2 write set")
        check(report["fully_migrated"] == list(EXPECTED_WRITE_TOOLS),
              "runtime coverage marks all and only selected writes fully migrated")
        check(report["missing_gateway_wrappers"] == [],
              "runtime coverage has no missing Gateway wrappers")
        check(
            (report["mapped_total"], report["unmapped_total"],
             report["mapped_not_fully_migrated_total"]) == (37, 31, 2),
            "B2 source-derived totals are mapped=37 unmapped=31 pending=2",
        )
        entries_ok = all(
            row["gateway_tool"] is True
            and row["read_only"] is False
            and row["source_type"] != "mcp"
            and row["side_effect"] == "write"
            and row["approval"] == "required"
            and row["requires_approval"] is True
            and row["capability_id"] in row["capability_ids"]
            and row["binding_kind"] == "native"
            and isinstance(row["binding_priority"], int)
            and isinstance(row["use_when"], list)
            and isinstance(row["avoid_when"], list)
            and isinstance(row["preconditions"], list)
            and isinstance(row["outputs"], list)
            and isinstance(row["artifact_contract"], dict)
            and row["policy"].get("side_effect") == "write"
            and row["input_schema_digest"] == row["runtime_schema_digest"]
            for row in report["entries"]
        )
        check(entries_ok, "every B2 report entry preserves its physical schema digest")

        fake_registry, _caps, _gateway, fakes, installed = (
            _fake_registry_from_runtime(real_runtime)
        )
        check(set(installed) == set(EXPECTED_WRITE_TOOLS),
              "synthetic proof registry exposes all 20 write wrappers")

        matrix_ok = True
        matrix_detail = ""
        for index, name in enumerate(selected):
            state = RunState()
            flush_count = {"n": 0}
            persisted: dict = {}

            async def flush() -> None:
                flush_count["n"] += 1
                persisted.clear()
                persisted.update(state.to_json())

            params = _required_params(fakes[name].parameters)
            with use_gateway_run_state(state, flush):
                denied = await fake_registry.execute(name, params)
            approved_params = _required_params(fakes[name].parameters)
            tool, casted, prepare_error = fake_registry.prepare_call(
                name, approved_params)
            approval_key = gateway_approval_key(
                name, approved_params if prepare_error else casted)
            with use_gateway_run_state(state, flush):
                with use_gateway_call_id(f"b2-{index}-{name}"):
                    with use_gateway_approvals([approval_key]):
                        result = await fake_registry.execute(name, approved_params)
            with use_gateway_run_state(state, flush):
                replay = await fake_registry.execute(name, approved_params)

            ok = (
                is_tool_error(denied)
                and "APPROVAL_REQUIRED" in str(denied)
                and isinstance(result, GatewayResult)
                and result == replay
                and fakes[name].calls == 1
                and bool(persisted)
                and flush_count["n"] >= 2
            )
            if not ok:
                matrix_ok = False
                matrix_detail = (
                    f"{name}: denied={denied!r}, result={result!r}, "
                    f"calls={fakes[name].calls}, flushes={flush_count['n']}"
                )
                break
        check(matrix_ok,
              "every write: default approval deny, one approved call, cached replay"
              + (f" ({matrix_detail})" if matrix_detail else ""))

        # Crash window 1: claim is durable, but the physical call never starts.
        crash_registry, _crash_caps, _crash_gateway, crash_fakes, _ = (
            _fake_registry_from_runtime(real_runtime)
        )
        name = "write_file"
        params = _required_params(crash_fakes[name].parameters)
        tool, casted, prepare_error = crash_registry.prepare_call(name, params)
        approval = gateway_approval_key(
            name, params if prepare_error else casted)
        state = RunState()
        durable: dict = {}

        async def crash_before_physical() -> None:
            durable.clear()
            durable.update(state.to_json())
            raise SimulatedCrash("before physical")

        try:
            with use_gateway_run_state(state, crash_before_physical):
                with use_gateway_call_id("b2-claim-before-physical"):
                    with use_gateway_approvals([approval]):
                        await crash_registry.execute(name, params)
            crashed = False
        except SimulatedCrash:
            crashed = True
        restored = RunState.from_json(durable)
        statuses = [row.get("status") for row in restored.gateway_idempotency.values()]
        check(crashed and crash_fakes[name].calls == 0
              and statuses == ["claimed"],
              "claim is durably written before the physical write starts")

        async def noop_flush() -> None:
            return None

        with use_gateway_run_state(restored, noop_flush):
            claim_replay = await crash_registry.execute(name, params)
        check(is_tool_error(claim_replay)
              and "GATEWAY_OUTCOME_UNKNOWN" in str(claim_replay)
              and crash_fakes[name].calls == 0,
              "claimed recovery cannot execute a second physical write")

        # Crash window 2: physical side effect happened, completed state did not persist.
        crash_registry, _crash_caps, _crash_gateway, crash_fakes, _ = (
            _fake_registry_from_runtime(real_runtime)
        )
        params = _required_params(crash_fakes[name].parameters)
        tool, casted, prepare_error = crash_registry.prepare_call(name, params)
        approval = gateway_approval_key(
            name, params if prepare_error else casted)
        state = RunState()
        durable = {}
        flush_n = {"n": 0}

        async def crash_after_side_effect() -> None:
            flush_n["n"] += 1
            if flush_n["n"] == 1:
                durable.clear()
                durable.update(state.to_json())
                return
            raise SimulatedCrash("completed not durable")

        try:
            with use_gateway_run_state(state, crash_after_side_effect):
                with use_gateway_call_id("b2-after-side-effect"):
                    with use_gateway_approvals([approval]):
                        await crash_registry.execute(name, params)
            crashed = False
        except SimulatedCrash:
            crashed = True
        restored = RunState.from_json(durable)
        statuses = [row.get("status") for row in restored.gateway_idempotency.values()]
        check(crashed and crash_fakes[name].calls == 1 and statuses == ["claimed"],
              "side effect may happen once while completed remains undurable")
        with use_gateway_run_state(restored, noop_flush):
            side_effect_replay = await crash_registry.execute(name, params)
        check(is_tool_error(side_effect_replay)
              and "GATEWAY_OUTCOME_UNKNOWN" in str(side_effect_replay)
              and crash_fakes[name].calls == 1,
              "claimed recovery after side effect stays at-most-once")

        # Physical exception after entering the writer must become indeterminate.
        fail_registry, _fail_caps, _fail_gateway, fail_fakes, _ = (
            _fake_registry_from_runtime(real_runtime, mode_map={name: "raise"})
        )
        params = _required_params(fail_fakes[name].parameters)
        tool, casted, prepare_error = fail_registry.prepare_call(name, params)
        approval = gateway_approval_key(
            name, params if prepare_error else casted)
        state = RunState()

        async def persist_state() -> None:
            return None

        with use_gateway_run_state(state, persist_state):
            with use_gateway_call_id("b2-indeterminate"):
                with use_gateway_approvals([approval]):
                    failed = await fail_registry.execute(name, params)
        statuses = [row.get("status") for row in state.gateway_idempotency.values()]
        check(is_tool_error(failed)
              and "GATEWAY_OUTCOME_UNKNOWN" in str(failed)
              and statuses == ["indeterminate"]
              and fail_fakes[name].calls == 1,
              "global physical exception becomes indeterminate")
        with use_gateway_run_state(state, persist_state):
            failed_replay = await fail_registry.execute(name, params)
        check(is_tool_error(failed_replay)
              and "GATEWAY_OUTCOME_UNKNOWN" in str(failed_replay)
              and fail_fakes[name].calls == 1,
              "indeterminate replay never re-executes the write")

        string_fail_registry, _string_caps, _string_gateway, string_fakes, _ = (
            _fake_registry_from_runtime(
                real_runtime, mode_map={name: "error_string"})
        )
        params = _required_params(string_fakes[name].parameters)
        tool, casted, prepare_error = string_fail_registry.prepare_call(
            name, params)
        approval = gateway_approval_key(
            name, params if prepare_error else casted)
        state = RunState()
        with use_gateway_run_state(state, persist_state):
            with use_gateway_call_id("b2-error-string"):
                with use_gateway_approvals([approval]):
                    string_failed = await string_fail_registry.execute(name, params)
        statuses = [
            row.get("status") for row in state.gateway_idempotency.values()
        ]
        check(
            is_tool_error(string_failed)
            and "GATEWAY_OUTCOME_UNKNOWN" in str(string_failed)
            and statuses == ["indeterminate"]
            and string_fakes[name].calls == 1,
            "global write returning Error text becomes indeterminate",
        )

        # Receipt and artifact tampering are fail-closed for global writes too.
        ok_registry, _ok_caps, _ok_gateway, ok_fakes, _ = (
            _fake_registry_from_runtime(real_runtime)
        )
        params = _required_params(ok_fakes[name].parameters)
        tool, casted, prepare_error = ok_registry.prepare_call(name, params)
        approval = gateway_approval_key(
            name, params if prepare_error else casted)
        state = RunState()

        async def persist_completed() -> None:
            return None

        with use_gateway_run_state(state, persist_completed):
            with use_gateway_call_id("b2-tamper"):
                with use_gateway_approvals([approval]):
                    completed = await ok_registry.execute(name, params)
        receipt_call_id = next(iter(state.gateway_receipts))
        artifact_id = completed.receipt.artifact_id
        state.gateway_artifacts[artifact_id]["data"]["ok"] = False
        with use_gateway_run_state(state, persist_completed):
            artifact_tamper = await ok_registry.execute(name, params)
        check(is_tool_error(artifact_tamper)
              and "GATEWAY_OUTCOME_UNKNOWN" in str(artifact_tamper)
              and ok_fakes[name].calls == 1,
              "global completed cache rejects artifact tampering")

        state.gateway_artifacts[artifact_id]["data"]["ok"] = True
        state.gateway_receipts.pop(receipt_call_id)
        with use_gateway_run_state(state, persist_completed):
            receipt_tamper = await ok_registry.execute(name, params)
        check(is_tool_error(receipt_tamper)
              and "GATEWAY_OUTCOME_UNKNOWN" in str(receipt_tamper)
              and ok_fakes[name].calls == 1,
              "global completed cache rejects missing persisted receipt")

        # Malformed and forged committed reports fail through the real CLI.
        bad_json = root / "bad-write-coverage.json"
        bad_json.write_text("{not-json", encoding="utf-8")
        bad_process = _run_cli_check(bad_json)
        try:
            payload = json.loads(bad_process.stdout)
        except ValueError:
            payload = {}
        check(
            bad_process.returncode == 1
            and bad_process.stderr == ""
            and bool(payload.get("issues"))
            and "Traceback" not in bad_process.stdout,
            "malformed report JSON fails CLI with structured issues",
        )

        malformed = copy.deepcopy(valid_report)
        malformed["entries"].append("not-an-object")
        malformed_path = root / "malformed-write-coverage.json"
        malformed_path.write_text(
            json.dumps(malformed, ensure_ascii=False), encoding="utf-8")
        malformed_process = _run_cli_check(malformed_path)
        try:
            malformed_payload = json.loads(malformed_process.stdout)
        except ValueError:
            malformed_payload = {}
        check(
            malformed_process.returncode == 1
            and malformed_process.stderr == ""
            and bool(malformed_payload.get("issues"))
            and "Traceback" not in malformed_process.stdout,
            "parseable but malformed report fails CLI with specific issues",
        )

        duplicate_inventory = _load_inventory()
        duplicate_row = next(
            row for row in duplicate_inventory["tools"]
            if row["canonical_name"] == "write_file"
        )
        duplicate_inventory["tools"].append(copy.deepcopy(duplicate_row))
        duplicate_path = root / "duplicate-write-inventory.json"
        duplicate_path.write_text(
            json.dumps(duplicate_inventory, ensure_ascii=False),
            encoding="utf-8",
        )
        try:
            selected_write_non_mcp_names(duplicate_path)
            duplicate_rejected = False
        except CoverageError as exc:
            duplicate_rejected = any(
                issue.get("code") == "duplicate_write_name"
                for issue in exc.issues
            )
        check(duplicate_rejected,
              "duplicate selected write inventory row is rejected")


def main() -> int:
    valid_report = json.loads(WRITE_REPORT.read_text(encoding="utf-8"))
    check(valid_report["selected"] == list(EXPECTED_WRITE_TOOLS),
          "committed B2 report has exact 20-tool set")
    check(valid_report["selected_count"] == 20,
          "committed B2 selected_count is 20")
    check(valid_report["fully_migrated_count"] == 20,
          "committed B2 fully_migrated_count is 20")
    check(valid_report["missing_gateway_wrappers"] == [],
          "committed B2 report has no missing wrappers")
    check(
        (valid_report["mapped_total"], valid_report["unmapped_total"],
         valid_report["mapped_not_fully_migrated_total"]) == (37, 31, 2),
        "committed B2 source-derived totals are 37/31/2",
    )
    check(validate_write_coverage(valid_report) == [],
          "committed B2 report passes exact contract validation")

    _write_negative_tests(valid_report)
    asyncio.run(_focused_async_tests(valid_report))

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
