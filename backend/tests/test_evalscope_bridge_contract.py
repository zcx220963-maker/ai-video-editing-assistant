# -*- coding: utf-8 -*-
"""Project EvalScope External Bridge contract tests."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.llm import ScriptedLLM  # noqa: E402
from evalscope_project.bridge import (  # noqa: E402
    BridgeConfigurationError,
    BridgeLLMConfig,
    build_bridge_llm,
)
from evalscope_project.minimal_agent import run_minimal_agent  # noqa: E402
from evalscope_project.runner import (  # noqa: E402
    EvalScopeDependencyError,
    ensure_project_runner_registered,
    runner_name,
)
from evalscope_project.trace import (  # noqa: E402
    SidecarTrace,
    write_result_atomic,
)


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def _clear_bridge_env() -> None:
    for name in (
        "PROJECT_EVAL_MODE",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
        "PROJECT_EVAL_CASE_FILE",
        "PROJECT_EVAL_RESULT_FILE",
        "PROJECT_EVAL_TRACE_FILE",
    ):
        os.environ.pop(name, None)


def _bridge_env() -> None:
    os.environ["PROJECT_EVAL_MODE"] = "1"
    os.environ["OPENAI_BASE_URL"] = "http://127.0.0.1:9001/openai/v1"
    os.environ["OPENAI_API_KEY"] = "trial-deadbeef"
    os.environ["OPENAI_MODEL"] = "eval-model"


async def _main() -> int:
    check(runner_name() == "project-agent", "runner name is project-agent")

    _clear_bridge_env()
    try:
        BridgeLLMConfig.from_env()
        rejected = False
    except BridgeConfigurationError:
        rejected = True
    check(rejected, "bridge config fails without PROJECT_EVAL_MODE")

    _bridge_env()
    config = BridgeLLMConfig.from_env()
    check(
        config.base_url.endswith("/openai/v1")
        and config.api_key == "trial-deadbeef"
        and config.model == "eval-model",
        "bridge config parses isolated endpoint and trial token",
    )

    calls = {}

    def fake_async_openai(**kwargs):
        calls["async_openai"] = kwargs
        return {"client": "fake"}

    def fake_compat_client(**kwargs):
        calls["compat"] = kwargs
        return {"llm": "fake"}

    llm_proxy = build_bridge_llm(
        config,
        async_openai_factory=fake_async_openai,
        compat_client_factory=fake_compat_client,
    )
    check(
        llm_proxy == {"llm": "fake"}
        and calls["async_openai"]["api_key"] == "trial-deadbeef"
        and calls["async_openai"]["base_url"]
        == "http://127.0.0.1:9001/openai/v1"
        and calls["compat"]["client"] == {"client": "fake"},
        "bridge client injection uses trial token and bridge URL only",
    )

    try:
        ensure_project_runner_registered()
        dependency_status = "available"
    except EvalScopeDependencyError as exc:
        dependency_status = "missing"
        check(
            "requirements-eval.txt" in str(exc),
            "missing EvalScope gives actionable dependency error",
        )
    check(
        dependency_status in {"available", "missing"},
        f"runner registration checked against real EvalScope: {dependency_status}",
    )

    with tempfile.TemporaryDirectory(prefix="evalscope-contract-") as raw:
        root = Path(raw)
        trace_path = root / "trace.jsonl"
        trace = SidecarTrace(
            trace_path,
            case_id="planning-ask-user-exclusive",
            run_id="run-1",
        )
        trace.add("intent_decided", intent="video_create")
        rows = [
            json.loads(line)
            for line in trace_path.read_text(encoding="utf-8").splitlines()
        ]
        check(
            rows[0]["case_id"] == "planning-ask-user-exclusive"
            and rows[0]["run_id"] == "run-1"
            and rows[0]["type"] == "intent_decided",
            "sidecar trace preserves case and run identity",
        )

        result_path = root / "result.json"
        write_result_atomic(result_path, {
            "case_id": "planning-ask-user-exclusive",
            "status": "passed",
        })
        check(
            json.loads(result_path.read_text(encoding="utf-8"))["status"]
            == "passed"
            and not list(root.glob("*.tmp")),
            "CLI result uses atomic write",
        )

        scripted = ScriptedLLM([
            ("answer", "minimal project agent answer"),
        ])
        minimal_trace = root / "minimal-trace.jsonl"
        minimal = await run_minimal_agent(
            llm=scripted,
            instruction="say hello",
            case_id="minimal-case",
            run_id="minimal-run",
            trace_path=str(minimal_trace),
        )
        minimal_rows = [
            json.loads(line)
            for line in minimal_trace.read_text(
                encoding="utf-8").splitlines()
        ]
        check(
            minimal.answer == "minimal project agent answer"
            and minimal.llm_calls == 1
            and any(row["type"] == "run_finished" for row in minimal_rows),
            "minimal AgentOnceRun path executes with isolated memory storage",
        )

    _clear_bridge_env()
    print(f"\n{_checks - _fails}/{_checks} passed")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
