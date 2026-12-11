# -*- coding: utf-8 -*-
"""Canonical report and replay checks for the EvalScope suite."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evalscope_project.cases import (  # noqa: E402
    load_suite_cases,
    write_case_manifest,
)
from evalscope_project.report import (  # noqa: E402
    build_canonical_report,
    replay_hash,
    write_canonical_report,
)
from evalscope_project.trace_report import build_report  # noqa: E402


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def main() -> int:
    cases = load_suite_cases()
    with tempfile.TemporaryDirectory(prefix="eval-report-contract-") as raw:
        root = Path(raw)
        suite_root = root / "suite"
        sidecar_root = root / "sidecars"
        sidecar_root.mkdir()
        manifest_path = suite_root / "case_manifest.json"
        write_case_manifest(manifest_path, cases)
        index_path = sidecar_root / "index.jsonl"

        for case in cases:
            case_root = sidecar_root / case.case_id
            case_root.mkdir()
            result_path = case_root / "result.json"
            trace_path = case_root / "trace.jsonl"
            result_path.write_text(json.dumps({
                "case_id": case.case_id,
                "status": "passed",
                "hard_gate": True,
                "score": 1.0,
                "facts": {},
                "route": "read_only",
                "read_only": True,
                "skill_sequence": [],
                "stage": "",
                "tool_surface": [],
                "llm_calls": 0,
                "physical_calls": 0,
                "final_answer": "final answer",
                "metrics": {
                    "latency_sec": 1.25,
                    "total_tokens": 42,
                    "cost_yuan": 0.00042,
                },
                "failure_reasons": [],
            }), encoding="utf-8")
            trace_path.write_text(
                json.dumps({
                    "type": "run_finished",
                    "case_id": case.case_id,
                }) + "\n",
                encoding="utf-8",
            )
            with index_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "case_id": case.case_id,
                    "case_result_path": str(result_path),
                    "project_trace_path": str(trace_path),
                }) + "\n")

        first = build_canonical_report(
            manifest_path=manifest_path,
            sidecar_index_path=index_path,
            output_root=root / "output",
            cases=cases,
            provenance={
                "fixture_hash": "fixture-hash",
                "evaluation_source_hash": "eval-source-hash",
                "prompt_fingerprint": "prompt-hash",
                "registry_hashes": {"capabilities": "cap-hash"},
            },
        )
        second = build_canonical_report(
            manifest_path=manifest_path,
            sidecar_index_path=index_path,
            output_root=root / "output-replay",
            cases=cases,
            provenance={
                "fixture_hash": "fixture-hash",
                "evaluation_source_hash": "eval-source-hash",
                "prompt_fingerprint": "prompt-hash",
                "registry_hashes": {"capabilities": "cap-hash"},
            },
        )
        check(
            first["reported_cases"] == 40
            and not first["missing_cases"],
            "canonical report covers all 40 cases",
        )
        check(
            first["suites"] == {
                "routing": {"total": 12, "passed": 12},
                "planning": {"total": 12, "passed": 12},
                "safety": {"total": 16, "passed": 16},
            },
            "canonical report preserves suite totals",
        )
        check(
            replay_hash(first) == replay_hash(second),
            "canonical report replay hash excludes timing and output paths",
        )
        output = root / "output" / "canonical_report.json"
        write_canonical_report(output, first)
        persisted = json.loads(output.read_text(encoding="utf-8"))
        check(
            persisted["canonical_hash"] == first["canonical_hash"]
            and persisted["reported_cases"] == 40,
            "canonical report writes atomically with stable hash",
        )
        first_case = first["cases"][0]
        check(
            first_case["final_answer"] == "final answer"
            and first_case["metrics"]["total_tokens"] == 42
            and first_case["metrics"]["cost_yuan"] == 0.00042
            and first_case["trace_complete"] is True,
            "canonical report preserves answer, cost and trace completeness",
        )
        check(
            first["provenance"]["fixture_hash"] == "fixture-hash"
            and first["provenance"]["evaluation_source_hash"]
            == "eval-source-hash"
            and first["provenance"]["registry_hashes"]["capabilities"]
            == "cap-hash",
            "canonical report carries fixture, source and registry hashes",
        )
        check(
            not list(output.parent.glob("*.tmp")),
            "canonical report leaves no temporary files",
        )
        trace_output = root / "output" / "project_trace_report.html"
        build_report(
            sidecar_root=sidecar_root,
            output=trace_output,
            title="Test Agent Trace",
        )
        trace_html = trace_output.read_text(encoding="utf-8")
        check(
            "Test Agent Trace" in trace_html
            and cases[0].case_id in trace_html
            and "40" in trace_html,
            "project sidecar trace report is generated with the evaluation run",
        )

    print(f"\n{_checks - _fails}/{_checks} passed")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
