"""Minimal ToolGateway for the approved audio_bgm_edit vertical slice."""

from __future__ import annotations

import hashlib
import json
import asyncio
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from ..identity import use_identity
from ..tool import Tool, ToolError, ToolRegistry, is_tool_error
from .capability_registry import CapabilityRegistry, STAGE_META_TOOLS
from .contracts import (
    ArtifactContract, CapabilitySpec, PreconditionSpec, ToolBinding,
)


GATEWAY_ROUTES = frozenset({"audio_bgm_edit"})
_APPROVED_CALLS: ContextVar[frozenset[str]] = ContextVar(
    "approved_gateway_calls", default=frozenset())
_ACTIVE_CALL_ID: ContextVar[str] = ContextVar(
    "active_gateway_call_id", default="")
_GLOBAL_STAGE_ID = "__global__"
_RUN_STATE: ContextVar[Any | None] = ContextVar(
    "gateway_run_state", default=None)
_RUN_FLUSH: ContextVar[Any | None] = ContextVar(
    "gateway_run_flush", default=None)

_ARTIFACT_CONTRACTS = {
    "film.list": ArtifactContract("film.list", ("films",)),
    "film.inspect": ArtifactContract(
        "film.inspect", ("film_id", "verified_result")),
    "film.replace_bgm": ArtifactContract(
        "film.replace_bgm", ("video_object_key", "bgm_metadata")),
    "video.storyboard": ArtifactContract(
        "video.storyboard", ("node", "artifact_id", "output")),
}

_PRECONDITION_CODES = {
    "film.exists": "FILM_NOT_FOUND",
    "film.has_object_key": "FILM_HAS_NO_VIDEO",
    "film.subtitles_verified": "FILM_HAS_NO_SUBTITLES",
    "material.is_audio": "BGM_MATERIAL_NOT_FOUND",
    "object_storage.available": "OBJECT_STORAGE_UNAVAILABLE",
}
_MISSING = object()


def artifact_contract_for_spec(
    spec: CapabilitySpec,
) -> ArtifactContract | None:
    contract = _ARTIFACT_CONTRACTS.get(spec.id)
    if contract is None and not spec.read_only:
        return ArtifactContract(spec.id, (), kind="result")
    return contract


class GatewayResult(str):
    """String tool result carrying stable Gateway completion metadata."""

    def __new__(
        cls, value: Any, *, receipt: "GatewayCompletionReceipt",
    ) -> "GatewayResult":
        text = (
            json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"), default=str)
            if isinstance(value, Mapping)
            else str(value)
        )
        obj = super().__new__(cls, text)
        obj.receipt = receipt
        return obj

    @property
    def capability_id(self) -> str:
        return self.receipt.capability_id

    @property
    def physical_tool(self) -> str:
        return self.receipt.physical_tool

    @property
    def binding_kind(self) -> str:
        return self.receipt.binding_kind


@dataclass(frozen=True)
class GatewayCompletionReceipt:
    capability_id: str
    stage_id: str
    call_id: str
    idempotency_key: str
    status: str
    artifact_id: str
    physical_tool: str
    binding_kind: str
    result_digest: str
    artifact_digest: str

    def to_json(self) -> dict[str, Any]:
        return {
            "capability_id": self.capability_id,
            "stage_id": self.stage_id,
            "call_id": self.call_id,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "artifact_id": self.artifact_id,
            "physical_tool": self.physical_tool,
            "binding_kind": self.binding_kind,
            "result_digest": self.result_digest,
            "artifact_digest": self.artifact_digest,
        }

    @classmethod
    def from_json(cls, raw: Any) -> "GatewayCompletionReceipt | None":
        if not isinstance(raw, Mapping):
            return None
        values = {key: str(raw.get(key) or "") for key in (
            "capability_id", "stage_id", "call_id", "idempotency_key",
            "status", "artifact_id", "physical_tool", "binding_kind",
            "result_digest", "artifact_digest",
        )}
        if any(not value for value in values.values()):
            return None
        if values["status"] != "completed":
            return None
        return cls(**values)


def _json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    try:
        parsed = json.loads(str(value or ""))
    except (TypeError, ValueError):
        return None
    return dict(parsed) if isinstance(parsed, Mapping) else None


def _business_failure_detail(value: Any) -> str:
    """Return an explicit tool-declared failure, never an inferred one."""
    data = _json_object(value)
    if data is None:
        return ""
    status = str(data.get("status") or "").strip().lower()
    if data.get("ok") is not False and status not in {
            "failed", "error", "rejected"}:
        return ""
    return str(
        data.get("error")
        or data.get("message")
        or data.get("detail")
        or status
        or "物理工具明确报告失败"
    ).strip()


def canonical_digest(value: Any) -> str:
    """Hash a JSON payload independently of textual key/space ordering."""
    parsed = _json_object(value) if isinstance(value, str) else None
    normalized = parsed if parsed is not None else value
    payload = json.dumps(
        normalized, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def artifact_record_digest(record: Mapping[str, Any]) -> str:
    return canonical_digest(dict(record))


def _canonical_key_value(value: Any) -> Any:
    """Normalize JSON-compatible key values without coercing strings."""
    if isinstance(value, Mapping):
        return {
            str(key): _canonical_key_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_key_value(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _call_key(
    name: str,
    params: Mapping[str, Any],
    stage_id: str = "",
    scope: str = "",
    capability_id: str = "",
) -> str:
    payload_value: dict[str, Any] = {
        "stage": stage_id,
        "tool": name,
        "params": dict(params),
    }
    if scope:
        payload_value["scope"] = scope
        if capability_id:
            payload_value["capability_id"] = capability_id
    normalized = _canonical_key_value(payload_value)
    payload = json.dumps(
        normalized,
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _artifact_id(capability_id: str, key: str) -> str:
    safe = capability_id.replace(".", "-").replace("_", "-")
    return f"gw-{safe}-{key[:12]}"


@contextmanager
def use_gateway_approvals(keys: Sequence[str]) -> Iterator[None]:
    token = _APPROVED_CALLS.set(frozenset(str(key) for key in keys))
    try:
        yield
    finally:
        _APPROVED_CALLS.reset(token)


def gateway_approval_key(
    tool_name: str,
    params: Mapping[str, Any],
    scope: str = "",
    capability_id: str = "",
) -> str:
    return _call_key(
        tool_name, params, scope=scope, capability_id=capability_id)


@contextmanager
def use_gateway_call_id(call_id: str) -> Iterator[None]:
    token = _ACTIVE_CALL_ID.set(str(call_id or ""))
    try:
        yield
    finally:
        _ACTIVE_CALL_ID.reset(token)


@contextmanager
def use_gateway_run_state(
    state: Any, flush: Any | None = None,
) -> Iterator[None]:
    """Bind durable global Gateway state for the current Agent run."""
    state_token = _RUN_STATE.set(state)
    flush_token = _RUN_FLUSH.set(flush)
    try:
        yield
    finally:
        _RUN_FLUSH.reset(flush_token)
        _RUN_STATE.reset(state_token)


class ToolGateway:
    """Single physical execution path for Gateway-managed tools."""

    def __init__(
        self,
        *,
        master: ToolRegistry,
        capabilities: CapabilityRegistry,
        stage_runtime: Any | None = None,
        global_capability_ids: Sequence[str] = (),
        user_id: str = "",
    ) -> None:
        self.master = master
        self.capabilities = capabilities
        self.stage_runtime = stage_runtime
        self.user_id = user_id
        self.global_capability_ids = tuple(
            dict.fromkeys(str(cid) for cid in global_capability_ids if cid)
        )
        self._global_specs: dict[str, CapabilitySpec] = {}
        for capability_id in self.global_capability_ids:
            spec = self.capabilities.require(capability_id)
            names = [spec.tool] + [item.tool for item in spec.bindings]
            for name in dict.fromkeys(item for item in names if item):
                previous = self._global_specs.get(name)
                if previous is not None and previous.id != spec.id:
                    raise RuntimeError(
                        f"Gateway 工具 {name} 被多个全局 Capability 占用："
                        f"{previous.id}, {spec.id}")
                self._global_specs[name] = spec

    def registry_for(self, capability_ids: Sequence[str]) -> ToolRegistry:
        subset = ToolRegistry()
        for cid in capability_ids:
            spec = self.capabilities.require(cid)
            if not self.capabilities.is_available(
                    spec.id, user_id=self.user_id, tools=self.master):
                continue
            resolved = self.resolve_binding(spec, self.user_id or None)
            if resolved is None:
                continue
            binding, tool = resolved
            subset.register(GatewayTool(self, spec, tool, binding))
        for name in sorted(STAGE_META_TOOLS):
            tool = self.master.get(name, user_id=self.user_id or None)
            if tool is not None:
                subset.register(tool)
        subset.set_approval(self.master.approvals())
        subset.unknown_tool_hint = (
            "当前 Stage 只允许已声明的 Gateway 能力；"
            "直接工具和外部内容不能扩大权限。"
        )
        return subset

    def _stage_spec(self, tool_name: str) -> CapabilitySpec | None:
        if self.stage_runtime is None:
            return None
        stage = self.stage_runtime.current
        if stage is None:
            return None
        for cid in stage.capabilities:
            spec = self.capabilities.require(cid)
            names = [spec.tool] + [item.tool for item in spec.bindings]
            if tool_name in names:
                return spec
        return None

    def _global_spec(self, tool_name: str) -> CapabilitySpec | None:
        return self._global_specs.get(tool_name)

    def _spec_for_tool(self, tool_name: str) -> CapabilitySpec | None:
        return self._stage_spec(tool_name) or self._global_spec(tool_name)

    def registry_for_global(
        self, capability_ids: Sequence[str] | None = None,
    ) -> ToolRegistry:
        """Expose only explicitly allowed global read-only capabilities."""
        subset = ToolRegistry()
        allowed = (
            self.global_capability_ids
            if capability_ids is None else tuple(capability_ids)
        )
        for capability_id in allowed:
            spec = self.capabilities.require(capability_id)
            if not self.capabilities.is_available(
                    spec.id, user_id=self.user_id, tools=self.master):
                continue
            resolved = self.resolve_binding(
                spec, self.user_id or None, preferred_tool=spec.tool)
            if resolved is None:
                continue
            binding, tool = resolved
            subset.register(GatewayTool(self, spec, tool, binding))
        subset.set_approval(self.master.approvals())
        subset.unknown_tool_hint = (
            "当前只允许已注册的全局只读能力；未列入 Capability policy 的"
            "工具不能直接执行。"
        )
        return subset

    def resolve_binding(
        self, spec: CapabilitySpec, user_id: str | None,
        *, preferred_tool: str = "",
    ) -> tuple[ToolBinding, Tool] | None:
        bindings = list(spec.bindings)
        if not bindings:
            inferred = "mcp" if spec.deferred else "native"
            server = ""
            if inferred == "mcp":
                candidate = self.master.get(spec.tool, user_id=user_id)
                client = getattr(candidate, "_client", None)
                server = str(getattr(client, "server", "") or "")
            bindings = [ToolBinding(inferred, spec.tool, server, 100)]
        for binding in sorted(bindings, key=lambda item: item.priority, reverse=True):
            if preferred_tool and binding.tool != preferred_tool:
                continue
            tool = self.master.get(binding.tool, user_id=user_id)
            if tool is not None:
                return binding, self._physical_tool(tool)
        return None

    @staticmethod
    def _physical_tool(tool: Tool) -> Tool:
        return getattr(tool, "_gateway_inner_tool", tool)

    def _gateway_state(self) -> Any | None:
        if self.stage_runtime is not None:
            return None
        state = _RUN_STATE.get()
        if state is not None:
            return state
        try:
            from ..hooks import _current_hook_ctx
            ctx = _current_hook_ctx.get()
        except Exception:  # noqa: BLE001
            ctx = None
        return getattr(ctx, "state", None) if ctx is not None else None

    def _gateway_stores(self) -> tuple[
        dict[str, Any], dict[str, Any], dict[str, Any], Any | None,
    ]:
        if self.stage_runtime is not None:
            return (
                self.stage_runtime.gateway_idempotency,
                self.stage_runtime.gateway_artifacts,
                self.stage_runtime.gateway_receipts,
                None,
            )
        state = self._gateway_state()
        if state is None:
            return {}, {}, {}, None
        return (
            state.gateway_idempotency,
            state.gateway_artifacts,
            state.gateway_receipts,
            state,
        )

    async def _flush_gateway_state(self) -> bool:
        if self.stage_runtime is not None:
            return await self.stage_runtime.flush_gateway_state()
        callback = _RUN_FLUSH.get()
        if callback is not None:
            result = callback()
            if hasattr(result, "__await__"):
                await result
            return True
        try:
            from ..hooks import _current_hook_ctx
            ctx = _current_hook_ctx.get()
        except Exception:  # noqa: BLE001
            ctx = None
        if ctx is None:
            return False
        cp = (ctx.extras or {}).get("checkpoint")
        cp_mgr = (ctx.extras or {}).get("checkpoint_manager")
        state = getattr(ctx, "state", None)
        if cp is None or cp_mgr is None or state is None:
            return False
        state.persist(cp)
        await cp_mgr.save_progress(
            cp,
            iteration=int(getattr(ctx, "iteration", 0) or 0),
            messages=list(getattr(ctx, "messages", []) or []),
        )
        return True

    def preconditions_for(self, spec: CapabilitySpec) -> tuple[PreconditionSpec, ...]:
        return tuple(
            PreconditionSpec(name, _PRECONDITION_CODES.get(name, "PRECONDITION_FAILED"))
            for name in spec.preconditions
        )

    def artifact_contract_for(self, spec: CapabilitySpec) -> ArtifactContract | None:
        return artifact_contract_for_spec(spec)

    def side_effect_for(self, spec: CapabilitySpec) -> str:
        return "none" if bool(spec.read_only) else "write"

    def approval_required_for(self, spec: CapabilitySpec, tool: Tool) -> bool:
        return (
            spec.approval == "required"
            or bool(getattr(tool, "requires_approval", False))
            or tool.name in self.master.approvals()
        )

    def approval_required(self, tool_name: str) -> bool:
        spec = self._spec_for_tool(tool_name)
        if spec is None:
            return False
        resolved = self.resolve_binding(
            spec, self.user_id or None, preferred_tool=tool_name)
        return bool(resolved and self.approval_required_for(spec, resolved[1]))

    async def execute(self, tool_name: str, params: Mapping[str, Any]) -> Any:
        spec = self._spec_for_tool(tool_name)
        if spec is None:
            detail = (
                "Error: 当前 Stage 不允许该能力；Gateway 拒绝跨 Stage 调用。"
                if self.stage_runtime is not None
                else "Error: 当前 Gateway policy 不允许该能力。"
            )
            return ToolError(
                tool_name,
                detail,
                counts_as_failure=False,
            )
        if not self.capabilities.is_available(
                spec.id, user_id=self.user_id, tools=self.master):
            return ToolError(
                tool_name,
                f"CAPABILITY_UNAVAILABLE: {spec.id} 当前执行策略未放行。",
                counts_as_failure=False,
            )
        prepared_tool, casted, error = self.master.prepare_call(tool_name, dict(params))
        if error:
            return ToolError(tool_name, error, counts_as_failure=False)
        assert prepared_tool is not None
        stage_id = (
            str(getattr(self.stage_runtime.current, "id", "") or "")
            if self.stage_runtime is not None else _GLOBAL_STAGE_ID
        )
        write = self.side_effect_for(spec) == "write"
        idem_store, artifact_store, receipt_store, run_state = (
            self._gateway_stores()
        )
        scope = (
            str(getattr(self.stage_runtime, "gateway_scope", "") or "")
            if self.stage_runtime is not None else ""
        )
        key = _call_key(
            tool_name, casted, stage_id, scope=scope,
            capability_id=spec.id)
        if self.stage_runtime is not None or write:
            cached = self._cached_outcome(
                tool_name, key, idem_store, artifact_store, receipt_store)
            if cached is not _MISSING:
                return cached
        resolved = self.resolve_binding(
            spec, self.user_id or None, preferred_tool=tool_name)
        if resolved is None:
            return ToolError(
                tool_name, f"Error: Capability {spec.id} 没有物理工具绑定。",
                counts_as_failure=False)
        binding, tool = resolved
        approval_key = _call_key(
            tool_name, casted, scope=scope, capability_id=spec.id)
        if (self.approval_required_for(spec, tool)
                and approval_key not in _APPROVED_CALLS.get()):
            return ToolError(
                tool_name,
                "APPROVAL_REQUIRED: Gateway 写操作必须先经用户批准。",
                counts_as_failure=False,
            )

        failures = await self.capabilities.preconditions.check_specs(
            self.preconditions_for(spec), casted, user_id=self.user_id)
        if failures:
            details = "; ".join(f"{f.code}: {f.message}" for f in failures)
            return ToolError(
                tool_name, f"前置条件未满足：{details}",
                counts_as_failure=False)

        call_id = _ACTIVE_CALL_ID.get().strip()
        if (self.stage_runtime is not None or write) and not call_id:
            return ToolError(
                tool_name,
                "GATEWAY_CALL_ID_REQUIRED: Gateway 物理调用缺少稳定 call identity。",
                counts_as_failure=False,
            )
        if write and self.stage_runtime is None and run_state is None:
            return ToolError(
                tool_name,
                "GATEWAY_PERSISTENCE_FAILED: 全局写操作缺少当前 run state。",
                counts_as_failure=False,
            )
        artifact_id = _artifact_id(spec.id, key)
        if write:
            idem_store[key] = {
                "status": "claimed",
                "stage_id": stage_id,
                "tool": tool_name,
                "capability_id": spec.id,
                "binding": {
                    "kind": binding.kind,
                    "server": binding.server,
                    "priority": binding.priority,
                },
                "side_effect": "write",
                "artifact_id": artifact_id,
            }
            try:
                persisted = await self._flush_gateway_state()
            except Exception as exc:  # noqa: BLE001
                return ToolError(
                    tool_name,
                    f"GATEWAY_PERSISTENCE_FAILED: WAL claim 未落盘：{exc}",
                    counts_as_failure=False,
                )
            if not persisted:
                return ToolError(
                    tool_name,
                    "GATEWAY_PERSISTENCE_FAILED: Gateway 写操作缺少持久化检查点。",
                    counts_as_failure=False,
                )

        try:
            result = tool.execute(**casted)
            if hasattr(result, "__await__"):
                result = await result
        except ToolError as exc:
            if not write:
                return exc
            if binding.kind == "mcp":
                await self._mark_indeterminate(
                    key, tool_name, f"MCP_CALL_FAILED:{type(exc).__name__}")
                return ToolError(
                    tool_name,
                    "MCP_CALL_FAILED: "
                    f"server={binding.server or 'storyline'} tool={binding.tool}; "
                    "GATEWAY_OUTCOME_UNKNOWN，原始 MCP 错误已隔离。",
                    counts_as_failure=False,
                )
            await self._mark_indeterminate(key, tool_name, str(exc))
            return ToolError(
                tool_name,
                f"GATEWAY_OUTCOME_UNKNOWN: 物理调用结果不确定：{exc}",
                counts_as_failure=False,
            )
        except Exception as exc:  # noqa: BLE001
            if not write:
                if binding.kind == "mcp":
                    return ToolError(
                        tool_name,
                        "MCP_CALL_FAILED: "
                        f"server={binding.server or 'storyline'} "
                        f"tool={binding.tool}; reason={type(exc).__name__}",
                        counts_as_failure=False,
                    )
                return ToolError(
                    tool_name,
                    f"Gateway 物理调用失败：{exc}",
                    counts_as_failure=False,
                )
            if binding.kind == "mcp":
                await self._mark_indeterminate(
                    key, tool_name, f"MCP_CALL_FAILED:{type(exc).__name__}")
                return ToolError(
                    tool_name,
                    "MCP_CALL_FAILED: "
                    f"server={binding.server or 'storyline'} tool={binding.tool}; "
                    "GATEWAY_OUTCOME_UNKNOWN，原始 MCP 错误已隔离。",
                    counts_as_failure=False,
                )
            await self._mark_indeterminate(key, tool_name, str(exc))
            return ToolError(
                tool_name,
                f"GATEWAY_OUTCOME_UNKNOWN: 物理调用异常，禁止自动重试：{exc}",
                counts_as_failure=False,
            )
        if result is None:
            if not write:
                return ToolError(
                    tool_name,
                    "Gateway 物理工具返回空值。",
                    counts_as_failure=False,
                )
            await self._mark_indeterminate(key, tool_name, "工具返回空值")
            return ToolError(
                tool_name,
                "GATEWAY_OUTCOME_UNKNOWN: 物理工具返回空值，禁止自动重试。",
                counts_as_failure=False,
            )
        if is_tool_error(result):
            if not write:
                return result
            await self._mark_indeterminate(key, tool_name, str(result))
            return ToolError(
                tool_name,
                f"GATEWAY_OUTCOME_UNKNOWN: 物理工具失败，禁止自动重试：{result}",
                counts_as_failure=False,
            )
        if write and isinstance(result, str) and result.startswith("Error"):
            if binding.kind == "mcp":
                await self._mark_indeterminate(
                    key, tool_name, "MCP_CALL_FAILED:error_text")
                return ToolError(
                    tool_name,
                    "MCP_CALL_FAILED: "
                    f"server={binding.server or 'storyline'} tool={binding.tool}; "
                    "GATEWAY_OUTCOME_UNKNOWN，原始 MCP 错误已隔离。",
                    counts_as_failure=False,
                )
            await self._mark_indeterminate(key, tool_name, str(result))
            return ToolError(
                tool_name,
                "GATEWAY_OUTCOME_UNKNOWN: 物理工具返回失败文本，"
                f"禁止自动重试：{result}",
                counts_as_failure=False,
            )

        failure_detail = _business_failure_detail(result)
        if failure_detail:
            if write:
                previous = dict(idem_store.get(key) or {})
                previous.update({
                    "status": "failed",
                    "tool": tool_name,
                    "error": failure_detail,
                })
                idem_store[key] = previous
                try:
                    await self._flush_gateway_state()
                except Exception as exc:  # noqa: BLE001
                    await self._mark_indeterminate(
                        key, tool_name, f"business failure 落盘失败：{exc}")
                    return ToolError(
                        tool_name,
                        "GATEWAY_OUTCOME_UNKNOWN: 物理工具明确失败，"
                        "但失败状态未落盘。",
                        counts_as_failure=False,
                    )
            return ToolError(
                tool_name,
                f"GATEWAY_BUSINESS_FAILED: {failure_detail}",
                counts_as_failure=False,
            )

        normalized = self._normalize(spec, result)
        if self.stage_runtime is None:
            if not write:
                return normalized
        artifact_error = self._register_artifact(
            spec, normalized, binding=binding,
            tool_name=tool_name, artifact_id=artifact_id,
            artifact_store=artifact_store, stage_id=stage_id)
        if artifact_error:
            await self._mark_indeterminate(key, tool_name, artifact_error)
            return ToolError(
                tool_name,
                f"GATEWAY_OUTCOME_UNKNOWN: {artifact_error}",
                counts_as_failure=False,
            )
        artifact = artifact_store[artifact_id]
        result_digest = canonical_digest(normalized)
        artifact_digest = artifact_record_digest(artifact)
        receipt = GatewayCompletionReceipt(
            capability_id=spec.id,
            stage_id=stage_id,
            call_id=call_id,
            idempotency_key=key,
            status="completed",
            artifact_id=artifact_id,
            physical_tool=tool_name,
            binding_kind=binding.kind,
            result_digest=result_digest,
            artifact_digest=artifact_digest,
        )
        receipt_store[receipt.call_id] = receipt.to_json()
        idem_store[key] = {
            "status": "completed",
            "stage_id": stage_id,
            "result": normalized,
            "artifact_id": artifact_id,
            "tool": tool_name,
            "capability_id": spec.id,
            "result_digest": result_digest,
            "artifact_digest": artifact_digest,
            "binding": {
                "kind": binding.kind,
                "server": binding.server,
                "priority": binding.priority,
            },
            "side_effect": self.side_effect_for(spec),
            "receipt": receipt.to_json(),
        }
        try:
            persisted = await self._flush_gateway_state()
        except Exception as exc:  # noqa: BLE001
            await self._mark_indeterminate(key, tool_name, f"completed 落盘失败：{exc}")
            return ToolError(
                tool_name,
                "GATEWAY_OUTCOME_UNKNOWN: completed 未落盘，禁止自动重试。",
                counts_as_failure=False,
            )
        if write and not persisted:
            await self._mark_indeterminate(
                key, tool_name, "completed 缺少持久化检查点")
            return ToolError(
                tool_name,
                "GATEWAY_OUTCOME_UNKNOWN: completed 未持久化，禁止自动重试。",
                counts_as_failure=False,
            )
        return GatewayResult(
            normalized, receipt=receipt,
        )

    def _cached_outcome(
        self, tool_name: str, key: str, idem_store: dict[str, Any],
        artifact_store: dict[str, Any], receipt_store: dict[str, Any],
    ) -> Any:
        previous = idem_store.get(key)
        if previous is None:
            return _MISSING
        status = str(previous.get("status") or "")
        if not status and previous.get("result") is not None:
            status = "completed"
        if status == "failed":
            return ToolError(
                tool_name,
                "GATEWAY_BUSINESS_FAILED: "
                f"{previous.get('error') or '物理工具明确报告失败'}",
                counts_as_failure=False,
            )
        if status == "completed":
            artifact_id = str(previous.get("artifact_id") or "")
            if artifact_id and artifact_id in artifact_store:
                receipt = GatewayCompletionReceipt.from_json(
                    previous.get("receipt"))
                if receipt is None:
                    return ToolError(
                        tool_name,
                        "GATEWAY_OUTCOME_UNKNOWN: completed 缺少内部 receipt。",
                        counts_as_failure=False,
                    )
                stored = receipt_store.get(receipt.call_id)
                artifact = artifact_store.get(receipt.artifact_id) or {}
                if not isinstance(stored, Mapping):
                    return ToolError(
                        tool_name,
                        "GATEWAY_OUTCOME_UNKNOWN: completed receipt 映射缺失。",
                        counts_as_failure=False,
                    )
                stored_receipt = GatewayCompletionReceipt.from_json(stored)
                binding = previous.get("binding")
                if (stored_receipt != receipt
                        or previous.get("status") != "completed"
                        or previous.get("tool") != tool_name
                        or previous.get("capability_id") != receipt.capability_id
                        or previous.get("stage_id") != receipt.stage_id
                        or previous.get("artifact_id") != receipt.artifact_id
                        or previous.get("result_digest") != receipt.result_digest
                        or previous.get("artifact_digest") != receipt.artifact_digest
                        or not isinstance(binding, Mapping)
                        or binding.get("kind") != receipt.binding_kind
                        or artifact.get("artifact_id") != receipt.artifact_id
                        or artifact.get("capability_id") != receipt.capability_id
                        or artifact.get("stage_id") != receipt.stage_id
                        or canonical_digest(previous.get("result"))
                        != receipt.result_digest
                        or artifact_record_digest(artifact)
                        != receipt.artifact_digest):
                    return ToolError(
                        tool_name,
                        "GATEWAY_OUTCOME_UNKNOWN: completed receipt/artifact "
                        "身份或摘要不一致。",
                        counts_as_failure=False,
                    )
                return GatewayResult(
                    previous.get("result"), receipt=receipt,
                )
            status = "indeterminate"
        if status in ("claimed", "indeterminate"):
            return ToolError(
                tool_name,
                "GATEWAY_OUTCOME_UNKNOWN: 相同幂等键已有未完成写操作，"
                "禁止自动再次执行；请先做只读核验或由用户决策。",
                counts_as_failure=False,
            )
        return ToolError(
            tool_name,
            f"GATEWAY_OUTCOME_UNKNOWN: 幂等状态无法解释：{status or '(空)'}",
            counts_as_failure=False,
        )

    async def _mark_indeterminate(
        self, key: str, tool_name: str, error: str,
        idem_store: dict[str, Any] | None = None,
    ) -> None:
        if idem_store is None:
            idem_store, _artifacts, _receipts, _state = self._gateway_stores()
        previous = dict(idem_store.get(key) or {})
        previous.update({
            "status": "indeterminate",
            "tool": tool_name,
            "error": error,
        })
        idem_store[key] = previous
        try:
            await self._flush_gateway_state()
        except Exception:  # noqa: BLE001
            pass

    def _normalize(self, spec: CapabilitySpec, result: Any) -> Any:
        if not spec.aliases:
            return result
        text_result = isinstance(result, str)
        data = _json_object(result)
        if data is None:
            return result
        for target, source in spec.aliases.items():
            if not data.get(target) and data.get(source):
                data[target] = data[source]
        return json.dumps(data, ensure_ascii=False) if text_result else data

    def _register_artifact(
        self,
        spec: CapabilitySpec,
        result: Any,
        *,
        binding: ToolBinding,
        tool_name: str,
        artifact_id: str,
        artifact_store: dict[str, Any],
        stage_id: str = "",
    ) -> str:
        contract = self.artifact_contract_for(spec)
        if contract is None:
            return ""
        data = _json_object(result)
        if data is None and contract.kind == "result":
            data = {"ok": True, "result": result}
        if data is None:
            return f"Error: {spec.id} 返回值不是可登记的结构化 artifact"
        missing = [key for key in contract.required_fields if key not in data]
        if missing:
            return f"Error: {spec.id} artifact 缺少字段 {missing}"
        artifact_store[artifact_id] = {
            "artifact_id": artifact_id,
            "capability_id": spec.id,
            "tool": tool_name,
            "stage_id": stage_id,
            "skill_id": (
                str(getattr(self.stage_runtime.workflow, "skill", "") or "")
                if self.stage_runtime is not None else ""),
            "workflow_id": (
                str(getattr(self.stage_runtime.workflow, "id", "") or "")
                if self.stage_runtime is not None else ""),
            "binding": {
                "kind": binding.kind,
                "server": binding.server,
                "priority": binding.priority,
            },
            "side_effect": self.side_effect_for(spec),
            "preconditions": [
                {"name": item.name, "code": item.code}
                for item in self.preconditions_for(spec)
            ],
            "contract": {
                "kind": contract.kind,
                "required_fields": list(contract.required_fields),
            },
            "data": data,
        }
        return ""


class GatewayTool(Tool):
    """Tool facade that makes Gateway.execute the physical entry point."""

    def __init__(
        self, gateway: ToolGateway, spec: CapabilitySpec, tool: Tool,
        binding: ToolBinding,
    ) -> None:
        self._gateway = gateway
        self._spec = spec
        self._tool = tool
        self._binding = binding

    @property
    def name(self) -> str:
        return self._tool.name

    @property
    def display_name(self) -> str:
        return self._tool.display_name

    @property
    def description(self) -> str:
        return self._tool.description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._tool.parameters

    @property
    def read_only(self) -> bool:
        return bool(self._spec.read_only)

    @property
    def requires_approval(self) -> bool:
        return self._gateway.approval_required(self.name)

    @property
    def side_effect(self) -> str:
        return self._gateway.side_effect_for(self._spec)

    @property
    def capability_id(self) -> str:
        return self._spec.id

    @property
    def binding(self) -> ToolBinding:
        return self._binding

    @property
    def _gateway_inner_tool(self) -> Tool:
        return self._tool

    @property
    def last_question(self) -> Any:
        return getattr(self._tool, "last_question", None)

    @last_question.setter
    def last_question(self, value: Any) -> None:
        setattr(self._tool, "last_question", value)

    @property
    def owner_user_id(self) -> str | None:
        return getattr(self._tool, "owner_user_id", None)

    @property
    def concurrency_safe(self) -> bool:
        return bool(self._tool.concurrency_safe)

    @property
    def reads(self) -> frozenset[str]:
        return self._tool.reads

    @property
    def writes(self) -> frozenset[str]:
        return self._tool.writes

    def to_schema(self) -> dict[str, Any]:
        return self._tool.to_schema()

    async def execute(self, **params: Any) -> Any:
        return await self._gateway.execute(self.name, params)


class SystemToolGateway:
    """Audited system entry for non-Agent HTTP integrations.

    System endpoints are not Agent runs, so they cannot rely on an Agent
    RunState checkpoint. Gateway state remains process-local by explicit
    system-only exception, while every attempt is appended to a durable audit
    ledger before a successful/error response is returned.
    """

    def __init__(
        self,
        *,
        master: ToolRegistry,
        capabilities: CapabilityRegistry,
        capability_ids: Sequence[str],
        audit_path: str | Path | None = None,
        call_id_prefix: str = "system",
    ) -> None:
        self.master = master
        self.capabilities = capabilities
        self.capability_ids = tuple(
            dict.fromkeys(str(cid) for cid in capability_ids if cid)
        )
        self._states: dict[tuple[str, str], Any] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.audit_path = (
            Path(audit_path).expanduser().resolve()
            if audit_path else None
        )
        self.call_id_prefix = str(call_id_prefix or "system")
        self._audit_lock = asyncio.Lock()

    def _identity(self, user_id: str, conversation_id: str) -> tuple[str, str]:
        user = str(user_id or "").strip()
        conversation = str(conversation_id or "").strip() or "__system__"
        if not user:
            raise ValueError("SYSTEM_IDENTITY_REQUIRED")
        return user, conversation

    def _state_for(self, identity: tuple[str, str]) -> Any:
        state = self._states.get(identity)
        if state is None:
            from ..run_state import RunState
            state = RunState()
            self._states[identity] = state
        return state

    def _lock_for(self, identity: tuple[str, str]) -> asyncio.Lock:
        lock = self._locks.get(identity)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[identity] = lock
        return lock

    async def _append_audit(self, record: Mapping[str, Any]) -> None:
        if self.audit_path is None:
            return
        path = self.audit_path
        payload = (
            json.dumps(dict(record), ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"))
            + "\n"
        ).encode("utf-8")

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            try:
                os.write(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)

        async with self._audit_lock:
            await asyncio.to_thread(write)

    async def execute(
        self,
        tool_name: str,
        params: Mapping[str, Any],
        *,
        user_id: str,
        conversation_id: str = "",
    ) -> Any:
        identity = self._identity(user_id, conversation_id)
        _, casted, error = self.master.prepare_call(tool_name, dict(params))
        if error:
            return ToolError(tool_name, error, counts_as_failure=False)
        approval = gateway_approval_key(tool_name, casted)
        call_material = json.dumps(
            {
                "user": identity[0],
                "conversation": identity[1],
                "tool": tool_name,
                "params": _canonical_key_value(dict(casted)),
            },
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        call_id = f"{self.call_id_prefix}-" + hashlib.sha256(
            call_material.encode("utf-8")).hexdigest()[:24]
        state = self._state_for(identity)
        gateway = ToolGateway(
            master=self.master,
            capabilities=self.capabilities,
            global_capability_ids=self.capability_ids,
            user_id=identity[0],
        )
        async with self._lock_for(identity):
            with use_identity(identity[0], identity[1]):
                with use_gateway_run_state(state, lambda: True):
                    with use_gateway_call_id(call_id):
                        with use_gateway_approvals([approval]):
                            result = await gateway.execute(tool_name, casted)
        receipt = getattr(result, "receipt", None)
        audit = {
            "timestamp": round(time.time(), 6),
            "audit_id": (
                f"{identity[0]}:{identity[1]}:{call_id}:"
                f"{time.time_ns()}"
            ),
            "identity": {
                "user_id": identity[0],
                "conversation_id": identity[1],
            },
            "tool": tool_name,
            "call_id": call_id,
            "status": "completed" if receipt is not None else "error",
            "capability_id": getattr(receipt, "capability_id", ""),
            "result_digest": getattr(receipt, "result_digest", ""),
            "artifact_digest": getattr(receipt, "artifact_digest", ""),
            "receipt": receipt.to_json() if receipt is not None else None,
            "error": (
                str(result)[:500]
                if is_tool_error(result) else ""
            ),
        }
        try:
            await self._append_audit(audit)
        except Exception as exc:  # noqa: BLE001
            return ToolError(
                tool_name,
                f"SYSTEM_AUDIT_WRITE_FAILED: {type(exc).__name__}: {exc}",
                counts_as_failure=False,
            )
        return result

    def audit_snapshot(self, *, user_id: str, conversation_id: str = "") -> dict[str, Any]:
        identity = self._identity(user_id, conversation_id)
        state = self._state_for(identity)
        return {
            "identity": {
                "user_id": identity[0],
                "conversation_id": identity[1],
            },
            "idempotency": dict(state.gateway_idempotency),
            "artifacts": dict(state.gateway_artifacts),
            "receipts": dict(state.gateway_receipts),
            "audit_path": str(self.audit_path or ""),
            "audit_durable": self.audit_path is not None,
            "idempotency_durable": False,
            "policy": "system-only; process-local idempotency",
        }


PreviewSystemGateway = SystemToolGateway


def install_global_readonly_gateway(
    registry: ToolRegistry,
    capabilities: CapabilityRegistry,
    capability_ids: Sequence[str],
    *,
    user_id: str = "",
) -> tuple[ToolGateway, tuple[str, ...]]:
    """Install explicit global wrappers for the selected Capability IDs.

    The historical name is retained for B1 compatibility; read/write behavior
    comes from each CapabilitySpec. Stage Gateways later unwrap these wrappers
    and still execute the physical tool through their own Stage-scoped path.
    """
    gateway = ToolGateway(
        master=registry,
        capabilities=capabilities,
        global_capability_ids=capability_ids,
        user_id=user_id,
    )
    wrapped = gateway.registry_for_global(capability_ids)
    installed: list[str] = []
    for name in wrapped.tool_names:
        tool = wrapped.get(name)
        if tool is not None:
            registry.register(tool)
            installed.append(name)
    return gateway, tuple(sorted(installed))
