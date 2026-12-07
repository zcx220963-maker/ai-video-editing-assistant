"""PostgreSQL-backed Memory v2 event ledger."""

from __future__ import annotations

from typing import Any

from .events import MemoryEvent


class MemoryEventLedger:
    def __init__(self, storage: Any) -> None:
        self._repo = storage.memory_events

    async def record(self, event: MemoryEvent) -> tuple[dict[str, Any], bool]:
        return await self._repo.record(event.to_row())

    async def recent(self, user_id: str, conversation_id: str = "", *,
                     limit: int = 100) -> list[dict[str, Any]]:
        return await self._repo.recent(user_id, conversation_id, limit=limit)

    async def claim_pending(self, *, limit: int = 20,
                            retry_delay_seconds: float = 0.0) -> list[dict[str, Any]]:
        return await self._repo.claim_pending(
            limit=limit, retry_delay_seconds=retry_delay_seconds)

    async def release_stale(self, *, older_than_seconds: float = 300.0) -> int:
        return await self._repo.release_stale(older_than_seconds=older_than_seconds)

    async def mark_done(self, event_id: str, episode_uuid: str) -> None:
        await self._repo.mark_done(event_id, episode_uuid)

    async def mark_error(self, event_id: str, error: str) -> None:
        await self._repo.mark_error(event_id, error)
