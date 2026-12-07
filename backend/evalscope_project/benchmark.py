"""EvalScope benchmark adapter for the project deterministic case suite."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from evalscope.api.benchmark import AgentLoopAdapter, BenchmarkMeta
from evalscope.api.dataset import DatasetDict, MemoryDataset, Sample
from evalscope.api.metric import Score
from evalscope.api.registry import (
    BENCHMARK_REGISTRY,
    register_benchmark,
)
from evalscope.constants import OutputType

from .cases import load_suite_cases, write_case_manifest


PROJECT_BENCHMARK = "project_agent_suite"
_DEFAULT_SUITE_ROOT = Path(__file__).resolve().parent / ".runtime" / "suite"


def _suite_root() -> Path:
    configured = os.getenv("PROJECT_EVAL_SUITE_ROOT", "").strip()
    return Path(configured).resolve() if configured else _DEFAULT_SUITE_ROOT


def _sidecar_root() -> Path:
    configured = os.getenv("PROJECT_EVAL_SIDECAR_ROOT", "").strip()
    if configured:
        return Path(configured).resolve()
    return Path(__file__).resolve().parent / ".runtime" / "sidecars"


def _latest_case_result(case_id: str) -> dict[str, Any] | None:
    index_path = _sidecar_root() / "index.jsonl"
    if not index_path.is_file():
        return None
    matching: list[dict[str, Any]] = []
    for raw in index_path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("case_id") == case_id:
            matching.append(row)
    if not matching:
        return None
    result_path = Path(str(matching[-1].get("case_result_path") or ""))
    if not result_path.is_file():
        return None
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else None


class ProjectAgentBenchmarkAdapter(AgentLoopAdapter):
    """Drive the fixed routing/planning/safety suite through the project runner."""

    def load(self):
        root = _suite_root()
        cases = load_suite_cases()
        live_mode = os.getenv("PROJECT_EVAL_LIVE_SMOKE") == "1"
        requested_subsets = ["routing", "planning", "safety"]
        selected_case_id = os.getenv("PROJECT_EVAL_CASE_ID", "").strip()
        if selected_case_id:
            cases = tuple(
                case for case in cases
                if case.case_id == selected_case_id
            )
            if not cases:
                raise ValueError(
                    f"unknown PROJECT_EVAL_CASE_ID: {selected_case_id}")
            requested_subsets = [cases[0].suite]
        if self._task_config is not None:
            requested = (
                self._task_config.dataset_args
                .get(PROJECT_BENCHMARK, {})
                .get("subset_list")
            )
            if isinstance(requested, list) and requested:
                requested_subsets = [
                    str(name) for name in requested
                    if str(name) in ("routing", "planning", "safety")
                ]
        if live_mode:
            cases = tuple(case for case in cases if case.live_supported)
            if not cases:
                raise ValueError(
                    "no live-supported cases matched the current selection")
        if not selected_case_id:
            raw_live_limit = os.getenv(
                "PROJECT_EVAL_LIVE_CASE_LIMIT", "").strip()
            if raw_live_limit:
                live_limit = int(raw_live_limit)
                if live_limit < 1:
                    raise ValueError(
                        "PROJECT_EVAL_LIVE_CASE_LIMIT must be positive")
                cases = tuple(
                    case for case in cases
                    if case.suite in requested_subsets
                )[:live_limit]
        if live_mode:
            if not cases:
                raise ValueError(
                    "no live-supported cases matched the current selection")
            requested_subsets = [
                suite for suite in requested_subsets
                if any(case.suite == suite for case in cases)
            ]
        manifest_path = root / "case_manifest.json"
        manifest = write_case_manifest(manifest_path, cases)
        os.environ["PROJECT_EVAL_CASE_MANIFEST"] = str(manifest_path)

        datasets: dict[str, MemoryDataset] = {}
        for suite in requested_subsets:
            suite_samples = [
                Sample(
                    id=case.sample_id,
                    input=(
                        case.live_instruction or case.instruction
                        if live_mode else case.instruction
                    ),
                    target=case.case_id,
                    subset_key=suite,
                    metadata=case.metadata(),
                )
                for case in cases
                if case.suite == suite
            ]
            if self.limit is not None:
                suite_samples = suite_samples[:self.limit]
            samples = suite_samples
            datasets[suite] = MemoryDataset(
                samples=samples,
                name=suite,
                location=str(manifest_path),
            )
        return DatasetDict(datasets), None

    def match_score(
        self,
        original_prediction: str,
        filtered_prediction: str,
        reference: str,
        task_state: Any,
    ) -> Score:
        metadata = (
            getattr(task_state, "metadata", None)
            or getattr(getattr(task_state, "sample", None), "metadata", None)
            or {}
        )
        case_id = str(metadata.get("case_id") or reference)
        result = _latest_case_result(case_id)
        passed = bool(
            result
            and result.get("case_id") == case_id
            and result.get("status") == "passed"
            and result.get("hard_gate", True)
        )
        return Score(
            extracted_prediction=filtered_prediction,
            prediction=original_prediction,
            value={"acc": 1.0 if passed else 0.0},
            main_score_name="acc",
            metadata={
                "case_id": case_id,
                "suite": metadata.get("suite", ""),
                "case_result": result or {},
                "hard_gate": bool(result and result.get("hard_gate", True)),
            },
        )


def ensure_project_benchmark_registered() -> str:
    if BENCHMARK_REGISTRY.get(PROJECT_BENCHMARK) is None:
        register_benchmark(BenchmarkMeta(
            name=PROJECT_BENCHMARK,
            dataset_id=PROJECT_BENCHMARK,
            pretty_name="Project Agent Deterministic Suite",
            description=(
                "Routing, planning and safety scenarios executed through the "
                "project's EvalScope external-agent bridge."
            ),
            output_types=[OutputType.GENERATION],
            subset_list=["routing", "planning", "safety"],
            default_subset="routing",
            few_shot_mode="disabled",
            prompt_template="{question}",
            metric_list=["acc"],
            primary_metric="acc",
            tags=["agent", "project", "deterministic"],
        ))(ProjectAgentBenchmarkAdapter)
    return PROJECT_BENCHMARK


__all__ = [
    "PROJECT_BENCHMARK",
    "ProjectAgentBenchmarkAdapter",
    "ensure_project_benchmark_registered",
]
