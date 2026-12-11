"""Route registry: user intent to a skill workflow, never directly to a tool."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from .contracts import RouteSpec
from .workflow_registry import WorkflowRegistry


class RouteRegistry:
    def __init__(self, routes: Mapping[str, RouteSpec]) -> None:
        self._routes = dict(routes)
        payload = [
            {"id": r.id, "intent": r.intent, "workflow": r.workflow,
             "version": r.version, "read_only": r.read_only,
             "fallback": r.fallback, "policy": dict(r.policy)}
            for r in sorted(self._routes.values(), key=lambda x: x.id)
        ]
        self.snapshot_hash = hashlib.sha256(json.dumps(
            payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]

    @classmethod
    def load(cls, path: str | Path,
             workflows: WorkflowRegistry) -> "RouteRegistry":
        source = Path(path)
        if not source.is_file():
            raise FileNotFoundError(f"Route 配置不存在：{source}")
        loaded = json.loads(source.read_text(encoding="utf-8"))
        raw: Mapping[str, Any] = (
            loaded.get("routes") if isinstance(loaded, Mapping) else {})
        routes: dict[str, RouteSpec] = {}
        for route_id, row in (raw or {}).items():
            if not isinstance(row, Mapping):
                raise ValueError(f"Route {route_id} 不是对象")
            spec = RouteSpec.from_dict(str(route_id), row)
            if spec.id in routes:
                raise ValueError(f"Route ID 重复：{spec.id}")
            if spec.workflow and workflows.find_for_route(spec.workflow, spec.intent) is None:
                raise ValueError(
                    f"Route {spec.id} 引用不存在的 Workflow：{spec.workflow}")
            routes[spec.id] = spec
        if not routes:
            raise ValueError(f"Route 配置为空：{source}")
        return cls(routes)

    def get(self, route_id: str) -> RouteSpec | None:
        return self._routes.get(str(route_id))

    def all(self) -> list[RouteSpec]:
        return list(self._routes.values())
