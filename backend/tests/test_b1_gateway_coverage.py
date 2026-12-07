# -*- coding: utf-8 -*-
"""B1 read-only non-MCP Gateway coverage and execution regression."""

from __future__ import annotations

import asyncio
import copy
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, CapabilitySpec, GatewayTool,
)
from agent_framework.tool_gateway_coverage import (  # noqa: E402
    CoverageError,
    generate_coverage_report,
    install_b1_readonly_gateway,
    main as coverage_main,
    selected_readonly_non_mcp_names,
    validate_coverage,
)
from agent_framework.tool import Tool, ToolRegistry  # noqa: E402

_pass = 0
_fail = 0


def check(ok: bool, label: str) -> None:
    global _pass, _fail
    if ok:
        _pass += 1
        print(f"  ok   {label}")
    else:
        _fail += 1
        print(f"  XX   {label}")


class FakeReadTool(Tool):
    def __init__(self, name: str, *, read_only: bool = True) -> None:
        self._name = name
        self._read_only = read_only
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"fake {self._name}"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}, "required": []}

    @property
    def read_only(self) -> bool:
        return self._read_only

    async def execute(self, **_: object) -> str:
        self.calls += 1
        return f"ok:{self._name}"


def _selected_specs(names: list[str]) -> dict[str, CapabilitySpec]:
    raw = json.loads((BACKEND / "config" / "capabilities.json").read_text(
        encoding="utf-8"))
    by_id: dict[str, CapabilitySpec] = {}
    for row in raw["capabilities"]:
        spec = CapabilitySpec.from_dict(row)
        if spec.tool not in names:
            continue
        # This is a transport-focused harness. Production preconditions and
        # policy availability are covered by the runtime coverage report.
        spec = replace(
            spec,
            preconditions=(),
            available_when=(),
            optional=True,
            read_only=True,
            approval="none",
        )
        by_id[spec.id] = spec
    return by_id


def _has_code(errors: list[str], code: str) -> bool:
    return any(
        str(error) == code or str(error).startswith(code + ":")
        for error in errors
    )


def _run_cli_check(report_path: Path, inventory_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND)
    return subprocess.run(
        [
            sys.executable,
            "-m", "agent_framework.tool_gateway_coverage",
            "check",
            "--inventory", str(inventory_path),
            "--output", str(report_path),
        ],
        cwd=str(BACKEND.parent),
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )


async def main() -> int:
    inventory = BACKEND / "config" / "tool_inventory.json"
    coverage_path = BACKEND / "config" / "tool_gateway_coverage.json"
    coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    errors = validate_coverage(coverage, inventory)
    check(not errors, f"coverage report validation: {errors}")
    check(coverage["selected_count"] == 15,
          f"B1 selected count is 15: {coverage['selected_count']}")
    check(coverage["fully_migrated_count"] == 15
          and not coverage["missing_gateway_wrappers"],
          "all 15 selected tools are fully Gateway-covered")
    check(coverage["mapped_total"] == 22
          and coverage["unmapped_total"] == 46,
          f"B1 mapped/unmapped stats: {coverage['mapped_total']}/"
          f"{coverage['unmapped_total']}")
    check(coverage["mapped_not_fully_migrated_total"] == 7,
          "seven mapped tools remain outside B1 (MCP/write)")
    check(all(row["side_effect"] == "none"
              for row in coverage["entries"]),
          "every B1 entry declares side_effect=none")
    check(all(row["input_schema_digest"] == row["runtime_schema_digest"]
              for row in coverage["entries"]),
          "every B1 Gateway wrapper preserves the physical input schema")
    rebuilt = generate_coverage_report(
        inventory_path=inventory, skills_dir=BACKEND / "examples" / "skills",
    )
    check(rebuilt["selected"] == coverage["selected"]
          and rebuilt["fully_migrated"] == coverage["fully_migrated"]
          and not rebuilt["missing_gateway_wrappers"],
          "committed coverage report is reproducible from the real runtime")

    def mutated_errors(change) -> list[str]:
        document = copy.deepcopy(coverage)
        change(document)
        return validate_coverage(document, inventory)

    def duplicate_same_length(document: dict) -> None:
        document["entries"][-1] = copy.deepcopy(document["entries"][0])

    duplicate_errors = mutated_errors(duplicate_same_length)
    check(_has_code(duplicate_errors, "duplicate_entry_name"),
          "duplicate same-length coverage entry is rejected")

    def replace_first_with_write(document: dict) -> None:
        template = next(
            row for row in document["entries"]
            if row["canonical_name"] == "load_skill"
        )
        replacement = copy.deepcopy(template)
        replacement["canonical_name"] = "write_file"
        document["entries"][0] = replacement

    write_errors = mutated_errors(replace_first_with_write)
    check(_has_code(write_errors, "entry_extra_or_wrong_name")
          and _has_code(write_errors, "entry_exact_set_mismatch"),
          "first entry replaced by same-length write_file is rejected")

    def extra_entry(document: dict) -> None:
        document["entries"].append(copy.deepcopy(document["entries"][0]))

    extra_errors = mutated_errors(extra_entry)
    check(_has_code(extra_errors, "entry_count_mismatch"),
          "extra coverage entry is rejected")

    def missing_entry(document: dict) -> None:
        document["entries"].pop(0)

    missing_errors = mutated_errors(missing_entry)
    check(_has_code(missing_errors, "entry_exact_set_mismatch"),
          "missing coverage entry is rejected")

    def wrong_canonical(document: dict) -> None:
        document["entries"][0]["canonical_name"] = "ask_userx"

    canonical_errors = mutated_errors(wrong_canonical)
    check(_has_code(canonical_errors, "entry_extra_or_wrong_name"),
          "wrong canonical name is rejected")

    def wrong_mcp(document: dict) -> None:
        document["entries"][0]["source_type"] = "mcp"

    mcp_errors = mutated_errors(wrong_mcp)
    check(_has_code(mcp_errors, "source_type_mismatch"),
          "MCP replacement is rejected")

    def wrong_write(document: dict) -> None:
        document["entries"][0]["read_only"] = False

    write_flag_errors = mutated_errors(wrong_write)
    check(_has_code(write_flag_errors, "read_only_mismatch"),
          "write replacement is rejected")

    def wrong_type(document: dict) -> None:
        row = next(
            item for item in document["entries"]
            if item["canonical_name"] == "team_status"
        )
        row["source_type"] = "native"

    type_errors = mutated_errors(wrong_type)
    check(_has_code(type_errors, "source_type_mismatch"),
          "wrong source type is rejected")

    def wrong_capability(document: dict) -> None:
        document["entries"][0]["capability_id"] = "fake.capability"

    capability_errors = mutated_errors(wrong_capability)
    check(_has_code(capability_errors, "capability_id_mismatch"),
          "wrong capability is rejected")

    def wrong_binding(document: dict) -> None:
        document["entries"][0]["binding_kind"] = "mcp"
        document["entries"][0]["binding_tool"] = "mcp_ask_user"

    binding_errors = mutated_errors(wrong_binding)
    check(_has_code(binding_errors, "binding_kind_mismatch")
          and _has_code(binding_errors, "binding_tool_mismatch"),
          "wrong binding is rejected")

    def wrong_approval(document: dict) -> None:
        document["entries"][0]["approval"] = "required"

    approval_errors = mutated_errors(wrong_approval)
    check(_has_code(approval_errors, "approval_mismatch"),
          "wrong approval policy is rejected")

    def wrong_policy(document: dict) -> None:
        document["entries"][0]["policy"] = {
            "scope": "definitely_wrong",
        }

    policy_errors = mutated_errors(wrong_policy)
    check(_has_code(policy_errors, "policy_mismatch"),
          "wrong ask_user policy is rejected")

    def wrong_nested_system_policy(document: dict) -> None:
        row = next(
            item for item in document["entries"]
            if item["canonical_name"] == "read_file"
        )
        row["policy"] = {
            "scope": "global", "route_bound": True, "side_effect": "none",
        }

    check(_has_code(mutated_errors(wrong_nested_system_policy),
                    "policy_mismatch"),
          "wrong nested system policy is rejected")

    def wrong_planning_policy(document: dict) -> None:
        row = next(
            item for item in document["entries"]
            if item["canonical_name"] == "submit_plan"
        )
        row["policy"] = {
            "scope": "planning_round", "route_bound": True,
            "side_effect": "none",
        }

    check(_has_code(mutated_errors(wrong_planning_policy),
                    "policy_mismatch"),
          "wrong planning policy is rejected")

    def wrong_ordinary_policy(document: dict) -> None:
        row = next(
            item for item in document["entries"]
            if item["canonical_name"] == "read_short_film"
        )
        row["policy"] = {"unexpected": {"nested": True}}

    check(_has_code(mutated_errors(wrong_ordinary_policy),
                    "policy_mismatch"),
          "wrong ordinary/stage policy is rejected")

    check(_has_code(
        mutated_errors(
            lambda document: document["entries"][0].__setitem__(
                "optional", False)),
        "optional_mismatch",
    ), "wrong optional flag is rejected")

    check(_has_code(
        mutated_errors(
            lambda document: document["entries"][0].__setitem__(
                "surface", "system")),
        "surface_mismatch",
    ), "wrong policy surface is rejected")

    for field, fake_value, code in (
        ("mapped_total", 999, "mapped_total_mismatch"),
        ("unmapped_total", 999, "unmapped_total_mismatch"),
        ("mapped_not_fully_migrated_total", 999,
         "mapped_not_fully_migrated_total_mismatch"),
        ("mapped_count", 0, "mapped_count_mismatch"),
    ):
        errors_for_field = mutated_errors(
            lambda document, field=field, value=fake_value:
            document.__setitem__(field, value))
        check(_has_code(errors_for_field, code),
              f"forged {field} is rejected")

    arbitrary_mapped_errors = mutated_errors(
        lambda document: document.__setitem__(
            "mapped_names", ["write_file", "asr"]))
    check(_has_code(arbitrary_mapped_errors, "mapped_names_mismatch"),
          "arbitrary mapped_names is rejected")

    arbitrary_inventory_errors = mutated_errors(
        lambda document: document.__setitem__(
            "mapped_inventory_names", ["write_file", "asr"]))
    check(_has_code(arbitrary_inventory_errors,
                    "mapped_inventory_names_mismatch"),
          "arbitrary mapped_inventory_names is rejected")

    malformed_errors = mutated_errors(
        lambda document: document["entries"].append("not-an-object"))
    check(_has_code(malformed_errors, "entry_not_object"),
          "malformed coverage row returns structured validation error")
    malformed_total_errors = mutated_errors(
        lambda document: document.__setitem__("mapped_total", {}))
    check(_has_code(malformed_total_errors, "mapped_total_mismatch"),
          "malformed coverage total returns structured validation error")

    check(_has_code(
        validate_coverage(None, inventory),  # type: ignore[arg-type]
        "coverage_report_not_object",
    ), "non-object coverage report is rejected without crashing")

    with tempfile.TemporaryDirectory(prefix="b1-negative-") as raw:
        root = Path(raw)
        duplicate_path = root / "duplicate-inventory.json"
        source_doc = json.loads(inventory.read_text(encoding="utf-8"))
        selected_row = next(
            row for row in source_doc["tools"]
            if row["canonical_name"] == "ask_user"
        )
        source_doc["tools"].append(copy.deepcopy(selected_row))
        duplicate_path.write_text(
            json.dumps(source_doc, ensure_ascii=False), encoding="utf-8")
        duplicate_inventory_errors = validate_coverage(
            coverage, duplicate_path,
        )
        check(_has_code(
            duplicate_inventory_errors, "duplicate_selected_name"),
              "duplicate selected inventory name is rejected")
        try:
            selected_readonly_non_mcp_names(duplicate_path)
            duplicate_selection_raised = False
        except CoverageError as exc:
            duplicate_selection_raised = any(
                item.get("code") == "duplicate_selected_name"
                for item in exc.issues
            )
        check(duplicate_selection_raised,
              "selection function returns structured duplicate failure")

        malformed_path = root / "malformed-inventory.json"
        malformed_path.write_text("{not-json", encoding="utf-8")
        malformed_inventory_errors = validate_coverage(
            coverage, malformed_path,
        )
        check(_has_code(
            malformed_inventory_errors, "inventory_parse_error"),
              "malformed inventory returns structured validation error")
        try:
            selected_readonly_non_mcp_names(malformed_path)
            malformed_selection_raised = False
        except CoverageError as exc:
            malformed_selection_raised = any(
                item.get("code") == "inventory_parse_error"
                for item in exc.issues
            )
        check(malformed_selection_raised,
              "selection function returns structured parse failure")

        malformed_report_path = root / "malformed-coverage.json"
        malformed_report_path.write_text("{not-json", encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = coverage_main([
                "check",
                "--inventory", str(inventory),
                "--output", str(malformed_report_path),
            ])
        check(exit_code == 1
              and '"ok": false' in output.getvalue()
              and "Coverage" not in output.getvalue(),
              "malformed coverage JSON returns structured CLI failure")

        bad_row = copy.deepcopy(coverage)
        bad_row["entries"].append("not-an-object")
        bad_row_path = root / "bad-row.json"
        bad_row_path.write_text(
            json.dumps(bad_row, ensure_ascii=False), encoding="utf-8")
        bad_total = copy.deepcopy(coverage)
        bad_total["mapped_total"] = {}
        bad_total_path = root / "bad-total.json"
        bad_total_path.write_text(
            json.dumps(bad_total, ensure_ascii=False), encoding="utf-8")
        bad_non_object_path = root / "bad-non-object.json"
        bad_non_object_path.write_text("[]", encoding="utf-8")
        bad_syntax_path = root / "bad-syntax.json"
        bad_syntax_path.write_text("{not-json", encoding="utf-8")

        for label, path in (
            ("malformed row", bad_row_path),
            ("malformed total", bad_total_path),
            ("non-object report", bad_non_object_path),
            ("invalid JSON", bad_syntax_path),
        ):
            proc = _run_cli_check(path, inventory)
            try:
                payload = json.loads(proc.stdout)
            except Exception:
                payload = {}
            check(proc.returncode == 1
                  and proc.stderr == ""
                  and isinstance(payload.get("issues"), list)
                  and bool(payload["issues"]),
                  f"subprocess {label} fails closed with structured issues")

    selected = selected_readonly_non_mcp_names(inventory)
    fake = ToolRegistry()
    physical: dict[str, FakeReadTool] = {}
    for name in selected:
        tool = FakeReadTool(name)
        physical[name] = tool
        fake.register(tool)
    # A write tool deliberately stays outside B1.
    write = FakeReadTool("write_file", read_only=False)
    fake.register(write)
    specs = _selected_specs(selected)
    check({spec.tool for spec in specs.values()} == set(selected),
          "every selected tool has a real CapabilitySpec")
    capabilities = CapabilityRegistry(fake, specs)
    coverage_install = install_b1_readonly_gateway(fake, capabilities)
    check(set(coverage_install["installed"]) == set(selected),
          f"all selected names wrapped: {coverage_install['installed']}")

    executions: list[str] = []
    for name in selected:
        tool = fake.get(name)
        check(isinstance(tool, GatewayTool),
              f"{name} has no direct execution path")
        if not isinstance(tool, GatewayTool):
            continue
        check(tool.side_effect == "none" and tool.read_only is True,
              f"{name} is read-only through Gateway")
        result = await tool.execute()
        executions.append(str(result))
        check(str(result) == f"ok:{name}"
              and physical[name].calls == 1,
              f"{name} physically executed once through Gateway")
    check(len(executions) == 15, "all 15 fake physical calls completed")
    check(write.calls == 0 and not isinstance(fake.get("write_file"), GatewayTool),
          "write tool remains outside B1 and untouched")

    print(f"\n{_pass} passed / {_fail} failed")
    return 1 if _fail else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
