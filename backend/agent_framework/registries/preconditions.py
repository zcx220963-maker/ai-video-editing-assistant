"""Executable precondition checks for declared capabilities."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

from ..tool import ToolError


SUPPORTED_PRECONDITIONS = frozenset({
    "film.exists",
    "film.has_object_key",
    "film.subtitles_verified",
    "material.is_audio",
    "object_storage.available",
})


@dataclass(frozen=True)
class PreconditionFailure:
    code: str
    message: str
    recoverable: bool = True


class PreconditionChecker:
    def __init__(self, storage: Any = None) -> None:
        self.storage = storage

    @staticmethod
    def _film(film_id: str, user_id: str = "") -> dict[str, Any] | None:
        if not film_id:
            return None
        try:
            from open_storyline.simple import project
            return project.load(film_id, user_id=user_id)
        except Exception:  # noqa: BLE001
            return None

    async def check(self, spec: Any, arguments: Mapping[str, Any],
                    *, user_id: str = "") -> list[PreconditionFailure]:
        requirements = list(getattr(spec, "preconditions", ()) or ())
        return await self.check_specs(requirements, arguments, user_id=user_id)

    async def check_specs(self, specs: Any,
                          arguments: Mapping[str, Any], *,
                          user_id: str = "") -> list[PreconditionFailure]:
        failures: list[PreconditionFailure] = []
        film = None
        for item in specs or ():
            requirement = str(getattr(item, "name", item) or "")
            declared_code = str(getattr(item, "code", "") or "").strip()
            if requirement == "film.exists":
                film = film or self._film(
                    str(arguments.get("film_id") or ""), user_id)
                if film is None:
                    failures.append(PreconditionFailure(
                        declared_code or requirement,
                        f"找不到影片工程：{arguments.get('film_id') or '(空)'}"))
            elif requirement == "film.has_object_key":
                film = film or self._film(
                    str(arguments.get("film_id") or ""), user_id)
                if film is not None and not str(film.get("object_key") or ""):
                    failures.append(PreconditionFailure(
                        declared_code or requirement,
                        "影片工程还没有可替换音轨的成片对象"))
            elif requirement == "film.subtitles_verified":
                film = film or self._film(
                    str(arguments.get("film_id") or ""), user_id)
                if film is not None and not film.get("subtitles"):
                    failures.append(PreconditionFailure(
                        declared_code or requirement,
                        "影片工程没有可用于配音的字幕"))
            elif requirement == "material.is_audio":
                name = str(arguments.get("bgm") or "")
                if not name:
                    failures.append(PreconditionFailure(
                        declared_code or requirement,
                        "没有指定 BGM：请先让用户选择已有配乐或上传音频。"))
                    continue
                materials = getattr(self.storage, "materials", None)
                found = False
                available: list[str] = []
                if self.storage is not None and materials is not None:
                    async def _maybe_await(value: Any) -> Any:
                        if hasattr(value, "__await__"):
                            return await value
                        return value

                    if name.startswith("mat-"):
                        get = getattr(materials, "get", None)
                        row = await _maybe_await(get(name)) if callable(get) else None
                        kind = str((row or {}).get("kind") or "")
                        found = bool(
                            row
                            and (
                                kind == "audio"
                                or (kind == "video"
                                    and bool(row.get("has_audio")))
                            )
                            and (not user_id
                                 or str(row.get("owner_user_id") or "") in ("", user_id))
                        )
                    else:
                        search = getattr(materials, "search", None)
                        if callable(search):
                            try:
                                rows = await _maybe_await(search(
                                    user_id, name, conv_id=None,
                                    kinds=("audio",), limit=5))
                                found = bool(rows)
                            except Exception:  # noqa: BLE001
                                found = False

                    if not found and not name.startswith("mat-"):
                        try:
                            from open_storyline.simple import mix as local_mix
                            found = local_mix.pick_local(name) is not None
                        except Exception:  # noqa: BLE001
                            found = False

                    if not found:
                        lister = getattr(materials, "search", None)
                        if callable(lister):
                            try:
                                rows = await _maybe_await(lister(
                                    user_id, "", conv_id=None,
                                    kinds=("audio", "video"), limit=8))
                                available = [
                                    str(row.get("filename") or row.get("id") or "")
                                    for row in rows
                                    if isinstance(row, Mapping)
                                    and (
                                        str(row.get("kind") or "") == "audio"
                                        or bool(row.get("has_audio"))
                                    )
                                ]
                            except Exception:  # noqa: BLE001
                                available = []

                    if not found:
                        suffix = ""
                        if available:
                            suffix = "；当前可用配乐：" + "、".join(
                                item for item in available if item)
                        failures.append(PreconditionFailure(
                            declared_code or requirement,
                            f"找不到当前用户可用的音频或含音轨视频：{name}{suffix}。"
                            "请先让用户选择已有配乐、上传音频或含音轨视频。"))
                elif self.storage is not None and name.startswith("mat-"):
                    try:
                        get = getattr(materials, "get", None)
                        row = get(name) if callable(get) else None
                        if hasattr(row, "__await__"):
                            row = await row
                    except Exception:  # noqa: BLE001
                        row = None
                    kind = str((row or {}).get("kind") or "")
                    usable = (
                        kind == "audio"
                        or (kind == "video" and bool(row.get("has_audio")))
                    )
                    if (row is None or not usable
                            or (user_id and str(row.get("owner_user_id") or "")
                                not in ("", user_id))):
                        failures.append(PreconditionFailure(
                            declared_code or requirement,
                            f"找不到当前用户可用的音频或含音轨视频素材：{name}"))
            elif requirement == "object_storage.available":
                if self.storage is None:
                    failures.append(PreconditionFailure(
                        declared_code or requirement,
                        "对象存储未接入"))
            else:
                failures.append(PreconditionFailure(
                    declared_code or requirement or "PRECONDITION_NOT_IMPLEMENTED",
                    f"能力声明了未注册的前置条件：{requirement}",
                    recoverable=False))
        return failures


class CapabilityToolAdapter:
    """Preserve the underlying Tool schema while enforcing capability preconditions."""

    def __init__(self, tool: Any, spec: Any, checker: PreconditionChecker,
                 *, user_id: str = "") -> None:
        self._tool = tool
        self._spec = spec
        self._checker = checker
        self._user_id = user_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tool, name)

    @property
    def name(self) -> str:
        return self._tool.name

    @property
    def description(self) -> str:
        return self._tool.description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._tool.parameters

    @property
    def read_only(self) -> bool:
        return self._tool.read_only

    @property
    def requires_approval(self) -> bool:
        return self._tool.requires_approval

    @property
    def last_question(self) -> Any:
        return getattr(self._tool, "last_question", None)

    @last_question.setter
    def last_question(self, value: Any) -> None:
        setattr(self._tool, "last_question", value)

    def to_schema(self) -> dict[str, Any]:
        return self._tool.to_schema()

    async def execute(self, **params: Any) -> Any:
        failures = await self._checker.check(
            self._spec, params, user_id=self._user_id)
        if failures:
            details = "; ".join(
                f"{item.code}: {item.message}" for item in failures)
            raise ToolError(
                self.name, f"前置条件未满足：{details}",
                counts_as_failure=False)
        result = self._tool.execute(**params)
        if hasattr(result, "__await__"):
            result = await result
        return self._apply_aliases(result)

    def _apply_aliases(self, result: Any) -> Any:
        """Add canonical output keys without changing the underlying transport.

        Storyline MCP render nodes return ``object_key/mp4_url`` while native
        tools return ``video/media_url``. Capability Workflows must see one
        stable contract, and MediaCardHook also requires ``media_url``.
        """
        if not self._spec.aliases:
            return result
        text_result = isinstance(result, str)
        data: dict[str, Any]
        if text_result:
            try:
                parsed = json.loads(result)
            except (TypeError, ValueError):
                return result
            if not isinstance(parsed, dict):
                return result
            data = dict(parsed)
        elif isinstance(result, Mapping):
            data = dict(result)
        else:
            return result
        for target, source in self._spec.aliases.items():
            if not data.get(target) and data.get(source):
                data[target] = data[source]
        return json.dumps(data, ensure_ascii=False) if text_result else data
