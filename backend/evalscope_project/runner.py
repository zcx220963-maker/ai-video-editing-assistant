"""EvalScope AgentRunner registration for the project external-agent bridge."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .cases import (
    CaseSuiteError,
    read_case_manifest,
    resolve_case_metadata,
)


PROJECT_RUNNER = "project-agent"
_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]+")
_API: Any | None = None
_RUNNER_CLASS: type[Any] | None = None


class EvalScopeDependencyError(RuntimeError):
    """The optional EvalScope dependency is unavailable."""


def runner_name() -> str:
    return PROJECT_RUNNER


def _api() -> Any:
    global _API
    if _API is not None:
        return _API
    try:
        from evalscope.agent.external.runners import (
            AgentRunner,
            AgentRunResult,
            BridgeEndpoint,
            ExternalAgentTask,
            RunnerTimeoutError,
        )
        from evalscope.api.registry import (
            get_runner,
            list_runners,
            register_runner,
        )
    except ImportError as exc:
        raise EvalScopeDependencyError(
            "EvalScope is not installed in this environment. "
            "Create an isolated eval environment and run "
            "`python -m pip install -r backend/requirements-eval.txt`."
        ) from exc
    _API = type("EvalScopeAPI", (), {
        "AgentRunner": AgentRunner,
        "AgentRunResult": AgentRunResult,
        "BridgeEndpoint": BridgeEndpoint,
        "ExternalAgentTask": ExternalAgentTask,
        "RunnerTimeoutError": RunnerTimeoutError,
        "get_runner": staticmethod(get_runner),
        "list_runners": staticmethod(list_runners),
        "register_runner": staticmethod(register_runner),
    })
    return _API


def _project_python() -> Path:
    configured = os.getenv("PROJECT_EVAL_PYTHON", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / ".venv" / "Scripts" / "python.exe"


def _safe_id(value: Any) -> str:
    text = _SAFE_ID.sub("-", str(value or "").strip()).strip("-")
    return text or "unknown"


def _default_sidecar_root() -> Path:
    configured = os.getenv("PROJECT_EVAL_SIDECAR_ROOT", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent / ".runtime" / "sidecars"


def ensure_project_runner_registered() -> str:
    global _RUNNER_CLASS
    api = _api()
    registered = set(api.list_runners())
    if PROJECT_RUNNER in registered:
        return PROJECT_RUNNER
    if _RUNNER_CLASS is not None:
        return PROJECT_RUNNER

    @api.register_runner(PROJECT_RUNNER)
    class ProjectAgentRunner(api.AgentRunner):
        framework = PROJECT_RUNNER

        def __init__(
            self,
            *,
            model_name: str = "",
            project_python: str = "",
            sidecar_root: str = "",
            case_manifest: str = "",
            deterministic: bool = True,
            **kwargs: Any,
        ) -> None:
            self.model_name = str(model_name or "eval-model")
            self.project_python = (
                Path(project_python) if project_python else _project_python())
            self.sidecar_root = (
                Path(sidecar_root) if sidecar_root else _default_sidecar_root()
            ).resolve()
            manifest_value = case_manifest or os.getenv(
                "PROJECT_EVAL_CASE_MANIFEST", "").strip()
            self.case_manifest = (
                Path(manifest_value).resolve() if manifest_value else None)
            self.deterministic = bool(deterministic)
            self.kwargs = dict(kwargs)

        async def setup(self, env: Any) -> None:
            if not self.project_python.is_file():
                raise RuntimeError(
                    f"project evaluation Python not found: {self.project_python}")
            if self.case_manifest is not None and not self.case_manifest.is_file():
                raise RuntimeError(
                    f"project evaluation case manifest not found: "
                    f"{self.case_manifest}")

        async def run(
            self,
            task: Any,
            env: Any,
            bridge: Any,
        ) -> Any:
            metadata = dict(task.metadata or {})
            if self.case_manifest is not None:
                try:
                    manifest = read_case_manifest(self.case_manifest)
                    resolved = resolve_case_metadata(
                        manifest, metadata.get("sample_id"))
                except (CaseSuiteError, OSError, json.JSONDecodeError) as exc:
                    raise RuntimeError(
                        f"invalid project evaluation case manifest: {exc}") from exc
                metadata = {**metadata, **resolved}
            case_id = str(
                metadata.get("case_id")
                or f"case-{metadata.get('sample_id')}"
            )
            trial_id = str(bridge.trial_token).removeprefix("trial-")
            runtime_dir = (
                self.sidecar_root
                / _safe_id(trial_id)
                / _safe_id(case_id)
            )
            runtime_dir.mkdir(parents=True, exist_ok=True)
            case_path = runtime_dir / "case.json"
            result_path = runtime_dir / "result.json"
            trace_path = runtime_dir / "trace.jsonl"
            case_path.write_text(
                json.dumps({
                    **metadata,
                    "case_id": case_id,
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            env_vars = {
                "OPENAI_BASE_URL": f"{bridge.base_url}/openai/v1",
                "OPENAI_API_KEY": bridge.trial_token,
                "OPENAI_MODEL": self.model_name,
                "PROJECT_EVAL_MODE": "1",
                "PROJECT_EVAL_DETERMINISTIC": (
                    "1" if self.deterministic else "0"),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "PROJECT_EVAL_CASE_FILE": str(case_path),
                "PROJECT_EVAL_RESULT_FILE": str(result_path),
                "PROJECT_EVAL_TRACE_FILE": str(trace_path),
                "PROJECT_EVAL_RUN_ID": str(
                    metadata.get("run_id") or case_id),
                "PROJECT_EVAL_CASE_MANIFEST": (
                    str(self.case_manifest) if self.case_manifest else ""),
                "PROJECT_EVAL_SIDECAR_ROOT": str(self.sidecar_root),
            }
            result = await env.exec(
                [
                    str(self.project_python),
                    "-X",
                    "utf8",
                    "-m",
                    "evalscope_project.cli",
                ],
                input=task.instruction,
                timeout=task.timeout,
                env=env_vars,
            )
            if result.timed_out:
                raise api.RunnerTimeoutError(
                    f"project-agent timed out after {task.timeout}s")
            if result.returncode != 0:
                raise RuntimeError(
                    f"project-agent exited {result.returncode}: "
                    f"{(result.stderr or '')[:1200]}")
            if not result_path.is_file():
                raise RuntimeError("project-agent did not write result.json")
            payload = json.loads(result_path.read_text(encoding="utf-8"))
            index_row = {
                "case_id": case_id,
                "trial_id": trial_id,
                "suite": metadata.get("suite", ""),
                "case_result_path": str(result_path),
                "project_trace_path": str(trace_path),
                "runner": PROJECT_RUNNER,
            }
            index_path = self.sidecar_root / "index.jsonl"
            index_path.parent.mkdir(parents=True, exist_ok=True)
            with index_path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(
                    index_row, ensure_ascii=False, sort_keys=True) + "\n")
            return api.AgentRunResult(
                output=result.stdout,
                final_answer=str(payload.get("final_answer") or ""),
                metrics={
                    "wall_time": result.duration,
                    "returncode": result.returncode,
                    "case_result_path": str(result_path),
                    "project_trace_path": str(trace_path),
                    "llm_calls": payload.get("llm_calls", 0),
                    "tool_calls": payload.get("tool_calls", 0),
                },
            )

    _RUNNER_CLASS = ProjectAgentRunner
    return PROJECT_RUNNER


__all__ = [
    "EvalScopeDependencyError",
    "PROJECT_RUNNER",
    "ensure_project_runner_registered",
    "runner_name",
]
