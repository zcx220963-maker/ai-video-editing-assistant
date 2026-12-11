"""Memory v2 基础层离线验证。

覆盖：配置默认关闭、Graphiti group_id 安全、事件去重、FilmVersion 与
RenderAttempt 判定、PostgreSQL 事件账本、Graphiti 写入失败重试。
不连接云端、不连接 FalkorDB。
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.graph_memory import (  # noqa: E402
    ENTITY_TYPES,
    IDENTITY_PROPERTIES,
    GraphitiContextSource,
    GraphitiEpisodeWriter,
    GraphMemoryConfig,
    GraphMemoryRecorderHook,
    GraphMemoryService,
    MemoryEvent,
    MemoryEventLedger,
    RecallGraphMemoryTool,
    agent_group_id,
    creative_revision_hash,
    film_group_id,
    is_render_attempt,
    is_version_change,
    user_group_id,
)
from agent_framework.hooks import AgentHookContext  # noqa: E402
from agent_framework.identity import use_identity  # noqa: E402
from agent_framework.memory import MemoryStore  # noqa: E402
from agent_framework.session import Session  # noqa: E402
from agent_framework.tool import ToolRegistry  # noqa: E402
from agent_framework.agent import Agent  # noqa: E402
from agent_framework.storage import build_storage  # noqa: E402
from agent_framework.graph_memory.graphiti_client import _first_json_document  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    if ok:
        print(f"  ok   {label}")
    else:
        _fails += 1
        print(f"  XX   {label}")


class FakeWriter:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.events: list[MemoryEvent] = []
        self.closed = False

    async def write(self, event: MemoryEvent) -> str:
        if self.fail:
            raise RuntimeError("cloud unavailable")
        self.events.append(event)
        return "episode-1"

    async def close(self) -> None:
        self.closed = True

    async def check_connectivity(self):
        return {
            "ok": True,
            "checks": {
                "llm": {"ok": True, "model": "memory-model"},
                "embedding": {"ok": True, "model": "embed-model", "dim": 1024},
                "graph": {"ok": True, "backend": "falkordb"},
            },
        }


class CaptureService:
    enabled = True

    def __init__(self) -> None:
        self.events: list[MemoryEvent] = []

    async def record(self, event: MemoryEvent):
        self.events.append(event)
        return {"id": event.id}, True


class SearchWriter:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def search(self, query: str, *, group_ids: list[str],
                     num_results: int = 8):
        from types import SimpleNamespace
        self.calls.append({"query": query, "groups": group_ids, "n": num_results})
        return [
            SimpleNamespace(fact="第3镜已经改为 wipe", valid_at="2026-12-01T10:00:00Z",
                            invalid_at=""),
            SimpleNamespace(fact="用户明确否决满屏粒子", valid_at="", invalid_at=""),
            SimpleNamespace(fact="第3镜旧版使用 fade", valid_at="2026-11-01T10:00:00Z",
                            invalid_at="2026-12-01T10:00:00Z"),
        ]


class CaptureGraphiti:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def add_episode(self, **kwargs):
        from types import SimpleNamespace
        self.calls.append(kwargs)
        return SimpleNamespace(episode=SimpleNamespace(uuid="episode-ontology"))


def case_config() -> None:
    print("\n=== ① 配置与作用域 ===")
    old = os.environ.get("GRAPH_MEMORY_MODE")
    try:
        os.environ.pop("GRAPH_MEMORY_MODE", None)
        cfg = GraphMemoryConfig.from_env()
        check(cfg.mode == "off" and not cfg.enabled, "未配置时默认 off")
        check(not cfg.injects_context and cfg.uses_legacy_memory,
              "off 模式不注入且保留旧记忆")
        os.environ["GRAPH_MEMORY_MODE"] = "shadow"
        os.environ["GRAPH_MEMORY_LLM_BASE_URL"] = "https://example.test/v1"
        os.environ["GRAPH_MEMORY_LLM_API_KEY"] = "secret"
        os.environ["GRAPH_MEMORY_LLM_MODEL"] = "memory-model"
        os.environ["GRAPH_MEMORY_EMBED_BASE_URL"] = "https://example.test/v1"
        os.environ["GRAPH_MEMORY_EMBED_API_KEY"] = "secret"
        os.environ["GRAPH_MEMORY_EMBED_MODEL"] = "embed-model"
        shadow = GraphMemoryConfig.from_env()
        check(shadow.enabled and not shadow.injects_context and shadow.cloud_ready,
              "shadow 记录事件但不注入，云端配置可识别")
        status = shadow.public_status()
        check("api_key" not in str(status), "公开状态不包含密钥")
        os.environ["GRAPH_MEMORY_MODE"] = "bad"
        try:
            GraphMemoryConfig.from_env()
            check(False, "非法模式应抛错")
        except ValueError:
            check(True, "非法模式直接抛错")
    finally:
        if old is None:
            os.environ.pop("GRAPH_MEMORY_MODE", None)
        else:
            os.environ["GRAPH_MEMORY_MODE"] = old
        for k in ("GRAPH_MEMORY_LLM_BASE_URL", "GRAPH_MEMORY_LLM_API_KEY",
                  "GRAPH_MEMORY_LLM_MODEL", "GRAPH_MEMORY_EMBED_BASE_URL",
                  "GRAPH_MEMORY_EMBED_API_KEY", "GRAPH_MEMORY_EMBED_MODEL"):
            os.environ.pop(k, None)

    groups = [
        user_group_id("u:中文/1"),
        film_group_id("u:中文/1", "conv:中文/2"),
        agent_group_id("u:中文/1", "director"),
    ]
    import re
    check(all(re.fullmatch(r"[A-Za-z0-9_-]+", g) for g in groups),
          f"Graphiti group_id 只含安全字符：{groups}")
    check(groups[1] == film_group_id("u:中文/1", "conv:中文/2"),
          "同一作用域分组稳定")
    check(groups[1] != film_group_id("u:中文/1", "conv:other"),
          "不同对话分组隔离")


def case_events() -> None:
    print("\n=== ② 事件与版本语义 ===")
    event = MemoryEvent.create(
        user_id="u-1", conversation_id="c-1", event_type="shot_rewritten",
        artifact_id="art-1", version_id="ver-1", run_id="run-1",
        payload={"facts": ["第3镜从 fade 改成 wipe"], "shot": 3},
        evidence={"source": "test"},
    )
    check(event.film_id == "c-1", "conversation_id 默认就是 film_id")
    check(event.dedupe_key and len(event.dedupe_key) == 64, "自动生成稳定去重键")
    same = MemoryEvent.create(
        user_id="u-1", conversation_id="c-1", event_type="shot_rewritten",
        artifact_id="art-1", version_id="ver-1", run_id="run-1",
        payload={"facts": ["第3镜从 fade 改成 wipe"], "shot": 3},
        evidence={"source": "test"},
        dedupe_key=event.dedupe_key,
    )
    check(same.dedupe_key == event.dedupe_key, "相同语义事件可复用去重键")
    check(is_version_change("shot_rewritten") and not is_render_attempt("shot_rewritten"),
          "镜头改写算 FilmVersion")
    check(is_render_attempt("render_attempt_started")
          and not is_version_change("render_attempt_started"),
          "重新渲染只算 RenderAttempt")

    h1 = creative_revision_hash(plan={"shots": [1, 2]}, shot_code="A", timeline={})
    h2 = creative_revision_hash(plan={"shots": [1, 2]}, shot_code="A", timeline={})
    h3 = creative_revision_hash(plan={"shots": [1, 2, 3]}, shot_code="A", timeline={})
    h4 = creative_revision_hash(plan={"shots": [1, 2]}, shot_code="B", timeline={})
    check(h1 == h2, "相同创作结构 hash 相同")
    check(h1 != h3 and h1 != h4, "分镜或镜头代码变化会改变 revision hash")


async def case_ledger() -> None:
    print("\n=== ③ 事件账本与 Graphiti 同步 ===")
    storage = build_storage("memory")
    await storage.start()
    try:
        await storage.users.provision("u-1")
        off = GraphMemoryService(GraphMemoryConfig(mode="off"),
                                 MemoryEventLedger(storage), None)
        off_event = MemoryEvent.create(
            user_id="u-1", conversation_id="c-off", event_type="film_created",
            payload={"facts": ["不应落账"]},
        )
        check(await off.record(off_event) is None
              and await storage.memory_events.count() == 0,
              "off 模式不写账本，现有行为不变")

        cfg = GraphMemoryConfig(
            mode="shadow", retry_delay_seconds=60, processing_timeout_seconds=1)
        writer = FakeWriter()
        svc = GraphMemoryService(cfg, MemoryEventLedger(storage), writer)
        event = MemoryEvent.create(
            user_id="u-1", conversation_id="c-1", event_type="plan_submitted",
            artifact_id="art-1", payload={"facts": ["分镜共三镜"]},
        )
        first = await svc.record(event)
        second = await svc.record(event)
        check(first is not None and first[1] is True, "第一次写入创建事件")
        check(second is not None and second[1] is False, "重复事件按 dedupe_key 幂等")
        check(await storage.memory_events.count() == 1, "账本只保留一行")

        report = await svc.drain_pending()
        check(report == {"claimed": 1, "done": 1, "error": 0}, f"成功同步：{report}")
        row = await storage.memory_events.by_dedupe(event.dedupe_key)
        check(row is not None and row["graph_status"] == "done"
              and row["graph_episode_uuid"] == "episode-1",
              "成功后记录 Graphiti Episode UUID")
        check(writer.events[0].graph_group_id == event.graph_group_id,
              "写入 Graphiti 时使用影片分组")

        failed_event = MemoryEvent.create(
            user_id="u-1", conversation_id="c-1", event_type="render_attempt_started",
            render_job_id="rj-1", payload={"facts": ["开始渲染"]},
        )
        await svc.record(failed_event)
        svc.writer = FakeWriter(fail=True)
        failed = await svc.drain_pending()
        check(failed["error"] == 1, f"Graphiti 失败不影响账本：{failed}")
        failed_row = await storage.memory_events.by_dedupe(failed_event.dedupe_key)
        check(failed_row is not None and failed_row["graph_status"] == "error"
              and "cloud unavailable" in failed_row["error"],
              "失败事件保留 error 以便重试")
        backed_off = await svc.drain_pending()
        check(backed_off["claimed"] == 0, f"失败事件遵守退避窗口：{backed_off}")

        svc.writer = FakeWriter()
        await storage.memory_events.db.update(
            "memory_events",
            {"updated_at": datetime.now(timezone.utc) - timedelta(seconds=120)},
            where={"id": failed_event.id},
        )
        retried = await svc.drain_pending()
        check(retried["done"] == 1, f"退避结束后可重试：{retried}")

        interrupted = MemoryEvent.create(
            user_id="u-1", conversation_id="c-1", event_type="timeline_revised",
            payload={"facts": ["时间线增加片尾"]},
        )
        await svc.record(interrupted)
        claimed = await svc.ledger.claim_pending(limit=1)
        check(claimed and claimed[0]["graph_status"] == "processing",
              "事件可被 worker 原子领取")
        await storage.memory_events.db.update(
            "memory_events",
            {"updated_at": datetime.now(timezone.utc) - timedelta(seconds=120)},
            where={"id": interrupted.id},
        )
        recovered = await svc.drain_pending()
        check(recovered["done"] == 1, f"超时 processing 事件自动回收：{recovered}")

        manual = MemoryEvent.create(
            user_id="u-1", conversation_id="c-1", event_type="style_changed",
            payload={"facts": ["改为剪纸风"]},
        )
        await svc.record(manual)
        await svc.ledger.mark_error(manual.id, "temporary outage")
        denied = await storage.memory_events.requeue(manual.id, "u-other")
        allowed = await storage.memory_events.requeue(manual.id, "u-1")
        check(denied is None and allowed is not None
              and allowed["graph_status"] == "pending" and allowed["error"] == "",
              "手动重试仅作用于本人 error 事件")
    finally:
        await storage.close()


async def case_ontology() -> None:
    print("\n=== ③·b Graphiti 项目本体 ===")
    required = {
        "FilmProject", "FilmVersion", "RenderAttempt", "Shot",
        "Decision", "Style", "Character", "AssetRef",
    }
    check(set(ENTITY_TYPES) == required, "项目本体覆盖影片、版本、渲染与创作实体")
    check(IDENTITY_PROPERTIES["FilmVersion"] == ["version_id"]
          and IDENTITY_PROPERTIES["RenderAttempt"] == ["render_job_id"],
          "版本和渲染使用稳定身份字段")
    parsed = _first_json_document('{"ok": true}\n额外说明不应导致整次抽取失败')
    check(parsed == '{"ok": true}', "兼容模型在 JSON 后附加解释文本")
    decision_cls = ENTITY_TYPES["Decision"]
    decision = decision_cls(
        decision_id=None, content="用户否决满屏粒子", scope="film", confidence=None)
    check(bool(decision.decision_id and decision.decision_id.startswith("decision-")),
          "本体身份字段缺失时生成确定性稳定 ID")

    fake = CaptureGraphiti()
    writer = GraphitiEpisodeWriter(
        GraphMemoryConfig(mode="shadow"), graphiti=fake)
    event = MemoryEvent.create(
        user_id="u-onto", conversation_id="film-onto",
        event_type="render_attempt_started",
        version_id="ver-onto", render_job_id="render-onto",
        payload={"facts": ["开始渲染"]},
    )
    await writer.write(event)
    call = fake.calls[0]
    check(call["entity_types"] is ENTITY_TYPES
          and call["identity_properties"] is IDENTITY_PROPERTIES,
          "add_episode 始终携带本体和身份属性")
    check("never a new FilmVersion" in call["custom_extraction_instructions"],
          "抽取指令明确区分重新渲染与版本变化")


async def case_hook() -> None:
    print("\n=== ④ MCP 工具事件 Hook ===")
    svc = CaptureService()
    hook = GraphMemoryRecorderHook(svc)
    ctx = AgentHookContext(
        session=Session(user_id="u-hook", conversation_id="c-hook"),
        extras={"run_id": "run-hook"},
    )
    with use_identity("u-hook", "c-hook", artifact_id="art-hook"):
        await hook.after_tool_call(
            ctx, "plan_short_film", {"prompt": "天空为什么蓝"},
            '{"ok":true}', 1.0, call_id="call-plan",
        )
        await hook.before_tool_call(
            ctx, "render_short_film", {"film_id": "f1"}, call_id="call-render",
        )
        await hook.after_tool_call(
            ctx, "render_short_film", {"film_id": "f1"},
            '{"ok":true}', 2.0, call_id="call-render",
        )
    types = [e.event_type for e in svc.events]
    check(types == ["plan_submitted", "render_attempt_started",
                    "render_attempt_succeeded"],
          f"MCP 计划与渲染事件齐全：{types}")
    check(all(e.run_id == "run-hook" and e.artifact_id == "art-hook"
              for e in svc.events),
          "Hook 事件带 run_id 与当前 artifact_id")


async def case_context_source() -> None:
    print("\n=== ⑤ Graphiti 只读上下文 ===")
    writer = SearchWriter()
    svc = GraphMemoryService(
        GraphMemoryConfig(mode="read", context_bytes=512),
        MemoryEventLedger(build_storage("memory")), writer,
    )
    source = GraphitiContextSource(svc)
    with use_identity("u-read", "c-read"):
        body = await source.render("第三镜怎么改")
    check(body is not None and "第3镜已经改为 wipe" in body,
          f"read 模式注入相关事实：{body}")
    check(writer.calls and len(writer.calls[0]["groups"]) == 2,
          "检索同时覆盖用户全局组和当前影片组")
    check(len((body or "").encode("utf-8")) <= 512,
          "记忆上下文受独立字节预算限制")
    check("旧版使用 fade" not in (body or ""), "默认上下文排除已失效事实")

    facts = await svc.recall_facts(
        "第三镜以前是什么转场", user_id="u-read",
        conversation_id="c-read", include_expired=True)
    check(any("旧版使用 fade" in row["fact"] for row in facts),
          "主动检索可选择包含历史失效事实")
    tool = RecallGraphMemoryTool(svc)
    with use_identity("u-read", "c-read"):
        recalled = await tool.execute("第三镜怎么改")
    check(tool.name == "recall_graph_memory" and tool.read_only
          and "第3镜已经改为 wipe" in recalled,
          "recall_graph_memory 在当前身份内返回相关事实")

    shadow = GraphMemoryService(
        GraphMemoryConfig(mode="shadow"), MemoryEventLedger(build_storage("memory")),
        SearchWriter(),
    )
    with use_identity("u-read", "c-read"):
        hidden = await GraphitiContextSource(shadow).render("第三镜怎么改")
    check(hidden is None, "shadow 模式只写不读")


async def case_agent_retro() -> None:
    print("\n=== ⑥ 计划复盘转发 MemoryEvent ===")
    storage = build_storage("memory")
    await storage.start()
    try:
        await storage.users.provision("u-retro")
        capture = CaptureService()
        agent = Agent(
            llm=None,
            registry=ToolRegistry(),
            storage=storage,
            memory_store=MemoryStore(storage),
            graph_memory=capture,
        )
        written = await agent._record_retro(
            [("user", "换一版计划的理由：不要满屏粒子")],
            user_id="u-retro", conversation_id="c-retro", run_id="run-retro",
        )
        check(bool(written), "旧记忆正常写入")
        check(capture.events and capture.events[-1].event_type == "plan_revised",
              "同一条复盘同时生成 plan_revised")
        check(capture.events[-1].run_id == "run-retro"
              and "满屏粒子" in str(capture.events[-1].payload),
              "图谱事件保留 run_id 与确定性复盘正文")
    finally:
        await storage.close()


async def case_worker_and_probe() -> None:
    print("\n=== ⑦ 后台同步与连通性探针 ===")
    storage = build_storage("memory")
    await storage.start()
    try:
        await storage.users.provision("u-worker")
        writer = FakeWriter()
        svc = GraphMemoryService(
            GraphMemoryConfig(
                mode="shadow",
                sync_interval_seconds=0.02,
                sync_batch_size=5,
                retry_delay_seconds=0,
            ),
            MemoryEventLedger(storage),
            writer,
        )
        await svc.start()
        event = MemoryEvent.create(
            user_id="u-worker", conversation_id="c-worker",
            event_type="film_created", payload={"facts": ["创建影片"]},
        )
        await svc.record(event)
        row = None
        for _ in range(100):
            row = await storage.memory_events.by_dedupe(event.dedupe_key)
            if row is not None and row["graph_status"] == "done":
                break
            await asyncio.sleep(0.01)
        check(row is not None and row["graph_status"] == "done",
              "后台 worker 自动同步 pending 事件")
        status = svc.status()
        check(status["sync"]["worker_running"], "状态接口可见 worker 正在运行")
        probe = await svc.check_connectivity()
        check(probe["ok"] and probe["checks"]["graph"]["backend"] == "falkordb",
              "连通性接口分项返回 LLM / Embedding / Graph")
        await svc.close()
        check(writer.closed and not svc.status()["sync"]["worker_running"],
              "关闭服务会停止 worker 并释放 writer")
    finally:
        await storage.close()


async def case_simple_http_events() -> None:
    print("\n=== ⑧ HTTP 快线事件语义 ===")
    from agent_framework import simple_api

    capture = CaptureService()
    job = {
        "id": "simple-job-1",
        "user_id": "u-simple",
        "conversation_id": "simple-conv-1",
        "film_id": "simple-conv-1",
        "prompt": "为什么会下雨",
        "title": "一场雨",
        "aspect": "portrait",
    }
    h1, v1 = simple_api._creative_version(job, code="<Series/>")
    h2, v2 = simple_api._creative_version(job, code="<Series><Shot/></Series>")
    check(h1 != h2 and v1 != v2, "镜头代码变化产生不同 FilmVersion")
    job["version_id"] = v1
    job["revision_hash"] = h1
    await simple_api._record_job_event(
        job, capture, "plan_submitted",
        facts=["形成分镜计划"], version_id=v1,
    )
    attempt = await simple_api._begin_render_attempt(
        job, capture, facts=["开始渲染"])
    check(capture.events and capture.events[0].event_type == "plan_submitted",
          "HTTP 快线记录计划版本")
    check(capture.events[-1].render_job_id == attempt
          and capture.events[-1].conversation_id == "simple-conv-1",
          "RenderAttempt 带独立 render_job_id 且归属于同一影片")
    check(capture.events[-1].version_id == v1,
          "渲染复用当前 FilmVersion，不另造版本")


async def main() -> int:
    case_config()
    case_events()
    await case_ledger()
    await case_ontology()
    await case_hook()
    await case_context_source()
    await case_agent_retro()
    await case_worker_and_probe()
    await case_simple_http_events()
    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
