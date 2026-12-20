"""Borrow a private fact for this answer only, while the exact authorization still holds."""

import json

import pytest
from sqlalchemy import select

from ling.domains.conversation.context_sources import context_sources_available
from ling.domains.memory import experience
from ling.infra.db import independent_session_scope
from ling.infra.models import MemoryRow, Message, Window, utcnow
from ling.kernel import memory_tools
from ling.kernel.pending_reply import pending_sources_current, projections_current, uses_projection
from ling.ports.config import MemoryPolicy
from tests.integration import test_independent_onebot as qq
from tests.integration.conftest import read_sse
from tests.integration.test_audience_snapshot import _snapshot
from tests.integration.test_cross_window_current_fact import QUESTION, _store
from tests.integration.test_memory_policy import _publish
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web
VALUE = "雾灯街"


async def _lookup(env, window):
    audience = await _snapshot(env, window)
    async with independent_session_scope() as session:
        direct = await experience.search_facts(
            session, window=await session.get_one(Window, window), subject_id=env.subject_id,
            slot="likes", mode="current", audience=audience, policy=MemoryPolicy(), retention_days=365,
        )
    assert direct.fact_source and direct.projection and direct.projection.startswith("current_fact:")
    required = {direct.fact_source, direct.projection}
    for tool, args in (
        (memory_tools.recall_experience, {"slot": "likes", "mode": "current", "query": QUESTION}),
        (memory_tools.recall_current_fact, {"slot": "likes"}),
    ):
        refs = set()
        text = await tool(args, audience=audience, context_sources=refs)
        assert VALUE in text and refs == required
        assert all(marker not in text + str(direct.items) for marker in (*refs, "晚钟"))
    return required


@pytest.mark.parametrize("change", [
    "revoke", "regrant", "isolate", "edit", "correct", "conflict", "retract", "budget", "persona",
])
async def test_only_the_original_grant_and_fact_can_authorize_a_delivery(logged_in, change):
    env = logged_in
    await qq._consent(env, "memory.cross_device")
    source, dest = await new_window(env), await new_window(env)
    fact, mid = await _store(env, source, VALUE)
    refs = await _lookup(env, dest)
    assert f"message:{mid}" in refs and uses_projection(refs)
    receipt = next(ref for ref in refs if ref.startswith("current_fact:"))
    async with independent_session_scope() as session:
        session.add(Message(
            id="draft", window_id=dest, role="actor", text="已经查过。", context_sources=sorted(refs),
        ))
        await session.flush()
        # A borrowed answer cannot feed the next prompt, even while still deliverable.
        assert not await session.scalar(select(Message.id).where(
            Message.id == "draft", context_sources_available(Message),
        ))
        assert not await projections_current(session, sources={receipt}, subject_id=env.subject_id, window_id=dest)
        assert not await projections_current(
            session, sources=refs, subject_id=env.subject_id, window_id=await new_window(env),
        )
        assert not await projections_current(
            session, sources=refs | {"current_fact:invalid"}, subject_id=env.subject_id, window_id=dest,
        )

    async def approved():
        async with independent_session_scope() as session:
            return await pending_sources_current(session, dest, "draft", env.subject_id, tuple(refs), None)

    assert await approved()
    if change in {"revoke", "regrant"}:
        await qq._consent(env, "memory.cross_device", granted=False)
        if change == "regrant":
            await qq._consent(env, "memory.cross_device")
            assert await _lookup(env, dest) != refs
    elif change == "isolate":
        for mode in ("sealed", "per_window"):
            assert (await env.client.put("/v1/isolation", json={"mode": mode})).is_success
        assert await _lookup(env, dest) != refs
    elif change == "budget":
        await _publish(env, {"memory": {"max_injected_memories": 0}})
    elif change == "conflict":
        await _store(env, await new_window(env), "鹤鸣路")
    else:
        async with independent_session_scope() as session:
            if change == "edit":
                (await session.get_one(Message, mid)).text = "我没说过。"
            elif change == "correct":
                (await session.get_one(MemoryRow, fact)).value = "鹤鸣路"
            elif change == "retract":
                (await session.get_one(Message, mid)).retracted_at = utcnow()
            elif change == "persona":
                (await session.get_one(Window, source)).persona_id = "another"
    assert not await approved()


@pytest.mark.parametrize("name", ["memory_current_fact", "memory_experience"])
@pytest.mark.parametrize("revoke", [False, True])
async def test_tool_continuation_rechecks_the_grant_after_reading(logged_in, endpoint, monkeypatch, name, revoke):
    env = logged_in
    await _bind_model(env, enabled=True)
    await qq._consent(env, "memory.cross_device")
    source, dest = await new_window(env), await new_window(env)
    fact, mid = await _store(env, source, VALUE)
    endpoint.tool_name = name
    endpoint.arguments = {"slot": "likes"}
    if name == "memory_experience":
        endpoint.arguments.update(query="街道", mode="current")
    observed = []
    module, method = (
        (memory_tools, "current_fact_evidence") if name == "memory_current_fact" else (experience, "search_facts")
    )
    lookup = getattr(module, method)

    async def after_lookup(*args, **kwargs):
        result = await lookup(*args, **kwargs)
        if endpoint.requests:
            if name == "memory_current_fact":
                observed.extend(hit.text for hit in result.hits)
            else:
                observed.extend(item["text"] for item in result.items)
            if revoke:
                await qq._consent(env, "memory.cross_device", granted=False)
        return result

    monkeypatch.setattr(module, method, after_lookup)
    question = QUESTION if name == "memory_experience" else "请核对我提到的街道。"
    response = await env.client.post(
        f"/v1/sessions/{dest}/turns", json={"client_turn_id": "checking", "text": question},
    )
    events = await read_sse(response)
    assert observed and VALUE in observed[0]
    assert len(endpoint.requests) == (1 if revoke else 2)
    wire = str(endpoint.requests) + json.dumps(events, ensure_ascii=False)
    assert all(mark not in wire for mark in (fact, mid, source, "晚钟", "current_fact:"))
    if revoke:
        assert VALUE not in json.dumps(events, ensure_ascii=False)
    else:
        assert any(m["role"] == "tool" and VALUE in m["content"] for m in endpoint.requests[1]["messages"])
        assert VALUE in json.dumps(events, ensure_ascii=False)


@pytest.mark.parametrize("change", ["none", "revoke", "correct", "retract"])
async def test_generated_fact_is_checked_again_before_streaming(logged_in, endpoint, monkeypatch, change):
    env = logged_in
    await _bind_model(env, enabled=True)
    await qq._consent(env, "memory.cross_device")
    source, dest = await new_window(env), await new_window(env)
    fact, mid = await _store(env, source, VALUE)
    endpoint.tool_name = "memory_current_fact"
    endpoint.arguments = {"slot": "likes"}
    router = env.app.state.router
    stream = router.stream
    generated = []

    async def inspect(*args, **kwargs):
        async for chunk, outcome in stream(*args, **kwargs):
            if VALUE in (chunk.delta or ""):
                generated.append(chunk.delta)
                if change == "revoke":
                    await qq._consent(env, "memory.cross_device", granted=False)
                elif change in {"correct", "retract"}:
                    async with independent_session_scope() as session:
                        if change == "correct":
                            (await session.get_one(MemoryRow, fact)).value = "鹤鸣路"
                        else:
                            (await session.get_one(Message, mid)).retracted_at = utcnow()
            yield chunk, outcome

    monkeypatch.setattr(router, "stream", inspect)
    response = await env.client.post(
        f"/v1/sessions/{dest}/turns", json={"client_turn_id": "in_flight", "text": "帮我确认街道的记录。"},
    )
    events = await read_sse(response)
    assert generated and len(endpoint.requests) == 2
    assert any(m["role"] == "tool" and VALUE in m["content"] for m in endpoint.requests[1]["messages"])
    visible = json.dumps(events, ensure_ascii=False)
    assert (VALUE in visible) == (change == "none")
    assert all(mark not in visible for mark in (mid, fact, source, "晚钟", "current_fact:"))
