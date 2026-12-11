# -*- coding: utf-8 -*-
"""Phase-A ToolGateway vertical slice for audio_bgm_edit."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_framework.registries import (  # noqa: E402
    CapabilityRegistry, GatewayTool, StageRuntime, ToolGateway, WorkflowRegistry,
)
from agent_framework.registries.gateway import (  # noqa: E402
    GatewayCompletionReceipt, GatewayResult, gateway_approval_key,
    artifact_contract_for_spec, artifact_record_digest, canonical_digest,
    use_gateway_approvals,
    use_gateway_call_id,
)
from agent_framework.registries.contracts import (  # noqa: E402
    CapabilitySpec, PreconditionSpec, StageSpec, ToolBinding, WorkflowSpec,
)
from agent_framework.run_state import RunState  # noqa: E402
from agent_framework.tool import (  # noqa: E402
    Tool, ToolError, ToolRegistry, UnknownToolError, is_tool_error,
)
from agent_framework.tools.short_video import SetFilmBgmTool  # noqa: E402
from open_storyline.simple import project  # noqa: E402

_checks = 0
_fails = 0


def check(ok: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    print(f"  {'ok' if ok else 'XX'}   {label}")
    if not ok:
        _fails += 1


class ListFilms(Tool):
    @property
    def name(self) -> str:
        return "list_short_films"

    @property
    def description(self) -> str:
        return "list"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}, "required": []}

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **_: object) -> str:
        return json.dumps({"ok": True, "films": [{"id": "film-1"}]})


class WebSearch(Tool):
    calls = 0

    @property
    def name(self) -> str:
        return "web_search"

    @property
    def description(self) -> str:
        return "search"

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer"},
            },
            "required": ["query"],
        }

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, query: str, max_results: int = 1) -> str:
        type(self).calls += 1
        return json.dumps({
            "ok": True,
            "results": [
                {"title": query, "url": "https://example.com", "snippet": "ok"}
            ][:max_results],
        })


class ReadFilm(Tool):
    calls = 0

    @property
    def name(self) -> str:
        return "read_short_film"

    @property
    def description(self) -> str:
        return "read"

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {"film_id": {"type": "string"}},
            "required": ["film_id"],
        }

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, film_id: str) -> str:
        type(self).calls += 1
        return json.dumps({
            "ok": True, "film_id": film_id,
            "verified_result": {"film_id": film_id},
        })


class SetBgm(Tool):
    calls = 0

    @property
    def name(self) -> str:
        return "set_film_bgm"

    @property
    def description(self) -> str:
        return "write"

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "film_id": {"type": "string"},
                "bgm": {"type": "string"},
                "start_sec": {"type": "number"},
            },
            "required": ["film_id", "bgm"],
        }

    @property
    def read_only(self) -> bool:
        return False

    async def execute(self, film_id: str, bgm: str,
                      start_sec: float = 0.0) -> str:
        type(self).calls += 1
        if bgm == "missing-song.mp3":
            return json.dumps({
                "ok": False,
                "error": f"找不到指定的 BGM：{bgm}",
            })
        return json.dumps({
            "ok": True,
            "video_object_key": f"renders/{film_id}-{bgm}.mp4",
            "media_url": f"http://media/{film_id}-{bgm}.mp4",
            "bgm_metadata": {"source": bgm, "start_sec": start_sec},
        })


class McpSetBgm(SetBgm):
    calls = 0

    @property
    def name(self) -> str:
        return "mcp_set_film_bgm"

    async def execute(self, film_id: str, bgm: str,
                      start_sec: float = 0.0) -> str:
        type(self).calls += 1
        return json.dumps({
            "ok": True,
            "video_object_key": f"mcp/{film_id}-{bgm}.mp4",
            "media_url": f"http://mcp/{film_id}-{bgm}.mp4",
            "bgm_metadata": {"source": bgm, "via": "mcp",
                             "start_sec": start_sec},
        })


class FailAfterEffect(SetBgm):
    calls = 0

    async def execute(self, film_id: str, bgm: str,
                      start_sec: float = 0.0) -> str:
        type(self).calls += 1
        raise RuntimeError("transport lost after write")


class Ask(Tool):
    @property
    def name(self) -> str:
        return "ask_user"

    @property
    def description(self) -> str:
        return "ask"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}, "required": []}

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, **_: object) -> str:
        return json.dumps({"ok": True, "asked": True})


def build():
    tools = ToolRegistry()
    for tool in (Ask(), ListFilms(), WebSearch(), ReadFilm(), SetBgm()):
        tools.register(tool)
    specs = {
        "video.search": CapabilitySpec(
            "video.search", "web_search", read_only=True,
            bindings=(ToolBinding("native", "web_search", priority=100),),
            outputs=("results",),
        ),
        "film.list": CapabilitySpec(
            "film.list", "list_short_films", read_only=True,
            bindings=(ToolBinding("native", "list_short_films", priority=100),),
            outputs=("films",),
        ),
        "film.inspect": CapabilitySpec(
            "film.inspect", "read_short_film", read_only=True,
            preconditions=("film.exists",),
            bindings=(ToolBinding("native", "read_short_film", priority=100),),
            outputs=("film_id", "verified_result"),
        ),
        "film.replace_bgm": CapabilitySpec(
            "film.replace_bgm", "set_film_bgm", read_only=False,
            preconditions=("film.exists", "material.is_audio"),
            approval="required",
            bindings=(ToolBinding("native", "set_film_bgm", priority=100),),
            outputs=("video_object_key", "bgm_metadata"),
        ),
    }
    caps = CapabilityRegistry(tools, specs)
    workflow = WorkflowSpec(
        id="bgm_edit", skill="short_video_skill", version=1,
        stages=(
            StageSpec(
                "resolve_film", "existing-film",
                ("film.list", "film.inspect"),
                produces=("film_id",), completion_tool="film.inspect",
            ),
            StageSpec(
                "apply_bgm", "bgm-edit", ("film.replace_bgm",),
                requires=("film_id", "bgm"),
                produces=("video_object_key", "bgm_metadata"),
                completion_tool="film.replace_bgm",
            ),
            StageSpec(
                "verify", "bgm-edit", ("film.inspect",),
                requires=("video_object_key",),
                produces=("verified_result",),
                completion_tool="film.inspect",
            ),
        ),
    )
    stage = StageRuntime(
        route_id="audio_bgm_edit", workflow=workflow, capabilities=caps,
        sections={"existing-film": "resolve", "bgm-edit": "apply"},
    )
    return tools, caps, workflow, stage


class SimulatedCrash(BaseException):
    pass


async def main() -> int:
    old_out = os.environ.get("SIMPLE_OUT_DIR")
    with tempfile.TemporaryDirectory(prefix="tool-gateway-") as td:
        os.environ["SIMPLE_OUT_DIR"] = td
        project.save(
            "film-1", code="<Film/>", prompt="test", seconds=5,
            aspect="portrait", fps=30,
            plan={"title": "test", "shots": [{"text": "字幕"}]},
            secs=[5.0], kinds=["cut"], bodies=["<Shot/>"],
            object_key="simple/u/old.mp4", audio="audio.m4a",
            owner_user_id="u")

        tools, caps, workflow, stage = build()
        readonly_search_spec = CapabilitySpec(
            "video.search",
            "web_search",
            read_only=True,
            bindings=(ToolBinding("native", "web_search", priority=100),),
            outputs=("results",),
        )
        readonly_search_contract = artifact_contract_for_spec(
            readonly_search_spec)
        check(
            readonly_search_contract is not None
            and readonly_search_contract.kind == "result"
            and readonly_search_contract.required_fields == (),
            "只读能力没有显式 ArtifactContract 时仍生成 synthetic result artifact",
        )
        search_workflow = WorkflowSpec(
            id="search_test",
            skill="short_video_skill",
            version=1,
            stages=(
                StageSpec(
                    "search", "video-create-plan", ("video.search",),
                    produces=("results",), completion_tool="video.search",
                ),
                StageSpec(
                    "write", "bgm-edit", ("film.replace_bgm",),
                    completion_tool="film.replace_bgm",
                ),
            ),
        )
        search_stage = StageRuntime(
            route_id="search_test", workflow=search_workflow,
            capabilities=caps,
            sections={"video-create-plan": "search"},
        )
        search_registry = search_stage.tool_registry(tools, user_id="u")
        with use_gateway_call_id("search-call"):
            search_result = await search_registry.execute(
                "web_search", {"query": "薄肌", "max_results": 1})
        check(
            isinstance(search_result, GatewayResult)
            and "results" in str(search_result)
            and WebSearch.calls == 1,
            "只读 web_search 经 Gateway 正常返回，不再因 artifact KeyError 失败",
        )
        real_schema_registry = ToolRegistry()
        real_schema_registry.register(SetFilmBgmTool())
        real_tool, rejected_params, rejected_error = (
            real_schema_registry.prepare_call(
                "set_film_bgm",
                {"film_id": "film-1", "bgm": "song.mp3", "start_sec": "2"},
            ))
        check(real_tool is not None
              and rejected_params.get("start_sec") == "2"
              and rejected_error is not None
              and "expected number" in rejected_error,
              f"真实 SetFilmBgmTool number schema 拒绝字符串 '2'：{rejected_error}")
        _, cast_int, int_error = real_schema_registry.prepare_call(
            "set_film_bgm",
            {"film_id": "film-1", "bgm": "song.mp3", "start_sec": 2},
        )
        _, cast_float, float_error = real_schema_registry.prepare_call(
            "set_film_bgm",
            {"film_id": "film-1", "bgm": "song.mp3", "start_sec": 2.0},
        )
        check(int_error is None and float_error is None
              and cast_int.get("start_sec") == 2
              and cast_float.get("start_sec") == 2.0
              and gateway_approval_key("set_film_bgm", cast_int)
              == gateway_approval_key("set_film_bgm", cast_float),
              "真实 number schema 下 2 与 2.0 命中同一 canonical key")

        first = stage.tool_registry(tools, user_id="u")
        check(isinstance(first.get("read_short_film"), GatewayTool)
              and isinstance(first.get("set_film_bgm"), GatewayTool) is False,
              "audio_bgm_edit Stage 1 只把当前能力包装成 GatewayTool")

        gateway = ToolGateway(
            master=tools, capabilities=caps,
            stage_runtime=stage, user_id="u")
        wal_path = Path(td) / "gateway-wal.json"
        state = RunState()

        async def persist_wal() -> None:
            stage.apply_state(state)
            wal_path.write_text(
                json.dumps(state.to_json(), ensure_ascii=False),
                encoding="utf-8")

        stage.persist_callback = persist_wal
        def approval_key_for(reg, name: str, params: dict) -> str:
            _tool, casted, prepare_error = reg.prepare_call(name, dict(params))
            return gateway_approval_key(
                name, dict(params) if prepare_error else casted)
        other_route = StageRuntime(
            route_id="video_render", workflow=workflow,
            capabilities=caps,
            sections={"existing-film": "resolve", "bgm-edit": "apply"})
        other_reg = other_route.tool_registry(tools, user_id="u")
        check(isinstance(other_reg.get("read_short_film"), GatewayTool),
              "native-write Workflow 按能力自动切到 Stage Gateway，不依赖 Route 名")
        denied = await gateway.execute("set_film_bgm", {
            "film_id": "film-1", "bgm": "song.mp3"})
        check(is_tool_error(denied) and "跨 Stage" in str(denied),
              f"Gateway 拒绝跨 Stage 写工具：{denied}")
        unknown = await first.execute("read_file", {})
        check(isinstance(unknown, UnknownToolError),
              "提示词注入/未知工具不能扩展 Gateway Stage 工具面")

        bad = await first.execute("read_short_film", {})
        check(is_tool_error(bad) and "missing" in str(bad).lower(),
              f"参数错误返回结构化 ToolError：{bad}")
        pre = await first.execute("read_short_film", {"film_id": "missing"})
        check(is_tool_error(pre) and "FILM_NOT_FOUND" in str(pre),
              f"precondition 失败返回结构化 ToolError：{pre}")

        with use_gateway_call_id("list-resolve"):
            listed = await first.execute("list_short_films", {})
        check(json.loads(listed)["films"][0]["id"] == "film-1",
              "film.list 经 Gateway 返回归一化结果")
        ReadFilm.calls = 0
        with use_gateway_call_id("read-resolve"):
            read = await first.execute(
                "read_short_film", {"film_id": "film-1"})
        check(json.loads(read)["verified_result"]["film_id"] == "film-1",
              "film.inspect 经 Gateway 执行")
        stage.observe(
            [SimpleNamespace(id="read-resolve", name="read_short_film")],
            {"read-resolve": read})
        check(stage.stage_id == "apply_bgm",
              "Stage completion 正常推进到 apply_bgm")

        apply_reg = stage.tool_registry(tools, user_id="u")
        apply_tool = apply_reg.get("set_film_bgm")
        check(apply_tool.requires_approval and apply_tool.side_effect == "write",
              "Capability approval policy 默认生效并暴露 write side effect")

        SetBgm.calls = 0
        invalid_before = len(stage.gateway_idempotency)
        invalid_number = await apply_reg.execute(
            "set_film_bgm",
            {"film_id": "film-1", "bgm": "song.mp3", "start_sec": "2"},
        )
        check(is_tool_error(invalid_number)
              and "expected number" in str(invalid_number)
              and SetBgm.calls == 0
              and len(stage.gateway_idempotency) == invalid_before,
              f"字符串 number 在 claim/cache/physical 调用前被拒绝：{invalid_number}")

        args = {"film_id": "film-1", "bgm": "song.mp3", "start_sec": 2.0}
        unapproved = await apply_reg.execute("set_film_bgm", args)
        check(is_tool_error(unapproved) and "APPROVAL_REQUIRED" in str(unapproved)
              and SetBgm.calls == 0,
              f"默认装配写审批 hard reject 且物理调用为 0：{unapproved}")
        with use_gateway_call_id("set-apply"):
            with use_gateway_approvals([
                    approval_key_for(apply_reg, "set_film_bgm", args)]):
                one = await apply_reg.execute("set_film_bgm", args)
        two = await apply_reg.execute("set_film_bgm", args)
        typed_args = {"film_id": "film-1", "bgm": "song.mp3", "start_sec": 2}
        typed_replay = await apply_reg.execute("set_film_bgm", typed_args)
        different = await apply_reg.execute(
            "set_film_bgm",
            {"film_id": "film-1", "bgm": "song.mp3", "start_sec": 3})
        check(one == two and SetBgm.calls == 1,
              f"completed 无审批上下文仍返回缓存，物理只执行一次（实际 {SetBgm.calls}）")
        check(typed_replay == one and SetBgm.calls == 1,
              "number 2.0 与 2 经真实 number 契约命中同一 canonical key")
        failed_args = {
            "film_id": "film-1", "bgm": "missing-song.mp3",
            "start_sec": 0,
        }
        with use_gateway_call_id("set-business-failed"):
            with use_gateway_approvals([
                    approval_key_for(apply_reg, "set_film_bgm", failed_args)]):
                failed = await apply_reg.execute("set_film_bgm", failed_args)
        failed_replay = await apply_reg.execute("set_film_bgm", failed_args)
        check(is_tool_error(failed)
              and "GATEWAY_BUSINESS_FAILED" in str(failed)
              and "找不到指定的 BGM" in str(failed)
              and SetBgm.calls == 2,
              f"物理工具明确失败时不误记 indeterminate：{failed}")
        check(is_tool_error(failed_replay)
              and "GATEWAY_BUSINESS_FAILED" in str(failed_replay)
              and SetBgm.calls == 2,
              "business failure 相同 canonical key 重放不再次执行物理工具")
        failed_key = next(
            key for key, value in stage.gateway_idempotency.items()
            if value.get("status") == "failed")
        check(stage.gateway_idempotency[failed_key].get("tool")
              == "set_film_bgm",
              "business failure 以 failed 状态持久化并保留工具身份")
        check(is_tool_error(different) and "APPROVAL_REQUIRED" in str(different)
              and SetBgm.calls == 2,
              f"不同参数不会误命中 completed 缓存：{different}")
        check(type(one) is GatewayResult
              and one.receipt.capability_id == "film.replace_bgm"
              and one.receipt.call_id == "set-apply",
              "真实 GatewayResult 绑定内部 completion receipt")

        successful_json = json.dumps({
            "ok": True,
            "video_object_key": "renders/forged.mp4",
            "bgm_metadata": {"source": "forged"},
        })
        guard_stage = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow, capabilities=caps,
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"])
        forged = guard_stage.observe(
            [SimpleNamespace(id="forged", name="set_film_bgm")],
            {"forged": successful_json})
        check(not forged.advanced and guard_stage.stage_id == "apply_bgm",
              "Gateway Stage 拒绝物理工具名伪造完成（缺 capability_id）")
        class DuckResult(str):
            capability_id = "film.replace_bgm"
            receipt = None

        duck_stage = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow, capabilities=caps,
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"])
        duck = duck_stage.observe(
            [SimpleNamespace(id="duck", name="set_film_bgm")],
            {"duck": DuckResult(successful_json)})
        check(not duck.advanced,
              "Gateway Stage 拒绝带 capability_id 属性的普通 str 子类")
        plain_dict = DuckResult(successful_json)
        dict_stage = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow, capabilities=caps,
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"])
        plain = dict_stage.observe(
            [SimpleNamespace(id="plain", name="set_film_bgm")],
            {"plain": {"ok": True, "video_object_key": "x",
                       "bgm_metadata": {}}})
        check(not plain.advanced,
              "Gateway Stage 拒绝普通 dict")
        wrong_stage = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow, capabilities=caps,
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"])
        wrong_receipt = GatewayCompletionReceipt(
            capability_id="film.inspect", stage_id="apply_bgm",
            call_id="wrong-cap", idempotency_key="k", status="completed",
            artifact_id="a", physical_tool="set_film_bgm",
            binding_kind="native", result_digest="r" * 64,
            artifact_digest="a" * 64)
        wrong = wrong_stage.observe(
            [SimpleNamespace(id="wrong-cap", name="set_film_bgm")],
            {"wrong-cap": GatewayResult(
                successful_json, receipt=wrong_receipt)})
        check(not wrong.advanced and wrong_stage.stage_id == "apply_bgm",
              "Gateway Stage 拒绝非本 Stage capability_id")
        wrong_stage_receipt = GatewayCompletionReceipt(
            capability_id="film.replace_bgm", stage_id="resolve_film",
            call_id="wrong-stage", idempotency_key="k", status="completed",
            artifact_id="a", physical_tool="set_film_bgm",
            binding_kind="native", result_digest="r" * 64,
            artifact_digest="a" * 64)
        wrong_stage_rt = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow, capabilities=caps,
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"])
        wrong_stage_obs = wrong_stage_rt.observe(
            [SimpleNamespace(id="wrong-stage", name="set_film_bgm")],
            {"wrong-stage": GatewayResult(
                successful_json, receipt=wrong_stage_receipt)})
        check(not wrong_stage_obs.advanced,
              "Gateway Stage 拒绝错误 stage receipt")
        wrong_call_receipt = GatewayCompletionReceipt(
            capability_id="film.replace_bgm", stage_id="apply_bgm",
            call_id="other-call", idempotency_key="k", status="completed",
            artifact_id="a", physical_tool="set_film_bgm",
            binding_kind="native", result_digest="r" * 64,
            artifact_digest="a" * 64)
        wrong_call_rt = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow, capabilities=caps,
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"])
        wrong_call_obs = wrong_call_rt.observe(
            [SimpleNamespace(id="wrong-call", name="set_film_bgm")],
            {"wrong-call": GatewayResult(
                successful_json, receipt=wrong_call_receipt)})
        check(not wrong_call_obs.advanced,
              "Gateway Stage 拒绝错误 call identity")
        legacy_workflow = WorkflowSpec(
            id="legacy_read", skill="short_video_skill", version=1,
            stages=(StageSpec(
                "read", "existing-film", ("film.inspect",),
                produces=("film_id",), completion_tool="film.inspect",
            ),),
        )
        legacy_stage = StageRuntime(
            route_id="video_render", workflow=legacy_workflow,
            capabilities=caps, sections={"existing-film": "resolve"})
        legacy = legacy_stage.observe(
            [SimpleNamespace(id="legacy", name="read_short_film")],
            {"legacy": json.dumps({"ok": True, "film_id": "film-1"})})
        check(legacy.advanced and legacy_stage.all_done,
              "非 native-write Workflow 的旧完成路径保持兼容")
        set_key = next(
            key for key, value in stage.gateway_idempotency.items()
            if value.get("tool") == "set_film_bgm")
        check(stage.gateway_idempotency[set_key]["status"] == "completed",
              "正常完成后的幂等状态为 completed")
        check(len(stage.gateway_artifacts) == 3,
              f"每次成功能力调用登记 Gateway artifact：{list(stage.gateway_artifacts)}")
        artifact = next(
            item for item in stage.gateway_artifacts.values()
            if item["capability_id"] == "film.replace_bgm")
        check(artifact["binding"]["kind"] == "native"
              and artifact["contract"]["required_fields"] == [
                  "video_object_key", "bgm_metadata"],
              f"artifact 记录 native binding 与输出契约：{artifact}")
        check(stage.route_id == "audio_bgm_edit",
              "工具结果不能改变 Route")

        set_observation = stage.observe(
            [SimpleNamespace(id="set-apply", name="set_film_bgm")],
            {"set-apply": one})
        check(set_observation.advanced
              and stage.stage_id == "verify"
              and stage.gateway_receipts["set-apply"].get("_consumed") is True,
              "正确 GatewayResult receipt 推进并消费 Stage")
        verify_reg = stage.tool_registry(tools, user_id="u")
        with use_gateway_call_id("verify-read"):
            verify_read = await verify_reg.execute(
                "read_short_film", {"film_id": "film-1"})
        check(stage.stage_id == "verify" and ReadFilm.calls == 2
              and json.loads(verify_read)["verified_result"]["film_id"] == "film-1",
              f"verify Stage 重新执行 film.inspect，不复用 resolve 缓存"
              f"（读调用 {ReadFilm.calls}）")

        stage.apply_state(state)
        restored_state = RunState.from_json(state.to_json())
        restored = StageRuntime.restore(
            restored_state, capabilities=caps,
            workflows=WorkflowRegistry({"short_video_skill:bgm_edit": workflow}),
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            snapshot_hash=state.registry_snapshot)
        check(restored is not None
              and restored.stage_id == "verify"
              and restored.gateway_artifacts == stage.gateway_artifacts
              and restored.gateway_idempotency == stage.gateway_idempotency,
              "checkpoint 恢复后 Stage、Gateway artifacts 与幂等记录不丢")

        restored_reg = restored.tool_registry(tools, user_id="u")
        replay = await restored_reg.execute(
            "read_short_film", {"film_id": "film-1"})
        check(replay == verify_read and ReadFilm.calls == 2,
              "checkpoint 恢复后同一 Stage 相同调用仍幂等")

        # Binding priority: MCP binding 200 must execute instead of native 50.
        mcp_tools = ToolRegistry()
        for tool in (Ask(), ListFilms(), ReadFilm(), SetBgm(), McpSetBgm()):
            mcp_tools.register(tool)
        mcp_caps = CapabilityRegistry(mcp_tools, {
            "film.replace_bgm": CapabilitySpec(
                "film.replace_bgm", "set_film_bgm", read_only=False,
                preconditions=("film.exists",),
                approval="required",
                bindings=(
                    ToolBinding("native", "set_film_bgm", priority=50),
                    ToolBinding("mcp", "mcp_set_film_bgm",
                                server="fake-storyline", priority=200),
                ),
            ),
        })
        mcp_workflow = WorkflowSpec(
            id="bgm_mcp", skill="short_video_skill", version=1,
            stages=(StageSpec(
                "apply_bgm", "bgm-edit", ("film.replace_bgm",),
                produces=("video_object_key", "bgm_metadata"),
                completion_tool="film.replace_bgm",
            ),),
        )
        mcp_stage = StageRuntime(
            route_id="audio_bgm_edit", workflow=mcp_workflow,
            capabilities=mcp_caps, sections={"bgm-edit": "apply"})
        mcp_state = RunState()

        async def persist_mcp() -> None:
            mcp_stage.apply_state(mcp_state)

        mcp_stage.persist_callback = persist_mcp
        mcp_reg = mcp_stage.tool_registry(mcp_tools, user_id="u")
        SetBgm.calls = 0
        McpSetBgm.calls = 0
        mcp_args = {"film_id": "film-1", "bgm": "mcp-song"}
        with use_gateway_call_id("mcp-set-1"):
            with use_gateway_approvals([
                    approval_key_for(mcp_reg, "mcp_set_film_bgm", mcp_args)]):
                mcp_result = await mcp_reg.execute("mcp_set_film_bgm", mcp_args)
        mcp_observe = mcp_stage.observe(
            [SimpleNamespace(id="mcp-set-1", name="mcp_set_film_bgm")],
            {"mcp-set-1": mcp_result})
        mcp_artifact = next(iter(mcp_stage.gateway_artifacts.values()))
        check(json.loads(mcp_result)["bgm_metadata"]["via"] == "mcp"
              and McpSetBgm.calls == 1 and SetBgm.calls == 0
              and mcp_result.capability_id == "film.replace_bgm"
              and mcp_observe.advanced and mcp_stage.all_done
              and mcp_artifact["binding"]["kind"] == "mcp"
              and mcp_artifact["binding"]["priority"] == 200,
              f"fake MCP 按 capability_id 完成 Stage：{mcp_artifact['binding']}")

        # Gateway completed + artifact + idempotency persisted, but Stage observe
        # has not happened. Recovery must consume the receipt without replaying.
        tools_completed, caps_completed, workflow_completed, _ = build()
        completed_stage = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow_completed,
            capabilities=caps_completed,
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"],
            stage_records={"resolve_film": {"film_id": "film-1"}})
        completed_state = RunState()
        completed_wal = Path(td) / "gateway-completed-before-observe.json"

        async def persist_completed() -> None:
            completed_stage.apply_state(completed_state)
            completed_wal.write_text(
                json.dumps(completed_state.to_json()), encoding="utf-8")

        completed_stage.persist_callback = persist_completed
        completed_reg = completed_stage.tool_registry(
            tools_completed, user_id="u")
        SetBgm.calls = 0
        completed_args = {
            "film_id": "film-1", "bgm": "completed-no-observe",
            "start_sec": 2.0}
        with use_gateway_call_id("completed-no-observe"):
            with use_gateway_approvals([
                    approval_key_for(
                        completed_reg, "set_film_bgm", completed_args)]):
                completed_result = await completed_reg.execute(
                    "set_film_bgm", completed_args)
        check(type(completed_result) is GatewayResult
              and completed_result.receipt.call_id == "completed-no-observe"
              and completed_stage.stage_id == "apply_bgm"
              and SetBgm.calls == 1,
              "Gateway completed 已落盘但 Stage 尚未 observe")
        receipt_ref = json.loads(completed_stage.result_reference(
            completed_result))
        check(receipt_ref.get("gateway_receipt", {}).get("call_id")
              == "completed-no-observe"
              and receipt_ref["gateway_receipt"].get("status") == "completed",
              "逐调用 checkpoint result_reference 包含内部 Gateway receipt")
        saved_completed = RunState.from_json(json.loads(
            completed_wal.read_text(encoding="utf-8")))
        restored_completed = StageRuntime.restore(
            saved_completed, capabilities=caps_completed,
            workflows=WorkflowRegistry({
                "short_video_skill:bgm_edit": workflow_completed}),
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            snapshot_hash=saved_completed.registry_snapshot)
        consumed = restored_completed.consume_gateway_receipts()
        check(consumed.advanced
              and restored_completed.stage_id == "verify"
              and SetBgm.calls == 1
              and restored_completed.gateway_receipts[
                  "completed-no-observe"].get("_consumed") is True,
              "恢复从内部 receipt 收口 Stage，不重放物理工具")
        recovered_records = copy.deepcopy(restored_completed.stage_records)
        recovered_again = restored_completed.consume_gateway_receipts()
        check(not recovered_again.advanced
              and restored_completed.stage_records == recovered_records,
              "恢复 receipt 只能消费一次，重复恢复不再写 Stage 记录")

        baseline_call_id = completed_result.receipt.call_id
        baseline_key = completed_result.receipt.idempotency_key
        baseline_artifact_id = completed_result.receipt.artifact_id

        def fresh_completed_runtime() -> StageRuntime:
            return StageRuntime(
                route_id="audio_bgm_edit", workflow=workflow_completed,
                capabilities=caps_completed,
                sections={"existing-film": "resolve", "bgm-edit": "apply"},
                stage_id=saved_completed.stage_id,
                completed_stages=saved_completed.completed_stages,
                stage_records=copy.deepcopy(saved_completed.stage_records),
                gateway_artifacts=copy.deepcopy(
                    saved_completed.gateway_artifacts),
                gateway_idempotency=copy.deepcopy(
                    saved_completed.gateway_idempotency),
                gateway_receipts=copy.deepcopy(
                    saved_completed.gateway_receipts),
                snapshot_hash=saved_completed.registry_snapshot,
            )

        def reject_receipt(
            label: str, *, result: Any = None,
            mutate: Any = None,
        ) -> None:
            runtime = fresh_completed_runtime()
            records_before = copy.deepcopy(runtime.stage_records)
            if mutate is not None:
                mutate(runtime)
            observation = runtime.observe(
                [SimpleNamespace(
                    id=baseline_call_id, name="set_film_bgm")],
                {baseline_call_id: completed_result if result is None else result},
            )
            check(
                not observation.advanced
                and runtime.stage_id == "apply_bgm"
                and runtime.stage_records == records_before,
                label,
            )

        for field, changed in {
            "call_id": "lookalike-call",
            "capability_id": "film.inspect",
            "stage_id": "resolve_film",
            "physical_tool": "mcp_set_film_bgm",
            "binding_kind": "mcp",
            "artifact_id": "lookalike-artifact",
            "status": "claimed",
        }.items():
            changed_receipt = replace(
                completed_result.receipt, **{field: changed})
            reject_receipt(
                f"D033 receipt 字段篡改被拒绝且不写 Stage：{field}",
                result=GatewayResult(
                    str(completed_result), receipt=changed_receipt),
            )

        def mismatch_mapping_key(runtime: StageRuntime) -> None:
            runtime.gateway_receipts["wrong-mapping-key"] = (
                runtime.gateway_receipts.pop(baseline_call_id))

        reject_receipt(
            "D033 receipt 映射键不等于 call_id 时拒绝推进",
            mutate=mismatch_mapping_key,
        )

        reject_receipt(
            "D033 删除实际 receipt 后 exact lookalike 仍不能推进",
            mutate=lambda runtime: runtime.gateway_receipts.pop(
                baseline_call_id),
        )

        for field, changed in {
            "status": "claimed",
            "capability_id": "film.inspect",
            "stage_id": "resolve_film",
            "tool": "mcp_set_film_bgm",
            "artifact_id": "lookalike-artifact",
        }.items():
            def mutate_idem(
                runtime: StageRuntime, field: str = field,
                changed: str = changed,
            ) -> None:
                runtime.gateway_idempotency[baseline_key][field] = changed

            reject_receipt(
                f"D033 completed 幂等身份篡改被拒绝：{field}",
                mutate=mutate_idem,
            )

        def mutate_idem_receipt(runtime: StageRuntime) -> None:
            raw = runtime.gateway_idempotency[baseline_key]["receipt"]
            raw["physical_tool"] = "mcp_set_film_bgm"

        reject_receipt(
            "D033 completed 幂等记录内 receipt 篡改被拒绝",
            mutate=mutate_idem_receipt,
        )

        def mutate_idem_result(runtime: StageRuntime) -> None:
            runtime.gateway_idempotency[baseline_key]["result"] = json.dumps({
                **json.loads(str(completed_result)),
                "video_object_key": "renders/idempotency-tampered.mp4",
            })

        reject_receipt(
            "D033 completed 幂等 result 篡改被拒绝",
            mutate=mutate_idem_result,
        )

        def mutate_idem_binding(runtime: StageRuntime) -> None:
            runtime.gateway_idempotency[
                baseline_key]["binding"]["kind"] = "mcp"

        reject_receipt(
            "D033 completed 幂等 binding 篡改被拒绝",
            mutate=mutate_idem_binding,
        )

        tampered_payload = json.loads(str(completed_result))
        tampered_payload["video_object_key"] = "renders/tampered.mp4"
        reject_receipt(
            "D033 result payload 篡改被 result_digest 拒绝",
            result=GatewayResult(
                json.dumps(tampered_payload),
                receipt=completed_result.receipt,
            ),
        )

        def mutate_artifact_data(runtime: StageRuntime) -> None:
            runtime.gateway_artifacts[
                baseline_artifact_id]["data"]["bgm_metadata"]["source"] = (
                    "tampered.mp3")

        reject_receipt(
            "D033 artifact.data 篡改被 artifact_digest 拒绝",
            mutate=mutate_artifact_data,
        )

        for field in ("result_digest", "artifact_digest"):
            missing_receipt = replace(
                completed_result.receipt, **{field: ""})
            reject_receipt(
                f"D033 {field} 缺失被拒绝",
                result=GatewayResult(
                    str(completed_result), receipt=missing_receipt),
            )
            wrong_receipt = replace(
                completed_result.receipt, **{field: "0" * 64})
            reject_receipt(
                f"D033 {field} 错误被拒绝",
                result=GatewayResult(
                    str(completed_result), receipt=wrong_receipt),
            )

        reject_receipt(
            "D033 持久化 receipt 缺失 digest 被拒绝",
            mutate=lambda runtime: runtime.gateway_receipts[
                baseline_call_id].pop("result_digest"),
        )

        once_runtime = fresh_completed_runtime()
        once = once_runtime.observe(
            [SimpleNamespace(id=baseline_call_id, name="set_film_bgm")],
            {baseline_call_id: completed_result},
        )
        records_after_once = copy.deepcopy(once_runtime.stage_records)
        twice = once_runtime.observe(
            [SimpleNamespace(id=baseline_call_id, name="set_film_bgm")],
            {baseline_call_id: completed_result},
        )
        check(once.advanced
              and once_runtime.stage_id == "verify"
              and once_runtime.gateway_receipts[
                  baseline_call_id].get("_consumed") is True
              and not twice.advanced
              and once_runtime.stage_records == records_after_once,
              "D033 正确 receipt 只推进一次，重复 observe 不写 Stage 记录")

        canonical_runtime = fresh_completed_runtime()
        canonical_payload = dict(reversed(list(
            json.loads(str(completed_result)).items())))
        canonical_observation = canonical_runtime.observe(
            [SimpleNamespace(id=baseline_call_id, name="set_film_bgm")],
            {baseline_call_id: GatewayResult(
                json.dumps(canonical_payload),
                receipt=completed_result.receipt,
            )},
        )
        check(canonical_observation.advanced
              and canonical_runtime.stage_id == "verify",
              "D033 result digest 对等价 JSON 键序保持确定性")

        # Crash window 1: claim persisted, then crash before physical call.
        tools1, caps1, workflow1, _ = build()
        stage1 = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow1, capabilities=caps1,
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"],
            stage_records={"resolve_film": {"film_id": "film-1"}})
        state1 = RunState()
        wal1 = Path(td) / "gateway-claim-before-call.json"

        async def crash_before_call() -> None:
            stage1.apply_state(state1)
            wal1.write_text(json.dumps(state1.to_json()), encoding="utf-8")
            raise SimulatedCrash("before call")

        stage1.persist_callback = crash_before_call
        reg1 = stage1.tool_registry(tools1, user_id="u")
        SetBgm.calls = 0
        args1 = {
            "film_id": "film-1", "bgm": "crash-before", "start_sec": 2.0}
        try:
            with use_gateway_call_id("crash-claim-1"):
                with use_gateway_approvals([
                        approval_key_for(reg1, "set_film_bgm", args1)]):
                    await reg1.execute("set_film_bgm", args1)
            crashed1 = False
        except SimulatedCrash:
            crashed1 = True
        check(crashed1 and SetBgm.calls == 0,
              "WAL claim 落盘后、物理调用前中断，物理调用为 0")
        saved1 = RunState.from_json(json.loads(wal1.read_text(encoding="utf-8")))
        claim_status1 = next(iter(saved1.gateway_idempotency.values()))["status"]
        check(claim_status1 == "claimed",
              f"物理调用前持久化状态为 claimed：{claim_status1}")
        restored1 = StageRuntime.restore(
            saved1, capabilities=caps1,
            workflows=WorkflowRegistry({"short_video_skill:bgm_edit": workflow1}),
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            snapshot_hash=saved1.registry_snapshot)

        async def persist_noop() -> None:
            restored1.apply_state(saved1)

        restored1.persist_callback = persist_noop
        replay1 = await restored1.tool_registry(
            tools1, user_id="u").execute("set_film_bgm", args1)
        check(is_tool_error(replay1) and "GATEWAY_OUTCOME_UNKNOWN" in str(replay1)
              and SetBgm.calls == 0,
              f"claimed 恢复后禁止二次物理写：{replay1}")

        # Crash window 2: physical side effect happened, completed was not persisted.
        tools2, caps2, workflow2, _ = build()
        stage2 = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow2, capabilities=caps2,
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"],
            stage_records={"resolve_film": {"film_id": "film-1"}})
        state2 = RunState()
        wal2 = Path(td) / "gateway-after-side-effect.json"
        persist_count = 0

        async def crash_after_side_effect() -> None:
            nonlocal persist_count
            persist_count += 1
            stage2.apply_state(state2)
            if persist_count == 2:
                raise SimulatedCrash("after side effect")
            wal2.write_text(json.dumps(state2.to_json()), encoding="utf-8")

        stage2.persist_callback = crash_after_side_effect
        reg2 = stage2.tool_registry(tools2, user_id="u")
        SetBgm.calls = 0
        args2 = {"film_id": "film-1", "bgm": "crash-after"}
        try:
            with use_gateway_call_id("crash-side-effect-2"):
                with use_gateway_approvals([
                        approval_key_for(reg2, "set_film_bgm", args2)]):
                    await reg2.execute("set_film_bgm", args2)
            crashed2 = False
        except SimulatedCrash:
            crashed2 = True
        check(crashed2 and SetBgm.calls == 1,
              "物理副作用发生、completed 未落盘时中断一次")
        saved2 = RunState.from_json(json.loads(wal2.read_text(encoding="utf-8")))
        claim_status2 = next(iter(saved2.gateway_idempotency.values()))["status"]
        check(claim_status2 == "claimed",
              f"副作用后 completed 未落盘时恢复状态仍为 claimed：{claim_status2}")
        restored2 = StageRuntime.restore(
            saved2, capabilities=caps2,
            workflows=WorkflowRegistry({"short_video_skill:bgm_edit": workflow2}),
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            snapshot_hash=saved2.registry_snapshot)

        async def persist_noop2() -> None:
            restored2.apply_state(saved2)

        restored2.persist_callback = persist_noop2
        replay2 = await restored2.tool_registry(
            tools2, user_id="u").execute("set_film_bgm", args2)
        check(is_tool_error(replay2) and "GATEWAY_OUTCOME_UNKNOWN" in str(replay2)
              and SetBgm.calls == 1,
              f"副作用后恢复仍禁止二次写，保持 at-most-once：{replay2}")

        tools3, caps3, workflow3, _ = build()
        tools3.register(FailAfterEffect())
        caps3 = CapabilityRegistry(tools3, {
            **{cid: caps3.require(cid) for cid in (
                "film.list", "film.inspect")},
            "film.replace_bgm": CapabilitySpec(
                "film.replace_bgm", "set_film_bgm", read_only=False,
                preconditions=("film.exists",), approval="required",
                bindings=(ToolBinding("native", "set_film_bgm"),),
            ),
        })
        stage3 = StageRuntime(
            route_id="audio_bgm_edit", workflow=workflow3,
            capabilities=caps3, sections={"existing-film": "resolve", "bgm-edit": "apply"},
            stage_id="apply_bgm", completed_stages=["resolve_film"],
            stage_records={"resolve_film": {"film_id": "film-1"}})
        state3 = RunState()
        wal3 = Path(td) / "gateway-indeterminate.json"

        async def persist3() -> None:
            stage3.apply_state(state3)
            wal3.write_text(json.dumps(state3.to_json()), encoding="utf-8")

        stage3.persist_callback = persist3
        args3 = {"film_id": "film-1", "bgm": "uncertain"}
        reg3 = stage3.tool_registry(tools3, user_id="u")
        with use_gateway_call_id("indeterminate-3"):
            with use_gateway_approvals([
                    approval_key_for(reg3, "set_film_bgm", args3)]):
                uncertain = await reg3.execute("set_film_bgm", args3)
        check(is_tool_error(uncertain) and "GATEWAY_OUTCOME_UNKNOWN" in str(uncertain)
              and FailAfterEffect.calls == 1
              and next(iter(stage3.gateway_idempotency.values()))["status"]
              == "indeterminate",
              f"无法确定结果时标记 indeterminate：{uncertain}")
        saved3 = RunState.from_json(json.loads(wal3.read_text(encoding="utf-8")))
        restored3 = StageRuntime.restore(
            saved3, capabilities=caps3, workflows=WorkflowRegistry({
                "short_video_skill:bgm_edit": workflow3}),
            sections={"existing-film": "resolve", "bgm-edit": "apply"},
            snapshot_hash=saved3.registry_snapshot)

        async def persist_noop3() -> None:
            restored3.apply_state(saved3)

        restored3.persist_callback = persist_noop3
        replay3 = await restored3.tool_registry(
            tools3, user_id="u").execute("set_film_bgm", args3)
        check(is_tool_error(replay3) and "GATEWAY_OUTCOME_UNKNOWN" in str(replay3)
              and FailAfterEffect.calls == 1,
              f"indeterminate 无审批恢复仍禁止二次写：{replay3}")

        custom_codes = await caps.preconditions.check_specs(
            [
                PreconditionSpec("film.exists", "E_FILM_REQUIRED"),
                PreconditionSpec("object_storage.available", "E_STORAGE_REQUIRED"),
            ],
            {"film_id": "missing"},
            user_id="u")
        check({item.code for item in custom_codes}
              == {"E_FILM_REQUIRED", "E_STORAGE_REQUIRED"},
              f"PreconditionSpec.code 优先于 requirement 默认码：{custom_codes}")
        fallback_codes = await caps.preconditions.check_specs(
            [
                PreconditionSpec("film.exists", ""),
                PreconditionSpec("object_storage.available", "   "),
            ],
            {"film_id": "missing"},
            user_id="u")
        check({item.code for item in fallback_codes}
              == {"film.exists", "object_storage.available"},
              f"PreconditionSpec.code 空值时回退 requirement id：{fallback_codes}")

    if old_out is None:
        os.environ.pop("SIMPLE_OUT_DIR", None)
    else:
        os.environ["SIMPLE_OUT_DIR"] = old_out

    print(f"\n{_checks - _fails}/{_checks} 通过")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
