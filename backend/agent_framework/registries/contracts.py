"""Stable contracts shared by the three registries."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


def _strs(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = (value,)
    return tuple(str(x).strip() for x in value if str(x).strip())


@dataclass(frozen=True)
class SkillRouteStep:
    """One allowlisted Skill workflow in a deterministic ordered route."""

    skill: str
    workflow: str
    workflow_version: int = 0

    @property
    def workflow_key(self) -> str:
        return f"{self.skill}:{self.workflow}"

    def to_json(self) -> dict[str, Any]:
        return {
            "skill": self.skill,
            "workflow": self.workflow,
            "workflow_version": int(self.workflow_version),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "SkillRouteStep":
        return cls(
            skill=str(raw.get("skill") or "").strip(),
            workflow=str(raw.get("workflow") or "").strip(),
            workflow_version=int(raw.get("workflow_version") or 0),
        )


@dataclass(frozen=True)
class SkillSelection:
    """Validated LLM selection result before runtime activation."""

    steps: tuple[SkillRouteStep, ...]
    confidence: float
    reason: str

    @property
    def skills(self) -> tuple[str, ...]:
        return tuple(step.skill for step in self.steps)


@dataclass(frozen=True)
class ToolBinding:
    """Minimal physical binding used by the phase-A gateway."""

    kind: str
    tool: str
    server: str = ""
    priority: int = 100


@dataclass(frozen=True)
class PreconditionSpec:
    """Named precondition plus its stable failure code."""

    name: str
    code: str


@dataclass(frozen=True)
class ArtifactContract:
    """Required output fields for a gateway-registered artifact."""

    capability_id: str
    required_fields: tuple[str, ...]
    kind: str = "structured"


@dataclass(frozen=True)
class CapabilitySpec:
    """A logical capability, independent from its native or MCP implementation."""

    id: str
    tool: str
    description: str = ""
    use_when: tuple[str, ...] = ()
    avoid_when: tuple[str, ...] = ()
    read_only: bool | None = None
    preconditions: tuple[str, ...] = ()
    available_when: tuple[str, ...] = ()
    deferred: bool = False
    aliases: Mapping[str, str] = field(default_factory=dict)
    approval: str = "none"
    bindings: tuple[ToolBinding, ...] = ()
    outputs: tuple[str, ...] = ()
    surface: str = "stage"
    policy: Mapping[str, Any] = field(default_factory=dict)
    optional: bool = False

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "CapabilitySpec":
        return cls(
            id=str(raw.get("id") or "").strip(),
            tool=str(raw.get("tool") or "").strip(),
            description=str(raw.get("description") or "").strip(),
            use_when=_strs(raw.get("use_when")),
            avoid_when=_strs(raw.get("avoid_when")),
            read_only=(bool(raw["read_only"])
                       if "read_only" in raw else None),
            preconditions=_strs(raw.get("preconditions")),
            available_when=_strs(raw.get("available_when")),
            deferred=bool(raw.get("deferred")),
            aliases={
                str(key): str(value)
                for key, value in (raw.get("aliases") or {}).items()
                if str(key).strip() and str(value).strip()
            },
            approval=str(raw.get("approval") or "none").strip().lower(),
            bindings=tuple(
                ToolBinding(
                    kind=str(row.get("kind") or "native").strip().lower(),
                    tool=str(row.get("tool") or "").strip(),
                    server=str(row.get("server") or "").strip(),
                    priority=int(row.get("priority", 100)),
                )
                for row in (raw.get("bindings") or ())
                if isinstance(row, Mapping) and str(row.get("tool") or "").strip()
            ),
            outputs=_strs(raw.get("outputs")),
            surface=str(raw.get("surface") or "stage").strip().lower(),
            policy=(
                dict(raw.get("policy") or {})
                if isinstance(raw.get("policy"), Mapping) else {}
            ),
            optional=bool(raw.get("optional")),
        )


@dataclass(frozen=True)
class StageSpec:
    """One executable phase inside a skill workflow."""

    id: str
    section: str
    capabilities: tuple[str, ...]
    requires: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()
    completion_tool: str = ""
    next_stage: str = ""
    gate: Mapping[str, str] = field(default_factory=dict)
    artifact_map: Mapping[str, str] = field(default_factory=dict)
    completion_when: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "StageSpec":
        completion = raw.get("completion") or {}
        completion_tool = ""
        if isinstance(completion, Mapping):
            completion_tool = str(completion.get("capability") or "").strip()
        return cls(
            id=str(raw.get("id") or "").strip(),
            section=str(raw.get("section") or "").strip(),
            capabilities=_strs(raw.get("capabilities")),
            requires=_strs(raw.get("requires")),
            produces=_strs(raw.get("produces")),
            completion_tool=completion_tool or str(raw.get("completion_tool") or "").strip(),
            next_stage=str(raw.get("next") or "").strip(),
            gate={
                str(key): str(value)
                for key, value in (raw.get("gate") or {}).items()
                if str(key).strip() and str(value).strip()
            },
            artifact_map={
                str(key): str(value)
                for key, value in (raw.get("artifact_map") or {}).items()
                if str(key).strip() and str(value).strip()
            },
            completion_when=(
                dict(raw.get("completion_when") or {})
                if isinstance(raw.get("completion_when"), Mapping) else {}
            ),
        )


@dataclass(frozen=True)
class WorkflowSpec:
    """A skill-owned workflow compiled from workflow.json."""

    id: str
    skill: str
    version: int
    stages: tuple[StageSpec, ...]
    description: str = ""
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()

    @property
    def stage_map(self) -> dict[str, StageSpec]:
        return {stage.id: stage for stage in self.stages}

    @classmethod
    def from_dict(cls, workflow_id: str, skill: str, raw: Mapping[str, Any],
                  version: int = 1) -> "WorkflowSpec":
        stages = tuple(
            StageSpec.from_dict(row)
            for row in (raw.get("stages") or [])
            if isinstance(row, Mapping)
        )
        return cls(
            id=workflow_id,
            skill=skill,
            version=int(raw.get("version") or version),
            stages=stages,
            description=str(raw.get("description") or "").strip(),
            inputs=_strs(raw.get("inputs")),
            outputs=_strs(raw.get("outputs")),
        )


@dataclass(frozen=True)
class RouteSpec:
    """Intent-level routing. It selects a workflow, never a raw tool."""

    id: str
    intent: str
    workflow: str = ""
    read_only: bool = False
    version: int = 1
    fallback: str = ""
    policy: Mapping[str, Any] = field(default_factory=dict)

    @property
    def workflow_key(self) -> str:
        return f"{self.workflow}:{self.intent}" if self.workflow else ""

    @classmethod
    def from_dict(cls, route_id: str, raw: Mapping[str, Any]) -> "RouteSpec":
        return cls(
            id=route_id,
            intent=str(raw.get("intent") or route_id).strip(),
            workflow=str(raw.get("workflow") or "").strip(),
            read_only=bool(raw.get("read_only")),
            version=int(raw.get("version") or 1),
            fallback=str(raw.get("fallback") or "").strip(),
            policy=dict(raw.get("policy") or {}),
        )
