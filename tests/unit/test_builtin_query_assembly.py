"""Check conditional registration without touching an external provider or saved data."""

from dataclasses import FrozenInstanceError, asdict, replace

import pytest

from ling.capabilities import tools
from ling.capabilities.web_search import register_web_search
from ling.domains.audience import AudienceSnapshot
from ling.domains.awareness.service import IsolationMode
from ling.ports.tool_ids import DEFAULT_TOOL_ALLOWLIST, WEB_SEARCH_TOOL_ID


@pytest.mark.parametrize("broken", [
    "missing", "no_factory", "duplicate", "alias", "id", "effect", "unbound", "empty",
])
def test_assembly_rejects_incomplete_or_conflicting_factories(monkeypatch, broken):
    real = tools._bind_queries

    def install(registry, factories):
        clock, *others = factories
        assert clock.tool_id == tools.CLOCK_NOW_TOOL_ID

        def invalid(tool_id):
            if broken == "empty":
                return None
            spec, handler = clock.build(tool_id)
            if broken == "id":
                return replace(spec, tool_id="other"), handler
            if broken == "effect":
                return replace(spec, risk=tools.ToolRisk.external_call), handler
            return spec, None

        malformed = {
            "missing": (*others,),
            "no_factory": (replace(clock, available=False, build=None), *others),
            "duplicate": (*factories, clock),
            "alias": (*factories, replace(clock, tool_id="clock_now")),
        }.get(broken, (replace(clock, build=invalid), *others))
        real(registry, malformed)

    monkeypatch.setattr(tools, "_bind_queries", install)
    with pytest.raises(ValueError, match="clock.now"):
        tools.build_default_registry()


@pytest.mark.parametrize("mode", ["missing", "sealed", "private"])
def test_inspection_reflects_real_bindings_without_granting_or_reading(mode):
    audience = None if mode == "missing" else AudienceSnapshot(
        "subject", "window", "private",
        IsolationMode.sealed if mode == "sealed" else IsolationMode.per_window, 1, False,
    )
    calls = []

    async def lookup(args):
        calls.append(args)
        return "private-result"

    registry = tools.build_default_registry(
        knowledge_audience=audience, current_fact_lookup=lookup, experience_lookup=lookup,
    )
    rows = registry.query_assembly()
    assert len(rows) == len(DEFAULT_TOOL_ALLOWLIST)
    assert {r.tool_id for r in rows} == DEFAULT_TOOL_ALLOWLIST
    expected = {tools.CLOCK_NOW_TOOL_ID}
    if mode == "private":
        expected.update((
            tools.KNOWLEDGE_SEARCH_TOOL_ID, tools.MEMORY_CURRENT_FACT_TOOL_ID,
            tools.MEMORY_EXPERIENCE_TOOL_ID,
        ))
    assert {r.tool_id for r in rows if r.registered} == expected
    assert {r.tool_id for r in rows if r.model_callable} == expected
    assert {item.tool_id for item in registry.list_model_tools()} == expected
    assert all(r.source == "default" or r.tool_id == WEB_SEARCH_TOOL_ID for r in rows)
    with pytest.raises(FrozenInstanceError):
        rows[0].registered = False
    scoped = registry.fork()
    register_web_search(scoped, key="fixture-private", user_text="private-input")
    search, = [r for r in scoped.query_assembly() if r.tool_id == WEB_SEARCH_TOOL_ID]
    assert search.source == "turn" and search.registered and search.model_callable
    assert search.wire_name == "web_search"
    assert registry.query_assembly() == rows
    assert not calls
    for row in scoped.query_assembly():
        assert set(asdict(row)) == {
            "tool_id", "wire_name", "source", "version", "registered", "model_callable",
        }
        assert "private" not in repr(row)
