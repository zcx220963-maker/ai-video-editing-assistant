"""B2 write-native Gateway coverage report and validation CLI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from .tool_gateway_coverage import (
    CoverageError,
    DEFAULT_CAPABILITIES,
    DEFAULT_INVENTORY,
    DEFAULT_SKILLS,
    DEFAULT_WRITE_COVERAGE,
    _canonical,
    _issue_from_error,
    build_runtime_write_coverage,
    validate_write_coverage,
)


def generate_write_coverage_report(
    *,
    inventory_path: str | Path = DEFAULT_INVENTORY,
    skills_dir: str | Path = DEFAULT_SKILLS,
) -> dict[str, Any]:
    report = build_runtime_write_coverage(
        inventory_path=inventory_path, skills_dir=skills_dir,
    )
    errors = validate_write_coverage(report, inventory_path)
    if errors:
        raise CoverageError(
            "B2 coverage validation failed",
            issues=[_issue_from_error(item) for item in errors],
        )
    return report


def write_write_coverage_report(
    path: str | Path, report: Mapping[str, Any],
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("generate", "check"):
        item = sub.add_parser(command)
        item.add_argument("--inventory", default=str(DEFAULT_INVENTORY))
        item.add_argument("--capabilities", default=str(DEFAULT_CAPABILITIES))
        item.add_argument("--skills-dir", default=str(DEFAULT_SKILLS))
        item.add_argument("--output", default=str(DEFAULT_WRITE_COVERAGE))
    args = parser.parse_args(argv)
    try:
        current: Any = None
        if args.command == "check":
            path = Path(args.output)
            if not path.is_file():
                raise CoverageError(
                    f"write coverage report missing: {path}",
                    issues=[{
                        "code": "write_coverage_report_missing",
                        "message": str(path),
                    }],
                )
            current = json.loads(path.read_text(encoding="utf-8"))
            errors = validate_write_coverage(
                current, args.inventory, args.capabilities,
            )
            if errors:
                raise CoverageError(
                    "committed write coverage validation failed",
                    issues=[_issue_from_error(item) for item in errors],
                )
        report = generate_write_coverage_report(
            inventory_path=args.inventory, skills_dir=args.skills_dir,
        )
        if args.command == "generate":
            write_write_coverage_report(args.output, report)
        elif _canonical(current) != _canonical(report):
            raise CoverageError(
                f"write coverage report drift: {args.output}",
                issues=[{
                    "code": "write_coverage_report_drift",
                    "message": (
                        "committed report is semantically valid but differs "
                        "from generated canonical report"
                    ),
                }],
            )
        print(json.dumps({
            "selected": report["selected_count"],
            "fully_migrated": report["fully_migrated_count"],
            "missing": report["missing_gateway_wrappers"],
        }, ensure_ascii=False, indent=2))
        return 0
    except json.JSONDecodeError as exc:
        print(json.dumps({
            "ok": False,
            "error": "write_coverage_report_parse_error",
            "issues": [{
                "code": "write_coverage_report_parse_error",
                "message": str(exc),
            }],
        }, ensure_ascii=False, indent=2))
        return 1
    except CoverageError as exc:
        print(json.dumps({
            "ok": False,
            "error": str(exc),
            "issues": list(exc.issues),
        }, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
