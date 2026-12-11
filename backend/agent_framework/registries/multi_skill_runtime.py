"""Ordered multi-Skill controller for the v1 sequential route."""

from __future__ import annotations

import copy
import json
import math
from typing import Any, Mapping, Sequence

from ..tool import ToolRegistry
from .capability_registry import CapabilityRegistry
from .contracts import SkillRouteStep, WorkflowSpec
from .stage_runtime import StageObservation, StageRuntime


MAX_SKILLS = 4
ROUTE_ID = "multi_skill"
HANDOFF_JSON_LIMIT = 4000
_MISSING = object()


def _utf8_size(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8_bytes(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", errors="ignore")


class MultiSkillRuntime:
    """Activate one Skill workflow at a time and hand artifacts forward."""

    def __init__(
        self,
        *,
        steps: Sequence[SkillRouteStep],
        workflows: Any,
        capabilities: CapabilityRegistry,
        sections_by_skill: Mapping[str, Mapping[str, str]],
        snapshot_hash: str = "",
        route_id: str = ROUTE_ID,
        confidence: float = 0.0,
        reason: str = "",
        skill_index: int = 0,
        current_skill: str | None = None,
        current_workflow: str | None = None,
        current_skill_stage: str | None = None,
        skill_states: Mapping[str, Mapping[str, Any]] | None = None,
        completed_skills: Sequence[str] = (),
        handoff_artifacts: Mapping[str, Any] | None = None,
        gateway_artifacts: Mapping[str, Mapping[str, Any]] | None = None,
        gateway_idempotency: Mapping[str, Mapping[str, Any]] | None = None,
        gateway_receipts: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.steps = tuple(steps)
        self._validate_steps(self.steps)
        self.workflows = workflows
        self.capabilities = capabilities
        self.sections_by_skill = {
            str(skill): dict(values or {})
            for skill, values in sections_by_skill.items()
        }
        self.snapshot_hash = str(snapshot_hash or "")
        if str(route_id) != ROUTE_ID:
            raise ValueError(
                f"MultiSkillRuntime route_id must be {ROUTE_ID!r}")
        self.route_id = ROUTE_ID
        try:
            confidence_value = float(confidence)
        except (TypeError, ValueError) as exc:
            raise ValueError("Skill selection confidence must be numeric") from exc
        if not math.isfinite(confidence_value) or not 0.0 <= confidence_value <= 1.0:
            raise ValueError(
                "Skill selection confidence must be finite and in [0, 1]")
        self.confidence = confidence_value
        self.reason = str(reason or "")
        if isinstance(skill_index, bool) or not isinstance(skill_index, int):
            raise ValueError("skill_index must be an integer")
        if not 0 <= skill_index <= len(self.steps):
            raise ValueError(
                f"skill_index out of range: {skill_index}")
        self.skill_index = skill_index
        raw_completed = list(completed_skills)
        if any(not isinstance(item, str) or not item for item in raw_completed):
            raise ValueError("completed_skills must contain non-empty strings")
        if len(raw_completed) != len(set(raw_completed)):
            raise ValueError("completed_skills contains duplicates")
        expected_completed = [
            step.skill for step in self.steps[:self.skill_index]
        ]
        if raw_completed != expected_completed:
            raise ValueError(
                "completed_skills must equal the completed prefix of "
                f"skill_sequence: expected={expected_completed}, "
                f"actual={raw_completed}")
        self.completed_skills = raw_completed
        self.handoff_artifacts = {
            str(key): copy.deepcopy(value)
            for key, value in (handoff_artifacts or {}).items()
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
        self._validate_handoff_artifacts()
        self._skill_states = {
            str(skill): copy.deepcopy(dict(values or {}))
            for skill, values in (skill_states or {}).items()
        }
        self._persist_callback: Any = None
        self._runtimes: dict[str, StageRuntime] = {}
        self._blocked_missing: tuple[str, ...] = ()
        self._blocked_outputs: tuple[str, ...] = ()

        for step in self.steps:
            self._runtime_for(step)
        self._active = (
            self._runtime_for(self.steps[self.skill_index])
            if self.skill_index < len(self.steps) else None
        )
        if self._active is not None:
            self._validate_current_inputs()
        expected_skill = (
            self.steps[self.skill_index].skill
            if self.skill_index < len(self.steps) else "")
        expected_workflow = (
            self.steps[self.skill_index].workflow
            if self.skill_index < len(self.steps) else "")
        if current_skill is not None and str(current_skill) != expected_skill:
            raise ValueError(
                f"current_skill mismatch: expected={expected_skill!r}, "
                f"actual={current_skill!r}")
        if current_workflow is not None and str(current_workflow) != expected_workflow:
            raise ValueError(
                f"current_workflow mismatch: expected={expected_workflow!r}, "
                f"actual={current_workflow!r}")
        expected_stage = self._active.stage_id if self._active is not None else ""
        if (current_skill_stage is not None
                and str(current_skill_stage) != expected_stage):
            raise ValueError(
                f"current_skill_stage mismatch: expected={expected_stage!r}, "
                f"actual={current_skill_stage!r}")

    @staticmethod
    def _validate_steps(steps: Sequence[SkillRouteStep]) -> None:
        if not 1 <= len(steps) <= MAX_SKILLS:
            raise ValueError(
                f"Skill sequence must contain 1..{MAX_SKILLS} steps")
        skills = [step.skill for step in steps]
        if any(not step.skill or not step.workflow for step in steps):
            raise ValueError("Skill sequence contains an empty skill/workflow")
        if len(skills) != len(set(skills)):
            raise ValueError("Skill sequence cannot repeat a Skill in v1")

    def _validate_handoff_artifacts(self) -> None:
        from .gateway import canonical_digest

        required_fields = {
            "artifact_id", "digest", "value",
            "source_skill", "source_stage", "source_path",
        }
        for key, raw in self.handoff_artifacts.items():
            if not isinstance(raw, Mapping):
                raise ValueError(
                    f"handoff artifact {key!r} must be a structured record")
            if set(raw) != required_fields:
                raise ValueError(
                    f"handoff artifact {key!r} has invalid fields: "
                    f"{sorted(set(raw) ^ required_fields)}")
            artifact_id = str(raw.get("artifact_id") or "")
            artifact = self.gateway_artifacts.get(artifact_id)
            if not artifact_id or not isinstance(artifact, Mapping):
                raise ValueError(
                    f"handoff artifact {key!r} references a missing artifact")
            if artifact.get("artifact_id") != artifact_id:
                raise ValueError(
                    f"handoff artifact {key!r} artifact identity mismatch")
            source_skill = str(raw.get("source_skill") or "")
            source_stage = str(raw.get("source_stage") or "")
            source_path = str(raw.get("source_path") or "")
            if source_skill != str(artifact.get("skill_id") or ""):
                raise ValueError(
                    f"handoff artifact {key!r} source skill mismatch")
            step = next(
                (item for item in self.steps if item.skill == source_skill),
                None,
            )
            if step is None:
                raise ValueError(
                    f"handoff artifact {key!r} source skill is not in sequence")
            workflow = self.workflows.get(step.skill, step.workflow)
            if str(artifact.get("workflow_id") or "") != workflow.id:
                raise ValueError(
                    f"handoff artifact {key!r} source workflow mismatch")
            if source_stage != str(artifact.get("stage_id") or ""):
                raise ValueError(
                    f"handoff artifact {key!r} source stage mismatch")
            stage = workflow.stage_map.get(source_stage)
            if (stage is None
                    or stage.completion_tool != artifact.get("capability_id")
                    or stage.artifact_map.get(key) != source_path):
                raise ValueError(
                    f"handoff artifact {key!r} source provenance mismatch")
            data = artifact.get("data")
            if not source_path or not isinstance(data, Mapping):
                raise ValueError(
                    f"handoff artifact {key!r} source path is unavailable")
            actual_value = StageRuntime._mapping_path(data, source_path)
            if actual_value != raw.get("value"):
                raise ValueError(
                    f"handoff artifact {key!r} value mismatch")
            if canonical_digest(raw.get("value")) != str(raw.get("digest") or ""):
                raise ValueError(
                    f"handoff artifact {key!r} digest mismatch")

    @property
    def active_runtime(self) -> StageRuntime | None:
        return self._active

    @property
    def current_skill(self) -> str:
        step = self.current_step
        return step.skill if step is not None else ""

    @property
    def current_step(self) -> SkillRouteStep | None:
        if self.skill_index >= len(self.steps):
            return None
        return self.steps[self.skill_index]

    @property
    def current(self) -> Any | None:
        return self._active.current if self._active is not None else None

    @property
    def workflow(self) -> WorkflowSpec | None:
        return self._active.workflow if self._active is not None else None

    @property
    def stage_id(self) -> str:
        if self._active is None or not self._active.stage_id:
            return ""
        return f"{self._active.workflow.skill}:{self._active.stage_id}"

    @property
    def completed_stages(self) -> list[str]:
        return self._active.completed_stages if self._active is not None else []

    @property
    def all_done(self) -> bool:
        return (
            self.skill_index >= len(self.steps)
            and not self._blocked_missing
            and not self._blocked_outputs
        )

    @property
    def gateway_scope(self) -> str:
        return self._active.gateway_scope if self._active is not None else ""

    @property
    def persist_callback(self) -> Any:
        return self._persist_callback

    @persist_callback.setter
    def persist_callback(self, callback: Any) -> None:
        self._persist_callback = callback
        for runtime in self._runtimes.values():
            runtime.persist_callback = callback

    @property
    def skill_sequence(self) -> tuple[SkillRouteStep, ...]:
        return self.steps

    def _runtime_for(self, step: SkillRouteStep) -> StageRuntime:
        existing = self._runtimes.get(step.skill)
        if existing is not None:
            return existing
        workflow = self.workflows.get(step.skill, step.workflow)
        saved = self._skill_states.get(step.skill) or {}
        runtime = StageRuntime(
            route_id=self.route_id,
            workflow=workflow,
            capabilities=self.capabilities,
            sections=self.sections_by_skill.get(step.skill, {}),
            stage_id=str(saved.get("stage_id") or ""),
            completed_stages=saved.get("completed_stages") or (),
            stage_outputs=saved.get("stage_outputs") or {},
            stage_records=saved.get("stage_records") or {},
            snapshot_hash=self.snapshot_hash,
            gateway_scope=step.workflow_key,
        )
        runtime.gateway_artifacts = self.gateway_artifacts
        runtime.gateway_idempotency = self.gateway_idempotency
        runtime.gateway_receipts = self.gateway_receipts
        runtime.persist_callback = self._persist_callback
        self._runtimes[step.skill] = runtime
        return runtime

    def _capture_runtime(self, step: SkillRouteStep) -> None:
        runtime = self._runtimes.get(step.skill)
        if runtime is None:
            return
        self._skill_states[step.skill] = {
            "skill": step.skill,
            "workflow": step.workflow,
            "workflow_version": runtime.workflow.version,
            "stage_id": runtime.stage_id,
            "completed_stages": list(runtime.completed_stages),
            "stage_outputs": copy.deepcopy(runtime.stage_outputs),
            "stage_records": copy.deepcopy(runtime.stage_records),
        }

    def _capture_all_runtimes(self) -> None:
        for step in self.steps:
            self._capture_runtime(step)

    def _validate_current_inputs(self) -> None:
        step = self.current_step
        self._blocked_missing = ()
        if step is None or self._active is None:
            return
        missing = tuple(
            key for key in self._active.workflow.inputs
            if key not in self.handoff_artifacts
            and key not in self._active.stage_outputs
        )
        self._blocked_missing = missing

    def _required_outputs(self, workflow: WorkflowSpec) -> tuple[str, ...]:
        return tuple(workflow.outputs or (
            workflow.stages[-1].produces if workflow.stages else ()
        ))

    def _artifact_for_output(
        self, key: str, value: Any,
    ) -> Mapping[str, Any] | None:
        if self._active is None:
            return None
        stage = next((
            item for item in reversed(self._active.workflow.stages)
            if key in item.produces
        ), None)
        if stage is None:
            return None
        candidates = [
            record
            for record in self.gateway_artifacts.values()
            if isinstance(record, Mapping)
            and record.get("stage_id") == stage.id
            and isinstance(record.get("data"), Mapping)
        ]
        completion_candidates = [
            record for record in candidates
            if record.get("capability_id") == stage.completion_tool
        ]
        selected = (completion_candidates or candidates)
        if not selected:
            return None
        artifact = selected[-1]
        artifact_id = str(artifact.get("artifact_id") or "")
        if not artifact_id:
            return None
        from .gateway import canonical_digest

        return {
            "artifact_id": artifact_id,
            "digest": canonical_digest(value),
            "source_skill": self._active.workflow.skill,
            "source_stage": stage.id,
            "source_path": str(stage.artifact_map.get(key) or ""),
        }

    def _complete_skill(self) -> bool:
        step = self.current_step
        if step is None or self._active is None:
            return False
        if step.skill in self.completed_skills:
            return True
        missing = [
            key for key in self._required_outputs(self._active.workflow)
            if key not in self._active.stage_outputs
        ]
        if missing:
            self._blocked_outputs = tuple(missing)
            return False
        records: dict[str, dict[str, Any]] = {}
        for key in self._required_outputs(self._active.workflow):
            value = copy.deepcopy(self._active.stage_outputs[key])
            metadata = self._artifact_for_output(key, value)
            if metadata is None:
                missing.append(key)
                continue
            records[key] = {
                **metadata,
                "value": value,
            }
        if missing:
            self._blocked_outputs = tuple(dict.fromkeys(missing))
            return False
        self.handoff_artifacts.update(records)
        self._validate_handoff_artifacts()
        self._capture_runtime(step)
        if step.skill not in self.completed_skills:
            self.completed_skills.append(step.skill)
        self.skill_index += 1
        self._blocked_outputs = ()
        self._blocked_missing = ()
        if self.skill_index >= len(self.steps):
            self._active = None
            return True
        self._active = self._runtime_for(self.steps[self.skill_index])
        self._validate_current_inputs()
        return True

    def _after_active_change(self) -> None:
        if self._active is not None and self._active.all_done:
            self._complete_skill()

    def tool_registry(self, master: Any, *, user_id: str = "") -> Any:
        if self._active is None:
            return ToolRegistry()
        if self._blocked_missing or self._blocked_outputs:
            return self.capabilities.registry_for((), user_id=user_id)
        return self._active.tool_registry(master, user_id=user_id)

    def stage_uses_gateway(self, stage: Any | None = None) -> bool:
        return (
            self._active.stage_uses_gateway(stage)
            if self._active is not None else False
        )

    def _ordered_handoff_keys(self, declared: set[str]) -> list[str]:
        ordered_keys: list[str] = []
        for step in self.steps:
            workflow = self.workflows.get(step.skill, step.workflow)
            for output in workflow.outputs:
                if (output in declared
                        and output in self.handoff_artifacts
                        and output not in ordered_keys):
                    ordered_keys.append(output)
        return ordered_keys

    def _handoff_instruction_payload(self) -> str:
        if self._active is None:
            return ""
        declared = set(self._active.workflow.inputs)
        for key in declared:
            if key in self.handoff_artifacts:
                self._validate_handoff_record(
                    key,
                    self.handoff_artifacts[key],
                    gateway_artifacts=self.gateway_artifacts,
                    steps=self.steps,
                    workflows=self.workflows,
                )
        ordered_keys = self._ordered_handoff_keys(declared)
        payload: list[dict[str, Any]] = []
        for key in ordered_keys:
            record = self.handoff_artifacts[key]
            payload.append({
                "name": key,
                "value": copy.deepcopy(record["value"]),
                "artifact_id": record["artifact_id"],
                "digest": record["digest"],
                "source_skill": record["source_skill"],
                "source_stage": record["source_stage"],
                "source_path": record["source_path"],
            })
        if not payload:
            return ""
        text = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), default=str,
        )
        if _utf8_size(text) <= HANDOFF_JSON_LIMIT:
            return text
        compact: list[dict[str, Any]] = []
        for record in payload:
            value = copy.deepcopy(record.get("value"))
            value_text = json.dumps(
                value, ensure_ascii=False, separators=(",", ":"), default=str,
            )
            value_preview = _truncate_utf8_bytes(value_text, 400)
            compact.append({
                "name": record["name"],
                "artifact_id": record["artifact_id"],
                "digest": record["digest"],
                "source_skill": record.get("source_skill", ""),
                "source_stage": record.get("source_stage", ""),
                "source_path": record.get("source_path", ""),
                "value_preview": value_preview,
                "value_truncated": _utf8_size(value_text) > 400,
            })
        compact_text = json.dumps(
            compact, ensure_ascii=False, separators=(",", ":"), default=str,
        )
        if _utf8_size(compact_text) > HANDOFF_JSON_LIMIT:
            raise ValueError("bounded handoff instruction exceeds size limit")
        return compact_text

    def instruction(self) -> str:
        if self._blocked_missing:
            step = self.current_step
            return (
                f"<multi_skill index=\"{self.skill_index + 1}\" "
                f"skill=\"{step.skill if step else ''}\" status=\"blocked\">\n"
                f"缺少必需的上游 Artifact：{list(self._blocked_missing)}。\n"
                "当前不允许调用该 Skill 的领域工具；请使用 ask_user 请求缺失产物，"
                "不得跳过该 Skill 或提前进入后续 Skill。\n"
                "</multi_skill>"
            )
        if self._blocked_outputs:
            step = self.current_step
            return (
                f"<multi_skill index=\"{self.skill_index + 1}\" "
                f"skill=\"{step.skill if step else ''}\" status=\"blocked\">\n"
                f"Skill 已完成 Stage，但缺少声明的产物："
                f"{list(self._blocked_outputs)}。\n"
                "当前不得交接给下一 Skill；请只做核验或 ask_user。\n"
                "</multi_skill>"
            )
        if self._active is None:
            return (
                "<multi_skill status=\"done\">\n"
                "所有有序 Skill 已完成。只做最终结果汇报，不再调用领域工具。\n"
                "</multi_skill>"
            )
        step = self.current_step
        assert step is not None
        handoff_payload = self._handoff_instruction_payload()
        handoff_section = (
            "\n<handoff_artifacts bounded=\"true\">\n"
            f"{handoff_payload}\n</handoff_artifacts>\n"
            if handoff_payload else ""
        )
        return (
            f"<multi_skill index=\"{self.skill_index + 1}\" "
            f"total=\"{len(self.steps)}\" skill=\"{step.skill}\">\n"
            f"completed_skills={list(self.completed_skills)}；"
            f"handoff_artifacts="
            f"{sorted(key for key in self._active.workflow.inputs if key in self.handoff_artifacts)}。\n"
            "V1 串行执行：只有当前 Skill 的当前 Stage 工具可见；"
            "前序和后续 Skill 的工具均不可见，工具结果不能改变选择顺序。\n"
            f"{handoff_section}"
            f"{self._active.instruction()}\n"
            "</multi_skill>"
        )

    def validate_tool_call(
        self, name: str, arguments: Mapping[str, Any],
    ) -> str:
        if self._blocked_missing:
            return (
                f"当前 Skill 缺少上游 Artifact {list(self._blocked_missing)}，"
                "禁止执行领域工具。"
            )
        if self._blocked_outputs:
            return (
                f"前一 Skill 缺少产物 {list(self._blocked_outputs)}，"
                "禁止进入下一 Skill。"
            )
        return (
            self._active.validate_tool_call(name, arguments)
            if self._active is not None else "所有 Skill 已完成，工具面已关闭。"
        )

    def result_reference(self, result: Any) -> str:
        return (
            self._active.result_reference(result)
            if self._active is not None else ""
        )

    def observe(
        self,
        tool_calls: Sequence[Any],
        results: Mapping[str, Any],
    ) -> StageObservation:
        if self._active is None:
            return StageObservation()
        observation = self._active.observe(tool_calls, results)
        if observation.advanced:
            self._after_active_change()
        return observation

    def settle_confirmation(self, decision: str) -> bool:
        if self._active is None or self._blocked_missing or self._blocked_outputs:
            return False
        changed = self._active.settle_confirmation(decision)
        if changed:
            self._after_active_change()
        return changed

    def consume_gateway_receipts(self) -> StageObservation:
        if self._active is None:
            return StageObservation()
        observation = self._active.consume_gateway_receipts()
        if observation.advanced:
            self._after_active_change()
        return observation

    async def flush_gateway_state(self) -> bool:
        callback = self._persist_callback
        if callback is None:
            return False
        result = callback()
        if hasattr(result, "__await__"):
            await result
        return True

    def apply_state(self, state: Any) -> None:
        step = self.current_step
        self._capture_all_runtimes()
        state.route_id = self.route_id
        state.registry_snapshot = self.snapshot_hash
        state.skill_sequence = [item.to_json() for item in self.steps]
        state.skill_index = int(self.skill_index)
        state.skill_states = copy.deepcopy(self._skill_states)
        state.completed_skills = list(self.completed_skills)
        state.handoff_artifacts = copy.deepcopy(self.handoff_artifacts)
        state.skill_selection_confidence = float(self.confidence)
        state.skill_selection_reason = self.reason
        state.current_skill = step.skill if step is not None else ""
        state.current_workflow = step.workflow if step is not None else ""
        state.current_skill_stage = (
            self._active.stage_id
            if self._active is not None else ""
        )
        if self._active is not None:
            self._active.apply_state(state)
            state.current_skill = step.skill if step is not None else ""
            state.current_workflow = step.workflow if step is not None else ""
            state.current_skill_stage = self._active.stage_id
        else:
            state.stage_id = ""
            state.gateway_artifacts = {
                key: copy.deepcopy(value)
                for key, value in self.gateway_artifacts.items()
            }
            state.gateway_idempotency = {
                key: copy.deepcopy(value)
                for key, value in self.gateway_idempotency.items()
            }
            state.gateway_receipts = {
                key: copy.deepcopy(value)
                for key, value in self.gateway_receipts.items()
            }

    @staticmethod
    def _json_int(value: Any, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{label} must be a JSON integer")
        return value

    @staticmethod
    def _json_confidence(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("confidence must be a finite JSON number")
        number = float(value)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise ValueError("confidence must be finite and in [0, 1]")
        return number

    @classmethod
    def _validate_skill_state(
        cls,
        raw: Any,
        *,
        step: SkillRouteStep,
        workflow: WorkflowSpec,
        label: str,
    ) -> None:
        if not isinstance(raw, Mapping):
            raise ValueError(f"{label} must be an object")
        required = {
            "skill", "workflow", "workflow_version", "stage_id",
            "completed_stages", "stage_outputs", "stage_records",
        }
        if set(raw) != required:
            raise ValueError(
                f"{label} fields mismatch: {sorted(set(raw) ^ required)}")
        if raw.get("skill") != step.skill or raw.get("workflow") != step.workflow:
            raise ValueError(f"{label} identity mismatch")
        version = cls._json_int(
            raw.get("workflow_version"), f"{label}.workflow_version")
        if version != workflow.version:
            raise ValueError(f"{label} workflow version mismatch")
        completed = raw.get("completed_stages")
        if (not isinstance(completed, list)
                or any(not isinstance(item, str) or not item for item in completed)
                or len(completed) != len(set(completed))):
            raise ValueError(f"{label}.completed_stages is malformed")
        stage_ids = [stage.id for stage in workflow.stages]
        if completed != stage_ids[:len(completed)]:
            raise ValueError(f"{label}.completed_stages is not a valid prefix")
        expected_stage = (
            "" if len(completed) == len(stage_ids)
            else stage_ids[len(completed)]
        )
        if raw.get("stage_id") != expected_stage:
            raise ValueError(
                f"{label}.stage_id mismatch: expected={expected_stage!r}, "
                f"actual={raw.get('stage_id')!r}")
        records = raw.get("stage_records")
        if not isinstance(records, Mapping) or set(records) != set(completed):
            raise ValueError(f"{label}.stage_records mismatch")
        if any(not isinstance(value, Mapping) for value in records.values()):
            raise ValueError(f"{label}.stage_records contains a malformed row")
        outputs = raw.get("stage_outputs")
        if not isinstance(outputs, Mapping):
            raise ValueError(f"{label}.stage_outputs must be an object")
        rebuilt: dict[str, Any] = {}
        for stage in workflow.stages:
            rebuilt.update(records.get(stage.id) or {})
        if dict(outputs) != rebuilt:
            raise ValueError(f"{label}.stage_outputs does not match records")

    @classmethod
    def _validate_handoff_record(
        cls,
        key: str,
        raw: Any,
        *,
        gateway_artifacts: Mapping[str, Any],
        steps: Sequence[SkillRouteStep],
        workflows: Any,
    ) -> None:
        from .gateway import canonical_digest

        required = {
            "artifact_id", "digest", "value",
            "source_skill", "source_stage", "source_path",
        }
        if not isinstance(raw, Mapping) or set(raw) != required:
            raise ValueError(f"handoff artifact {key!r} has invalid structure")
        artifact_id = raw.get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id:
            raise ValueError(f"handoff artifact {key!r} has invalid artifact_id")
        artifact = gateway_artifacts.get(artifact_id)
        if not isinstance(artifact, Mapping):
            raise ValueError(f"handoff artifact {key!r} is not in artifact store")
        if artifact.get("artifact_id") != artifact_id:
            raise ValueError(f"handoff artifact {key!r} identity mismatch")
        source_skill = raw.get("source_skill")
        source_stage = raw.get("source_stage")
        source_path = raw.get("source_path")
        if not all(isinstance(item, str) and item for item in (
                source_skill, source_stage, source_path)):
            raise ValueError(f"handoff artifact {key!r} source is malformed")
        step = next((item for item in steps if item.skill == source_skill), None)
        if step is None:
            raise ValueError(f"handoff artifact {key!r} source skill mismatch")
        workflow = workflows.get(step.skill, step.workflow)
        if artifact.get("skill_id") != source_skill:
            raise ValueError(f"handoff artifact {key!r} artifact skill mismatch")
        if artifact.get("workflow_id") != workflow.id:
            raise ValueError(
                f"handoff artifact {key!r} artifact workflow mismatch")
        stage = workflow.stage_map.get(source_stage)
        if (stage is None or artifact.get("stage_id") != source_stage
                or artifact.get("capability_id") != stage.completion_tool
                or stage.artifact_map.get(key) != source_path):
            raise ValueError(f"handoff artifact {key!r} provenance mismatch")
        data = artifact.get("data")
        if not isinstance(data, Mapping):
            raise ValueError(f"handoff artifact {key!r} artifact data is malformed")
        actual_value = StageRuntime._mapping_path(data, source_path)
        if actual_value != raw.get("value"):
            raise ValueError(f"handoff artifact {key!r} value mismatch")
        if raw.get("digest") != canonical_digest(raw.get("value")):
            raise ValueError(f"handoff artifact {key!r} digest mismatch")

    @classmethod
    def validate_raw_checkpoint(cls, raw: Any, *, workflows: Any) -> None:
        """Validate multi-Skill checkpoint JSON before RunState normalization."""
        if not isinstance(raw, Mapping):
            raise ValueError("checkpoint plan.state must be an object")
        if raw.get("route_id") != ROUTE_ID:
            raise ValueError(f"checkpoint route_id must be {ROUTE_ID!r}")
        sequence = raw.get("skill_sequence")
        if not isinstance(sequence, list) or not 1 <= len(sequence) <= MAX_SKILLS:
            raise ValueError("checkpoint skill_sequence must be a list of 1..4 steps")
        for index, row in enumerate(sequence):
            if not isinstance(row, Mapping):
                raise ValueError(
                    f"checkpoint skill_sequence[{index}] must be an object")
            if set(row) != {"skill", "workflow", "workflow_version"}:
                raise ValueError(
                    f"checkpoint skill_sequence[{index}] fields mismatch")
            if not isinstance(row.get("skill"), str) or not row.get("skill"):
                raise ValueError(
                    f"checkpoint skill_sequence[{index}].skill is invalid")
            if not isinstance(row.get("workflow"), str) or not row.get("workflow"):
                raise ValueError(
                    f"checkpoint skill_sequence[{index}].workflow is invalid")
            cls._json_int(
                row.get("workflow_version"),
                f"checkpoint skill_sequence[{index}].workflow_version",
            )
        steps = tuple(SkillRouteStep.from_dict(row) for row in sequence)
        cls._validate_steps(steps)
        for step in steps:
            workflow = workflows.get(step.skill, step.workflow)
            if step.workflow_version != workflow.version:
                raise ValueError(
                    f"checkpoint workflow version mismatch: {step.workflow_key}")

        index = cls._json_int(raw.get("skill_index"), "checkpoint skill_index")
        if not 0 <= index <= len(steps):
            raise ValueError("checkpoint skill_index out of range")
        cls._json_confidence(raw.get("skill_selection_confidence"))
        completed = raw.get("completed_skills")
        expected_completed = [step.skill for step in steps[:index]]
        if (not isinstance(completed, list)
                or any(not isinstance(item, str) or not item for item in completed)
                or completed != expected_completed):
            raise ValueError("checkpoint completed_skills prefix mismatch")
        expected_skill = steps[index].skill if index < len(steps) else ""
        expected_workflow = steps[index].workflow if index < len(steps) else ""
        if raw.get("current_skill") != expected_skill:
            raise ValueError("checkpoint current_skill mismatch")
        if raw.get("current_workflow") != expected_workflow:
            raise ValueError("checkpoint current_workflow mismatch")
        skill_states = raw.get("skill_states")
        expected_state_keys = {step.skill for step in steps}
        if (not isinstance(skill_states, Mapping)
                or set(skill_states) != expected_state_keys):
            raise ValueError("checkpoint skill_states keys mismatch")
        skill_states = cls._normalize_legacy_confirmation_record(
            skill_states, steps=steps, workflows=workflows)
        for step in steps:
            workflow = workflows.get(step.skill, step.workflow)
            cls._validate_skill_state(
                skill_states[step.skill],
                step=step,
                workflow=workflow,
                label=f"checkpoint skill_states[{step.skill}]",
            )
        if index < len(steps):
            current_state = skill_states[steps[index].skill]
            if raw.get("current_skill_stage") != current_state.get("stage_id"):
                raise ValueError("checkpoint current_skill_stage mismatch")
        elif raw.get("current_skill_stage") != "":
            raise ValueError("completed checkpoint current_skill_stage must be empty")

        expected_outputs: list[str] = []
        for step in steps[:index]:
            workflow = workflows.get(step.skill, step.workflow)
            expected_outputs.extend(workflow.outputs)
        handoff = raw.get("handoff_artifacts")
        artifacts = raw.get("gateway_artifacts")
        if (not isinstance(handoff, Mapping)
                or set(handoff) != set(expected_outputs)
                or len(handoff) != len(set(expected_outputs))):
            raise ValueError("checkpoint handoff_artifacts keys mismatch")
        if not isinstance(artifacts, Mapping):
            raise ValueError("checkpoint gateway_artifacts must be an object")
        for key, record in handoff.items():
            cls._validate_handoff_record(
                key,
                record,
                gateway_artifacts=artifacts,
                steps=steps,
                workflows=workflows,
            )

    @classmethod
    def restore(
        cls,
        state: Any,
        *,
        workflows: Any,
        capabilities: CapabilityRegistry,
        sections_by_skill: Mapping[str, Mapping[str, str]],
        snapshot_hash: str = "",
    ) -> "MultiSkillRuntime":
        raw_sequence = getattr(state, "skill_sequence", _MISSING)
        if (raw_sequence is _MISSING or not isinstance(raw_sequence, list)
                or not 1 <= len(raw_sequence) <= MAX_SKILLS):
            raise ValueError(
                "checkpoint skill_sequence must be a list of 1..4 steps")
        if any(not isinstance(row, Mapping) for row in raw_sequence):
            raise ValueError("checkpoint skill_sequence contains a malformed row")
        steps = tuple(SkillRouteStep.from_dict(row) for row in raw_sequence)

        route_id = getattr(state, "route_id", _MISSING)
        if route_id is _MISSING or str(route_id) != ROUTE_ID:
            raise ValueError(
                f"checkpoint route_id must be {ROUTE_ID!r}")
        skill_index = getattr(state, "skill_index", _MISSING)
        if skill_index is _MISSING:
            raise ValueError("checkpoint is missing skill_index")
        if isinstance(skill_index, bool) or not isinstance(skill_index, int):
            raise ValueError("checkpoint skill_index must be an integer")
        if not 0 <= skill_index <= len(steps):
            raise ValueError(
                f"checkpoint skill_index out of range: {skill_index}")

        required_current = (
            "current_skill", "current_workflow", "current_skill_stage",
            "completed_skills", "handoff_artifacts",
            "skill_selection_confidence", "skill_states",
        )
        missing_fields = [
            name for name in required_current if not hasattr(state, name)
        ]
        if missing_fields:
            raise ValueError(
                f"checkpoint is missing multi-Skill fields: {missing_fields}")

        completed_skills = list(getattr(state, "completed_skills"))
        expected_completed = [
            step.skill for step in steps[:skill_index]
        ]
        if completed_skills != expected_completed:
            raise ValueError(
                "checkpoint completed_skills does not match the completed "
                f"sequence prefix: expected={expected_completed}, "
                f"actual={completed_skills}")

        handoff = getattr(state, "handoff_artifacts")
        if not isinstance(handoff, Mapping):
            raise ValueError("checkpoint handoff_artifacts must be an object")
        skill_states = getattr(state, "skill_states")
        if not isinstance(skill_states, Mapping):
            raise ValueError("checkpoint skill_states must be an object")
        skill_states = cls._normalize_legacy_confirmation_record(
            skill_states, steps=steps, workflows=workflows)
        unknown_state_skills = set(skill_states) - {
            step.skill for step in steps
        }
        if unknown_state_skills:
            raise ValueError(
                f"checkpoint contains unknown skill_states: "
                f"{sorted(unknown_state_skills)}")

        for step in steps:
            workflow = workflows.get(step.skill, step.workflow)
            if step.workflow_version and step.workflow_version != workflow.version:
                raise RuntimeError(
                    f"Skill Workflow 版本已变化：{step.workflow_key} "
                    f"run={step.workflow_version}, current={workflow.version}")
        expected_state_keys = {step.skill for step in steps}
        if set(skill_states) != expected_state_keys:
            raise ValueError("checkpoint skill_states keys mismatch")
        for step in steps:
            workflow = workflows.get(step.skill, step.workflow)
            cls._validate_skill_state(
                skill_states[step.skill],
                step=step,
                workflow=workflow,
                label=f"checkpoint skill_states[{step.skill}]",
            )
        expected_outputs: list[str] = []
        for step in steps[:skill_index]:
            workflow = workflows.get(step.skill, step.workflow)
            expected_outputs.extend(workflow.outputs)
        if set(handoff) != set(expected_outputs):
            raise ValueError("checkpoint handoff_artifacts keys mismatch")
        return cls(
            steps=steps,
            workflows=workflows,
            capabilities=capabilities,
            sections_by_skill=sections_by_skill,
            snapshot_hash=snapshot_hash,
            route_id=route_id,
            confidence=getattr(state, "skill_selection_confidence"),
            reason=str(getattr(state, "skill_selection_reason", "") or ""),
            skill_index=skill_index,
            current_skill=getattr(state, "current_skill"),
            current_workflow=getattr(state, "current_workflow"),
            current_skill_stage=getattr(state, "current_skill_stage"),
            skill_states=skill_states,
            completed_skills=completed_skills,
            handoff_artifacts=handoff,
            gateway_artifacts=getattr(state, "gateway_artifacts", {}) or {},
            gateway_idempotency=getattr(state, "gateway_idempotency", {}) or {},
            gateway_receipts=getattr(state, "gateway_receipts", {}) or {},
        )

    @classmethod
    def _normalize_legacy_confirmation_record(
        cls,
        skill_states: Mapping[str, Mapping[str, Any]],
        *,
        steps: Sequence[SkillRouteStep],
        workflows: Any,
    ) -> dict[str, dict[str, Any]]:
        """Repair the pre-fix missing record for an approved storyboard gate.

        Older code appended ``confirm_storyboard`` to ``completed_stages`` but
        did not write its empty gate record. The repair is intentionally narrow:
        it only applies to ``video_create_planned`` and only when the persisted
        ``approved_plan_hash`` exactly matches the plan record hash.
        """
        normalized = copy.deepcopy(dict(skill_states))
        for step in steps:
            workflow = workflows.get(step.skill, step.workflow)
            if workflow.id != "video_create_planned":
                continue
            raw = normalized.get(step.skill)
            if not isinstance(raw, Mapping):
                continue
            completed = raw.get("completed_stages")
            records = raw.get("stage_records")
            outputs = raw.get("stage_outputs")
            if (
                not isinstance(completed, list)
                or "confirm_storyboard" not in completed
                or not isinstance(records, Mapping)
                or "confirm_storyboard" in records
                or not isinstance(outputs, Mapping)
            ):
                continue
            plan_record = records.get("plan_storyboard")
            plan_hash = (
                plan_record.get("plan_hash")
                if isinstance(plan_record, Mapping) else "")
            approved_hash = outputs.get("approved_plan_hash")
            if (
                not isinstance(plan_hash, str)
                or not plan_hash
                or approved_hash != plan_hash
            ):
                continue
            repaired_records = copy.deepcopy(dict(records))
            repaired_records["confirm_storyboard"] = {
                "approved_plan_hash": plan_hash,
            }
            repaired = dict(raw)
            repaired["stage_records"] = repaired_records
            rebuilt: dict[str, Any] = {}
            for stage in workflow.stages:
                rebuilt.update(repaired_records.get(stage.id) or {})
            repaired["stage_outputs"] = rebuilt
            normalized[step.skill] = repaired
        return normalized
