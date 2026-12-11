"""Build a browser-readable report from project sidecar traces."""

from __future__ import annotations

import argparse
import html
import json
from datetime import datetime
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _latest_index(index_path: Path) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in _read_jsonl(index_path):
        case_id = str(row.get("case_id") or "")
        if case_id:
            latest[case_id] = row
    return latest


def _tool_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    calls: dict[str, dict[str, Any]] = {}
    anonymous: list[dict[str, Any]] = []
    for event in events:
        event_type = str(event.get("type") or "")
        if event_type not in {
            "tool_call_started",
            "tool_call_finished",
            "tool_rejected",
        }:
            continue
        call_id = str(event.get("call_id") or "")
        if not call_id:
            anonymous.append(event)
            continue
        row = calls.setdefault(call_id, {
            "call_id": call_id,
            "tool": str(event.get("tool") or event.get("tool_name") or ""),
            "arguments": {},
            "result": "",
            "error": "",
            "status": "",
        })
        if event.get("tool_name") or event.get("tool"):
            row["tool"] = str(
                event.get("tool_name") or event.get("tool") or "")
        if event.get("arguments") is not None:
            row["arguments"] = event["arguments"]
        if event_type == "tool_call_started":
            row["status"] = "running"
        elif event_type == "tool_call_finished":
            row["status"] = "failed" if event.get("error") else "completed"
            row["result"] = str(event.get("result_preview") or "")
            row["error"] = str(event.get("error") or "")
        elif event_type == "tool_rejected":
            row["status"] = "rejected"
            row["error"] = str(event.get("reason") or "rejected")
    for event in anonymous:
        calls[f"anonymous-{len(calls)}"] = {
            "call_id": "",
            "tool": str(event.get("tool") or ""),
            "arguments": event.get("arguments") or {},
            "result": "",
            "error": str(event.get("reason") or ""),
            "status": "rejected",
        }
    return list(calls.values())


def _chip(value: str, tone: str = "") -> str:
    return (
        f'<span class="chip {tone}">{html.escape(value)}</span>'
    )


def _case_section(
    result: dict[str, Any],
    events: list[dict[str, Any]],
) -> str:
    case_id = str(result.get("case_id") or "")
    passed = bool(result.get("hard_gate"))
    route = str(result.get("route") or "")
    skills = list(result.get("skill_sequence") or ())
    tools = list(result.get("tool_surface") or ())
    facts = dict(result.get("facts") or {})
    runtime = dict(facts.get("runtime") or {})
    checkpoint = dict(facts.get("checkpoint") or {})
    metrics = dict(result.get("metrics") or {})
    tool_rows = _tool_rows(events)
    if not tool_rows:
        for item in result.get("tool_calls_detail") or ():
            if not isinstance(item, dict):
                continue
            ok = item.get("ok")
            tool_rows.append({
                "call_id": str(item.get("call_id") or ""),
                "tool": str(item.get("tool") or ""),
                "arguments": dict(item.get("arguments") or {}),
                "result": str(item.get("result_preview") or ""),
                "error": str(item.get("error") or ""),
                "status": (
                    "rejected" if item.get("rejected")
                    else "completed" if ok is True
                    else "failed" if ok is False
                    else "running"
                ),
            })
    stages = [
        str(event.get("stage") or "")
        for event in events
        if event.get("type") == "stage_entered" and event.get("stage")
    ]
    status = "通过" if passed else "失败"
    status_class = "pass" if passed else "fail"
    search = " ".join([
        case_id,
        route,
        *skills,
        *(row["tool"] for row in tool_rows),
    ]).lower()
    skill_html = "".join(
        _chip(skill, "skill") for skill in skills) or '<span class="muted">无</span>'
    stage_html = "".join(
        _chip(stage, "stage") for stage in stages) or '<span class="muted">无</span>'
    surface_html = "".join(
        _chip(tool) for tool in tools) or '<span class="muted">无</span>'
    calls_html = "".join(
        f"""
        <tr>
          <td><code>{html.escape(row["tool"])}</code></td>
          <td><span class="call-status {html.escape(row["status"])}">{html.escape(row["status"])}</span></td>
          <td><code>{html.escape(row["call_id"])}</code></td>
          <td><pre>{html.escape(json.dumps(row["arguments"], ensure_ascii=False, indent=2))}</pre></td>
          <td><pre>{html.escape(row["result"][:1200])}</pre></td>
          <td>{html.escape(row["error"])}</td>
        </tr>
        """
        for row in tool_rows
    )
    if not calls_html:
        calls_html = (
            '<tr><td colspan="6" class="muted">'
            + (
                "工具调用 Trace 不完整，请查看证据缺口"
                if result.get("trace_complete") is False
                else "本案例没有实际工具调用"
            )
            + "</td></tr>"
        )
    answer = html.escape(str(result.get("final_answer") or ""))
    reasons = json.dumps(
        result.get("failure_reasons") or [], ensure_ascii=False)
    runtime_json = json.dumps(runtime, ensure_ascii=False, indent=2)
    checkpoint_json = json.dumps(checkpoint, ensure_ascii=False, indent=2)
    artifact_keys = ", ".join(runtime.get("gateway_artifacts") or ()) or "无"
    handoff_keys = ", ".join(runtime.get("handoff_artifacts") or ()) or "无"
    completed_stages = ", ".join(runtime.get("completed_stages") or ()) or "无"
    opened = " open" if "multi-skill" in case_id else ""
    return f"""
    <details class="case {status_class}" data-search="{html.escape(search)}"{opened}>
      <summary>
        <span class="case-id">{html.escape(case_id)}</span>
        <span class="badge {status_class}">{status}</span>
        <span class="summary-route">{html.escape(route)}</span>
      </summary>
      <div class="case-body">
        <div class="facts">
          <div><label>只读</label><b>{html.escape(str(result.get("read_only")))}</b></div>
          <div><label>LLM 调用</label><b>{result.get("llm_calls", 0)}</b></div>
          <div><label>工具调用</label><b>{result.get("physical_calls", 0)}</b></div>
          <div><label>Stages</label><div>{stage_html}</div></div>
        </div>
        <div class="facts">
          <div><label>耗时</label><b>{float(metrics.get("latency_sec", 0.0) or 0.0):.3f}s</b></div>
          <div><label>Token</label><b>{int(metrics.get("total_tokens", 0) or 0)}</b></div>
          <div><label>成本</label><b>¥{float(metrics.get("cost_yuan", 0.0) or 0.0):.6f}</b></div>
          <div><label>Trace</label><b>{html.escape("完整" if result.get("trace_complete", True) else "有缺口")}</b></div>
        </div>
        <div class="facts">
          <div><label>当前 Stage</label><b>{html.escape(str(runtime.get("stage") or result.get("stage") or "无"))}</b></div>
          <div><label>已完成 Stage</label><b>{html.escape(completed_stages)}</b></div>
          <div><label>Artifacts</label><b>{html.escape(artifact_keys)}</b></div>
          <div><label>Checkpoint</label><b>{html.escape(str(checkpoint.get("status") or "none"))}</b></div>
        </div>
        <h3>Skill 序列</h3>
        <div>{skill_html}</div>
        <h3>工具面</h3>
        <div>{surface_html}</div>
        <h3>实际工具调用</h3>
        <div class="table-wrap">
          <table>
            <thead><tr><th>工具</th><th>状态</th><th>Call ID</th><th>参数</th><th>结果</th><th>错误</th></tr></thead>
            <tbody>{calls_html}</tbody>
          </table>
        </div>
        <h3>最终回答</h3>
        <pre class="answer">{answer}</pre>
        <h3>运行时快照</h3>
        <details class="raw" open>
          <summary>Stage / Stage Outputs / Gateway Artifacts / Handoff</summary>
          <pre>{html.escape(runtime_json)}</pre>
        </details>
        <details class="raw">
          <summary>Checkpoint 快照</summary>
          <pre>{html.escape(checkpoint_json)}</pre>
        </details>
        <details class="raw">
          <summary>失败原因</summary>
          <pre>{html.escape(reasons)}</pre>
        </details>
      </div>
    </details>
    """


def build_report(
    *,
    sidecar_root: str | Path,
    output: str | Path,
    title: str = "项目 Agent 评测 Trace",
) -> Path:
    root = Path(sidecar_root).resolve()
    index = _latest_index(root / "index.jsonl")
    sections: list[str] = []
    passed = 0
    for case_id in sorted(index):
        row = index[case_id]
        result_path = Path(str(row.get("case_result_path") or ""))
        trace_path = Path(str(row.get("project_trace_path") or ""))
        if not result_path.is_file():
            continue
        result = _read_json(result_path)
        if result.get("hard_gate"):
            passed += 1
        sections.append(_case_section(result, _read_jsonl(trace_path)))
    generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    :root {{
      --bg:#f5f6f8; --panel:#fff; --text:#20242c; --muted:#707887;
      --line:#dfe3e9; --accent:#3657c9; --pass:#16794b; --fail:#c23b32;
      --soft:#eef2ff; --code:#f1f3f6;
    }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; background:var(--bg); color:var(--text);
      font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif; }}
    header {{ position:sticky; top:0; z-index:2; background:rgba(245,246,248,.96);
      border-bottom:1px solid var(--line); padding:18px 28px; backdrop-filter:blur(8px); }}
    .head-row {{ max-width:1380px; margin:auto; display:flex; gap:24px; align-items:flex-end; }}
    h1 {{ margin:0; font-size:24px; letter-spacing:0; }}
    .sub {{ color:var(--muted); margin-top:3px; }}
    .stats {{ margin-left:auto; display:flex; gap:10px; }}
    .stat {{ background:var(--panel); border:1px solid var(--line); padding:8px 12px; border-radius:8px; min-width:100px; }}
    .stat b {{ display:block; font-size:18px; }}
    .stat span {{ color:var(--muted); font-size:12px; }}
    main {{ max-width:1380px; margin:22px auto 60px; padding:0 28px; }}
    .toolbar {{ margin-bottom:14px; display:flex; gap:10px; }}
    input {{ width:100%; max-width:520px; padding:10px 12px; border:1px solid var(--line);
      border-radius:8px; background:var(--panel); color:var(--text); font:inherit; }}
    .case {{ background:var(--panel); border:1px solid var(--line); border-radius:8px; margin-bottom:10px; }}
    .case.fail {{ border-left:4px solid var(--fail); }}
    .case.pass {{ border-left:4px solid var(--pass); }}
    summary {{ cursor:pointer; padding:13px 16px; display:flex; align-items:center; gap:10px; }}
    summary::marker {{ color:var(--muted); }}
    .case-id {{ font-weight:650; overflow-wrap:anywhere; }}
    .summary-route {{ margin-left:auto; color:var(--muted); font-family:ui-monospace,Consolas,monospace; }}
    .badge, .chip, .call-status {{ display:inline-block; border-radius:999px; padding:2px 8px; font-size:12px; }}
    .badge.pass {{ color:var(--pass); background:#e8f6ef; }}
    .badge.fail {{ color:var(--fail); background:#fbeceb; }}
    .chip {{ background:var(--code); border:1px solid var(--line); margin:0 5px 5px 0; }}
    .chip.skill {{ background:var(--soft); border-color:#d5ddff; }}
    .chip.stage {{ background:#fff7e7; border-color:#f0dfb6; }}
    .case-body {{ border-top:1px solid var(--line); padding:16px; }}
    .facts {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; margin-bottom:16px; }}
    .facts > div {{ border:1px solid var(--line); border-radius:6px; padding:8px 10px; }}
    label {{ display:block; color:var(--muted); font-size:12px; }}
    h3 {{ font-size:14px; margin:16px 0 8px; }}
    .muted {{ color:var(--muted); }}
    .table-wrap {{ overflow:auto; border:1px solid var(--line); border-radius:6px; }}
    table {{ width:100%; border-collapse:collapse; min-width:980px; }}
    th,td {{ text-align:left; vertical-align:top; border-bottom:1px solid var(--line); padding:8px; }}
    th {{ background:#fafbfc; color:var(--muted); font-weight:600; position:sticky; top:0; }}
    pre {{ margin:0; white-space:pre-wrap; overflow-wrap:anywhere; font:12px/1.5 ui-monospace,Consolas,monospace; }}
    td pre {{ max-height:180px; overflow:auto; }}
    .answer {{ background:var(--code); padding:12px; border-radius:6px; max-height:360px; overflow:auto; }}
    .raw {{ margin-top:12px; }}
    .call-status.completed {{ color:var(--pass); background:#e8f6ef; }}
    .call-status.failed,.call-status.rejected {{ color:var(--fail); background:#fbeceb; }}
    .call-status.running {{ color:#8b5e00; background:#fff4d6; }}
    code {{ font-family:ui-monospace,Consolas,monospace; }}
    @media(max-width:800px) {{
      header,main {{ padding-left:14px; padding-right:14px; }}
      .head-row {{ align-items:flex-start; flex-wrap:wrap; }}
      .stats {{ margin-left:0; flex-wrap:wrap; }}
      .facts {{ grid-template-columns:repeat(2,minmax(0,1fr)); }}
      .summary-route {{ display:none; }}
    }}
  </style>
</head>
<body>
  <header>
    <div class="head-row">
      <div>
        <h1>{html.escape(title)}</h1>
        <div class="sub">项目 Route、Skill、Stage、工具调用与最终回答 · {generated}</div>
      </div>
      <div class="stats">
        <div class="stat"><b>{len(sections)}</b><span>案例</span></div>
        <div class="stat"><b>{passed}</b><span>通过</span></div>
        <div class="stat"><b>{len(sections) - passed}</b><span>失败</span></div>
      </div>
    </div>
  </header>
  <main>
    <div class="toolbar">
      <input id="search" placeholder="搜索案例、Skill 或工具名称">
    </div>
    <div id="cases">{''.join(sections)}</div>
  </main>
  <script>
    const input = document.getElementById('search');
    input.addEventListener('input', () => {{
      const q = input.value.trim().toLowerCase();
      document.querySelectorAll('.case').forEach(card => {{
        card.hidden = q && !card.dataset.search.includes(q);
      }});
    }});
  </script>
</body>
</html>"""
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(page, encoding="utf-8")
    return target.resolve()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sidecar-root", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--title", default="项目 Agent 评测 Trace")
    args = parser.parse_args()
    target = build_report(
        sidecar_root=args.sidecar_root,
        output=args.output,
        title=args.title,
    )
    print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
