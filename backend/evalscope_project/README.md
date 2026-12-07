# Project EvalScope External Bridge

This package registers a real EvalScope external AgentRunner and drives the
project through the bridge-backed model endpoint.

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
- Project sidecar index: `<sidecar-root>/index.jsonl`

The deterministic suite uses scripted fixture models unless `deterministic`
is explicitly disabled. It does not connect to production MCP, production
database, object storage, 8003, or a real model API.
