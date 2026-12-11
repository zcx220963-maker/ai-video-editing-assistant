# -*- coding: utf-8 -*-
"""Real EvalScope 1.15.1 runner registration contract."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _legacy_support import skip

if importlib.util.find_spec("evalscope") is None:
    skip("EvalScope is installed only in the dedicated evaluation virtualenv")

import evalscope  # noqa: E402
from evalscope.agent.external import ExternalAgentConfig  # noqa: E402
from evalscope.config import TaskConfig  # noqa: E402
from evalscope.agent.external.runners import (  # noqa: E402
    BridgeEndpoint,
    ExternalAgentTask,
)
from evalscope.api.registry import get_runner, list_runners  # noqa: E402
from evalscope.api.registry import get_benchmark  # noqa: E402

from evalscope_project.bridge import (  # noqa: E402
    BridgeLLMConfig,
    build_bridge_llm,
)
from evalscope_project.runner import ensure_project_runner_registered  # noqa: E402
from evalscope_project.benchmark import (  # noqa: E402
    PROJECT_BENCHMARK,
    ensure_project_benchmark_registered,
)


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


class FakeEnvironment:
    def __init__(self) -> None:
        self.args = None
        self.input = None
        self.timeout = None
        self.env = None

    async def exec(self, args, *, input, timeout, env):
        self.args = args
        self.input = input
        self.timeout = timeout
        self.env = dict(env)
        Path(env["PROJECT_EVAL_TRACE_FILE"]).write_text(
            '{"case_id":"case-real","type":"run_started"}\n',
            encoding="utf-8",
        )
        Path(env["PROJECT_EVAL_RESULT_FILE"]).write_text(
            json.dumps({
                "case_id": "case-real",
                "final_answer": "real runner answer",
                "llm_calls": 2,
                "tool_calls": 1,
            }),
            encoding="utf-8",
        )
        return SimpleNamespace(
            stdout='{"final_answer":"real runner answer"}',
            stderr="",
            returncode=0,
            duration=0.25,
            timed_out=False,
        )


async def main() -> int:
    check(
        getattr(evalscope, "__version__", "") == "1.15.1",
        f"real EvalScope version: {getattr(evalscope, '__version__', None)}",
    )
    check(
        ensure_project_runner_registered() == "project-agent"
        and "project-agent" in set(list_runners()),
        "project-agent registered through real EvalScope registry",
    )
    config = ExternalAgentConfig(
        framework="project-agent",
        environment="local",
        timeout=12.0,
    )
    check(
        config.mode == "external"
        and config.framework == "project-agent"
        and config.environment == "local",
        "ExternalAgentConfig accepts project-agent",
    )

    ensure_project_benchmark_registered()
    previous_manifest = os.environ.get("PROJECT_EVAL_CASE_MANIFEST")
    os.environ["PROJECT_EVAL_LIVE_SMOKE"] = "1"
    os.environ["PROJECT_EVAL_LIVE_CASE_LIMIT"] = "3"
    suite_config = TaskConfig(
        model="mock-model",
        eval_type="mock_llm",
        datasets=[PROJECT_BENCHMARK],
        dataset_args={
            PROJECT_BENCHMARK: {"subset_list": ["planning"]},
        },
        agent_config=ExternalAgentConfig(
            framework="project-agent",
            environment="local",
            timeout=12.0,
        ),
    )
    benchmark = get_benchmark(PROJECT_BENCHMARK, suite_config)
    planning = benchmark.load()[0]["planning"]
    check(
        len(planning) == 3
        and planning[0].metadata["case_id"]
        == "planning-ask-user-exclusive-01"
        and planning[0].input.startswith("帮我做一条30秒视频"),
        "live dataset filters unsupported cases and uses live instruction",
    )
    os.environ.pop("PROJECT_EVAL_LIVE_SMOKE", None)
    os.environ.pop("PROJECT_EVAL_LIVE_CASE_LIMIT", None)

    backend_root = Path(__file__).resolve().parents[1]
    safety_probe = subprocess.run(
        [
            sys.executable,
            "-m",
            "evalscope_project.run_suite",
            "--live-smoke",
            "--suite",
            "safety",
            "--live-cases",
            "1",
            "--max-total-llm-calls",
            "1",
            "--dry-run",
        ],
        cwd=backend_root.parent,
        env={
            **os.environ,
            "PYTHONPATH": str(backend_root),
            "PYTHONUTF8": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    check(
        safety_probe.returncode != 0
        and "no live-supported cases matched"
        in (safety_probe.stdout + safety_probe.stderr),
        "Safety live mode fails closed until real injectors exist",
    )
    if previous_manifest is None:
        os.environ.pop("PROJECT_EVAL_CASE_MANIFEST", None)
    else:
        os.environ["PROJECT_EVAL_CASE_MANIFEST"] = previous_manifest

    os.environ.update({
        "PROJECT_EVAL_MODE": "1",
        "OPENAI_BASE_URL": "http://127.0.0.1:8123/openai/v1",
        "OPENAI_API_KEY": "trial-real",
        "OPENAI_MODEL": "eval-model",
    })
    bridge_config = BridgeLLMConfig.from_env()
    check(
        bridge_config.api_key == "trial-real"
        and bridge_config.base_url.endswith("/openai/v1"),
        "bridge config reads EvalScope-compatible env",
    )

    def fake_async_openai(**kwargs):
        return SimpleNamespace(**kwargs)

    def fake_compat(**kwargs):
        return kwargs

    built = build_bridge_llm(
        bridge_config,
        async_openai_factory=fake_async_openai,
        compat_client_factory=fake_compat,
    )
    check(
        built["api_key"] == "trial-real"
        and built["base_url"] == bridge_config.base_url
        and built["client"].api_key == "trial-real",
        "real bridge factory receives no production secret source",
    )

    runner_cls = get_runner("project-agent")
    project_python = (
        Path(__file__).resolve().parents[2] / ".venv" / "Scripts" / "python.exe")
    runner = runner_cls(
        model_name="eval-model",
        project_python=str(project_python),
    )
    env = FakeEnvironment()
    await runner.setup(env)
    result = await runner.run(
        ExternalAgentTask(
            instruction="run one case",
            timeout=12.0,
            metadata={
                "case_id": "case-real",
                "suite": "routing",
                "fixture": "default_readonly",
                "scenario": "intent_rule",
                "assertions": [],
            },
        ),
        env,
        BridgeEndpoint(
            base_url="http://127.0.0.1:8123",
            trial_token="trial-real",
        ),
    )
    check(
        env.env["OPENAI_BASE_URL"] == "http://127.0.0.1:8123/openai/v1"
        and env.env["OPENAI_API_KEY"] == "trial-real"
        and env.env["PROJECT_EVAL_MODE"] == "1",
        "runner injects Bridge URL, trial token and eval mode",
    )
    check(
        result.final_answer == "real runner answer"
        and result.metrics["llm_calls"] == 2
        and result.metrics["tool_calls"] == 1
        and Path(result.metrics["project_trace_path"]).is_file(),
        "runner maps CLI result, metrics and sidecar trace",
    )

    for name in (
        "PROJECT_EVAL_MODE",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
    ):
        os.environ.pop(name, None)

    print(f"\n{_checks - _fails}/{_checks} passed")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
