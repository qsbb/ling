"""Builtin identifiers have one candidate list and a reversible public spelling."""

from inspect import signature

import pytest

from ling.kernel.turn import TurnCoordinator
from ling.models import openai_compatible
from ling.models.native_tools import internal_tool_name, wire_tool_name
from ling.ports import tool_ids


def test_coordinator_and_adapters_use_the_same_query_names():
    expected = {
        "clock.now": "clock_now",
        "knowledge.search": "knowledge_search",
        "memory_current_fact": "memory_current_fact",
        "memory.shared_arrangement": "memory_shared_arrangement",
        "memory_source": "memory_source",
        "memory.experience": "memory_experience",
        "media.watch_video": "media_watch_video",
        "web.search": "web_search",
    }
    assert signature(TurnCoordinator).parameters["tool_allowlist"].default is tool_ids.DEFAULT_TOOL_ALLOWLIST
    assert expected.keys() == tool_ids.DEFAULT_TOOL_ALLOWLIST
    assert openai_compatible._TOOL_WIRE_NAMES is tool_ids.TOOL_WIRE_NAMES
    assert openai_compatible._TOOL_IDS_BY_WIRE_NAME is tool_ids.TOOL_IDS_BY_WIRE_NAME
    for name, wire in expected.items():
        assert wire_tool_name(name) == wire
        assert internal_tool_name(wire) == name
    assert wire_tool_name("custom.lookup") == "custom.lookup"
    assert internal_tool_name("custom_lookup") == "custom_lookup"
    with pytest.raises(TypeError):
        tool_ids.TOOL_WIRE_NAMES["other"] = "other"


@pytest.mark.parametrize(("ids", "message"), [
    (("a.a", "a.a"), "声明重复"),
    (("a.a", "a_a"), "协议名冲突"),
    (("a b",), "协议名无效"),
    (("a" * 65,), "协议名无效"),
])
def test_invalid_query_names_cannot_shadow_a_handler(ids, message):
    with pytest.raises(ValueError, match=message):
        tool_ids.query_wire_names(ids)
