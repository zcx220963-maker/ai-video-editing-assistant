"""Run the project deterministic suite through real EvalScope."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .benchmark import (
    PROJECT_BENCHMARK,
    ensure_project_benchmark_registered,
)
from .cases import load_suite_cases, write_case_manifest
from .report import build_canonical_report, write_canonical_report
from .runner import PROJECT_RUNNER, ensure_project_runner_registered
from .trace_report import build_report


DEFAULT_OUTPUT = Path(__file__).resolve().parent / ".runtime" / "outputs"
DEFAULT_SIDECAR = Path(__file__).resolve().parent / ".runtime" / "sidecars"
DEFAULT_SUITE = Path(__file__).resolve().parent / ".runtime" / "suite"
BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _hash_paths(paths: list[Path], *, root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(
        (item for item in paths if item.is_file()),
        key=lambda item: item.relative_to(root).as_posix(),
    ):
        rel = path.relative_to(root).as_posix().encode("utf-8")
        content = path.read_bytes()
        digest.update(len(rel).to_bytes(8, "big"))
        digest.update(rel)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _provenance(manifest: dict[str, Any]) -> dict[str, Any]:
    eval_root = BACKEND_ROOT / "evalscope_project"
    config_root = BACKEND_ROOT / "config"
    skills_root = BACKEND_ROOT / "examples" / "skills"
    prompt_root = BACKEND_ROOT / "prompts"
    eval_sources = list(eval_root.rglob("*.py")) + list(
        eval_root.rglob("*.jsonl"))
    registry_hashes = {
        "capabilities": _hash_paths(
            [config_root / "capabilities.json"], root=BACKEND_ROOT),
        "mcp_capabilities": _hash_paths(
            [config_root / "mcp_capabilities.json"], root=BACKEND_ROOT),
        "routes": _hash_paths(
            [config_root / "routes.json"], root=BACKEND_ROOT),
        "workflows": _hash_paths(
            list(skills_root.rglob("workflow.json")), root=BACKEND_ROOT),
    }
    prompt_files = list(prompt_root.rglob("*.md")) + list(
        skills_root.rglob("SKILL.md"))
    return {
        "fixture_hash": str(manifest.get("suite_digest") or ""),
        "evaluation_source_hash": _hash_paths(
            eval_sources, root=BACKEND_ROOT),
        "prompt_fingerprint": _hash_paths(
            prompt_files, root=BACKEND_ROOT),
        "registry_hashes": registry_hashes,
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the project agent suite through EvalScope.")
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional maximum number of deterministic cases.",
    )
    parser.add_argument(
        "--suite",
        choices=("all", "routing", "planning", "safety"),
        default="all",
        help="Limit the run to one deterministic suite.",
    )
    parser.add_argument(
        "--case-id",
        default="",
        help="Run one explicit deterministic case.",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help="EvalScope output root.",
    )
    parser.add_argument(
        "--sidecar-root",
        default=str(DEFAULT_SIDECAR),
        help="Project sidecar trace/result root.",
    )
    parser.add_argument(
        "--suite-root",
        default=str(DEFAULT_SUITE),
        help="Case manifest root.",
    )
    parser.add_argument(
        "--project-python",
        default="",
        help="Project Python used by ProjectAgentRunner.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print configuration without running cases.",
    )
    parser.add_argument(
        "--reuse-output",
        default="",
        help="Reuse predictions from an existing EvalScope output run.",
    )
    parser.add_argument(
        "--rerun-review",
        action="store_true",
        help="Re-run review/scoring for cached predictions without inference.",
    )
    parser.add_argument(
        "--live-smoke",
        action="store_true",
        help=(
            "Drive the production Agent.handle path through the real "
            "EvalScope Bridge. Defaults to one capability-question case."
        ),
    )
    parser.add_argument(
        "--api-smoke",
        action="store_true",
        help=(
            "Run one live Agent smoke through a real OpenAI-compatible "
            "model API. Requires EVAL_API_BASE_URL and EVAL_API_KEY."
        ),
    )
    parser.add_argument(
        "--api-model",
        default=os.getenv("EVAL_API_MODEL", ""),
        help="Model id for --api-smoke.",
    )
    parser.add_argument(
        "--api-base-url",
        default=os.getenv("EVAL_API_BASE_URL", ""),
        help="OpenAI-compatible API base URL for --api-smoke.",
    )
    parser.add_argument(
        "--live-cases",
        type=int,
        default=1,
        help=(
            "Number of live Agent cases to run after --live-smoke or "
            "--api-smoke. Defaults to one."
        ),
    )
    parser.add_argument(
        "--max-total-llm-calls",
        type=int,
        default=int(os.getenv("EVAL_MAX_TOTAL_LLM_CALLS", "40")),
        help=(
            "Hard upper bound for the worst-case live evaluation LLM calls."
        ),
    )
    return parser.parse_args()


def _find_predictions(output_root: Path) -> list[Path]:
    return sorted(
        output_root.glob("**/predictions/*/*.jsonl"),
        key=lambda path: path.stat().st_mtime,
    )


def main() -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv(
            Path(__file__).resolve().parents[1] / ".env.eval",
            override=False,
        )
    except ImportError:
        pass
    args = _parse_args()
    if args.limit is not None and args.limit < 0:
        raise SystemExit("--limit must be non-negative")
    if args.live_cases < 1:
        raise SystemExit("--live-cases must be positive")
    if args.max_total_llm_calls < 1:
        raise SystemExit("--max-total-llm-calls must be positive")

    cases = load_suite_cases()
    suite_root = Path(args.suite_root).resolve()
    manifest_path = suite_root / "case_manifest.json"
    manifest = write_case_manifest(manifest_path, cases)
    sidecar_root = Path(args.sidecar_root).resolve()
    sidecar_root.mkdir(parents=True, exist_ok=True)
    output_root = Path(args.output).resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    os.environ["PROJECT_EVAL_SUITE_ROOT"] = str(suite_root)
    os.environ["PROJECT_EVAL_CASE_MANIFEST"] = str(manifest_path)
    os.environ["PROJECT_EVAL_SIDECAR_ROOT"] = str(sidecar_root)
    selected_case_id = args.case_id
    live_smoke = bool(args.live_smoke or args.api_smoke)
    if (
        live_smoke
        and not selected_case_id
        and args.live_cases == 1
        and args.suite in {"all", "routing"}
    ):
        selected_case_id = "routing-capability-can-generate-01"
    if selected_case_id:
        os.environ["PROJECT_EVAL_CASE_ID"] = selected_case_id
    else:
        os.environ.pop("PROJECT_EVAL_CASE_ID", None)
    if live_smoke:
        os.environ["PROJECT_EVAL_LIVE_SMOKE"] = "1"
        os.environ["PROJECT_EVAL_LIVE_CASE_LIMIT"] = str(args.live_cases)
        selected_cases = cases
        if selected_case_id:
            selected_cases = tuple(
                case for case in cases
                if case.case_id == selected_case_id
                and case.live_supported
            )
        else:
            suites = (
                {"routing", "planning", "safety"}
                if args.suite == "all" else {args.suite}
            )
            selected_cases = tuple(
                case for case in cases
                if case.suite in suites and case.live_supported
            )[:args.live_cases]
        if not selected_cases:
            raise SystemExit(
                "no live-supported cases matched the current selection")
        worst_case_calls = sum(
            int(case.budgets.get("max_llm_calls", 2))
            for case in selected_cases
        )
        if worst_case_calls > args.max_total_llm_calls:
            raise SystemExit(
                "live LLM budget rejected: "
                f"worst_case_calls={worst_case_calls} > "
                f"max_total_llm_calls={args.max_total_llm_calls}")
        print(
            f"live budget: cases={len(selected_cases)} "
            f"worst_case_llm_calls={worst_case_calls} "
            f"max_total_llm_calls={args.max_total_llm_calls}",
            flush=True,
        )
    else:
        os.environ.pop("PROJECT_EVAL_LIVE_SMOKE", None)
        os.environ.pop("PROJECT_EVAL_LIVE_CASE_LIMIT", None)

    ensure_project_runner_registered()
    ensure_project_benchmark_registered()

    import evalscope
    from evalscope import TaskConfig, run_task
    from evalscope.agent.external import ExternalAgentConfig

    project_python = (
        str(Path(args.project_python).resolve())
        if args.project_python
        else str(Path(__file__).resolve().parents[2] / ".venv" / "Scripts" / "python.exe")
    )
    subset_list = (
        ["routing", "planning", "safety"]
        if args.suite == "all" else [args.suite]
    )
    model_name = "mock-model"
    eval_type = "mock_llm"
    api_url = None
    api_key = None
    if args.api_smoke:
        api_key = os.getenv("EVAL_API_KEY", "").strip()
        if not args.api_base_url or not args.api_model or not api_key:
            raise SystemExit(
                "--api-smoke requires EVAL_API_BASE_URL, "
                "EVAL_API_MODEL and EVAL_API_KEY")
        model_name = args.api_model
        eval_type = "openai_api"
        api_url = args.api_base_url

    generation_config: dict[str, Any] = {}
    if args.api_smoke:
        generation_config = {
            "temperature": 0.0,
            "max_tokens": 2048,
            "timeout": 60.0,
            "retries": 1,
            "retry_interval": 0,
            "reasoning_history": "none",
            "extra_body": {
                "thinking": {"type": "disabled"},
            },
        }

    config = TaskConfig(
        model=model_name,
        eval_type=eval_type,
        api_url=api_url,
        api_key=api_key,
        datasets=[PROJECT_BENCHMARK],
        dataset_args={
            PROJECT_BENCHMARK: {
                "subset_list": subset_list,
            },
        },
        limit=args.limit,
        work_dir=str(output_root),
        use_cache=args.reuse_output or None,
        rerun_review=bool(args.rerun_review),
        no_timestamp=True,
        eval_batch_size=1,
        generation_config=generation_config,
        ignore_errors=bool(live_smoke),
        dry_run=args.dry_run,
        agent_config=ExternalAgentConfig(
            framework=PROJECT_RUNNER,
            environment="local",
            timeout=60.0 if live_smoke else 180.0,
            kwargs={
                "model_name": model_name,
                "project_python": project_python,
                "sidecar_root": str(sidecar_root),
                "case_manifest": str(manifest_path),
                "deterministic": not live_smoke,
            },
        ),
    )
    if args.dry_run:
        print(json.dumps({
            "evalscope_version": getattr(evalscope, "__version__", ""),
            "benchmark": PROJECT_BENCHMARK,
            "runner": PROJECT_RUNNER,
            "case_count": manifest["total"],
            "suite_digest": manifest["suite_digest"],
            "manifest": str(manifest_path),
            "sidecar_root": str(sidecar_root),
            "output_root": str(output_root),
        }, ensure_ascii=False, indent=2))
        run_task(config)
        return 0

    result: dict[str, Any] = run_task(config)
    predictions = _find_predictions(output_root)
    canonical = build_canonical_report(
        manifest_path=manifest_path,
        sidecar_index_path=sidecar_root / "index.jsonl",
        output_root=output_root,
        cases=cases,
        provenance=_provenance(manifest),
    )
    canonical_path = output_root / "canonical_report.json"
    write_canonical_report(canonical_path, canonical)
    project_trace_path = build_report(
        sidecar_root=sidecar_root,
        output=output_root / "project_trace_report.html",
        title="FramePilot Agent 执行链路",
    )
    summary = {
        "evalscope_version": getattr(evalscope, "__version__", ""),
        "benchmark": PROJECT_BENCHMARK,
        "runner": PROJECT_RUNNER,
        "case_count": manifest["total"],
        "suite_digest": manifest["suite_digest"],
        "manifest": str(manifest_path),
        "sidecar_root": str(sidecar_root),
        "output_root": str(output_root),
        "canonical_report": str(canonical_path),
        "canonical_hash": canonical["canonical_hash"],
        "project_trace_report": str(project_trace_path),
        "reported_cases": canonical["reported_cases"],
        "missing_cases": canonical["missing_cases"],
        "prediction_files": [str(path) for path in predictions],
        "result": result,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
