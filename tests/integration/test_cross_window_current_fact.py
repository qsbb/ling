"""A current, attributed fact can travel without a private conversation or quote handle."""

from dataclasses import replace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from ling import worker
from ling.contracts.v1 import MemoryProposal, Origin, Visibility
from ling.domains.identity.service import IdentityService
from ling.domains.memory.experience import search_facts
from ling.domains.memory.service import MemoryService
from ling.infra.db import independent_session_scope
from ling.infra.models import MemoryRow, Message, Subject, Window, utcnow
from ling.kernel.memory_tools import recall_current_fact, recall_experience
from ling.kernel.pending_reply import pending_sources_current, projections_current
from ling.ports.config import MemoryPolicy
from ling.ports.model import ModelChunk
from tests.integration import test_independent_onebot as qq
from tests.integration.conftest import WEB_ORIGIN
from tests.integration.test_audience_snapshot import _snapshot, _window
from tests.integration.test_identity_binding import _other_subject
from tests.integration.test_memory_policy import _publish
from tests.integration.test_private_continuity import ROUTES, _preview
from tests.integration.test_tools_turn_wiring import _bind_model, _web_reply
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.regression.chat_fixture import ScriptedProvider, install_provider, new_window

pytestmark = pytest.mark.w0_web

INITIAL = "我喜欢枫灯巷的旧书店，票根上写着银鸢编号。"
CORRECTION = "我上次说错了。我喜欢枫灯巷这条街，和书店无关。"
CURRENT = "枫灯巷这条街"
QUESTION = "你记得我现在喜欢的是哪条街吗？"


async def _reply(_):
    yield ModelChunk(delta="我在听。")
    yield ModelChunk(done=True, finish_reason="stop")


async def _ask(env, provider, question=QUESTION, *, window=None):
    window = window or await new_window(env)
    start = len(provider.requests)
    response = await env.client.post(
        f"/v1/sessions/{window}/turns", json={"client_turn_id": "request", "text": question},
    )
    assert response.status_code == 200, response.text
    requests = provider.requests[start:]
    assert any(
        request.profile == "dialogue.fast" and any(question in m.content for m in request.messages if m.role == "user")
        for request in requests
    )
    async with independent_session_scope() as session:
        reply = (await session.scalars(select(Message).filter_by(window_id=window, role="actor"))).one()
    return reply, "\n".join(m.content for request in requests for m in request.messages if m.role != "user")


async def _lookups(audience, slot="likes"):
    args = {"slot": slot, "mode": "current", "query": QUESTION}
    return (
        await recall_current_fact({"slot": slot}, audience=audience),
        await recall_experience(args, audience=audience),
    )


async def test_qq_correction_in_authorized_web_lookups_without_a_quote_handle(logged_in, monkeypatch):
    env = logged_in
    async def reply(request):
        local = any(CURRENT in m.content for m in request.messages if m.role == "system")
        if local and request.profile == "dialogue.fast" and QUESTION in request.messages[-1].content:
            yield ModelChunk(delta=f"我记得，是{CURRENT}呀。")
            yield ModelChunk(done=True, finish_reason="stop")
        else:
            async for chunk in _reply(request):
                yield chunk

    provider = ScriptedProvider(reply)
    install_provider(env, provider)
    remote = qq.FakeOneBot()
    await qq._install(env, remote)
    await qq._bind(env)
    await qq._consent(env, "memory.cross_device")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", None)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    for event, text in [(732001, INITIAL), (732002, CORRECTION)]:
        await qq._completed_prompt(await qq._qq(env, event, text))
    assert await worker.drain_outbox(limit=8, only_topic="memory.extract") == 2
    old, change = await qq._row(INITIAL), await qq._row(CORRECTION)
    async with independent_session_scope() as session:
        facts = {f.source_message_id: f for f in await session.scalars(select(MemoryRow).filter_by(slot="likes"))}
        assert facts[old.id].retracted and facts[old.id].superseded_by == facts[change.id].id
        assert facts[change.id].value == CURRENT and not facts[change.id].retracted

    target = await new_window(env)
    audience = await _snapshot(env, target)
    assert audience.mode.value == "per_window" and audience.cross_device_granted
    assert all(CURRENT not in text for text in await _lookups(audience))

    async def allow_target():
        assert (await env.client.put("/v1/isolation", json={"mode": "continuous"})).is_success
        before = await _snapshot(env, target)
        assert all(CURRENT not in text for text in await _lookups(before))
        choice = await _preview(env, change.window_id, target)
        assert (await env.client.put(ROUTES, json=choice)).is_success
        return await _snapshot(env, target)

    audience = await allow_target()
    refs = set()
    tool = await recall_current_fact({"slot": "likes"}, audience=audience, context_sources=refs)
    assert CURRENT in tool and f"message:{change.id}" in refs and len(refs) == 2
    projection = next(ref for ref in refs if ref.startswith("current_fact:"))
    refs.clear()
    evidence = await recall_experience(
        {"slot": "likes", "mode": "current", "query": QUESTION}, audience=audience, context_sources=refs,
    )
    assert CURRENT in evidence and refs == {f"message:{change.id}", projection}
    assert projection not in evidence + tool
    for hidden in (INITIAL, CORRECTION, "旧书店", "银鸢编号", old.id, change.id, change.window_id, facts[change.id].id):
        assert hidden not in evidence + tool
    sent = len(remote.sent)
    local = await qq._completed_prompt(await qq._qq(env, 732003, QUESTION))
    assert local["context"]["experience_source_ids"] == [f"message:{change.id}"]
    assert CURRENT in str(remote.sent[sent:])

    for mode in ("sealed", "per_window"):
        assert (await env.client.put("/v1/isolation", json={"mode": mode})).is_success
        audience = await _snapshot(env, target)
        assert all(CURRENT not in text for text in await _lookups(audience))
    audience = await allow_target()
    assert all(CURRENT in text for text in await _lookups(audience))
    sibling = await _snapshot(env, await new_window(env))
    assert all(CURRENT not in text for text in await _lookups(sibling))

    notice = qq._event_body(post_type="notice", notice_type="friend_recall", message_id=732002)
    receipt = await env.client.post(
        f"/v1/onebot/instances/{qq.CFG.instance_id}/events", content=notice, headers=qq._headers(notice),
    )
    assert receipt.is_success and receipt.json()["accepted"]
    async with independent_session_scope() as session:
        assert (await session.get_one(Message, change.id)).retracted_at
    _, withdrawn = await _ask(env, provider, window=target)
    assert "枫灯巷" not in withdrawn
    assert all("枫灯巷" not in text for text in await _lookups(audience))


async def _store(env, window, value, *, slot="likes"):
    verb = {"likes": "喜欢", "has_pet": "养了", "ongoing_project": "正在做"}[slot]
    async with independent_session_scope() as session:
        message = Message(
            id="msg_" + window, window_id=window, sender_subject_id=env.subject_id,
            role="user", text=f"我{verb}{value}，私聊票号是晚钟。",
        )
        session.add(message)
        await session.flush()
        fact = await MemoryService(session).propose(
            MemoryProposal(
                proposal_id=window, kind="assertion", text=f"用户{verb}{value}，补记晚钟。",
                origin=Origin.user_statement, visibility=Visibility.subject_private,
                source_event_ids=[f"message:{message.id}"],
            ),
            subject_id=env.subject_id, source_window_id=window, source_message_id=message.id,
            slot=slot, value=value, fact_operation="assert",
        )
        assert fact
        return fact, message.id


async def test_cross_window_projection_requires_both_grants_and_excludes_other_material(logged_in):
    env = logged_in
    source, dest = await new_window(env), await new_window(env)
    value = "柚香乌龙"
    fact, message = await _store(env, source, value)
    before = await _snapshot(env, dest)
    assert not before.cross_device_granted
    assert all(value not in text for text in await _lookups(before))
    await qq._consent(env, "memory.cross_device")
    granted = await _snapshot(env, dest)
    for text in await _lookups(granted):
        assert value in text
        assert all(mark not in text for mark in ("晚钟", "私聊票号", message, source, fact))
    for mode in ("originals", "past"):
        result = await recall_experience({"query": value, "mode": mode, "slot": "likes"}, audience=granted)
        assert value not in result and "晚钟" not in result
    assert all(value not in text for text in await _lookups(before))
    await qq._consent(env, "memory.cross_device", granted=False)
    assert all(value not in text for text in await _lookups(granted))


async def test_same_display_name_and_unrelated_question_do_not_borrow_a_fact(logged_in):
    env = logged_in
    provider = ScriptedProvider(_reply)
    install_provider(env, provider)
    await qq._consent(env, "memory.cross_device")
    await _store(env, await new_window(env), "白桦大道")
    own = await _snapshot(env, await new_window(env))
    assert all("白桦大道" in text for text in await _lookups(own))
    _, unrelated = await _ask(env, provider, "今天有点累，想安静一会儿。")
    assert "白桦大道" not in unrelated
    async with independent_session_scope() as session:
        name = (await session.get_one(Subject, env.subject_id)).display_name
        person = await IdentityService(session).create_user(
            username="other", password="other-password", display_name=name,
        )
    assert person.subject_id != env.subject_id
    async with AsyncClient(
        transport=ASGITransport(app=env.app), base_url=WEB_ORIGIN, headers={"Origin": WEB_ORIGIN},
    ) as client:
        assert (await client.post("/v1/auth/login", json={"username": "other", "password": "other-password"})).is_success
        other = replace(env, client=client, subject_id=person.subject_id)
        await qq._consent(other, "memory.cross_device")
        reply, messages = await _ask(other, provider)
        assert "白桦大道" not in messages
        assert all("白桦大道" not in text for text in await _lookups(await _snapshot(other, reply.window_id)))


@pytest.mark.parametrize("change", [
    "group", "window", "restricted_record", "restricted_origin", "other_sender", "other_persona",
    "unknown_binding", "unbound_target", "archived", "conflicting", "restricted_actor",
])
async def test_only_an_unambiguous_current_statement_from_the_owner_can_cross(logged_in, change):
    env = logged_in
    await qq._consent(env, "memory.cross_device")
    source = await new_window(env)
    dest = await _window(env)
    value = "沿江小路"
    fact, mid = await _store(env, source, value)
    assert all(value in text for text in await _lookups(await _snapshot(env, dest)))
    if change == "conflicting":
        await _store(env, await new_window(env), "青石山道")
    else:
        if change in {"unknown_binding", "unbound_target"}:
            await qq._install(env, qq.FakeOneBot())
        async with independent_session_scope() as session:
            origin = await session.get_one(Window, source)
            row = await session.get_one(MemoryRow, fact)
            if change == "group":
                (await session.get_one(Window, dest)).visibility = "group_scope"
            elif change == "window":
                (await session.get_one(Window, dest)).visibility = "window_private"
            elif change == "restricted_record":
                row.visibility = "window_private"
            elif change == "restricted_actor":
                row.visibility = "actor_private"
            elif change == "restricted_origin":
                row.source_visibility = "window_private"
            elif change == "other_sender":
                (await session.get_one(Message, mid)).sender_subject_id = await _other_subject()
            elif change == "other_persona":
                origin.persona_id = "other_persona"
            elif change in {"unknown_binding", "unbound_target"}:
                endpoint = origin if change == "unknown_binding" else await session.get_one(Window, dest)
                endpoint.channel = endpoint.origin_scope = "onebot"
                endpoint.origin_status = "known"
                endpoint.origin_instance_id = qq.CFG.instance_id
                endpoint.connector_window_ref = f"{qq.CFG.instance_id}:private:100200300"
            elif change == "archived":
                origin.archived = True
    for text in await _lookups(await _snapshot(env, dest)):
        assert value not in text and "青石山道" not in text and "晚钟" not in text


async def test_web_fact_tool_passes_only_the_extracted_value_into_the_model_request(logged_in, endpoint):
    env = logged_in
    await _bind_model(env, enabled=True)
    await qq._consent(env, "memory.cross_device")
    source = await new_window(env)
    fact, mid = await _store(env, source, "云杉街")
    endpoint.tool_name = "memory_experience"
    endpoint.arguments = {"query": "喜欢的街道", "slot": "likes", "mode": "current"}
    answer = await _web_reply(env, text=QUESTION)
    tool_messages = [m for r in endpoint.requests for m in r["messages"] if m["role"] == "tool"]
    assert any("云杉街" in m["content"] for m in tool_messages)
    for hidden in ("晚钟", "私聊票号", mid, fact, source):
        assert hidden not in str(endpoint.requests) + answer


async def test_explicit_lookup_needs_the_turn_snapshot_and_only_projects_the_value(logged_in):
    env = logged_in
    source, dest = await new_window(env), await new_window(env)
    fact, mid = await _store(env, source, "海棠路")
    before = await _snapshot(env, dest)
    await qq._consent(env, "memory.cross_device")
    granted = await _snapshot(env, dest)
    async with independent_session_scope() as session:
        window = await session.get_one(Window, dest)

        async def read(audience, policy=MemoryPolicy()):
            return await search_facts(
                session, subject_id=env.subject_id, window=window, slot="likes", mode="current",
                retention_days=365, audience=audience, policy=policy,
            )

        visible = await read(granted)
        assert len(visible.items) == 1 and "海棠路" in visible.items[0]["text"]
        assert set(visible.items[0]) == {"role", "text"}
        assert all(value not in str(visible.items) for value in (fact, mid, source, "晚钟"))
        assert visible.fact_source == f"message:{mid}"
        for scope in (None, before, replace(granted, window_id=source)):
            assert not (await read(scope)).items
        for policy in (None, MemoryPolicy(max_injected_memories=0), MemoryPolicy(gist_mode="records")):
            assert not (await read(granted, policy)).items


@pytest.mark.parametrize(("slot", "first", "second"), [
    ("has_pet", "花猫阿饼", "小狗豆卷"),
    ("ongoing_project", "车站随笔", "雨夜插画"),
])
async def test_each_borrowed_value_has_its_own_delivery_check(logged_in, slot, first, second):
    env = logged_in
    await qq._consent(env, "memory.cross_device")
    source, other, dest = await new_window(env), await new_window(env), await new_window(env)
    fid, mid = await _store(env, source, first, slot=slot)
    fid2, mid2 = await _store(env, other, second, slot=slot)
    audience = await _snapshot(env, dest)

    async def valid(refs):
        async with independent_session_scope() as db:
            return await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=dest)

    refs = set()
    tool = await recall_current_fact({"slot": slot}, audience=audience, context_sources=refs)
    assert first in tool and second in tool
    assert len(refs) == 4 and {f"message:{mid}", f"message:{mid2}"} <= refs
    lookup_refs = set()
    answer = await recall_experience(
        {"query": "我的近况", "mode": "current", "slot": slot}, audience=audience, context_sources=lookup_refs,
    )
    assert first in answer and second in answer and lookup_refs == refs
    assert await valid(refs)
    async with independent_session_scope() as db:
        db.add(Message(id="draft", window_id=dest, role="actor", text="两件都记得。", context_sources=sorted(refs)))
        await db.flush()
        assert await pending_sources_current(db, dest, "draft", env.subject_id, tuple(refs), None)
    for missing in (mid, mid2):
        assert not await valid(refs - {f"message:{missing}"})
    async with independent_session_scope() as db:
        explicit = await search_facts(
            db, window=await db.get_one(Window, dest), subject_id=env.subject_id, slot=slot, mode="current",
            retention_days=365, audience=audience, policy=MemoryPolicy(),
        )
    assert len(explicit.items) == 2 and all(set(item) == {"role", "text"} for item in explicit.items)
    assert {explicit.fact_source, explicit.projection, *explicit.additional_fact_sources} == refs
    for hidden in (*refs, source, other, mid, mid2, fid, fid2, "晚钟", "私聊票号"):
        assert hidden not in tool + str(explicit.items)
    async with independent_session_scope() as db:
        (await db.get_one(Message, mid)).retracted_at = utcnow()
    assert not await valid(refs)
    async with independent_session_scope() as db:
        assert not await pending_sources_current(db, dest, "draft", env.subject_id, tuple(refs), None)
    fresh = set()
    tool = await recall_current_fact({"slot": slot}, audience=audience, context_sources=fresh)
    assert second in tool and first not in tool
    assert len(fresh) == 2 and fresh < refs and await valid(fresh)
    await qq._consent(env, "memory.cross_device", granted=False)
    assert not await valid(fresh)


async def test_borrowed_projects_obey_budget_and_skip_a_different_persona(logged_in):
    env = logged_in
    await qq._consent(env, "memory.cross_device")
    audience = await _snapshot(env, await new_window(env))
    slot = "ongoing_project"
    foreign = await new_window(env)
    await _store(env, foreign, "另一位角色的项目", slot=slot)
    async with independent_session_scope() as db:
        (await db.get_one(Window, foreign)).persona_id = "other_persona"
    await _store(env, await new_window(env), "下雨", slot=slot)
    await _store(env, await new_window(env), "放晴", slot=slot)
    previous = set()
    for limit in (3, 1, 0):
        await _publish(env, {"memory": {"max_injected_memories": limit}})
        refs = set()
        text = await recall_current_fact({"slot": slot}, audience=audience, context_sources=refs)
        assert "另一位角色的项目" not in text and "晚钟" not in text
        assert ("下雨" in text) == (limit >= 2) and ("放晴" in text) == (limit >= 1)
        assert len(refs) == 2 * min(limit, 2)
        async with independent_session_scope() as db:
            if previous:
                assert not await projections_current(
                    db, sources=previous, subject_id=env.subject_id, window_id=audience.window_id,
                )
        previous = refs


async def test_local_and_projected_pets_keep_their_own_source_rules(logged_in):
    env = logged_in
    await qq._consent(env, "memory.cross_device")
    source, dest = await new_window(env), await new_window(env)
    _, borrowed = await _store(env, source, "异窗花猫", slot="has_pet")
    _, direct = await _store(env, dest, "本窗小狗", slot="has_pet")
    audience = await _snapshot(env, dest)
    refs = set()
    text = await recall_current_fact({"slot": "has_pet"}, audience=audience, context_sources=refs)
    assert "本窗小狗" in text and "异窗花猫" in text
    assert text.count("晚钟") == 1
    assert len(refs) == 3 and {f"message:{borrowed}", f"message:{direct}"} <= refs
    async with independent_session_scope() as db:
        assert await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=dest)
    # The experience lookup prefers a local original whenever it has one.
    local = await recall_experience(
        {"slot": "has_pet", "mode": "current", "query": "宠物"}, audience=audience,
    )
    assert "异窗花猫" not in local and "本窗小狗" in local
    await qq._consent(env, "memory.cross_device", granted=False)
    new = set()
    text = await recall_current_fact({"slot": "has_pet"}, audience=audience, context_sources=new)
    assert "异窗花猫" not in text and "本窗小狗" in text
    assert new == {f"message:{direct}"}


async def test_job_correction_keeps_the_stated_activity_without_borrowing_the_conversation(
    logged_in, monkeypatch,
):
    env = logged_in
    provider = ScriptedProvider(_reply)
    install_provider(env, provider)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", None)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    await qq._consent(env, "memory.cross_device")
    source, dest = await new_window(env), await new_window(env)
    for index, words in enumerate(("我在晴川印社工作。", "上次我说错了，我在春晖学院上学。")):
        response = await env.client.post(
            f"/v1/sessions/{source}/turns", json={"client_turn_id": str(index), "text": words},
        )
        assert response.is_success
        assert await worker.drain_outbox(only_topic="memory.extract") == 1
    async with independent_session_scope() as session:
        jobs = {r.value: r for r in await session.scalars(select(MemoryRow).filter_by(slot="works_at"))}
        assert jobs["晴川印社"].text == "用户在 晴川印社 工作"
        assert jobs["晴川印社"].retracted and jobs["春晖学院"].text == "用户在 春晖学院 上学"
        # Reproject a legacy generic label using the verified message, never raw memory prose.
        jobs["春晖学院"].text = "用户在 春晖学院 工作/学习，私聊补记晚钟。"

    audience = await _snapshot(env, dest)
    current = await recall_current_fact({"slot": "works_at"}, audience=audience)
    assert "用户在 春晖学院 上学" in current
    assert all(mark not in current for mark in ("晴川印社", "工作/学习", "晚钟", "说错了"))
    await qq._consent(env, "memory.cross_device", granted=False)
    assert "春晖学院" not in await recall_current_fact({"slot": "works_at"}, audience=audience)
