"""Start and stop the local EvalScope dashboard with the FramePilot service."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path


def _port_is_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex((host, port)) == 0


def _health_payload(host: str, port: int) -> dict[str, object] | None:
    """Read local dashboard health without inheriting HTTP proxy settings."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(
            f"http://{host}:{port}/health",
            timeout=1,
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001
        return None


def probe_eval_dashboard() -> dict[str, object]:
    """Return the current local dashboard state for the project API/UI."""
    host = os.getenv("EVAL_DASHBOARD_HOST", "127.0.0.1").strip()
    try:
        port = int(os.getenv("EVAL_DASHBOARD_PORT", "9011"))
    except ValueError:
        port = 9011
    payload = _health_payload(host, port)
    return {
        "available": bool(payload and payload.get("status") == "ok"),
        "url": f"http://{host}:{port}/dashboard",
        "host": host,
        "port": port,
        "health": payload or {},
    }


@dataclass
class EvalDashboardHandle:
    process: subprocess.Popen[bytes] | None = None
    reused: bool = False

    def stop(self) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()


def ensure_eval_dashboard(backend_root: str | Path) -> EvalDashboardHandle:
    """Reuse a healthy dashboard or start one from the isolated eval runtime."""
    if os.getenv("EVAL_DASHBOARD_AUTOSTART", "1").strip().lower() in {
        "0", "false", "off", "no",
    }:
        return EvalDashboardHandle()

    host = os.getenv("EVAL_DASHBOARD_HOST", "127.0.0.1").strip()
    try:
        port = int(os.getenv("EVAL_DASHBOARD_PORT", "9011"))
    except ValueError:
        port = 9011
    if _port_is_open(host, port):
        return EvalDashboardHandle(reused=True)

    backend = Path(backend_root).resolve()
    project_root = backend.parent
    outer_root = project_root.parent
    executable_name = "evalscope.exe" if os.name == "nt" else "evalscope"
    executable = Path(
        os.getenv("EVAL_DASHBOARD_EXECUTABLE", "").strip()
        or outer_root / ".venvs" / "evalscope-1.15.1"
        / "Scripts" / executable_name
    )
    if not executable.is_file():
        raise RuntimeError(f"EvalScope executable not found: {executable}")
    dashboard_root = Path(
        os.getenv("EVAL_DASHBOARD_ROOT", "").strip()
        or project_root / ".tmp" / "project-evalscope-full2"
    ).resolve()
    log_dir = dashboard_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    stdout_path = log_dir / f"dashboard-{stamp}.out.log"
    stderr_path = log_dir / f"dashboard-{stamp}.err.log"
    stdout = stdout_path.open("ab")
    stderr = stderr_path.open("ab")
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    creationflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if os.name == "nt"
        else 0
    )
    try:
        process = subprocess.Popen(
            [
                str(executable),
                "service",
                "--host",
                host,
                "--port",
                str(port),
                "--outputs",
                str(dashboard_root),
            ],
            cwd=str(project_root),
            env=env,
            stdout=stdout,
            stderr=stderr,
            creationflags=creationflags,
        )
    finally:
        stdout.close()
        stderr.close()

    try:
        startup_timeout = max(
            5.0,
            float(os.getenv("EVAL_DASHBOARD_STARTUP_TIMEOUT", "35")),
        )
    except ValueError:
        startup_timeout = 35.0
    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        payload = _health_payload(host, port)
        if payload and payload.get("status") == "ok":
            return EvalDashboardHandle(process=process)
        time.sleep(0.35)
    if process.poll() is None:
        process.terminate()
    try:
        stderr_tail = stderr_path.read_text(
            encoding="utf-8", errors="replace")[-4000:]
        stdout_tail = stdout_path.read_text(
            encoding="utf-8", errors="replace")[-2000:]
    except OSError:
        stderr_tail = stdout_tail = ""
    raise RuntimeError(
        "EvalScope dashboard did not become healthy "
        f"within {startup_timeout:.0f}s; see {stderr_path}; "
        f"stderr={stderr_tail!r}; stdout={stdout_tail!r}")


__all__ = [
    "EvalDashboardHandle",
    "ensure_eval_dashboard",
    "probe_eval_dashboard",
]
