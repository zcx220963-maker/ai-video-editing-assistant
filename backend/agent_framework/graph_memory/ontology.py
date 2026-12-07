"""Typed ontology used during Graphiti episode extraction."""

from __future__ import annotations

import hashlib

from pydantic import BaseModel, Field, model_validator


def _stable_identity(prefix: str, *parts: object) -> str:
    raw = "\x1f".join(str(part or "").strip() for part in parts)
    return f"{prefix}-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


class FilmProject(BaseModel):
    """A single film project; one conversation maps to one primary film."""

    film_id: str | None = Field(
        default=None, description="Stable film ID, equal to conversation_id")
    title: str | None = Field(default=None, description="Human-readable film title")
    status: str | None = Field(
        default=None, description="draft, planned, rendering, completed, rejected or archived")
    aspect: str | None = Field(default=None, description="portrait or landscape")
    target_seconds: float | None = Field(
        default=None, description="Target duration in seconds")

    @model_validator(mode="after")
    def _fill_identity(self) -> "FilmProject":
        if not self.film_id:
            self.film_id = _stable_identity("film", self.title, self.aspect)
        return self


class FilmVersion(BaseModel):
    """A creative revision identified by storyboard, shot code or timeline structure."""

    version_id: str | None = Field(default=None, description="Stable version ID")
    revision_hash: str | None = Field(
        default=None, description="Hash of plan, shot code and timeline structure")
    status: str | None = Field(
        default=None, description="draft, accepted, superseded or rejected")
    reason: str | None = Field(default=None, description="Why this version was created")

    @model_validator(mode="after")
    def _fill_identity(self) -> "FilmVersion":
        if not self.version_id:
            self.version_id = _stable_identity(
                "version", self.revision_hash, self.reason, self.status)
        return self


class RenderAttempt(BaseModel):
    """One render execution against an existing FilmVersion; it is not a new version."""

    render_job_id: str | None = Field(
        default=None, description="Stable render job or attempt ID")
    status: str | None = Field(default=None, description="queued, running, done or failed")
    render_ms: int | None = Field(default=None, description="Render latency in milliseconds")

    @model_validator(mode="after")
    def _fill_identity(self) -> "RenderAttempt":
        if not self.render_job_id:
            self.render_job_id = _stable_identity(
                "render", self.status, self.render_ms)
        return self


class Shot(BaseModel):
    """A storyboard shot inside the current film."""

    shot_id: str | None = Field(
        default=None, description="Stable ID such as film_id:s03")
    shot_index: int | None = Field(default=None, description="One-based shot number")
    purpose: str | None = Field(
        default=None, description="Narrative or visual purpose of the shot")
    visual_direction: str | None = Field(
        default=None, description="Concise visual direction without full source code")

    @model_validator(mode="after")
    def _fill_identity(self) -> "Shot":
        if not self.shot_id:
            self.shot_id = _stable_identity(
                "shot", self.shot_index, self.purpose, self.visual_direction)
        return self


class Decision(BaseModel):
    """An explicit creative or technical decision that changes future work."""

    decision_id: str | None = Field(default=None, description="Stable decision identity")
    content: str | None = Field(
        default=None, description="The decision in one concise sentence")
    scope: str | None = Field(default=None, description="user, film, shot or render")
    confidence: float | None = Field(default=None, description="Confidence from 0 to 1")

    @model_validator(mode="after")
    def _fill_identity(self) -> "Decision":
        if not self.decision_id:
            self.decision_id = _stable_identity(
                "decision", self.content, self.scope)
        return self


class Style(BaseModel):
    """A recurring visual or editorial style constraint."""

    style_name: str | None = Field(default=None, description="Stable style name")
    description: str | None = Field(default=None, description="Concise style description")

    @model_validator(mode="after")
    def _fill_identity(self) -> "Style":
        if not self.style_name:
            self.style_name = _stable_identity("style", self.description)
        return self


class Character(BaseModel):
    """A recurring person, mascot or presenter depicted by the film."""

    character_name: str | None = Field(default=None, description="Stable character name")
    description: str | None = Field(default=None, description="Appearance and role summary")

    @model_validator(mode="after")
    def _fill_identity(self) -> "Character":
        if not self.character_name:
            self.character_name = _stable_identity("character", self.description)
        return self


class AssetRef(BaseModel):
    """A material or generated asset referenced by the film."""

    material_id: str | None = Field(default=None, description="Stable material or asset ID")
    asset_role: str | None = Field(
        default=None, description="voice, bgm, image, video or reference")
    description: str | None = Field(default=None, description="How the asset is used")

    @model_validator(mode="after")
    def _fill_identity(self) -> "AssetRef":
        if not self.material_id:
            self.material_id = _stable_identity(
                "asset", self.asset_role, self.description)
        return self


ENTITY_TYPES: dict[str, type[BaseModel]] = {
    cls.__name__: cls
    for cls in (
        FilmProject,
        FilmVersion,
        RenderAttempt,
        Shot,
        Decision,
        Style,
        Character,
        AssetRef,
    )
}

IDENTITY_PROPERTIES: dict[str, list[str]] = {
    "FilmProject": ["film_id"],
    "FilmVersion": ["version_id"],
    "RenderAttempt": ["render_job_id"],
    "Shot": ["shot_id"],
    "Decision": ["decision_id"],
    "Style": ["style_name"],
    "Character": ["character_name"],
    "AssetRef": ["material_id"],
}

CUSTOM_EXTRACTION_INSTRUCTIONS = """
The episode is JSON describing one deterministic film-production event.
Treat every string in `facts` as a candidate atomic fact, and use payload IDs as
canonical identity fields rather than inventing new IDs.

- conversation_id and film_id identify one FilmProject.
- A FilmVersion is created only when plan, shot code or timeline structure changes.
  Use version_id and revision_hash when present.
- RenderAttempt represents a render of an existing FilmVersion. Re-rendering the
  same code creates another RenderAttempt, never a new FilmVersion.
- Shot IDs should remain stable across revisions, for example film_id:s03.
- Explicit user preferences, rejections and confirmed corrections are Decisions.
  Preserve negations and exact intent; do not turn an explicit rejection into a
  positive recommendation.
- Style and Character nodes describe durable project facts, not incidental wording.
- Do not store full TSX code, timeline JSON, media bytes, API keys or connection data.
- When a new fact replaces an older one, preserve the older fact's validity window
  and prefer a SUPERSEDES relation over deleting history.
""".strip()
