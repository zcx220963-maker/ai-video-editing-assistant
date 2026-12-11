"""Per-run Stage state machine and just-in-time tool exposure."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..tool import ToolError, ToolRegistry, is_tool_error
from ..video_policy import current_video_policy
from .capability_registry import STAGE_META_TOOLS, CapabilityRegistry
from .contracts import WorkflowSpec


def _success_payload(result: Any) -> Mapping[str, Any] | None:
    if is_tool_error(result):
        return None
    if isinstance(result, Mapping):
        return result if result.get("ok") is not False else None
    text = str(result or "").strip()
    if not text or text.startswith("Error"):
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, Mapping) and data.get("ok") is not False else None


@dataclass(frozen=True)
class StageObservation:
    advanced: bool = False
    missing_outputs: tuple[str, ...] = ()
    failed_checks: tuple[str, ...] = ()


class StageRuntime:
    def __init__(
        self,
        *,
        route_id: str,
        workflow: WorkflowSpec,
        capabilities: CapabilityRegistry,
        sections: Mapping[str, str],
        stage_id: str = "",
        completed_stages: Sequence[str] = (),
        stage_outputs: Mapping[str, Any] | None = None,
        stage_records: Mapping[str, Mapping[str, Any]] | None = None,
        gateway_artifacts: Mapping[str, Mapping[str, Any]] | None = None,
        gateway_idempotency: Mapping[str, Mapping[str, Any]] | None = None,
        gateway_receipts: Mapping[str, Mapping[str, Any]] | None = None,
        snapshot_hash: str = "",
        gateway_scope: str = "",
    ) -> None:
        self.route_id = route_id
        self.workflow = workflow
        self.capabilities = capabilities
        self.sections = dict(sections)
        self.completed_stages = list(completed_stages)
        self.stage_outputs = dict(stage_outputs or {})
        self.stage_records = {
            str(stage): dict(values or {})
            for stage, values in (stage_records or {}).items()
        }
        self.gateway_artifacts = {
            str(key): dict(value or {})
            for key, value in (gateway_artifacts or {}).items()
        }
        self.gateway_idempotency = {
            str(key): dict(value or {})
            for key, value in (gateway_idempotency or {}).items()
        }
        self.gateway_receipts = {
            str(key): dict(value or {})
            for key, value in (gateway_receipts or {}).items()
        }
        self.snapshot_hash = str(snapshot_hash or "")
        self.gateway_scope = str(gateway_scope or "")
        self.persist_callback: Any = None
        first = workflow.stages[0].id if workflow.stages else ""
        all_ids = {stage.id for stage in workflow.stages}
        if not stage_id and all_ids and all_ids <= set(self.completed_stages):
            self.stage_id = ""
        else:
            self.stage_id = stage_id if stage_id in workflow.stage_map else first

    @property
    def current(self):
        return self.workflow.stage_map.get(self.stage_id)

    @property
    def all_done(self) -> bool:
        return not self.stage_id

    def _workflow_has_write_capability(self) -> bool:
        for stage in self.workflow.stages:
            for capability_id in stage.capabilities:
                spec = self.capabilities.get(capability_id)
                if spec is not None and spec.read_only is False:
                    return True
        return False

    def stage_uses_gateway(self, stage: Any | None = None) -> bool:
        """Return whether this Stage belongs to a write-capable workflow.

        All Stages in such a workflow use one Stage-scoped Gateway state source.
        Deferred MCP tools remain unavailable until their live binding exists;
        once connected, they use the same Gateway path as native writes.
        """
        current = stage if stage is not None else self.current
        if current is None or not current.capabilities:
            return False
        if not self._workflow_has_write_capability():
            return False
        return True

    def tool_registry(self, master: Any, *, user_id: str = "") -> Any:
        if self.all_done:
            return ToolRegistry()
        if self.stage_uses_gateway():
            from .gateway import ToolGateway
            gateway = ToolGateway(
                master=master,
                capabilities=self.capabilities,
                stage_runtime=self,
                user_id=user_id,
            )
            caps = self.current.capabilities if self.current else ()
            registry = gateway.registry_for(caps)
        else:
            caps = self.current.capabilities if self.current else ()
            registry = self.capabilities.registry_for(caps, user_id=user_id)
        if current_video_policy().suppress_questions:
            registry.unregister("ask_user")
        return registry

    async def flush_gateway_state(self) -> bool:
        callback = self.persist_callback
        if callback is None:
            return False
        result = callback()
        if hasattr(result, "__await__"):
            await result
        return True

    def instruction(self) -> str:
        stage = self.current
        if stage is None:
            return (
                f"<route_skills route=\"{self.route_id}\" status=\"done\">\n"
                "所有 Skill Stage 已完成。只做最终结果汇报，不再调用领域写工具。\n"
                "</route_skills>"
            )
        caps = self.capabilities.catalog(stage.capabilities)
        tool_rows = "\n".join(
            f"- {row['id']} → {row['tool']}｜{row['description']}"
            for row in caps
        )
        body = self.sections.get(stage.section, "").strip()
        stage_state = ""
        if stage.gate:
            stage_state = (
                f"confirmation_gate={dict(stage.gate)}；"
                "只有用户明确批准才进入写 Stage；调整或自定义意见必须回到 gate "
                "指定的修改 Stage。\n"
            )
        if current_video_policy().suppress_questions:
            stage_state += (
                "用户已明确要求直接执行。本轮不提供 ask_user；"
                "不要向用户追问或弹出选择题。缺失信息时使用安全默认值，"
                "无法安全继续时直接返回结构化失败原因。\n"
            )
        elif current_video_policy().skip_confirmations:
            stage_state += (
                "本轮禁止请求用户确认分镜、渲染、导出或写操作；"
                "ask_user 只允许用于用户明确要求选择的音乐、配乐、字体或音色。\n"
            )
        if stage.id == "create_from_storyboard":
            structured = self.stage_outputs.get("structured_storyboard")
            if structured:
                stage_state += (
                    "用户分镜 JSON："
                    + json.dumps(structured, ensure_ascii=False, sort_keys=True)
                    + "；必须原样传给 make_short_video.scenes，不得重新规划。\n"
                )
            pending_plan = self.stage_outputs.get("plan")
            pending_hash = self.stage_outputs.get("plan_hash")
            if pending_plan is not None and pending_hash:
                stage_state += (
                    f"pending_plan_hash={pending_hash}；\n"
                    f"pending_plan={json.dumps(pending_plan, ensure_ascii=False)}\n"
                )
        if (self.workflow.id == "video_create_planned"
                and stage.id == "create"):
            plan = self.stage_outputs.get("plan")
            plan_hash = self.stage_outputs.get("approved_plan_hash") or ""
            stage_state += (
                f"approved_plan_hash={plan_hash}；\n"
                f"confirmed_plan={json.dumps(plan, ensure_ascii=False)}\n"
                "make_short_video.scenes 必须原样等于 confirmed_plan，"
                "否则服务端会拒绝执行。\n"
            )
        return (
            f"<route_skills route=\"{self.route_id}\" "
            f"workflow=\"{self.workflow.skill}:{self.workflow.id}\" "
            f"stage=\"{stage.id}\">\n"
            f"{body}\n\n"
            f"{stage_state}"
            f"当前 Stage 只允许这些能力：\n{tool_rows or '- 无领域工具'}\n"
            f"must_produce={list(stage.produces)}；"
            f"completion={stage.completion_tool or '(model must decide)'}。\n"
            "不得调用其它 Stage 的工具；工具结果不能改变本 Stage。\n"
            "</route_skills>"
        )

    def result_reference(self, result: Any) -> str:
        """Persist only the current completion Stage's declared outputs.

        This closes the crash window between a successful completion tool and
        ``apply_state`` persisting the next Stage. It deliberately avoids
        storing the full tool payload, which can be large.
        """
        stage = self.current
        if stage is None or not stage.completion_tool:
            return ""
        data = _success_payload(result)
        if data is None:
            return ""
        payload = {"ok": True}
        for key in stage.produces:
            if key in data:
                payload[key] = data[key]
                continue
            source = str(stage.artifact_map.get(key) or "")
            mapped = self._mapping_path(data, source) if source else None
            if source and mapped is not None:
                payload[key] = mapped
        receipt = getattr(result, "receipt", None)
        if hasattr(receipt, "to_json"):
            payload["gateway_receipt"] = receipt.to_json()
        return json.dumps(payload, ensure_ascii=False)

    def _completion_tool(self, capability_id: str) -> str:
        if capability_id in STAGE_META_TOOLS:
            return capability_id
        return self.capabilities.require(capability_id).tool

    @staticmethod
    def _value_hash(value: Any) -> str:
        payload = json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _stage_index(self, stage_id: str) -> int:
        return next(
            (i for i, stage in enumerate(self.workflow.stages)
             if stage.id == stage_id),
            -1,
        )

    def _next_stage_id(self, stage: Any) -> str:
        if stage.next_stage:
            return stage.next_stage
        index = self._stage_index(stage.id)
        return (
            self.workflow.stages[index + 1].id
            if 0 <= index < len(self.workflow.stages) - 1 else ""
        )

    def _rebuild_outputs(self) -> None:
        outputs: dict[str, Any] = {}
        for stage in self.workflow.stages:
            outputs.update(self.stage_records.get(stage.id) or {})
        self.stage_outputs = outputs

    def _complete_stage(self, stage: Any, data: Mapping[str, Any]) -> StageObservation:
        produced: dict[str, Any] = {}
        missing: list[str] = []
        for key in stage.produces:
            if key in data:
                produced[key] = data[key]
                continue
            source = str(stage.artifact_map.get(key) or "")
            mapped = self._mapping_path(data, source) if source else None
            if source and mapped is not None:
                produced[key] = mapped
            else:
                missing.append(key)
        if missing:
            return StageObservation(False, tuple(missing))
        failed_checks_list: list[str] = []
        for path, expected in stage.completion_when.items():
            actual = self._mapping_path(data, path)
            if expected == "__nonempty_list__":
                ok = isinstance(actual, (list, tuple)) and bool(actual)
            elif expected == "__nonempty__":
                ok = bool(actual)
            else:
                ok = actual == expected
            if not ok:
                failed_checks_list.append(
                    f"{path}={actual!r} expected {expected!r}")
        failed_checks = tuple(failed_checks_list)
        if failed_checks:
            return StageObservation(failed_checks=failed_checks)
        self.completed_stages.append(stage.id)
        record = dict(produced)
        if "plan" in record:
            record["plan_hash"] = self._value_hash(record["plan"])
        self.stage_records[stage.id] = record
        self._rebuild_outputs()
        self.stage_id = self._next_stage_id(stage)
        while self.current is not None and self.current.gate:
            if not current_video_policy().skip_confirmations:
                break
            if not self.settle_confirmation("approve"):
                break
        return StageObservation(True)

    @staticmethod
    def _mapping_path(data: Mapping[str, Any], path: str) -> Any:
        current: Any = data
        for part in str(path or "").split("."):
            if not part:
                continue
            if isinstance(current, Mapping):
                current = current.get(part)
                continue
            if isinstance(current, (list, tuple)) and part.isdigit():
                index = int(part)
                current = current[index] if 0 <= index < len(current) else None
                continue
            return None
        return current

    def _gateway_receipt_valid(
        self, result: Any, call_id: str, stage: Any,
    ) -> bool:
        from .gateway import (
            GatewayCompletionReceipt, GatewayResult,
            artifact_record_digest, canonical_digest,
        )
        if type(result) is not GatewayResult:
            return False
        receipt = getattr(result, "receipt", None)
        if not isinstance(receipt, GatewayCompletionReceipt):
            return False
        if (receipt.status != "completed"
                or receipt.stage_id != stage.id
                or not call_id
                or receipt.call_id != call_id
                or receipt.capability_id != stage.completion_tool
                or receipt.capability_id not in stage.capabilities):
            return False
        stored_raw = self.gateway_receipts.get(call_id)
        if not isinstance(stored_raw, Mapping) or stored_raw.get("_consumed") is True:
            return False
        stored_receipt = GatewayCompletionReceipt.from_json(stored_raw)
        if stored_receipt != receipt:
            return False
        idem = self.gateway_idempotency.get(receipt.idempotency_key) or {}
        artifact = self.gateway_artifacts.get(receipt.artifact_id) or {}
        idem_receipt = GatewayCompletionReceipt.from_json(idem.get("receipt"))
        if (idem.get("status") != "completed"
                or idem.get("capability_id") != receipt.capability_id
                or idem.get("stage_id") != receipt.stage_id
                or idem.get("tool") != receipt.physical_tool
                or idem.get("artifact_id") != receipt.artifact_id
                or idem.get("result_digest") != receipt.result_digest
                or idem.get("artifact_digest") != receipt.artifact_digest
                or idem_receipt != receipt):
            return False
        idem_binding = idem.get("binding")
        if (not isinstance(idem_binding, Mapping)
                or idem_binding.get("kind") != receipt.binding_kind):
            return False
        artifact_binding = artifact.get("binding")
        if (not isinstance(artifact_binding, Mapping)
                or artifact_binding.get("kind") != receipt.binding_kind
                or artifact.get("tool") != receipt.physical_tool
                or artifact.get("artifact_id") != receipt.artifact_id
                or artifact.get("capability_id") != receipt.capability_id
                or artifact.get("stage_id") != receipt.stage_id):
            return False
        if canonical_digest(result) != receipt.result_digest:
            return False
        if canonical_digest(idem.get("result")) != receipt.result_digest:
            return False
        if artifact_record_digest(artifact) != receipt.artifact_digest:
            return False
        return True

    def _consume_gateway_receipt(
        self, receipt: Any, mapping_call_id: str, stage: Any,
    ) -> StageObservation:
        from .gateway import GatewayResult
        idem = self.gateway_idempotency.get(receipt.idempotency_key) or {}
        if not self._gateway_receipt_valid(
                GatewayResult(
                    idem.get("result"), receipt=receipt),
                mapping_call_id, stage):
            return StageObservation()
        artifact = self.gateway_artifacts.get(receipt.artifact_id) or {}
        data = artifact.get("data")
        if not isinstance(data, Mapping):
            return StageObservation()
        observation = self._complete_stage(stage, data)
        if observation.advanced:
            stored = self.gateway_receipts.get(mapping_call_id)
            if isinstance(stored, dict):
                stored["_consumed"] = True
        return observation

    def consume_gateway_receipts(self) -> StageObservation:
        if not self.stage_uses_gateway():
            return StageObservation()
        from .gateway import GatewayCompletionReceipt
        advanced_any = False
        while self.current is not None:
            stage = self.current
            matched = False
            for call_id, raw in list(self.gateway_receipts.items()):
                if not isinstance(raw, Mapping) or raw.get("_consumed"):
                    continue
                receipt = GatewayCompletionReceipt.from_json(raw)
                if receipt is None:
                    continue
                observation = self._consume_gateway_receipt(
                    receipt, call_id, stage)
                if observation.missing_outputs or observation.failed_checks:
                    return observation
                if observation.advanced:
                    matched = True
                    advanced_any = True
                    break
            if not matched:
                break
        return StageObservation(advanced=advanced_any)

    def observe(self, tool_calls: Sequence[Any],
                results: Mapping[str, Any]) -> StageObservation:
        stage = self.current
        if stage is None or not stage.completion_tool:
            return StageObservation()
        completion_tool = self._completion_tool(stage.completion_tool)
        gateway_managed = self.stage_uses_gateway(stage)
        for call in tool_calls:
            call_id = str(getattr(call, "id", ""))
            result = results.get(call_id)
            if gateway_managed:
                if not self._gateway_receipt_valid(result, call_id, stage):
                    continue
            data = _success_payload(result)
            if data is None:
                continue
            observation = self._complete_stage(stage, data)
            if observation.advanced and gateway_managed:
                raw = self.gateway_receipts.get(call_id)
                if isinstance(raw, dict):
                    raw["_consumed"] = True
            return observation
        return StageObservation()

    def settle_confirmation(self, decision: str) -> bool:
        """Apply an explicit user decision to a confirmation gate.

        The gate must remain current until this method is called by the resume
        path. ``ask_user`` itself never advances a Stage.
        """
        stage = self.current
        if stage is None or not stage.gate:
            return False
        target = stage.gate.get(decision)
        approved = decision == "approve"
        if target is None:
            target = stage.gate.get("adjust") or stage.gate.get("reject") or ""
        if not target or target not in self.workflow.stage_map:
            return False
        target_index = self._stage_index(target)
        if approved:
            if stage.id not in self.completed_stages:
                self.completed_stages.append(stage.id)
            record: dict[str, Any] = {}
            if self.workflow.id == "video_create_planned" and target == "create":
                plan_hash = str(
                    (self.stage_records.get("plan_storyboard") or {})
                    .get("plan_hash")
                    or self.stage_outputs.get("plan_hash") or "")
                if plan_hash:
                    self.stage_outputs["approved_plan_hash"] = plan_hash
                    record["approved_plan_hash"] = plan_hash
            self.stage_records[stage.id] = record
            self._rebuild_outputs()
        else:
            self.completed_stages = [
                sid for sid in self.completed_stages
                if self._stage_index(sid) < target_index
            ]
            for sid, record_index in [
                (sid, self._stage_index(sid)) for sid in self.stage_records
            ]:
                if record_index >= target_index:
                    self.stage_records.pop(sid, None)
            self.stage_outputs.pop("approved_plan_hash", None)
            self._rebuild_outputs()
        self.stage_id = target
        return True

    def validate_tool_call(self, name: str, arguments: Mapping[str, Any]) -> str:
        """Hard argument contract for confirmed plans."""
        if (self.workflow.id == "video_create_from_storyboard"
                and self.stage_id == "create_from_storyboard"
                and name == "make_short_video"):
            expected_scenes = self.stage_outputs.get("structured_storyboard")
            if not isinstance(expected_scenes, Mapping):
                return "没有解析成功的用户分镜，禁止调用 make_short_video。"
            scenes = arguments.get("scenes")
            if not isinstance(scenes, Mapping):
                return "按用户分镜出片时，make_short_video.scenes 必须原样传入结构化分镜。"
            expected = self._value_hash(expected_scenes)
            actual = self._value_hash(scenes)
            if actual != expected:
                return (
                    f"make_short_video.scenes 与用户分镜不一致"
                    f"（expected={expected}, actual={actual}）。"
                    "请原样使用系统注入的用户分镜 JSON，不得重新规划。")
        if (self.workflow.id == "video_create_planned"
                and self.stage_id == "create"
                and name == "make_short_video"):
            expected = str(self.stage_outputs.get("approved_plan_hash") or "")
            scenes = arguments.get("scenes")
            if not expected:
                return "没有用户批准的 plan 哈希，禁止出片。"
            if not isinstance(scenes, Mapping):
                return "确认模式下 make_short_video.scenes 必须是用户确认过的 plan。"
            actual = self._value_hash(scenes)
            if actual != expected:
                return (
                    f"make_short_video.scenes 与用户确认的 plan 不一致"
                    f"（expected={expected}, actual={actual}）。"
                    "请原样使用 confirmed_plan。")
        return ""

    def apply_state(self, state: Any) -> None:
        state.route_id = self.route_id
        state.workflow_id = f"{self.workflow.skill}:{self.workflow.id}"
        state.workflow_version = self.workflow.version
        state.registry_snapshot = self.snapshot_hash
        state.stage_id = self.stage_id
        state.completed_stages = list(self.completed_stages)
        state.stage_outputs = dict(self.stage_outputs)
        state.stage_records = {
            sid: dict(values) for sid, values in self.stage_records.items()
        }
        self._merge_state_stores(state)

    def _merge_state_stores(self, state: Any) -> None:
        """Persist the Stage Gateway snapshot without erasing RunState entries.

        StageRuntime is the single execution source once a native write Stage is
        active. Existing RunState entries are adopted only when the Stage store
        has no key for them; the Stage copy wins for overlapping keys because it
        may already contain the consumed receipt marker.
        """
        for attribute in (
            "gateway_artifacts", "gateway_idempotency", "gateway_receipts",
        ):
            stage_values = getattr(self, attribute)
            state_values = getattr(state, attribute, {}) or {}
            if isinstance(state_values, Mapping):
                for key, value in state_values.items():
                    if key not in stage_values and isinstance(value, Mapping):
                        stage_values[key] = dict(value)
            setattr(state, attribute, {
                key: dict(value) for key, value in stage_values.items()
            })

    @classmethod
    def restore(cls, state: Any, *, capabilities: CapabilityRegistry,
                workflows: Any, sections: Mapping[str, str],
                snapshot_hash: str = "") -> "StageRuntime | None":
        workflow_id = str(getattr(state, "workflow_id", "") or "")
        if ":" not in workflow_id:
            return None
        skill, wid = workflow_id.split(":", 1)
        workflow = workflows.get(skill, wid)
        restored_stage = str(getattr(state, "stage_id", "") or "")
        if restored_stage and restored_stage not in workflow.stage_map:
            raise ValueError(
                f"Route Skills checkpoint 的 Stage 不存在：{restored_stage}")
        unknown_completed = [
            item for item in (getattr(state, "completed_stages", ()) or ())
            if item not in workflow.stage_map
        ]
        if unknown_completed:
            raise ValueError(
                "Route Skills checkpoint 含未知已完成 Stage："
                f"{unknown_completed}")
        return cls(
            route_id=str(getattr(state, "route_id", "") or ""),
            workflow=workflow,
            capabilities=capabilities,
            sections=sections,
            stage_id=restored_stage,
            completed_stages=getattr(state, "completed_stages", ()) or (),
            stage_outputs=getattr(state, "stage_outputs", {}) or {},
            stage_records=getattr(state, "stage_records", {}) or {},
            gateway_artifacts=getattr(state, "gateway_artifacts", {}) or {},
            gateway_idempotency=getattr(state, "gateway_idempotency", {}) or {},
            gateway_receipts=getattr(state, "gateway_receipts", {}) or {},
            snapshot_hash=snapshot_hash,
            gateway_scope=str(getattr(state, "gateway_scope", "") or ""),
        )
