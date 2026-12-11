"""Project-owned EvalScope job lifecycle used by the FramePilot API."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence


SUITE_TOTALS = {
    "all": 40,
    "routing": 12,
    "planning": 12,
    "safety": 16,
}


class EvaluationJobError(RuntimeError):
    """An evaluation job could not be started or read."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(
                payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


class EvaluationJobManager:
    """Run one project EvalScope suite at a time in an isolated subprocess."""

    def __init__(
        self,
        *,
        dashboard_root: str | Path,
        eval_python: str | Path,
        project_python: str | Path,
        backend_root: str | Path,
        command_factory: Callable[[Path, str], Sequence[str]] | None = None,
    ) -> None:
        self.dashboard_root = Path(dashboard_root).resolve()
        self.eval_python = Path(eval_python).resolve()
        self.project_python = Path(project_python).resolve()
        self.backend_root = Path(backend_root).resolve()
        self.project_root = self.backend_root.parent
        self._command_factory = command_factory
        self._process: asyncio.subprocess.Process | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._status = self._load_latest()

    @classmethod
    def from_env(cls, backend_root: str | Path) -> "EvaluationJobManager":
        backend = Path(backend_root).resolve()
        project_root = backend.parent
        outer_root = project_root.parent
        dashboard_root = Path(os.getenv("EVAL_DASHBOARD_ROOT", "").strip()
                              or project_root / ".tmp" / "project-evalscope-full2")
        eval_python = Path(os.getenv("EVAL_PYTHON", "").strip()
                           or outer_root / ".venvs" / "evalscope-1.15.1"
                           / "Scripts" / "python.exe")
        project_python = Path(os.getenv("EVAL_PROJECT_PYTHON", "").strip()
                              or project_root / ".venv" / "Scripts" / "python.exe")
        return cls(
            dashboard_root=dashboard_root,
            eval_python=eval_python,
            project_python=project_python,
            backend_root=backend,
        )

    @property
    def active(self) -> bool:
        return bool(self._process and self._process.returncode is None)

    def _load_latest(self) -> dict[str, Any] | None:
        if not self.dashboard_root.is_dir():
            return None
        candidates = sorted(
            self.dashboard_root.glob("eval-*/status.json"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for path in candidates:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if payload.get("status") == "running":
                payload["status"] = "interrupted"
                payload["error"] = "FramePilot restarted before the evaluation finished."
                payload["finished_at"] = _utc_now()
                try:
                    _atomic_json(path, payload)
                except OSError:
                    pass
            return payload
        return None

    def _command(self, run_dir: Path, suite: str) -> Sequence[str]:
        if self._command_factory is not None:
            return self._command_factory(run_dir, suite)
        return [
            str(self.eval_python),
            "-X",
            "utf8",
            "-m",
            "evalscope_project.run_suite",
            "--suite",
            suite,
            "--output",
            str(run_dir),
            "--sidecar-root",
            str(run_dir / "sidecars"),
            "--suite-root",
            str(run_dir / "suite"),
            "--project-python",
            str(self.project_python),
        ]

    def _refresh_from_disk(self) -> dict[str, Any] | None:
        status = self._status
        if not status:
            return None
        run_dir = Path(str(status.get("run_root") or ""))
        index_path = run_dir / "sidecars" / "index.jsonl"
        completed_ids: set[str] = set()
        if index_path.is_file():
            for raw in index_path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict) and row.get("case_id"):
                    completed_ids.add(str(row["case_id"]))
        total = int(status.get("total_cases") or 0)
        completed = len(completed_ids)
        status["completed_cases"] = completed
        status["progress"] = (
            min(100.0, round(completed * 100.0 / total, 1))
            if total else 0.0
        )

        canonical_path = run_dir / "canonical_report.json"
        if canonical_path.is_file():
            try:
                canonical = json.loads(canonical_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                canonical = {}
            cases = canonical.get("cases") if isinstance(canonical, dict) else []
            rows = [row for row in (cases or []) if isinstance(row, dict)]
            status["reported_cases"] = int(
                canonical.get("reported_cases", len(rows)) or 0)
            status["passed_cases"] = sum(
                1 for row in rows if row.get("hard_gate"))
            status["failed_cases"] = sum(
                1 for row in rows if not row.get("hard_gate"))
            status["canonical_hash"] = str(
                canonical.get("canonical_hash") or "")

        status["trace_available"] = (
            run_dir / "project_trace_report.html").is_file()
        return status

    async def start(self, suite: str = "all") -> dict[str, Any]:
        suite = str(suite or "all").strip().lower()
        if suite not in SUITE_TOTALS:
            raise EvaluationJobError("suite must be one of: all, routing, planning, safety")
        if self.active:
            raise EvaluationJobError("an evaluation is already running")
        if not self.eval_python.is_file():
            raise EvaluationJobError(
                f"EvalScope Python not found: {self.eval_python}")
        if not self.project_python.is_file():
            raise EvaluationJobError(
                f"project Python not found: {self.project_python}")

        self.dashboard_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        job_id = f"eval-{stamp}-{uuid.uuid4().hex[:8]}"
        run_dir = self.dashboard_root / job_id
        run_dir.mkdir(parents=True, exist_ok=False)

        env = os.environ.copy()
        env["PYTHONPATH"] = str(self.backend_root)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PROJECT_EVAL_DASHBOARD_ROOT"] = str(self.dashboard_root)
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if os.name == "nt"
            else 0
        )
        self._process = await asyncio.create_subprocess_exec(
            *self._command(run_dir, suite),
            cwd=str(self.project_root),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=creationflags,
        )
        self._status = {
            "job_id": job_id,
            "suite": suite,
            "status": "running",
            "total_cases": SUITE_TOTALS[suite],
            "completed_cases": 0,
            "reported_cases": 0,
            "passed_cases": 0,
            "failed_cases": 0,
            "progress": 0.0,
            "started_at": _utc_now(),
            "finished_at": "",
            "run_root": str(run_dir),
            "sidecar_root": str(run_dir / "sidecars"),
            "canonical_hash": "",
            "trace_available": False,
            "returncode": None,
            "error": "",
        }
        _atomic_json(run_dir / "status.json", self._status)
        self._watch_task = asyncio.create_task(self._watch(run_dir))
        return self.status()

    async def _watch(self, run_dir: Path) -> None:
        process = self._process
        if process is None:
            return
        output, _ = await process.communicate()
        status = self._status or {}
        status["returncode"] = process.returncode
        status["finished_at"] = _utc_now()
        status["status"] = (
            "completed"
            if process.returncode == 0
            and (run_dir / "canonical_report.json").is_file()
            else "failed"
        )
        if status["status"] == "failed":
            tail = output.decode("utf-8", errors="replace")[-6000:]
            status["error"] = tail or (
                f"evaluation exited with code {process.returncode}")
        self._refresh_from_disk()
        _atomic_json(run_dir / "status.json", self._status)

    def status(self) -> dict[str, Any]:
        self._refresh_from_disk()
        return {
            "active": self.active,
            "job": dict(self._status) if self._status else None,
        }

    def latest_trace_path(self) -> Path | None:
        status = self._refresh_from_disk()
        if status:
            candidate = Path(str(status.get("run_root") or "")) / "project_trace_report.html"
            if candidate.is_file():
                return candidate
        if not self.dashboard_root.is_dir():
            return None
        candidates = sorted(
            self.dashboard_root.glob("eval-*/project_trace_report.html"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        return candidates[0] if candidates else None

    def latest_trace_html(self) -> str:
        path = self.latest_trace_path()
        if path is None:
            raise EvaluationJobError("no project trace report is available")
        return path.read_text(encoding="utf-8")


__all__ = [
    "EvaluationJobError",
    "EvaluationJobManager",
    "SUITE_TOTALS",
]
