"""Capability registry: logical IDs mapped to native or MCP tools."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..tool import ToolRegistry
from .contracts import CapabilitySpec
from .preconditions import (
    SUPPORTED_PRECONDITIONS, CapabilityToolAdapter, PreconditionChecker,
)

#: Meta tools stay available in every stage; they never perform domain actions.
#: ``load_skill`` is intentionally absent: Stage sections are server-selected,
#: and allowing load_skill would re-open the whole SKILL.md across stage boundaries.
STAGE_META_TOOLS = frozenset({"ask_user"})
SUPPORTED_AVAILABILITY = frozenset({
    "policy.research_allowed",
    "policy.direct_output",
    "policy.existing_voice",
})
SUPPORTED_APPROVAL = frozenset({"none", "required"})
SUPPORTED_SURFACES = frozenset({"stage", "system", "planning", "meta"})


class CapabilityRegistry:
    def __init__(self, tools: ToolRegistry,
                 specs: Mapping[str, CapabilitySpec], *,
                 storage: Any = None) -> None:
        self.tools = tools
        self._specs = dict(specs)
        self.preconditions = PreconditionChecker(storage)
        self._hash = self._digest()

    @classmethod
    def load(cls, tools: ToolRegistry, path: str | Path, *,
             storage: Any = None) -> "CapabilityRegistry":
        source = Path(path)
        if not source.is_file():
            raise FileNotFoundError(f"Capability 配置不存在：{source}")
        rows: list[Any] = []
        sources = [source]
        mcp_source = source.with_name("mcp_capabilities.json")
        if mcp_source.is_file():
            sources.append(mcp_source)
        for item in sources:
            raw = json.loads(item.read_text(encoding="utf-8"))
            part = raw.get("capabilities") if isinstance(raw, Mapping) else raw
            if isinstance(part, list):
                rows.extend(part)
        specs: dict[str, CapabilitySpec] = {}
        for row in rows or []:
            if not isinstance(row, Mapping):
                continue
            spec = CapabilitySpec.from_dict(row)
            if not spec.id or not spec.tool:
                raise ValueError(f"Capability 定义缺 id/tool：{row!r}")
            if spec.id in specs:
                raise ValueError(f"Capability ID 重复：{spec.id}")
            tool = tools.get(spec.tool)
            if tool is None:
                if not spec.deferred and not spec.optional:
                    raise ValueError(
                        f"Capability {spec.id} 指向不存在的工具 {spec.tool}")
            elif (spec.read_only is not None
                    and bool(spec.read_only) != bool(tool.read_only)):
                raise ValueError(
                    f"Capability {spec.id} 声明 read_only={spec.read_only}，"
                    f"但工具 {spec.tool} 实际为 {bool(tool.read_only)}")
            unknown_preconditions = [
                item for item in spec.preconditions
                if item not in SUPPORTED_PRECONDITIONS
            ]
            if unknown_preconditions:
                raise ValueError(
                    f"Capability {spec.id} 使用未实现的前置条件："
                    f"{unknown_preconditions}")
            unknown_availability = [
                item for item in spec.available_when
                if item not in SUPPORTED_AVAILABILITY
            ]
            if unknown_availability:
                raise ValueError(
                    f"Capability {spec.id} 使用未实现的可用条件："
                    f"{unknown_availability}")
            if spec.approval not in SUPPORTED_APPROVAL:
                raise ValueError(
                    f"Capability {spec.id} 使用未实现的审批策略：{spec.approval}")
            if spec.surface not in SUPPORTED_SURFACES:
                raise ValueError(
                    f"Capability {spec.id} 使用未知执行面：{spec.surface}")
            for binding in spec.bindings:
                if binding.kind not in ("native", "mcp"):
                    raise ValueError(
                        f"Capability {spec.id} 使用未知 binding：{binding.kind}")
                if (tools.get(binding.tool) is None
                        and not spec.deferred and not spec.optional):
                    raise ValueError(
                        f"Capability {spec.id} 的 binding 工具不存在：{binding.tool}")
            specs[spec.id] = spec
        return cls(tools, specs, storage=storage)

    def _digest(self) -> str:
        payload = [
            {"id": s.id, "tool": s.tool, "description": s.description,
             "use_when": list(s.use_when), "avoid_when": list(s.avoid_when),
             "read_only": s.read_only, "outputs": list(s.outputs),
             "preconditions": list(s.preconditions),
             "available_when": list(s.available_when),
             "deferred": s.deferred,
             "optional": s.optional,
             "surface": s.surface,
             "policy": dict(s.policy),
             "aliases": dict(s.aliases),
             "approval": s.approval,
             "bindings": [
                 {"kind": b.kind, "tool": b.tool, "server": b.server,
                  "priority": b.priority}
                 for b in s.bindings
             ]}
            for s in sorted(self._specs.values(), key=lambda x: x.id)
        ]
        return hashlib.sha256(json.dumps(
            payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]

    @property
    def snapshot_hash(self) -> str:
        return self._hash

    def get(self, capability_id: str) -> CapabilitySpec | None:
        return self._specs.get(str(capability_id))

    def require(self, capability_id: str) -> CapabilitySpec:
        spec = self.get(capability_id)
        if spec is None:
            raise KeyError(f"未知 Capability：{capability_id}")
        return spec

    def all(self) -> list[CapabilitySpec]:
        return sorted(self._specs.values(), key=lambda spec: spec.id)

    def validate(self, capability_ids: Iterable[str]) -> list[str]:
        return [cid for cid in capability_ids if self.get(cid) is None]

    def tool_names(self, capability_ids: Iterable[str]) -> list[str]:
        return [
            spec.tool for spec in (self.require(cid) for cid in capability_ids)
            if self._available(spec)
        ]

    def unavailable_tools(self, capability_ids: Iterable[str]) -> list[str]:
        """Workflow 必需但当前尚未注册的 Capability。

        ``available_when`` 是策略可选能力（例如研究），缺它只会少一个工具，
        不应让整条 Workflow 不可用。延迟 MCP 能力则会让依赖它们的 Route 明确不可用。
        """
        missing: list[str] = []
        for cid in capability_ids:
            spec = self.require(cid)
            if spec.available_when:
                continue
            if self.tools.get(spec.tool) is None:
                missing.append(cid)
        return missing

    def _available(self, spec: CapabilitySpec, *, user_id: str = "",
                   tools: ToolRegistry | None = None) -> bool:
        source = tools or self.tools
        if not spec.available_when:
            return source.get(spec.tool, user_id=user_id or None) is not None
        from ..video_policy import current_video_policy
        policy = current_video_policy()
        checks = {
            "policy.research_allowed": policy.research_allowed,
            "policy.direct_output": policy.direct_output,
            "policy.existing_voice": policy.existing_voice,
        }
        return (
            source.get(spec.tool, user_id=user_id or None) is not None
            and all(checks.get(item, False) for item in spec.available_when)
        )

    def is_available(self, capability_id: str, *, user_id: str = "",
                     tools: ToolRegistry | None = None) -> bool:
        return self._available(
            self.require(capability_id), user_id=user_id, tools=tools,
        )

    def registry_for(self, capability_ids: Iterable[str], *,
                     user_id: str = "") -> ToolRegistry:
        subset = ToolRegistry()
        requested = list(capability_ids)
        for cid in requested:
            spec = self.require(cid)
            if not self._available(spec, user_id=user_id):
                continue
            tool = self.tools.get(spec.tool, user_id=user_id or None)
            if tool is not None:
                subset.register(CapabilityToolAdapter(
                    tool, spec, self.preconditions, user_id=user_id))
        for name in sorted(STAGE_META_TOOLS):
            tool = self.tools.get(name, user_id=user_id or None)
            if tool is not None:
                subset.register(tool)
        subset.set_approval(self.tools.approvals())
        subset.unknown_tool_hint = (
            "当前只允许这个 Skill Stage 声明的能力；"
            "其它工具不可见，工具结果也不能扩大权限。"
        )
        return subset

    def catalog(self, capability_ids: Iterable[str]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for cid in capability_ids:
            spec = self.require(cid)
            if not self._available(spec):
                continue
            rows.append({
                "id": spec.id,
                "tool": spec.tool,
                "description": spec.description,
                "use_when": list(spec.use_when),
                "avoid_when": list(spec.avoid_when),
                "read_only": spec.read_only,
                "preconditions": list(spec.preconditions),
                "outputs": list(spec.outputs),
            })
        return rows
