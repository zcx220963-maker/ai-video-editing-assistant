"""Memory v2 Graphiti integration primitives.

The package is safe to import without graphiti-core. External Graphiti imports
are lazy and only occur when the enabled service actually drains events.
"""

from .config import GraphMemoryConfig, MODES
from .events import (
    EVENT_TYPES,
    MemoryEvent,
    agent_group_id,
    creative_revision_hash,
    film_group_id,
    is_render_attempt,
    is_version_change,
    user_group_id,
)
from .graphiti_client import GraphitiEpisodeWriter
from .hook import GraphMemoryRecorderHook
from .ledger import MemoryEventLedger
from .ontology import ENTITY_TYPES, IDENTITY_PROPERTIES
from .service import GraphMemoryService
from .source import GraphitiContextSource
from .tools import RecallGraphMemoryTool

__all__ = [
    "EVENT_TYPES",
    "ENTITY_TYPES",
    "IDENTITY_PROPERTIES",
    "MODES",
    "GraphitiEpisodeWriter",
    "GraphitiContextSource",
    "GraphMemoryRecorderHook",
    "GraphMemoryConfig",
    "GraphMemoryService",
    "MemoryEvent",
    "MemoryEventLedger",
    "RecallGraphMemoryTool",
    "agent_group_id",
    "creative_revision_hash",
    "film_group_id",
    "is_render_attempt",
    "is_version_change",
    "user_group_id",
]
