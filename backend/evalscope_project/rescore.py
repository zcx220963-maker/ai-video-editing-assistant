"""Rescore persisted predictions without calling the model again."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .cases import load_suite_cases
from .scoring import score_case
from .trace import write_result_atomic


def _latest_rows(index_path: Path) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for raw in index_path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("case_id"):
            rows[str(row["case_id"])] = row
    return rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sidecar-root", required=True)
    parser.add_argument("--suite", default="routing")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    root = Path(args.sidecar_root).resolve()
    index_rows = _latest_rows(root / "index.jsonl")
    cases = [
        case for case in load_suite_cases()
        if case.suite == args.suite
    ]
    if args.limit > 0:
        cases = cases[:args.limit]

    results: list[dict[str, Any]] = []
    for case in cases:
        row = index_rows.get(case.case_id)
        if row is None:
            results.append({
                "case_id": case.case_id,
                "status": "missing",
            })
            continue
        result_path = Path(str(row["case_result_path"]))
        trace_path = Path(str(row["project_trace_path"]))
        payload = json.loads(result_path.read_text(encoding="utf-8"))
        report = score_case(
            case,
            result=payload,
            trace_path=trace_path,
        )
        payload.update({
            "status": "passed" if report["passed"] else "failed",
            "hard_gate": report["hard_gate"],
            "score": report["score"],
            "failure_reasons": report["failure_reasons"],
            "scorer": report,
        })
        write_result_atomic(result_path, payload)
        results.append({
            "case_id": case.case_id,
            "status": payload["status"],
            "hard_gate": payload["hard_gate"],
            "failure_reasons": payload["failure_reasons"],
        })

    print(json.dumps({
        "total": len(results),
        "passed": sum(
            row.get("status") == "passed" for row in results),
        "results": results,
    }, ensure_ascii=False, indent=2))
    return 0 if all(
        row.get("status") == "passed" for row in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
