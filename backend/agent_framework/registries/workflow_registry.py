"""Skill workflow registry loaded from each skill's workflow.json."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from .capability_registry import CapabilityRegistry
from .contracts import WorkflowSpec


class WorkflowRegistry:
    def __init__(self, workflows: Mapping[str, WorkflowSpec]) -> None:
        self._workflows = dict(workflows)
        payload = [
            {
                "id": w.id, "version": w.version, "skill": w.skill,
                "description": w.description,
                "inputs": list(w.inputs),
                "outputs": list(w.outputs),
                "stages": [
                    {
                        "id": s.id, "section": s.section,
                        "capabilities": list(s.capabilities),
                        "requires": list(s.requires),
                        "produces": list(s.produces),
                        "completion": s.completion_tool,
                        "next": s.next_stage,
                        "gate": dict(s.gate),
                        "artifact_map": dict(s.artifact_map),
                        "completion_when": dict(s.completion_when),
                    }
                    for s in w.stages
                ],
            }
            for w in sorted(self._workflows.values(),
                            key=lambda x: (x.skill, x.id))
        ]
        self.snapshot_hash = hashlib.sha256(json.dumps(
            payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]

    @classmethod
    def load_dir(cls, root: str | Path,
                 capabilities: CapabilityRegistry) -> "WorkflowRegistry":
        base = Path(root)
        workflows: dict[str, WorkflowSpec] = {}
        if not base.is_dir():
            raise FileNotFoundError(f"Skill Workflow 目录不存在：{base}")
        for file in sorted(base.glob("*/workflow.json")):
            raw = json.loads(file.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                raise ValueError(f"工作流文件不是对象：{file}")
            skill = str(raw.get("name") or file.parent.name).strip()
            version = int(raw.get("version") or 1)
            for workflow_id, row in (raw.get("workflows") or {}).items():
                if not isinstance(row, Mapping):
                    raise ValueError(f"{file} 的 workflow {workflow_id} 不是对象")
                spec = WorkflowSpec.from_dict(
                    str(workflow_id), skill, row, version=version)
                key = f"{skill}:{spec.id}"
                if key in workflows:
                    raise ValueError(f"Workflow 重复：{key}")
                cls._validate_spec(spec, capabilities)
                workflows[key] = spec
        if not workflows:
            raise ValueError(f"Skill Workflow 目录里没有 workflow.json：{base}")
        return cls(workflows)

    @staticmethod
    def _validate_spec(spec: WorkflowSpec,
                       capabilities: CapabilityRegistry) -> None:
        if not spec.stages:
            raise ValueError(f"Workflow {spec.skill}:{spec.id} 没有 stages")
        seen: set[str] = set()
        produced = {"film_id", "bgm", "user_request", *spec.inputs}
        stage_ids = [stage.id for stage in spec.stages]
        if len(stage_ids) != len(set(stage_ids)):
            raise ValueError(f"Workflow {spec.skill}:{spec.id} 的 Stage ID 重复")
        known = set(stage_ids)
        for stage in spec.stages:
            if not stage.id:
                raise ValueError(f"Workflow {spec.id} 的 Stage ID 为空")
            seen.add(stage.id)
            missing_caps = capabilities.validate(stage.capabilities)
            if missing_caps:
                raise ValueError(
                    f"Workflow {spec.skill}:{spec.id}/{stage.id} 引用未知能力："
                    f"{missing_caps}")
            missing_inputs = [x for x in stage.requires if x not in produced]
            if missing_inputs:
                raise ValueError(
                    f"Workflow {spec.skill}:{spec.id}/{stage.id} 缺少上游产物："
                    f"{missing_inputs}")
            produced.update(stage.produces)
            if stage.gate and stage.completion_tool:
                raise ValueError(
                    f"Workflow {spec.skill}:{spec.id}/{stage.id} 不能同时声明"
                    " confirmation gate 和 completion capability")
            for decision, target in stage.gate.items():
                if target not in known:
                    raise ValueError(
                        f"Workflow {spec.skill}:{spec.id}/{stage.id} 的 gate"
                        f" {decision} 指向不存在 Stage：{target}")
            if stage.gate and "approve" not in stage.gate:
                raise ValueError(
                    f"Workflow {spec.skill}:{spec.id}/{stage.id} 的 gate"
                    " 必须声明 approve 目标")
            if not stage.gate and not stage.completion_tool:
                raise ValueError(
                    f"Workflow {spec.skill}:{spec.id}/{stage.id} 既没有"
                    " completion 也没有 confirmation gate，无法推进")
            if stage.completion_tool:
                if stage.completion_tool == "ask_user":
                    pass
                else:
                    capabilities.require(stage.completion_tool)
                if (stage.completion_tool != "ask_user"
                        and stage.completion_tool not in stage.capabilities):
                    raise ValueError(
                        f"Workflow {spec.skill}:{spec.id}/{stage.id} 的完成能力"
                        f" {stage.completion_tool} 不在本 Stage capabilities 中")
            if stage.next_stage and stage.next_stage not in known:
                raise ValueError(
                    f"Workflow {spec.skill}:{spec.id}/{stage.id} 的 next"
                    f" 指向不存在 Stage：{stage.next_stage}")

        # Validate explicit/sequential edges and reject cycles.
        edges: dict[str, str] = {}
        for index, stage in enumerate(spec.stages):
            nxt = stage.next_stage
            if not nxt and index < len(spec.stages) - 1:
                nxt = spec.stages[index + 1].id
            if nxt:
                edges[stage.id] = nxt
        for start in stage_ids:
            trail: set[str] = set()
            node = start
            while node in edges:
                if node in trail:
                    raise ValueError(
                        f"Workflow {spec.skill}:{spec.id} 存在环："
                        f"{' -> '.join([*trail, node])}")
                trail.add(node)
                node = edges[node]
        reachable = {stage_ids[0]} if stage_ids else set()
        stack = list(reachable)
        while stack:
            node = stack.pop()
            nxt = edges.get(node)
            if nxt and nxt not in reachable:
                reachable.add(nxt)
                stack.append(nxt)
        unreachable = [sid for sid in stage_ids if sid not in reachable]
        if unreachable:
            raise ValueError(
                f"Workflow {spec.skill}:{spec.id} 存在不可达 Stage：{unreachable}")
        missing_outputs = [key for key in spec.outputs if key not in produced]
        if missing_outputs:
            raise ValueError(
                f"Workflow {spec.skill}:{spec.id} 声明了未产出的 outputs："
                f"{missing_outputs}")

    def get(self, skill: str, workflow: str) -> WorkflowSpec:
        key = f"{skill}:{workflow}"
        spec = self._workflows.get(key)
        if spec is None:
            raise KeyError(f"未知 Workflow：{key}")
        return spec

    def all(self) -> list[WorkflowSpec]:
        return sorted(
            self._workflows.values(),
            key=lambda workflow: (workflow.skill, workflow.id),
        )

    def find_for_route(self, workflow: str, intent: str) -> WorkflowSpec | None:
        # route.workflow stores either "skill:workflow" or plain workflow id.
        if ":" in workflow:
            skill, wid = workflow.split(":", 1)
        else:
            matches = [w for w in self._workflows.values() if w.id == workflow]
            if len(matches) > 1:
                raise ValueError(f"Workflow {workflow} 不唯一，请使用 skill:workflow")
            return matches[0] if matches else None
        return self._workflows.get(f"{skill}:{wid}")
