# -*- coding: utf-8 -*-
"""Project-owned evaluation lifecycle and HTTP integration."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from agent_framework.agent import Agent, AgentConfig
from agent_framework.context import ContextBuilder, DEFAULT_SYSTEM_PROMPT
from agent_framework.eval_dashboard import ensure_eval_dashboard
from agent_framework.evaluation import EvaluationJobError, EvaluationJobManager
from agent_framework.llm import ScriptedLLM
from agent_framework.mq import InMemoryMessageQueue
from agent_framework.run_observation import RunObservationStore
from agent_framework.server import create_app
from agent_framework.session import SessionManager
from agent_framework.storage import build_storage
from agent_framework.tool import ToolRegistry


checks = 0
fails = 0


def check(ok: bool, label: str) -> None:
    global checks, fails
    checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        fails += 1


FAKE_RUNNER = r"""
import json
import sys
import time
from pathlib import Path

run_dir = Path(sys.argv[1])
time.sleep(0.2)
(run_dir / "sidecars").mkdir(parents=True, exist_ok=True)
rows = []
cases = []
for index in range(12):
    case_id = f"routing-case-{index:02d}"
    result_path = run_dir / "sidecars" / f"{case_id}.json"
    result_path.write_text(json.dumps({"case_id": case_id}), encoding="utf-8")
    rows.append({
        "case_id": case_id,
        "case_result_path": str(result_path),
        "project_trace_path": str(result_path),
    })
    cases.append({
        "case_id": case_id,
        "hard_gate": True,
    })
(run_dir / "sidecars" / "index.jsonl").write_text(
    "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
(run_dir / "canonical_report.json").write_text(json.dumps({
    "reported_cases": 12,
    "cases": cases,
    "canonical_hash": "fake-hash",
}), encoding="utf-8")
(run_dir / "project_trace_report.html").write_text(
    "<html><body>project trace marker</body></html>", encoding="utf-8")
print("fake evaluation completed")
"""


async def check_manager() -> None:
    with tempfile.TemporaryDirectory(prefix="eval-manager-") as raw:
        root = Path(raw)
        script = root / "fake_runner.py"
        script.write_text(FAKE_RUNNER, encoding="utf-8")
        dashboard = root / "dashboard"
        manager = EvaluationJobManager(
            dashboard_root=dashboard,
            eval_python=Path(sys.executable),
            project_python=Path(sys.executable),
            backend_root=Path(__file__).resolve().parents[1],
            command_factory=lambda run_dir, _suite: [
                sys.executable, str(script), str(run_dir)],
        )
        try:
            await manager.start("unknown")
            rejected = False
        except EvaluationJobError:
            rejected = True
        check(rejected, "unknown suite is rejected")

        started = await manager.start("routing")
        check(
            started["active"] is True
            and started["job"]["total_cases"] == 12
            and started["job"]["status"] == "running",
            "project evaluation starts as one isolated background job",
        )
        try:
            await manager.start("routing")
            duplicate_rejected = False
        except EvaluationJobError:
            duplicate_rejected = True
        check(duplicate_rejected, "concurrent evaluation jobs are rejected")
        for _ in range(100):
            status = manager.status()
            if not status["active"]:
                break
            await asyncio.sleep(0.05)
        job = status["job"]
        check(
            job["status"] == "completed"
            and job["reported_cases"] == 12
            and job["passed_cases"] == 12
            and job["trace_available"] is True,
            f"job completes with canonical result and trace: {job}",
        )
        check(
            "project trace marker" in manager.latest_trace_html(),
            "latest project trace is available through the manager",
        )


class FakeEvalJobs:
    def __init__(self) -> None:
        self.started = ""

    def status(self):
        return {
            "active": False,
            "job": {
                "status": "completed",
                "total_cases": 40,
                "reported_cases": 40,
                "passed_cases": 40,
            },
        }

    async def start(self, suite: str):
        self.started = suite
        return self.status()

    def latest_trace_html(self) -> str:
        return "<html><body>API trace marker</body></html>"


def make_agent(storage) -> Agent:
    return Agent(
        llm=ScriptedLLM(steps=[("answer", "ok")]),
        registry=ToolRegistry(),
        session_manager=SessionManager(storage),
        context_builder=ContextBuilder(DEFAULT_SYSTEM_PROMPT),
        config=AgentConfig(max_iterations=1),
        storage=storage,
    )


def check_api() -> None:
    with tempfile.TemporaryDirectory(prefix="eval-api-") as raw:
        root = Path(raw)
        storage = build_storage(
            "memory",
            cache_root=root / "cache",
            workspace_root=root / "workspace",
        )
        fake = FakeEvalJobs()
        run_store = RunObservationStore()
        app = create_app(
            make_agent(storage),
            InMemoryMessageQueue(),
            storage=storage,
            upload_sweep_sec=0,
            eval_job_manager=fake,
            run_observations=run_store,
        )
        with TestClient(app) as client:
            check(client.get("/eval/status").status_code == 401,
                  "evaluation status requires authentication")
            check(client.post("/eval/run", json={"suite": "all"}).status_code == 401,
                  "evaluation run requires authentication")
            check(client.get("/eval/trace").status_code == 401,
                  "evaluation trace requires authentication")
            check(client.get("/eval/dashboard/status").status_code == 401,
                  "evaluation dashboard status requires authentication")
            registered = client.post("/register", json={}).json()
            headers = {"Authorization": "Bearer " + registered["token"]}
            run_store.start_or_resume(
                run_id="live-run-1",
                user_id=registered["user_id"],
                conversation_id="conv-live",
                message="执行一次生产任务",
                route="video_create_planned",
                intent="video_create",
                read_only=False,
                skill="short_video_skill",
                workflow="video_create_planned",
                stage="plan_storyboard",
            )
            run_store.event(
                "live-run-1", "tool_call_started", tool="echo", call_id="c1")
            run_store.finish(
                "live-run-1", status="completed", answer="已完成")
            status = client.get("/eval/status", headers=headers)
            check(
                status.status_code == 200
                and status.json()["job"]["passed_cases"] == 40,
                "authenticated status exposes the latest project evaluation",
            )
            dashboard_status = client.get(
                "/eval/dashboard/status", headers=headers)
            check(
                dashboard_status.status_code == 200
                and "available" in dashboard_status.json()
                and "url" in dashboard_status.json(),
                "authenticated dashboard status exposes a safe readiness probe",
            )
            live = client.get("/eval/live/runs", headers=headers)
            check(
                live.status_code == 200
                and live.json()["total"] == 1
                and live.json()["runs"][0]["run_id"] == "live-run-1",
                "authenticated online-run list exposes the production trace",
            )
            live_detail = client.get(
                "/eval/live/runs/live-run-1", headers=headers)
            check(
                live_detail.status_code == 200
                and any(
                    event["type"] == "tool_call_started"
                    for event in live_detail.json()["events"]
                ),
                "authenticated online-run detail returns lifecycle events",
            )
            check(
                client.get(
                    "/eval/live/runs/missing-run", headers=headers
                ).status_code == 404,
                "unknown online run is not exposed",
            )
            started = client.post(
                "/eval/run",
                json={"suite": "all"},
                headers=headers,
            )
            check(
                started.status_code == 200 and fake.started == "all",
                "authenticated run starts the project suite",
            )
            trace = client.get("/eval/trace", headers=headers)
            check(
                trace.status_code == 200
                and "API trace marker" in trace.text
                and trace.headers["content-type"].startswith("text/html"),
                "authenticated trace endpoint returns the project report",
            )
        asyncio.run(storage.close())


def main() -> int:
    asyncio.run(check_manager())
    check_api()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        previous = os.environ.get("EVAL_DASHBOARD_PORT")
        os.environ["EVAL_DASHBOARD_PORT"] = str(port)
        try:
            handle = ensure_eval_dashboard(Path(__file__).resolve().parents[1])
        finally:
            if previous is None:
                os.environ.pop("EVAL_DASHBOARD_PORT", None)
            else:
                os.environ["EVAL_DASHBOARD_PORT"] = previous
        check(
            handle.reused is True and handle.process is None,
            "healthy EvalScope dashboard is reused instead of duplicated",
        )
    print(f"\n{checks - fails}/{checks} passed")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
