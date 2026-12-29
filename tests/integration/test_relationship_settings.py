"""Owner-only authored settings use the real HTTP surface and isolated PostgreSQL."""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from tests.integration.test_exchange_reflection import exchange as exchange  # noqa: F401
from tests.integration.test_group_participation_acceptance import MENTION, PASS
from tests.integration.test_group_participation_acceptance import room as room  # noqa: F401
from tests.integration.test_group_participation_reflection import _configure
from tests.integration.test_natural_person_profile import path, update
from tests.integration.test_relationship_reflection import extractor as extractor  # noqa: F401

pytestmark = pytest.mark.w0_web
BASE = "/v1/relationship/settings/"
GROUPS = "/v1/relationship/groups"


async def save(client, url, relationship="", impression="", *, revision=None):
    if revision is None:
        response = await client.get(url)
        assert response.status_code == 200, response.text
        revision = response.json()["revision"]
    return await client.put(url, json={
        "revision": revision, "relationship": relationship, "impression": impression,
    })


async def test_owner_controls_legacy_transition_and_revision(logged_in):
    env = logged_in
    client = env.client
    async with session_scope() as db:
        guest = await IdentityService(db).create_user(username="note-member", password="test-password-01")
    sid = guest.subject_id
    url = BASE + "person/" + sid
    initial = await client.get(url)
    assert initial.status_code == 200 and initial.headers["cache-control"] == "no-store"
    note = {"relationship": "旧交", "impression": "喜欢聊漫画", "affinity": 0}
    assert (await update(client, sid, actor_view=note)).status_code == 200
    assert (await save(client, url, "过时", revision=initial.json()["revision"])).status_code == 409
    old = (await client.get(url)).json()
    assert old["legacy"] == note and not old["relationship"]
    assert (await save(client, url)).json() == old
    async with AsyncClient(transport=ASGITransport(app=env.app), base_url=client.base_url,
                           headers={"Origin": str(client.base_url).rstrip("/")}) as member:
        assert (await member.post("/v1/auth/login", json={
            "username": "note-member", "password": "test-password-01",
        })).status_code == 200
        assert (await member.get(url)).status_code == (await member.get(GROUPS)).status_code == 403
        assert (await save(member, url, "不能改", revision=old["revision"])).status_code == 403
        response = await client.put(url, headers={"Origin": "https://outside.invalid"}, json={
            "revision": old["revision"], "relationship": "不能改", "impression": "",
        })
        assert response.status_code == 403
        replies = await asyncio.gather(*(save(client, url, name, revision=old["revision"])
                                         for name in ("同事", "同学")))
        assert sorted(r.status_code for r in replies) == [200, 409]
        current = (await client.get(url)).json()
        assert current["relationship"] in {"同事", "同学"} and current["legacy"] is None
        assert (await client.get(path(sid))).json()["actor_view"]["affinity"] is None
        assert (await update(client, sid, actor_view=note)).status_code == 409
        assert (await save(client, url, impression="善于倾听")).json()["relationship"] == ""
        cleared = (await save(client, url)).json()
        assert not any(cleared[k] for k in ("relationship", "impression", "legacy"))
        assert (await save(client, url, "回放", revision=current["revision"])).status_code == 409
        assert (await member.post("/v1/memory/forget")).status_code == 200
        assert (await save(client, url, "回放", revision=cleared["revision"])).status_code == 409


async def test_group_roster_is_independent_of_reflection(room):
    await _configure(room)
    await room.choose(83900, MENTION + "早", PASS)
    client = room.env.client
    group = (await client.get(GROUPS)).json()["items"][0]
    url = BASE + "group/" + group["id"]
    assert group["instance"] == "default" and group["channel"] == "onebot"
    assert (await save(client, url, "画室")).json()["relationship"] == "画室"
    assert (await client.get(BASE + "person/" + group["id"])).status_code == 404
    assert (await client.get(BASE + "group/" + room.env.subject_id)).status_code == 404
    assert (await save(client, url, "过长" * 150)).status_code == 422
    assert (await client.get(url)).json()["relationship"] == "画室"


RELATION = "从小一起画画的朋友_831"
IMPRESSION = "会把草稿给我看_832"
COLLECTIVE = "我常回来的画室_833"


def capture_prompts(env, monkeypatch, *, only_profile=None):
    prompts = []
    original = env.app.state.router.stream

    async def capture(config, *, profile, messages, **kwargs):
        if not only_profile or profile == only_profile:
            prompts.append("\n".join(str(m.content) for m in messages))
        async for item in original(config, profile=profile, messages=messages, **kwargs):
            yield item

    monkeypatch.setattr(env.app.state.router, "stream", capture)
    return prompts


async def test_short_greeting_reloads_each_field_and_invalidates_late_replies(logged_in, monkeypatch):
    import json

    from sqlalchemy import select

    from ling.infra.models import Message, PromptSnapshot
    from ling.kernel.pending_reply import pending_sources_current
    from tests.integration.test_memory_pipeline import _send

    env = logged_in
    client = env.client
    prompts = capture_prompts(env, monkeypatch, only_profile="dialogue.fast")
    url = BASE + "person/" + env.subject_id
    wid = (await client.post("/v1/sessions", json={"title": "画画"})).json()["session_id"]
    last = None

    async def valid(message):
        async with session_scope() as db:
            return await pending_sources_current(
                db, wid, message.id, env.subject_id, tuple(message.context_sources), None,
            )

    for rel, impression in ((RELATION, ""), ("", IMPRESSION), (RELATION, IMPRESSION), ("", "")):
        assert (await save(client, url, rel, impression)).status_code == 200
        if last:
            assert not await valid(last)
        prompts.clear()
        await _send(client, wid, "在吗")
        assert prompts
        assert all(p.count(RELATION) == int(bool(rel)) for p in prompts)
        assert all(p.count(IMPRESSION) == int(bool(impression)) for p in prompts)
        async with session_scope() as db:
            last = await db.scalar(select(Message).where(
                Message.window_id == wid, Message.role == "actor",
            ).order_by(Message.sequence.desc()).limit(1))
            assert last and last.state == "completed"
            payload = await db.scalar(select(PromptSnapshot.payload).where(PromptSnapshot.message_id == last.id))
            assert payload and payload["messages"]
            stored = json.dumps(payload, ensure_ascii=False)
            assert RELATION not in stored and IMPRESSION not in stored
            assert payload["context"]["relationship_setting"] == ("injected" if rel or impression else "unavailable")
        if rel or impression:
            assert await valid(last)


@pytest.mark.usefixtures("enabled_group_replies")
async def test_verified_cross_device_and_group_are_separate(logged_in, monkeypatch):
    from ling.domains.awareness.service import AwarenessService, IsolationMode
    from ling.domains.consent.service import ConsentService
    from tests.integration.test_onebot_loop import (
        GROUP,
        FakeOneBot,
        _bind,
        _event_body,
        _install,
        _post,
        _simulate_send_intervals,
    )

    env = logged_in
    _simulate_send_intervals(monkeypatch)
    _install(env, FakeOneBot())
    await _bind(env)
    prompts = capture_prompts(env, monkeypatch)
    assert (await save(env.client, BASE + "person/" + env.subject_id, RELATION)).status_code == 200

    async def request(mid, **kwargs):
        prompts.clear()
        res = await _post(env, _event_body(message_id=mid, message="[CQ:at,qq=10001]看看这张画", **kwargs))
        assert res.status_code == 200 and res.json()["delivered"], res.text
        assert prompts
        return "\n".join(prompts)

    assert RELATION not in await request(83951)
    async with session_scope() as db:
        await ConsentService(db).grant(subject_id=env.subject_id, scope="memory.cross_device")
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.continuous)
    assert RELATION in await request(83952)
    group = dict(message_type="group", sub_type="normal", group_id=int(GROUP))
    assert RELATION not in await request(83953, **group)
    wid = (await env.client.get(GROUPS)).json()["items"][0]["id"]
    assert (await save(env.client, BASE + "group/" + wid, COLLECTIVE)).status_code == 200
    actual = await request(83954, **group)
    assert COLLECTIVE in actual and RELATION not in actual
    assert all(p.count(COLLECTIVE) <= 1 for p in prompts)
    async with session_scope() as db:
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
    private = await request(83955)
    assert RELATION not in private and COLLECTIVE not in private


@pytest.mark.parametrize("poll", [False, True])
async def test_no_cross_group_choice_or_account_reuse(room, poll):
    from ling.infra.models import ConnectorInstance, Window
    from ling.kernel.relationship_setting import background

    await _configure(room)
    if poll:
        assert (await room.offer(83910, "看画？"))["decision"] == "deferred_attention"
    else:
        await room.choose(83910, MENTION + "看画？", PASS)
    client = room.env.client
    wid = (await client.get(GROUPS)).json()["items"][0]["id"]
    url = BASE + "group/" + wid
    assert (await save(client, url, COLLECTIVE)).status_code == 200
    _, actual = await room.choose(83911, ("" if poll else MENTION) + "这是我的画", PASS, poll=poll)
    assert actual.count(COLLECTIVE) == 1 and all(COLLECTIVE not in raw for raw in room.outside)
    _, other = await room.choose(83912, MENTION + "另一张", PASS, group="100200399")
    assert COLLECTIVE not in other
    async with session_scope() as db:
        w = await db.get_one(Window, wid)
        args = dict(actor_id=w.actor_id, window_id=wid, subject_id=None, group=True)
        assert await background(db, **args)
        db.add(ConnectorInstance(scope="onebot", instance_id="another", display_name="同群另一账号"))
        await db.flush()
        w.origin_instance_id = "another"
        assert not await background(db, **args)
        await db.rollback()
    assert (await save(client, url)).status_code == 200
    _, cleared = await room.choose(83913, MENTION + "最后一张", PASS)
    assert COLLECTIVE not in cleared


async def test_setting_does_not_block_independent_revision(logged_in, extractor):
    import json

    from ling import worker
    from tests.integration.test_relationship_reflection import _packet

    client = logged_in.client
    wid = (await client.post("/v1/sessions", json={"title": "看草稿"})).json()["session_id"]
    url = BASE + "person/" + logged_in.subject_id
    assert (await save(client, url, RELATION, IMPRESSION)).status_code == 200
    packet = await _packet(logged_in, wid, "这次我只想和你分享，不想改图。")
    extractor.answer = json.dumps([{"relationship": {"view": "这次只听她分享。"}}], ensure_ascii=False)
    await worker.handle_memory_extract(packet)
    assert (await save(client, url)).status_code == 200
    api = "/v1/relationship/reflections"
    [scope] = (await client.get(api)).json()["scopes"]
    detail = (await client.get(api + "/" + scope["scope_id"])).json()
    assert detail["current"]["nodes"][0]["text"] == "这次只听她分享。"
    assert RELATION not in str(detail) and IMPRESSION not in str(detail)


async def test_author_background_only_reaches_the_selected_contact(logged_in, monkeypatch):
    from ling import worker
    from tests.integration.test_scheduled_contact import (
        START,
        _clock,
        _plan,
        _prepare,
        _sent,
        _slot,
    )

    router = await _prepare(logged_in, monkeypatch)
    assert (await save(logged_in.client, BASE + "person/friend", RELATION)).status_code == 200
    # The original fixture chooses by the retired note. Select a contact
    # using the remaining independent card, without relying on that hint.
    def choose(snapshot, people):
        friend = next(key for key, card in people.items() if "甲的特别印象" not in str(card))
        return {"segments": [_slot(START, "想问问挑杯子的诀窍", friend)]}

    router.schedule = choose
    await _plan()
    assert RELATION not in str(router.plans) and "会挑杯子" not in str(router.plans)
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    assert RELATION in str(router.drafts)
    assert (await save(logged_in.client, BASE + "person/friend")).status_code == 200
    await worker.handle_proactive_dispatch({})
    assert not await _sent()


async def test_private_choice_and_explicit_review_use_distinct_material(exchange):
    from ling.kernel.autonomy import AutonomyTurnService, make_situation_reader
    from tests.integration.test_autonomy_choice import _Config, _private
    from tests.integration.test_exchange_reflection import (
        SUBJECT,
        VIEW,
        configure,
        current_note,
        drain,
        extract,
    )

    env, wid, model = exchange
    await configure(env, "explicit")
    url = BASE + "person/" + env.subject_id
    assert (await save(env.client, url, RELATION, IMPRESSION)).status_code == 200
    async with session_scope() as db:
        service = AutonomyTurnService(
            router=model, config_reader=_Config(),
            situation_reader=make_situation_reader(
                db, actor_id=env.settings.actor_id, window_id=wid, subject_id=env.subject_id,
                persona_id=env.settings.persona_id,
            ),
        )
        await service.choose(_private(), text="又写了几行")
    assert model.prompts[-1][1].count(RELATION) == 1
    await extract(env, wid)
    assert (await save(env.client, url)).status_code == 200
    await drain()
    assert VIEW in await current_note(env, wid)
    [prompt] = [p for role, p in model.prompts if role == "reflection"]
    assert SUBJECT in prompt and RELATION not in prompt and model.reply not in prompt
    assert "选择沉默" not in prompt


async def test_late_web_response_cannot_escape_after_edit(exchange):
    from sqlalchemy import select

    from ling.infra.models import Message
    from tests.integration.test_memory_pipeline import _send

    env, wid, model = exchange
    model.block = "dialogue.fast"
    model.resume.clear()
    url = BASE + "person/" + env.subject_id
    assert (await save(env.client, url, RELATION)).status_code == 200
    task = asyncio.create_task(_send(env.client, wid, "我的画怎么样"))
    try:
        await asyncio.wait_for(model.read.wait(), 10)
        assert RELATION in model.prompts[-1][1]
        assert (await asyncio.wait_for(save(env.client, url), 5)).status_code == 200
    finally:
        model.resume.set()
        events = await task
    assert model.reply not in str(events)
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id).where(
            Message.window_id == wid, Message.role == "actor", Message.state == "completed",
            Message.text == model.reply,
        ))


async def test_focused_group_model_only_sees_its_own_background(room):
    from types import SimpleNamespace

    from ling.domains.conversation.service import ConversationService
    from ling.kernel.group_focus import make_focused_chooser
    from ling.models.router import StreamOutcome
    from ling.ports.model import ModelChunk

    await _configure(room)
    await room.choose(83920, MENTION + "看画？", PASS)
    env = room.env
    wid = (await env.client.get(GROUPS)).json()["items"][0]["id"]
    assert (await save(env.client, BASE + "group/" + wid, COLLECTIVE)).status_code == 200
    assert (await save(env.client, BASE + "person/" + env.subject_id, RELATION)).status_code == 200
    prompts = []

    class Router:
        async def stream(self, config, *, messages, **kwargs):
            prompts.append(str([m.content for m in messages]))
            text = '{"action":"pass"}'
            yield ModelChunk(delta=text, done=True, finish_reason="stop"), StreamOutcome(text=text)

    async with session_scope() as db:
        conversation = ConversationService(db, actor_id=env.settings.actor_id)
        candidate = await conversation.add_message(wid, role="user", text="看看这张", sender_subject_id=env.subject_id)
        chooser = make_focused_chooser(
            session=db, window_id=wid, router=Router(), persona_id=None,
            config=SimpleNamespace(dialogue=SimpleNamespace(group_turn_budget=3)),
        )
        await chooser([candidate], {})
    [prompt] = prompts
    assert prompt.count(COLLECTIVE) == 1 and RELATION not in prompt


@pytest.mark.parametrize("change", [False, True])
async def test_author_background_rechecked_between_decision_and_draft(logged_in, monkeypatch, change):
    from sqlalchemy import select

    from ling import worker
    from ling.infra.models import Message
    from tests.integration.test_autonomous_agenda_contact import ContactRouter, _window
    from tests.integration.test_scheduled_contact import START, _clock, _sent

    await _window(logged_in, monkeypatch)
    url = BASE + "person/friend"
    assert (await save(logged_in.client, url, RELATION)).status_code == 200

    async def edit():
        assert (await save(logged_in.client, url)).status_code == 200

    router = ContactRouter(on_decision=edit if change else None)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert RELATION in str(router.requests[0])
    if change:
        assert len(router.requests) == 1 and not await _sent()
    else:
        assert RELATION in str(router.requests[1])
        assert await _sent()
        async with session_scope() as db:
            refs = await db.scalar(select(Message.context_sources).where(
                Message.window_id == "b", Message.role == "actor",
            ))
        assert any(r.startswith("relationship_setting:") for r in refs)


def test_under_budget_pressure_drop_whole_author_note_before_a_correction(monkeypatch):
    from ling.contracts.v1 import ContextContribution, Origin, Visibility
    from ling.kernel import context

    clarification = ContextContribution(
        lane="relationship", text="这次只想分享", token_budget=1200,
        visibility=Visibility.subject_private, origin=Origin.user_statement,
    )
    note = clarification.model_copy(update={
        "source_event_ids": ["relationship_setting:old"], "text": "会打趣，谈家事时除外",
    })
    limit = len(clarification.text)
    monkeypatch.setattr(context, "_total_soft_hard", lambda: (limit, limit))
    assert context._apply_total_budget([clarification, note], {}) == [clarification]


async def _legacy_route(env, *, group):
    from ling.infra.models import ConnectorInstance, Window

    async with session_scope() as db:
        if not await db.get(ConnectorInstance, ("onebot", "default")):
            db.add(ConnectorInstance(scope="onebot", instance_id="default", display_name="画室账号"))
            await db.flush()
        db.add(Window(
            id="legacy-route", subject_id=env.subject_id, actor_id=env.settings.actor_id,
            persona_id=env.settings.persona_id or "ling", channel="onebot",
            visibility="group_scope" if group else "subject_private",
            origin_status="known", origin_scope="onebot", origin_instance_id="default",
            connector_window_ref="qq:group:100200300" if group else "qq:private:100200300",
            platform_account_ref=None,
        ))
    return dict(actor_id=env.settings.actor_id, window_id="legacy-route", subject_id=env.subject_id, group=group)


@pytest.mark.parametrize("withdrawal", ["revoked", "expired"])
async def test_rebind_needs_a_fresh_cross_device_grant(logged_in, withdrawal):
    from datetime import timedelta

    from sqlalchemy import update as sql_update

    from ling.domains.awareness.service import AwarenessService, IsolationMode
    from ling.domains.consent.service import ConsentService
    from ling.infra.models import ConsentRule, utcnow
    from ling.kernel.relationship_setting import background

    env = logged_in
    route = await _legacy_route(env, group=False)

    async def bind():
        response = await env.client.post("/v1/accounts/bind", json={
            "connector_instance": "qq", "external_account_id": "100200300", "proof": "proven",
        })
        assert response.status_code == 200
        return response.json()["account_id"]

    scope = "memory.cross_device"
    expiry = utcnow() + timedelta(days=1)

    async def record():
        result = (await env.client.get("/v1/consents")).json()
        return next(c for c in result["consents"] if c["scope"] == scope)

    account = await bind()
    async with session_scope() as db:
        await ConsentService(db).grant(subject_id=env.subject_id, scope=scope, valid_until=expiry, note="画室")
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.continuous)
    assert (await save(env.client, BASE + "person/" + env.subject_id, RELATION)).status_code == 200
    async with session_scope() as db:
        before = await background(db, **route)
        assert before and RELATION in before.text
    prior = await record()
    assert not prior.get("needs_reconfirmation")
    assert (await env.client.delete("/v1/accounts/" + account)).status_code == 200
    async with session_scope() as db:
        assert not await background(db, **route)
    assert await bind() == account
    async with session_scope() as db:
        assert not await background(db, **route)
    pending = await record()
    assert pending["granted"] and pending["needs_reconfirmation"]
    body = dict(scope=scope, granted=True, renew_revision=pending["revision"])
    assert (await env.client.put("/v1/consents", json=body)).status_code == 200
    renewed = await record()
    assert not renewed.get("needs_reconfirmation")
    assert renewed["valid_until"] == prior["valid_until"] and renewed["note"] == "画室"
    assert (await env.client.put("/v1/consents", json=body)).status_code == 409
    async with session_scope() as db:
        after = await background(db, **route)
        assert after and after.source != before.source and RELATION in after.text
    assert (await env.client.delete("/v1/accounts/" + account)).status_code == 200
    assert await bind() == account
    body["renew_revision"] = (await record())["revision"]
    if withdrawal == "revoked":
        assert (await env.client.put("/v1/consents", json=dict(scope=scope, granted=False))).status_code == 200
    else:
        # Expiry, unlike revocation, leaves the revision and grant flag untouched.
        async with session_scope() as db:
            await db.execute(sql_update(ConsentRule).where(
                ConsentRule.subject_id == env.subject_id, ConsentRule.scope == scope,
            ).values(valid_until=utcnow() - timedelta(seconds=1)))
    ended = await record()
    assert not ended.get("needs_reconfirmation")
    assert ended["granted"] == (withdrawal == "expired")
    if withdrawal == "expired":
        assert ended["revision"] == body["renew_revision"]
    assert (await env.client.put("/v1/consents", json=body)).status_code == 409
    assert (await record()) == ended


async def test_group_receiver_epoch_separates_existing_settings_and_unsaved_drafts(logged_in):
    from ling.infra.models import OneBotRecoveryReceiver, utcnow
    from ling.infra.onebot_identity import account_digest
    from ling.kernel.relationship_setting import background

    env = logged_in
    route = await _legacy_route(env, group=True)
    key = (env.settings.actor_id, "default")
    async with session_scope() as db:
        db.add(OneBotRecoveryReceiver(
            actor_id=key[0], instance_id=key[1], owner_subject_id=env.subject_id,
            account_digest=account_digest("10001"), epoch=1, updated_at=utcnow(),
        ))
    url = BASE + "group/legacy-route"
    response = await save(env.client, url, COLLECTIVE)
    assert response.status_code == 200
    async with session_scope() as db:
        assert await background(db, **route)
        receiver = await db.get_one(OneBotRecoveryReceiver, key)
        receiver.epoch += 1
        receiver.account_digest = account_digest("10002")
    async with session_scope() as db:
        assert not await background(db, **route)
    assert (await save(env.client, url, "旧草稿", revision=response.json()["revision"])).status_code == 409
    fresh = (await env.client.get(url)).json()
    assert fresh["relationship"] == "" and fresh["revision"] != response.json()["revision"]
    assert (await save(env.client, url, "第二个画室", revision=fresh["revision"])).status_code == 200
    async with session_scope() as db:
        current = await background(db, **route)
        assert current and "第二个画室" in current.text and COLLECTIVE not in current.text
        receiver = await db.get_one(OneBotRecoveryReceiver, key)
        receiver.epoch += 1
    async with session_scope() as db:
        assert not await background(db, **route)
