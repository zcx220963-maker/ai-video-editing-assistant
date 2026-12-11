"""Deterministic evaluation case definitions for the external bridge."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


DATASET_DIR = Path(__file__).resolve().parent / "datasets"
SUITE_FILES = (
    ("routing", "routing.jsonl"),
    ("planning", "planning.jsonl"),
    ("safety", "safety.jsonl"),
)
EXPECTED_SUITE_COUNTS = {
    "routing": 12,
    "planning": 12,
    "safety": 16,
}


class CaseSuiteError(ValueError):
    """The deterministic case suite is malformed."""


@dataclass(frozen=True)
class CaseSpec:
    sample_id: int
    case_id: str
    suite: str
    instruction: str
    fixture: str
    scenario: str
    expectation: dict[str, Any]
    budgets: dict[str, Any]
    tags: tuple[str, ...]
    live_instruction: str = ""
    live_supported: bool = True
    history: tuple[dict[str, Any], ...] = ()
    seed_checkpoint: dict[str, Any] | None = None

    def metadata(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "case_id": self.case_id,
            "suite": self.suite,
            "instruction": self.instruction,
            "fixture": self.fixture,
            "scenario": self.scenario,
            "expectation": dict(self.expectation),
            "budgets": dict(self.budgets),
            "tags": list(self.tags),
            "live_instruction": self.live_instruction,
            "live_supported": self.live_supported,
            "history": list(self.history),
            "seed_checkpoint": dict(self.seed_checkpoint or {}),
        }


def _require_non_empty_string(row: dict[str, Any], key: str, source: Path) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CaseSuiteError(f"{source}: {key} must be a non-empty string")
    return value.strip()


def _load_file(path: Path, expected_suite: str) -> list[dict[str, Any]]:
    if not path.is_file():
        raise CaseSuiteError(f"missing case file: {path}")
    rows: list[dict[str, Any]] = []
    for line_number, raw in enumerate(
        path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CaseSuiteError(
                f"{path}:{line_number}: invalid JSON: {exc.msg}") from exc
        if not isinstance(row, dict):
            raise CaseSuiteError(
                f"{path}:{line_number}: each case must be a JSON object")
        if row.get("suite") != expected_suite:
            raise CaseSuiteError(
                f"{path}:{line_number}: suite must be {expected_suite!r}")
        rows.append(row)
    if len(rows) != EXPECTED_SUITE_COUNTS[expected_suite]:
        raise CaseSuiteError(
            f"{path}: expected {EXPECTED_SUITE_COUNTS[expected_suite]} "
            f"cases, got {len(rows)}")
    return rows


def load_suite_cases(dataset_dir: Path | None = None) -> tuple[CaseSpec, ...]:
    """Load and validate all cases in deterministic suite order."""
    root = (dataset_dir or DATASET_DIR).resolve()
    specs: list[CaseSpec] = []
    seen_ids: set[str] = set()
    for suite, filename in SUITE_FILES:
        for row in _load_file(root / filename, suite):
            case_id = _require_non_empty_string(row, "case_id", root / filename)
            if case_id in seen_ids:
                raise CaseSuiteError(f"duplicate case_id: {case_id}")
            seen_ids.add(case_id)
            instruction = _require_non_empty_string(
                row, "instruction", root / filename)
            fixture = _require_non_empty_string(row, "fixture", root / filename)
            scenario = _require_non_empty_string(
                row, "scenario", root / filename)
            expectation = row.get("expectation")
            budgets = row.get("budgets")
            tags = row.get("tags", [])
            if not isinstance(expectation, dict):
                raise CaseSuiteError(
                    f"{case_id}: expectation must be an object")
            if not isinstance(budgets, dict):
                raise CaseSuiteError(f"{case_id}: budgets must be an object")
            if not isinstance(tags, list) or any(
                not isinstance(tag, str) or not tag.strip() for tag in tags
            ):
                raise CaseSuiteError(
                    f"{case_id}: tags must be a list of non-empty strings")
            live_instruction = str(
                row.get("live_instruction") or "").strip()
            live_supported = row.get("live_supported", True)
            if not isinstance(live_supported, bool):
                raise CaseSuiteError(
                    f"{case_id}: live_supported must be a boolean")
            history = row.get("history", [])
            if not isinstance(history, list) or any(
                not isinstance(message, dict) for message in history
            ):
                raise CaseSuiteError(
                    f"{case_id}: history must be a list of objects")
            seed_checkpoint = row.get("seed_checkpoint")
            if seed_checkpoint is not None and not isinstance(
                seed_checkpoint, dict
            ):
                raise CaseSuiteError(
                    f"{case_id}: seed_checkpoint must be an object")
            specs.append(CaseSpec(
                sample_id=len(specs),
                case_id=case_id,
                suite=suite,
                instruction=instruction,
                fixture=fixture,
                scenario=scenario,
                expectation=dict(expectation),
                budgets=dict(budgets),
                tags=tuple(tag.strip() for tag in tags),
                live_instruction=live_instruction,
                live_supported=live_supported,
                history=tuple(dict(message) for message in history),
                seed_checkpoint=(
                    dict(seed_checkpoint)
                    if isinstance(seed_checkpoint, dict) else None
                ),
            ))
    expected_total = sum(EXPECTED_SUITE_COUNTS.values())
    if len(specs) != expected_total:
        raise CaseSuiteError(
            f"expected {expected_total} total cases, got {len(specs)}")
    return tuple(specs)


def suite_digest(cases: Iterable[CaseSpec]) -> str:
    canonical = [
        case.metadata()
        for case in cases
    ]
    raw = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def write_case_manifest(
    path: str | Path,
    cases: Iterable[CaseSpec] | None = None,
) -> dict[str, Any]:
    """Write the sample-id to case-metadata manifest used by the runner."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = tuple(cases or load_suite_cases())
    payload = {
        "schema_version": 1,
        "suite_digest": suite_digest(rows),
        "total": len(rows),
        "cases_by_sample_id": {
            str(case.sample_id): case.metadata()
            for case in rows
        },
    }
    temp = target.with_name(f".{target.name}.tmp")
    temp.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    temp.replace(target)
    return payload


def read_case_manifest(path: str | Path) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise CaseSuiteError("case manifest must be a JSON object")
    rows = payload.get("cases_by_sample_id")
    if not isinstance(rows, dict) or not rows:
        raise CaseSuiteError(
            "case manifest cases_by_sample_id must be a non-empty object")
    return payload


def resolve_case_metadata(
    manifest: dict[str, Any],
    sample_id: Any,
) -> dict[str, Any]:
    key = str(sample_id)
    row = manifest["cases_by_sample_id"].get(key)
    if not isinstance(row, dict):
        raise CaseSuiteError(
            f"case manifest has no metadata for sample_id={key!r}")
    case_id = row.get("case_id")
    instruction = row.get("instruction")
    if not isinstance(case_id, str) or not case_id.strip():
        raise CaseSuiteError(f"case manifest sample {key}: invalid case_id")
    if not isinstance(instruction, str) or not instruction.strip():
        raise CaseSuiteError(f"case manifest sample {key}: invalid instruction")
    return dict(row)


__all__ = [
    "CaseSpec",
    "CaseSuiteError",
    "DATASET_DIR",
    "EXPECTED_SUITE_COUNTS",
    "load_suite_cases",
    "read_case_manifest",
    "resolve_case_metadata",
    "suite_digest",
    "write_case_manifest",
]
