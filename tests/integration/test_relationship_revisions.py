"""Only live, authorized first-hand evidence may inform a revisable relationship."""

import asyncio
import json

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    OutboxEvent,
    RelationshipEvent,
    RelationshipState,
    Subject,
    Window,
    utcnow,
)
from ling.kernel import relationship_review as review
from ling.ports.config import MemoryPolicy
from tests.integration.test_attention_polling import _seed_unseen
from tests.integration.test_attention_reply_delivery import _group_window, _install
from tests.integration.test_independent_relationship import _allow_group_history
from tests.integration.test_relationship_reflection import _packet
from tests.integration.test_relationship_reflection import extractor as extractor

pytestmark = pytest.mark.w0_web

TREE = {"view": "我愿意让她看草稿", "aspects": [
    {"name": "一起试错", "meaning": "能讲不成形的点子", "children": [
        {"name": "校对", "view": "她对用词很细心"},
    ]},
]}
GROUP = {"view": "我在这里能说还没成形的想法"}
API = "/v1/relationship/reflections"


def test_model_owns_the_concepts_and_cannot_choose_authority():
    raw = json.dumps([{"relationship": TREE}], ensure_ascii=False)
    proposal = review.parse_reflection(raw)
    assert proposal and json.loads(proposal.note) == TREE
    for bad in (
        '{"name":"一","children":[{"name":"二","view":72}]}',
        '{"name":"一","view":"甲","view":"乙"}',
        '{"name":"一","view":"我喜欢","subject_id":"甲"}',
        '{"name":"一","children":[]}',
        '{"name":"一","view":"\\ud800"}',
    ):
        assert review.parse_reflection('[{"relationship":{"aspects":[' + bad + ']}}]') is None


@pytest.mark.parametrize("latest", ["two", None])
async def test_missing_tail_identity_does_not_borrow_another_speakers_view(logged_in, latest):
    from ling.domains.attention.service import GroupAttentionScheduler
    from tests.integration.test_attention_polling import _Chooser

    wid = await _group_window(logged_in)
    async with session_scope() as db:
        db.add_all([Subject(id=s, display_name="同名", trust_level="known") for s in ("one", "two")])
    ids = await _seed_unseen(wid, ["我先说", "我后说"], senders=["one", latest])
    chooser = _Chooser(respond=True)
    async with session_scope() as db:
        actor = (await db.get_one(Window, wid)).actor_id
        result = await GroupAttentionScheduler(db, actor_id=actor).poll_window(wid, chooser=chooser)
    assert chooser.speakers == [latest]
    assert result.speaker_subject_id == latest
    assert result.target_message_id == ids[-1]


async def _choice_prompt(env, wid, subject):
    from ling.domains.attention.service import make_group_chooser
    from ling.infra.security import SecretBox
    from ling.models.router import StreamOutcome
    from ling.ports.model import ModelChunk
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import FixedConfigReader, runtime_window_snapshot

    prompts = []

    class Choice:
        async def stream(self, config, *, profile, messages, **kwargs):
            prompts.append("\n".join(m.content for m in messages))
            payload = json.dumps({"respond": False, "reason": "先看"})
            yield ModelChunk(delta=payload, done=True, finish_reason="stop"), StreamOutcome(text=payload)

    settings = env.settings
    async with session_scope() as db:
        config = ConfigService(
            db, SecretBox(settings), test_mode_default=settings.test_mode, persona_id=settings.persona_id,
        )
        snapshot = await runtime_window_snapshot(config, wid)
        choose = make_group_chooser(
            session=db, actor_id=(await db.get_one(Window, wid)).actor_id, window_id=wid,
            router=Choice(), config_reader=FixedConfigReader(snapshot.config), persona_id=snapshot.persona,
        )
        await choose("刚翻到第三页", speaker_subject_id=subject)
    [prompt] = prompts
    return prompt


async def test_ordinary_poll_uses_delivered_source_for_separate_group_and_person(
    logged_in, monkeypatch,
):
    from tests.integration.conftest import publish_group_reply_delivery
    from tests.integration.test_economical_reflection import Router

    router, connector = _install(monkeypatch)
    await _allow_group_history(logged_in)
    await publish_group_reply_delivery(logged_in, enabled=True)
    wid = await _group_window(logged_in)
    async with session_scope() as db:
        db.add(Subject(id="reader", display_name="同名", trust_level="known"))
    ids = await _seed_unseen(wid, ["我想试试改写这个开头"], senders=["reader"])
    await worker.handle_attention_tick({})
    assert len(connector.sent) == router.decision_calls == 1
    async with session_scope() as db:
        packet = (await db.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.topic == "memory.extract", OutboxEvent.subject_id == "reader",
        ))).one()
        original = await db.get_one(Message, ids[0])
        assert original.turn_id != packet["turn_id"]
        assert packet.get("poll_target_message_id") == ids[0]
    model = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    model.answer = json.dumps([{"relationship": TREE}, {"group_relationship": GROUP}], ensure_ascii=False)
    await worker.handle_memory_extract({**packet, "subject_id": logged_in.subject_id})
    await worker.handle_memory_extract({**packet, "poll_target_message_id": "wrong"})
    assert not model.seen
    await worker.handle_memory_extract(packet)
    assert len(model.seen) == 1 and "group_relationship" in model.seen[0]
    async with session_scope() as db:
        rows = {e.kind: e for e in await db.scalars(select(RelationshipEvent))}
        assert rows["subjective_view"].subject_id == "reader"
        assert rows["group_view"].subject_id == wid
        assert f"message:{ids[0]}" in rows["group_view"].source_event_ids
        assert not await db.scalar(select(RelationshipState.subject_id).where(RelationshipState.subject_id == wid))
        window = await db.get_one(Window, wid)
        opts = dict(window=window, subject_id="reader", policy=MemoryPolicy(shared_events="enabled"), group=True)
        assert await review.current(db, **opts) is None
        shared = await review.current(db, **opts, group_sources=frozenset(ids))
        assert shared and json.loads(shared.note) == GROUP
    speaker = await _choice_prompt(logged_in, wid, "reader")
    other = await _choice_prompt(logged_in, wid, logged_in.subject_id)
    assert TREE["view"] in speaker and GROUP["view"] in speaker
    assert TREE["view"] not in other and GROUP["view"] in other
    assert GROUP["view"] not in await _choice_prompt(logged_in, wid, None)
    scopes = (await logged_in.client.get(API)).json()["scopes"]
    assert len(scopes) == 1 and scopes[0]["kind"] == "group" and not scopes[0]["subject_id"]
    detail = (await logged_in.client.get(f"{API}/{scopes[0]['scope_id']}")).json()
    assert GROUP["view"] in str(detail) and TREE["view"] not in str(detail)
    assert all(not e["can_forget"] for e in detail["current"]["evidence"])
    assert (await logged_in.client.delete(
        f"{API}/{wid}/sources/{ids[0]}", params={"revision": detail["current"]["revision"]},
    )).status_code == 404
    async with session_scope() as db:
        (await db.get_one(Message, ids[0])).recalled_at = utcnow()
    assert (await logged_in.client.get(API)).json()["scopes"] == []
    recalled = await _choice_prompt(logged_in, wid, "reader")
    assert TREE["view"] not in recalled and GROUP["view"] not in recalled


async def test_owner_can_inspect_revision_history_and_forget_the_original(logged_in, extractor):
    client = logged_in.client
    wid = (await client.post("/v1/sessions", json={"title": "草稿"})).json()["session_id"]
    for text, obj in (("看了你第一段", TREE), ("第二段想换个词", {"view": "还需要再想一想"})):
        packet = await _packet(logged_in, wid, text)
        extractor.answer = json.dumps([{"relationship": obj}], ensure_ascii=False)
        await worker.handle_memory_extract(packet)
    index = await client.get(API)
    assert index.status_code == 200, index.text
    [scope] = index.json()["scopes"]
    url = f"{API}/{scope['scope_id']}"
    detail = (await client.get(url)).json()
    [before] = detail["history"]
    assert detail["current"]["nodes"][0]["text"] == "还需要再想一想"
    assert before["nodes"][1]["children"][0]["text"] == "她对用词很细心"
    # A stale group callback pointing at a private window is not a private read.
    stale = await _choice_prompt(logged_in, wid, logged_in.subject_id)
    assert "还需要再想一想" not in stale
    assert (await client.delete(url, params={"revision": before["revision"]})).status_code == 409
    own = next(e for e in before["evidence"] if e["can_forget"])
    assert own["text"] == "看了你第一段"
    for invalid in ("missing", next(e["message_id"] for e in before["evidence"] if not e["can_forget"])):
        assert (await client.delete(f"{url}/sources/{invalid}", params={"revision": before["revision"]})).status_code == 404
    resp = await client.delete(f"{url}/sources/{own['message_id']}", params={"revision": before["revision"]})
    assert resp.status_code == 200, resp.text
    assert (await client.get(API)).json()["scopes"] == []
    assert (await client.get(url)).status_code == 404
    async with session_scope() as db:
        assert (await db.get_one(Message, own["message_id"])).memory_hidden_at is not None
        assert not any(await db.scalars(select(RelationshipEvent.note).where(RelationshipEvent.kind == "subjective_view")))


async def test_clear_blocks_late_changes_and_does_not_delete_conversation(logged_in, extractor):
    client = logged_in.client
    wid = (await client.post("/v1/sessions", json={"title": "草稿"})).json()["session_id"]
    packet = await _packet(logged_in, wid, "读完了你的诗")
    extractor.answer = json.dumps([{"relationship": TREE}], ensure_ascii=False)
    await worker.handle_memory_extract(packet)
    index = await client.get(API)
    [scope] = index.json()["scopes"]
    url = f"{API}/{scope['scope_id']}"
    detail = (await client.get(url)).json()
    late = await _packet(logged_in, wid, "还有一句想一起看看")
    extractor.started.clear()
    extractor.resume.clear()
    extractor.answer = '[{"relationship":{"view":"迟到的修改"}}]'
    task = asyncio.create_task(worker.handle_memory_extract(late))
    try:
        await asyncio.wait_for(extractor.started.wait(), timeout=5)
        resp = await client.delete(url, params={"revision": detail["current"]["revision"]})
        assert resp.status_code == 200, resp.text
    finally:
        extractor.resume.set()
        await task
    assert (await client.get(API)).json()["scopes"] == []
    async with session_scope() as db:
        assert all(m.memory_hidden_at is None for m in await db.scalars(select(Message)))
        window = await db.get_one(Window, wid)
        result = await review.current(db, window=window, subject_id=logged_in.subject_id, policy=MemoryPolicy())
        assert result and not result.note


async def test_older_queued_exchange_cannot_recreate_a_cleared_view(logged_in, extractor):
    client = logged_in.client
    wid = (await client.post("/v1/sessions", json={"title": "读诗"})).json()["session_id"]
    first = await _packet(logged_in, wid, "读了山里的那一段")
    extractor.answer = '[{"relationship":{"view":"她很认真"}}]'
    await worker.handle_memory_extract(first)
    late = await _packet(logged_in, wid, "我上次还读过海边那一段")
    url = f"{API}/{wid}"
    current = (await client.get(url)).json()["current"]
    assert (await client.delete(url, params={"revision": current["revision"]})).status_code == 200
    extractor.answer = '[{"relationship":{"view":"旧的印象"}}]'
    await worker.handle_memory_extract(late)
    assert (await client.get(url)).status_code == 404
    fresh = await _packet(logged_in, wid, "我今天在读新诗")
    extractor.answer = '[{"relationship":{"view":"新的印象"}}]'
    await worker.handle_memory_extract(fresh)
    extractor.answer = '[{"relationship":{"view":"被清空前的交流又来了"}}]'
    await worker.handle_memory_extract(late)
    today = (await client.get(url)).json()
    assert "新的印象" in str(today) and not today["history"]


async def test_private_views_are_owner_self_only_and_never_handwritten(logged_in, extractor):
    from tests.integration.test_life_timeline import _create_member, _login, _member_client
    from tests.integration.test_memory_pipeline import _send as _send_member

    owner = logged_in.client
    wid = (await owner.post("/v1/sessions", json={"title": "读诗"})).json()["session_id"]
    packet = await _packet(logged_in, wid, "请看我标的那一段")
    extractor.answer = '[{"relationship":{"view":"我愿意再看看"}}]'
    await worker.handle_memory_extract(packet)
    url = f"{API}/{wid}"
    current = (await owner.get(url)).json()["current"]
    key = current["revision"]
    source = next(e["message_id"] for e in current["evidence"] if e["can_forget"])
    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        assert (await member.get(API)).status_code == 403
        assert (await member.get(url)).status_code == 403
        assert (await member.delete(url, params={"revision": key})).status_code == 403
        assert (await member.delete(f"{url}/sources/{source}", params={"revision": key})).status_code == 403
        other = (await member.post("/v1/sessions", json={"title": "读诗"})).json()["session_id"]
        await _send_member(member, other, "请看另一个人的草稿")
    async with session_scope() as db:
        own_packet = await db.scalar(select(OutboxEvent.payload).where(
            OutboxEvent.topic == "memory.extract", OutboxEvent.payload["window_id"].as_string() == other,
        ))
    assert own_packet
    await worker.handle_memory_extract(own_packet)
    async with session_scope() as db:
        assert await db.scalar(select(RelationshipEvent.id).where(
            RelationshipEvent.turn_id == own_packet["turn_id"], RelationshipEvent.kind == "subjective_view",
        ))
    assert (await owner.get(f"{API}/{other}")).status_code == 404
    assert (await owner.delete(f"{API}/{other}", params={"revision": key})).status_code == 404
    assert [s["scope_id"] for s in (await owner.get(API)).json()["scopes"]] == [wid]
    for kind in ("subjective_view", "group_view"):
        assert (await owner.post("/v1/relationship/events", json={
            "kind": kind, "origin": "model_inference", "source_event_ids": [source], "note": "伪造",
        })).status_code == 422


async def test_group_revision_depends_on_every_contributor_and_does_not_follow_a_speaker(
    logged_in, extractor, monkeypatch,
):
    from unittest.mock import AsyncMock

    from ling.domains.awareness.service import AwarenessService, IsolationMode
    from tests.integration.test_relationship_reflection import _seed_exchange

    class Connector:
        connector_id = instance_id = "onebot"
        configured_account_id = "100200300"

        async def whole_group_history(self, ref):
            return frozenset({"platform-1", "platform-2"})

    monkeypatch.setattr(worker, "_connector_for_window", AsyncMock(return_value=Connector()))
    await _allow_group_history(logged_in)
    wid = await _group_window(logged_in)
    async with session_scope() as db:
        (await db.get_one(Window, wid)).platform_account_ref = "100200300"
        db.add_all([Subject(id=s, display_name="同名", trust_level="known") for s in ("one", "two")])
    for index, author in enumerate(("one", "two"), 1):
        async with session_scope() as db:
            source, reply = await _seed_exchange(db, wid, author, index)
            payload = dict(
                window_id=wid, turn_id=source.turn_id, subject_id=author,
                source_visibility="group_scope", user_text=source.text, actor_text=reply.text,
                read_confirmed_reply=True,
            )
        extractor.answer = json.dumps([{"relationship": {"view": f"发言者{index}"}},
                                       {"group_relationship": {"view": f"读书群{index}"}}])
        await worker.handle_memory_extract(payload)
    assert "读书群1" in extractor.seen[-1] and "发言者1" not in extractor.seen[-1]
    async with session_scope() as db:
        window = await db.get_one(Window, wid)
        opts = dict(
            window=window, policy=MemoryPolicy(shared_events="enabled"),
            group_sources=frozenset({"in-1", "in-2"}), subject_id="two",
        )
        collective = await review.current(db, **opts, group=True)
        assert collective and "读书群2" in collective.note
        assert {"member:one", "member:two", "message:in-1", "message:in-2"} <= set(collective.refs)
        individual = await review.current(db, **opts)
        assert individual and "发言者2" in individual.note
        # Both people are now in the proofs. That alone cannot attribute a fresh
        # exchange from "one" to "two", even with identical display names.
        source, reply = await _seed_exchange(db, wid, "one", 3)
        opts["group_sources"] = frozenset({"in-1", "in-2", "in-3"})
        await review.revise(
            db, **opts, source=source, reply=reply, previous=individual, other=collective,
            note='{"view":"错认旁人"}',
        )
        assert await review.current(db, **opts) == individual
        await AwarenessService(db).set_mode("one", IsolationMode.sealed)
        assert not (await review.current(db, **opts, group=True)).note
        assert not (await review.current(db, **opts)).note
        await AwarenessService(db).set_mode("one", IsolationMode.per_window)
        assert not (await review.current(db, **opts, group=True)).note
