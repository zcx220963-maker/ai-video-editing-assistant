"""Typed Memory v2 events and deterministic Graphiti scoping."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

EVENT_TYPES = frozenset({
    "film_created",
    "requirement_confirmed",
    "plan_submitted",
    "plan_confirmed",
    "plan_revised",
    "shot_revision_created",
    "shot_rewritten",
    "timeline_revised",
    "style_changed",
    "asset_selected",
    "render_attempt_started",
    "render_attempt_succeeded",
    "render_attempt_failed",
    "film_rejected",
    "film_accepted",
    "film_completed",
    "tool_lesson_recorded",
})

VERSION_EVENT_TYPES = frozenset({
    "plan_submitted",
    "plan_revised",
    "plan_confirmed",
    "shot_revision_created",
    "shot_rewritten",
    "timeline_revised",
    "style_changed",
})

RENDER_EVENT_TYPES = frozenset({
    "render_attempt_started",
    "render_attempt_succeeded",
    "render_attempt_failed",
})


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def _scope_id(prefix: str, *parts: str) -> str:
    """Graphiti only accepts ASCII alnum, '-' and '_' in group_id."""
    raw = "\x1f".join(str(p or "") for p in parts).encode("utf-8")
    return f"{prefix}_{hashlib.sha256(raw).hexdigest()[:24]}"


def user_group_id(user_id: str) -> str:
    return _scope_id("user", user_id)


def film_group_id(user_id: str, conversation_id: str) -> str:
    return _scope_id("film", user_id, conversation_id)


def agent_group_id(user_id: str, agent_role: str) -> str:
    return _scope_id("agent", user_id, agent_role)


def creative_revision_hash(*, plan: Any = None, shot_code: Any = None,
                           timeline: Any = None) -> str:
    """Stable hash for creative structure; render settings are intentionally absent."""
    payload = {
        "plan": plan,
        "shot_code": shot_code,
        "timeline": timeline,
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def is_version_change(event_type: str) -> bool:
    return event_type in VERSION_EVENT_TYPES


def is_render_attempt(event_type: str) -> bool:
    return event_type in RENDER_EVENT_TYPES


def _reference_time(value: datetime | str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class MemoryEvent:
    id: str
    user_id: str
    conversation_id: str
    film_id: str
    event_type: str
    graph_group_id: str
    dedupe_key: str
    artifact_id: str = ""
    version_id: str = ""
    render_job_id: str = ""
    run_id: str = ""
    agent_role: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    reference_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @classmethod
    def create(
        cls,
        *,
        user_id: str,
        conversation_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        evidence: Mapping[str, Any] | None = None,
        film_id: str = "",
        artifact_id: str = "",
        version_id: str = "",
        render_job_id: str = "",
        run_id: str = "",
        agent_role: str = "",
        reference_time: datetime | str | None = None,
        dedupe_key: str = "",
    ) -> "MemoryEvent":
        uid = str(user_id or "").strip()
        cid = str(conversation_id or "").strip()
        if not uid or not cid:
            raise ValueError("MemoryEvent 需要非空 user_id 和 conversation_id")
        if event_type not in EVENT_TYPES:
            raise ValueError(f"未知 MemoryEvent.event_type={event_type!r}")
        body = dict(payload or {})
        proof = dict(evidence or {})
        fid = str(film_id or cid).strip()
        key = str(dedupe_key or "").strip()
        if not key:
            key = hashlib.sha256(_canonical({
                "event_type": event_type,
                "user_id": uid,
                "conversation_id": cid,
                "film_id": fid,
                "artifact_id": str(artifact_id or ""),
                "version_id": str(version_id or ""),
                "render_job_id": str(render_job_id or ""),
                "run_id": str(run_id or ""),
                "payload": body,
            }).encode("utf-8")).hexdigest()
        return cls(
            id=f"mev-{uuid.uuid4().hex[:20]}",
            user_id=uid,
            conversation_id=cid,
            film_id=fid,
            event_type=event_type,
            graph_group_id=film_group_id(uid, cid),
            dedupe_key=key,
            artifact_id=str(artifact_id or ""),
            version_id=str(version_id or ""),
            render_job_id=str(render_job_id or ""),
            run_id=str(run_id or ""),
            agent_role=str(agent_role or ""),
            payload=body,
            evidence=proof,
            reference_time=_reference_time(reference_time),
        )

    def to_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "conversation_id": self.conversation_id,
            "film_id": self.film_id,
            "artifact_id": self.artifact_id or None,
            "version_id": self.version_id or None,
            "render_job_id": self.render_job_id or None,
            "run_id": self.run_id or None,
            "agent_role": self.agent_role or None,
            "event_type": self.event_type,
            "payload": dict(self.payload),
            "evidence": dict(self.evidence),
            "dedupe_key": self.dedupe_key,
            "graph_group_id": self.graph_group_id,
            "graph_status": "pending",
            "reference_time": self.reference_time,
        }

    def episode_body(self) -> str:
        return _canonical({
            "event_id": self.id,
            "event_type": self.event_type,
            "user_id": self.user_id,
            "conversation_id": self.conversation_id,
            "film_id": self.film_id,
            "artifact_id": self.artifact_id,
            "version_id": self.version_id,
            "render_job_id": self.render_job_id,
            "run_id": self.run_id,
            "agent_role": self.agent_role,
            "reference_time": self.reference_time.isoformat(),
            "facts": list(self.payload.get("facts") or []),
            "payload": dict(self.payload),
            "evidence": dict(self.evidence),
        })

    def episode_name(self) -> str:
        return f"{self.event_type}:{self.film_id}:{self.id}"[:240]
