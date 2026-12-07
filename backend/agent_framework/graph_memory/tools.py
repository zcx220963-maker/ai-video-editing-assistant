"""Read-only tools for querying Graphiti project memory."""

from __future__ import annotations

from typing import Any

from ..identity import current_identity
from ..tool import Tool


class RecallGraphMemoryTool(Tool):
    """Search current-film and user-global facts without accepting a user_id."""

    def __init__(self, service: Any) -> None:
        self._service = service

    @property
    def name(self) -> str:
        return "recall_graph_memory"

    @property
    def display_name(self) -> str:
        return "检索项目记忆"

    @property
    def description(self) -> str:
        return (
            "检索当前用户的长期偏好和当前影片的实体、镜头、版本、决策与渲染历史。"
            "适合回答“之前为什么这样改”“某镜的旧版是什么”“用户否决过什么”。"
            "默认只返回当前仍有效的事实；查历史版本时把 include_expired 设为 true。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要检索的自然语言问题或关键词，最多 4000 字符",
                },
                "scope": {
                    "type": "string",
                    "enum": ["user_film", "film", "user"],
                    "description": "默认 user_film；film 只查当前影片，user 只查长期偏好",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回多少条事实，1-20，默认 12",
                },
                "include_expired": {
                    "type": "boolean",
                    "description": "是否包含已经失效的历史事实，默认 false",
                },
            },
            "required": ["query"],
        }

    @property
    def read_only(self) -> bool:
        return True

    async def execute(self, query: str, scope: str = "user_film",
                      limit: int = 12, include_expired: bool = False) -> str:
        query = str(query or "").strip()
        if not query:
            return "Error: query 不能为空"
        if scope not in ("user_film", "film", "user"):
            return "Error: scope 只能是 user_film、film 或 user"
        identity = current_identity()
        if identity is None:
            return "Error: 当前没有可用的用户与影片作用域"
        facts = await self._service.recall_facts(
            query[:4000],
            user_id=identity.user_id,
            conversation_id=identity.conversation_id,
            limit=limit,
            scope=scope,
            include_expired=bool(include_expired),
        )
        if not facts:
            return "（没有命中项目记忆）"

        lines: list[str] = []
        for row in facts:
            prefix = "[历史]"
            if not row["invalid_at"]:
                valid = str(row.get("valid_at") or "")
                prefix = f"[有效 {valid[:10]}]" if valid else "[有效]"
            score = row.get("score")
            score_text = f" score={score:.3f}" if isinstance(score, (int, float)) else ""
            lines.append(f"{prefix}{score_text} {row['fact']}")
        return "\n".join(lines)
