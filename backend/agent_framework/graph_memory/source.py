"""ContextBuilder source for Memory v2."""

from __future__ import annotations

from typing import Any

from ..identity import current_identity


class GraphitiContextSource:
    name = "graph_memory"
    ledger_kind = "always"
    ledger_referenced_by = (
        "plan_short_film", "render_short_film", "recall_graph_memory")

    def __init__(self, service: Any) -> None:
        self.service = service

    async def render(self, query: str, *, user_id: str | None = None) -> str | None:
        ident = current_identity()
        if ident is None:
            return None
        return await self.service.render_context(
            query, user_id=user_id or ident.user_id,
            conversation_id=ident.conversation_id,
        )
