"""A real QQ silence can change tomorrow's local choice without authorizing group disclosure."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    OutboxEvent,
    RelationshipEvent,
    SessionPolicyRow,
    Subject,
    Window,
    utcnow,
)
from ling.kernel import exchange_reflection as job
from ling.kernel import relationship_review as review
from ling.models.router import StreamOutcome
from ling.ports.config import MemoryPolicy
from ling.ports.model import ModelChunk
from tests.integration.test_exchange_reflection import drain, status
from tests.integration.test_group_participation_acceptance import LISTEN, MENTION, PASS
from tests.integration.test_group_participation_acceptance import room as room  # noqa: F401
from tests.integration.test_relationship_revisions import _choice_prompt
from tests.integration.test_speech_routes import read, save
from tests.integration.test_tools_turn_wiring import _draft, _publish

pytestmark = pytest.mark.w0_web

MESSAGE = "我们在试两种不同的风扇。"
FIRST = "我在这里慢慢听别人比较，反而能发现新问题。"
REVISED = "我想参与这种一起做实验的讨论。"


async def _configure(room, *, shared="enabled", enabled=True, limit=3):
    await room.configure(debug=False)
    await _publish(room.env, await _draft(room.env, {"memory": {"shared_events": shared}}))
    client = room.env.client
    published = await save(
        client, await read(client),
        profiles=[{"profile": "reflection", "mode": "fixed", "enabled": enabled,
                   "provider_id": "fixture", "model_id": "fixture-chat"}],
        model_routing={"reflection_daily_limit": limit},
    )
    assert published["model_routing"]["reflection_daily_limit"] == limit


async def _drain(monkeypatch, answer, *, expected="revise"):
    prompts = []

    class Reconsider:
        async def stream(self, config, *, profile, messages, **kwargs):
            assert profile == "reflection" and not kwargs.get("tools")
            prompts.append("\n".join(m.content or "" for m in messages))
            text = json.dumps(answer, ensure_ascii=False)
            yield ModelChunk(delta=text), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text, finish_reason="stop")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", Reconsider())
        claim = await drain()
    assert await status(claim.payload["turn_id"]) == expected
    assert MESSAGE not in str(claim.payload) and LISTEN not in str(claim.payload)
    return claim.payload, prompts


@pytest.mark.parametrize("poll", [False, True])
async def test_observed_silence_changes_later_choice_only_for_original_audience(room, monkeypatch, poll):
    """Both signed entry points must enqueue. The next local choice sees a revisable group view only."""
    await _configure(room)
    answer = PASS + "<<<TOPIC_NOTE>>>" + LISTEN + "<<<TOPIC_NOTE/>>>"
    await room.choose(81201, ("" if poll else MENTION) + MESSAGE, answer, poll=poll)
    payload, prompts = await _drain(monkeypatch, {"group_relationship": FIRST})
    assert payload["poll"] is poll
    [reflection] = prompts
    assert MESSAGE in reflection and "选择沉默" in reflection and LISTEN not in reflection
    assert not room.peer.attempts
    wid, sid, mid = payload["window_id"], payload["subject_id"], payload["source_id"]
    async with session_scope() as db:
        source = await db.get_one(Message, mid)
        assert source.attention_state == "seen" and source.sender_subject_id == sid
        assert not await db.scalar(select(Message.id).where(Message.role == "actor", Message.text != ""))
        [event] = list(await db.scalars(select(RelationshipEvent).where(
            RelationshipEvent.kind.in_(("group_view", "subjective_view")),
        )))
        assert event.kind == "group_view" and event.subject_id == wid
        assert FIRST in event.note and LISTEN not in event.note
        assert {"reason:observed_silence", f"message:{mid}", f"poll:{mid}"} <= set(event.source_event_ids)
        window = await db.get_one(Window, wid)
        # Expressing a derivative still requires the original's audience proof.
        args = dict(window=window, subject_id=sid, group=True, persona_id=room.env.settings.persona_id,
                    policy=MemoryPolicy(shared_events="enabled"))
        hidden = await review.current(db, **args, group_sources=frozenset({"different-message"}))
        visible = await review.current(db, **args, group_sources=frozenset({mid}))
        assert hidden and not hidden.note and visible and FIRST in visible.note
        async def choice(subject, shared="enabled"):
            return await review.choice_notes(
                db, actor_id=window.actor_id, window_id=wid, subject_id=subject, persona_id=room.env.settings.persona_id,
                group_policy=MemoryPolicy(shared_events=shared),
            )

        assert await choice(sid) == ("", event.note)
        assert await choice(sid, "off") == ("", "")
        db.add(Subject(id="another-member", display_name="同群成员", trust_level="known"))
        assert await choice("another-member") == ("", event.note)
        focus = dict(window=window, speakers={sid, "another-member"}, sources=frozenset({mid}),
                     policy=MemoryPolicy(shared_events="enabled"), persona_id=room.env.settings.persona_id)
        assert FIRST in await review.focused_group_note(db, **focus)
        db.add(SessionPolicyRow(subject_id="another-member", mode="sealed"))
        assert await choice("another-member") == ("", "")
        assert not await review.focused_group_note(db, **focus)
    tomorrow = utcnow() + timedelta(days=1)
    monkeypatch.setattr(review, "utcnow", lambda: tomorrow)
    before = await _choice_prompt(room.env, wid, sid)
    assert FIRST in before and REVISED not in before
    _, native = await room.choose(81202, MENTION + "后来换成一大一小的风扇了。", PASS)
    assert FIRST in native and REVISED not in native
    _, revised = await _drain(monkeypatch, {"group_relationship": REVISED})
    assert FIRST in revised[0] and LISTEN not in revised[0]
    after = await _choice_prompt(room.env, wid, sid)
    assert REVISED in after and FIRST not in after
    _, outside = await room.choose(81203, MENTION + MESSAGE, PASS, group="88889")
    assert REVISED not in outside and FIRST not in outside
    async with session_scope() as db:
        other = (await db.scalars(select(Window.id).where(Window.channel == "onebot", Window.id != wid))).one()
    elsewhere = await _choice_prompt(room.env, other, sid)
    assert REVISED not in elsewhere and FIRST not in elsewhere
    async with session_scope() as db:
        (await db.get_one(Message, mid)).retracted_at = utcnow()
    withdrawn = await _choice_prompt(room.env, wid, sid)
    assert REVISED not in withdrawn and FIRST not in withdrawn
    assert not room.peer.attempts


@pytest.mark.parametrize("options", [{"shared": "off"}, {"shared": "shadow"}, {"enabled": False}, {"limit": 0}])
async def test_silence_has_no_implicit_grant(room, options):
    await _configure(room, **options)
    result, _ = await room.choose(81204, MENTION + MESSAGE, PASS)
    assert result["decision"] == "silence" and not room.peer.attempts
    assert await worker.claim_next_outbox_event(only_topic=job.TOPIC) is None


@pytest.mark.parametrize("change", ["unseen", "retracted", "identity", "forgotten", "profile", "lookup"])
async def test_no_revived_authority_or_personal_write(room, monkeypatch, change):
    await _configure(room)
    await room.choose(81205, MENTION + MESSAGE, PASS)
    async with session_scope() as db:
        payload = (await db.scalars(select(OutboxEvent.payload).where(OutboxEvent.topic == job.TOPIC))).one()
        source = await db.get_one(Message, payload["source_id"])
        if change == "unseen":
            source.attention_state = "unseen"
        elif change == "retracted":
            source.retracted_at = utcnow()
        elif change == "identity":
            (await db.get_one(Window, source.window_id)).platform_account_ref = "100200310"
        elif change == "forgotten":
            (await db.get_one(Subject, payload["subject_id"])).forget_generation += 1
    if change == "forgotten":
        # The existing forget fence may discard this outbox row before a handler is invoked.
        if claim := await worker.claim_next_outbox_event(only_topic=job.TOPIC):
            await worker._run_claim(claim)
    else:
        invalid = change in {"lookup", "profile"}
        answer = {"outcome": "lookup", "query": "其他内容"} if change == "lookup" else {"reflection": FIRST}
        _, prompts = await _drain(monkeypatch, answer, expected="invalid" if invalid else "stale")
        assert len(prompts) == int(invalid)
    async with session_scope() as db:
        assert not await db.scalar(select(RelationshipEvent.id).where(
            RelationshipEvent.kind.in_(("subjective_view", "group_view")),
        ))


async def test_role_can_explicitly_clear_its_group_view_without_resurrecting_a_prior_version(room, monkeypatch):
    await _configure(room)
    await room.choose(81206, MENTION + MESSAGE, PASS)
    payload, _ = await _drain(monkeypatch, {"group_relationship": FIRST})
    wid, sid = payload["window_id"], payload["subject_id"]
    assert FIRST in await _choice_prompt(room.env, wid, sid)
    await room.choose(81207, MENTION + "风扇测试结束了。", PASS)
    _, prompts = await _drain(monkeypatch, {"group_relationship": {}})
    assert FIRST in prompts[0]
    async with session_scope() as db:
        window = await db.get_one(Window, wid)
        notes = list(await db.scalars(review.events(window, sid, group=True)))
        assert notes[0].note == "{}" and FIRST in notes[1].note
    assert FIRST not in await _choice_prompt(room.env, wid, sid)
    assert not room.peer.attempts


@pytest.mark.parametrize("poll", [False, True])
async def test_owner_advice_has_one_window_and_no_implied_experience(room, poll):
    await _configure(room)
    if poll:
        assert (await room.offer(83701, "一起看画？"))["decision"] == "deferred_attention"
    else:
        await room.choose(83701, MENTION + "一起看画？", PASS)
    client = room.env.client
    account = (await client.get("/v1/group-culture/groups")).json()[0]["accounts"][0]
    wid = account["session_id"]
    path = f"/v1/group-culture/windows/{wid}/advice"
    initial = (await client.get(path)).json()
    assert initial == {"instance_id": "default", "text": "", "revision": None}
    note = "大家经常把过程图分几次发完。"
    body = {**initial, "text": note}
    assert (await client.put(path, json=body, headers={"Origin": "https://untrusted.test"})).status_code == 403
    saved = await client.put(path, json=body)
    assert saved.status_code == 200, saved.text
    assert (await client.put(path, json=body)).status_code == 409
    _, prompt = await room.choose(83702, ("" if poll else MENTION) + "我的画。", PASS, poll=poll)
    assert prompt.count(note) == 1 and "用户补充的本群背景" in prompt
    assert not any(note in raw for raw in room.outside)
    _, other = await room.choose(83703, MENTION + "另一张画。", PASS, group="100200399")
    assert note not in other
    async with session_scope() as db:
        from ling.domains.memory.group_advice import read_advice

        group = await db.get_one(Window, wid)
        assert (await read_advice(db, group)).text == note
        from ling.infra.models import ConnectorInstance

        db.add(ConnectorInstance(scope="onebot", instance_id="other", display_name="另一个接收账号"))
        await db.flush()
        group.origin_instance_id = "other"
        assert await read_advice(db, group) is None
        await db.rollback()
    assert (await client.put(path, json={**saved.json(), "text": ""})).status_code == 200
    _, cleared = await room.choose(83704, MENTION + "请看最后这张。", PASS)
    assert note not in cleared
