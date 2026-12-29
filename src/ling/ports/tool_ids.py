"""Stable tool identifiers shared by registries and model protocol adapters."""

import re
from collections.abc import Iterable, Mapping
from types import MappingProxyType

CLOCK_NOW_TOOL_ID = "clock.now"
KNOWLEDGE_SEARCH_TOOL_ID = "knowledge.search"
MEDIA_WATCH_VIDEO_TOOL_ID = "media.watch_video"
MEMORY_CURRENT_FACT_TOOL_ID = "memory_current_fact"
MEMORY_EXPERIENCE_TOOL_ID = "memory.experience"
MEMORY_EXPERIENCE_RESULT_CHARS = 1_200
MEMORY_SHARED_ARRANGEMENT_TOOL_ID = "memory.shared_arrangement"
MEMORY_SOURCE_TOOL_ID = "memory_source"
RECALL_TOOL_ID = "message.recall"
WEB_SEARCH_TOOL_ID = "web.search"

# Manual recall is an action. Search is bound only when the turn has an authorized source.
# The registry and the current audience can always further restrict the candidates.
BUILTIN_QUERY_IDS = (
    CLOCK_NOW_TOOL_ID,
    KNOWLEDGE_SEARCH_TOOL_ID,
    MEMORY_CURRENT_FACT_TOOL_ID,
    MEMORY_SHARED_ARRANGEMENT_TOOL_ID,
    MEMORY_SOURCE_TOOL_ID,
    MEMORY_EXPERIENCE_TOOL_ID,
    MEDIA_WATCH_VIDEO_TOOL_ID,
    WEB_SEARCH_TOOL_ID,
)


def query_wire_names(tool_ids: Iterable[str]) -> Mapping[str, str]:
    """Only declared names are translated. Dynamic tool IDs must round-trip unchanged."""
    names: dict[str, str] = {}
    owners: dict[str, str] = {}
    for tool_id in tool_ids:
        name = tool_id.replace(".", "_")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise ValueError(f"工具协议名无效: {tool_id}")
        if tool_id in names:
            raise ValueError(f"工具声明重复: {tool_id}")
        if name in owners:
            raise ValueError(f"工具协议名冲突: {owners[name]} / {tool_id}")
        names[tool_id] = name
        owners[name] = tool_id
    return MappingProxyType(names)


TOOL_WIRE_NAMES = query_wire_names(BUILTIN_QUERY_IDS)
TOOL_IDS_BY_WIRE_NAME = MappingProxyType({name: key for key, name in TOOL_WIRE_NAMES.items()})
DEFAULT_TOOL_ALLOWLIST = frozenset(BUILTIN_QUERY_IDS)
