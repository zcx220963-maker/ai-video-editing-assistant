# -*- coding: utf-8 -*-
"""Real EvalScope External Agent Bridge smoke test with built-in mock runner."""

from __future__ import annotations

import json
import importlib.util
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _legacy_support import skip

if importlib.util.find_spec("evalscope") is None:
    skip("EvalScope is installed only in the dedicated evaluation virtualenv")

import evalscope  # noqa: E402
from evalscope import TaskConfig, run_task  # noqa: E402
from evalscope.agent.external import ExternalAgentConfig  # noqa: E402

from evalscope_project.runner import ensure_project_runner_registered  # noqa: E402


_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


def main() -> int:
    ensure_project_runner_registered()
    check(
        getattr(evalscope, "__version__", "") == "1.15.1",
        "real EvalScope version is 1.15.1",
    )
    with tempfile.TemporaryDirectory(
        prefix="evalscope-mock-bridge-",
        ignore_cleanup_errors=True,
    ) as raw:
        root = Path(raw)
        data = root / "data"
        output = root / "output"
        data.mkdir()
        output.mkdir()
        (data / "sample.jsonl").write_text(
            json.dumps({
                "query": "Smoke test question",
                "response": "Default output from mockllm/model",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        cfg = TaskConfig(
            model="mock-model",
            eval_type="mock_llm",
            datasets=["general_qa"],
            dataset_args={
                "general_qa": {
                    "local_path": str(data),
                    "subset_list": ["sample"],
                },
            },
            limit=1,
            work_dir=str(output),
            no_timestamp=True,
            eval_batch_size=1,
            agent_config=ExternalAgentConfig(
                framework="mock",
                environment="local",
                timeout=30.0,
            ),
        )
        run_task(cfg)
        predictions = list(
            (output / "predictions").glob("*/general_qa_sample.jsonl"))
        check(bool(predictions), "EvalScope mock bridge wrote predictions")
        prediction = json.loads(
            predictions[0].read_text(encoding="utf-8").splitlines()[0])
        trace = prediction.get("agent_trace") or {}
        event_types = [
            event.get("type") for event in trace.get("events") or ()
        ]
        check(
            trace.get("framework") == "mock"
            and bool(trace.get("trial_id"))
            and "run_start" in event_types
            and "model_generate" in event_types
            and "run_end" in event_types,
            f"EvalScope automatically records AgentTrace: {event_types}",
        )
        check(
            (output / "reports" / "report.html").is_file(),
            "EvalScope wrote an HTML report",
        )

    print(f"\n{_checks - _fails}/{_checks} passed")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
