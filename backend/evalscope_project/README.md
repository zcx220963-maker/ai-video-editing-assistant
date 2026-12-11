# Project EvalScope External Bridge

This package registers a real EvalScope external AgentRunner and drives the
project through the bridge-backed model endpoint.

## FramePilot integration

`run_server.py` starts the isolated EvalScope dashboard when port `9011` is free.
The FramePilot `评测` drawer can then:

- start the deterministic 40-case suite without a terminal or model API cost;
- poll project-side progress while the suite runs;
- open the EvalScope report list and automatic AgentTrace;
- open the authenticated project Route/Skill/Stage/tool trace.

The same dashboard root is used by the job manager and the EvalScope service, so
new runs appear in the embedded report list as soon as EvalScope writes them.

Normal production conversations are also observed without changing their route or
tool permissions. `RunObservationHook` writes sanitized JSONL traces under
`backend/.runtime/run-observations/`, and the FramePilot `在线运行` view polls:

```text
GET /eval/live/runs
GET /eval/live/runs/{run_id}?after_seq=...
```

Each record includes the user request, Route/intent, Stage changes, LLM requests and
responses, tool calls and results, approvals, progress, token totals, final answer,
errors and timing.

## Deterministic suite

```powershell
$env:PYTHONPATH=(Resolve-Path 'backend').Path
& '..\..\.venvs\evalscope-1.15.1\Scripts\python.exe' `
  -m evalscope_project.run_suite --suite all
```

Useful scoped runs:

```powershell
-m evalscope_project.run_suite --suite routing
-m evalscope_project.run_suite --suite planning
-m evalscope_project.run_suite --suite safety
-m evalscope_project.run_suite --case-id safety-unapproved-write-03
```

## Live Agent smoke

The live smoke path calls the production `Agent.handle` entry point. It still
uses memory storage, isolated tools, and no production MCP/database.

Official mock smoke:

```powershell
-m evalscope_project.run_suite --live-smoke
```

Real OpenAI-compatible API smoke:

```powershell
Copy-Item backend\.env.eval.example backend\.env.eval
# Fill EVAL_API_BASE_URL, EVAL_API_MODEL and EVAL_API_KEY in backend\.env.eval

-m evalscope_project.run_suite --api-smoke
```

Use a dedicated evaluation key and cost budget. Do not reuse production
credentials.

Outputs:

- EvalScope predictions: `<output>/predictions/`
- EvalScope HTML report: `<output>/reports/report.html`
- Canonical report: `<output>/canonical_report.json`
- Project Route/Stage/tool trace: `<output>/project_trace_report.html`
- Project sidecar index: `<sidecar-root>/index.jsonl`

The deterministic suite uses scripted fixture models unless `deterministic`
is explicitly disabled. It does not connect to production MCP, production
database, object storage, 8003, or a real model API.

Deterministic runs set `PROJECT_EVAL_MODE=1` and
`JUDGE_MAIN_LLM_FALLBACK=0`. The project judge therefore cannot fall through to
a paid main-model call when a fixture intentionally omits a judge response.

The canonical report records the final answer, latency, token usage, cost,
per-tool arguments/results/order, approvals, trace completeness, fixture hash,
prompt fingerprint, evaluation-source hash and registry hashes. Replay hashes
exclude timing fields and output paths.
