"""Two active OneBot accounts, one audience. No cross-account message_id assumption."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from sqlalchemy import func, select

from ling.infra.db import session_scope
from ling.infra.group_budget import participation_counts, reserve_turn, settle_turn
from ling.infra.group_routing import eligible, permitted
from ling.infra.models import ActorAccount, GroupArrival, Message, utcnow
from ling.kernel.inbound_intake import process_inbound_payload
from tests.integration.test_group_directory import _pair
from tests.integration.test_onebot_loop import CFG, FakeOneBot, _event_body

pytestmark = pytest.mark.w0_web


def _bot(second):
    fake = FakeOneBot()
    config = replace(CFG, self_id="100002" if second else "100001",
                     instance_id="second" if second else "onebot-loop")
    bot = OneBotV11Connector(config, http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
    return bot, fake


async def _in(env, bot, number, text="在河边等你", *, sender=23001, at=None):
    second = bot.configured_account_id == "100002"
    body = json.loads(_event_body(
        message_type="group", sub_type="normal", group_id=97888, user_id=sender,
        message_id=number, self_id=int(bot.configured_account_id), message=text, raw_message=text,
        time=int((at or utcnow()).timestamp()),
    ))
    result = await process_inbound_payload(
        env.app, bot, body, trusted_instance_key=("onebot", "other" if second else "default"),
    )
    assert result["accepted"], result
    return result


async def _change(env, gid, wid, *, paused=False):
    ref = f"/v1/groups/{gid}"
    detail = (await env.client.get(ref)).json()
    response = await env.client.put(ref + "/participation", json={
        "primary": wid, "paused": paused, "revision": detail["revision"],
    })
    assert response.status_code == 200, response.text
    return response.json()


async def test_secondary_and_associated_receipts_skip_identity_learning_and_poll(logged_in):
    env = logged_in
    gid, a, b = await _pair(env)
    first, sender = _bot(False)
    second, mirror = _bot(True)
    copy = await _in(env, second, 88)
    assert copy["decision"] == "record_only", copy
    echo = await _in(env, second, 89, "[CQ:at,qq=100002] 在吗", sender=100001)
    assert echo["decision"] == "record_only", echo
    async with session_scope() as db:
        assert not await db.scalar(select(ActorAccount).where(
            ActorAccount.external_account_id.in_(["100001", "23001"]),
        ))
        receipts = list(await db.scalars(select(GroupArrival).order_by(GroupArrival.native_id)))
        assert [r.reason for r in receipts] == ["secondary", "associated_sender"]
        assert all(r.message_id and r.window_id == b and not r.admitted for r in receipts)
        assert all(m.recovery_record_only for m in await db.scalars(select(Message).where(Message.window_id == b)))
    assert (await _in(env, first, 88))["decision"] == "deferred_attention"
    assert (await _in(env, first, 90))["decision"] == "deferred_attention"
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(Message).where(eligible(), Message.window_id == a)) == 2
        assert not await db.scalar(select(Message.id).where(eligible(), Message.window_id == b))
    rows = (await env.client.get("/v1/sessions")).json()["sessions"]
    group = next(r for r in rows if r.get("group_id") == gid)
    assert group["message_count"] == 4 and group["unread_count"] == 2, group
    assert not sender.sent and not mirror.sent


async def test_mentions_choose_only_an_addressee_and_override_quote(logged_in):
    env = logged_in
    _, a, b = await _pair(env)
    first, sender = _bot(False)
    second, mirror = _bot(True)
    text = "[CQ:reply,id=987][CQ:at,qq=100002] 看到了吗"
    assert (await _in(env, first, 91, text))["decision"] == "record_only"
    answer = await _in(env, second, 91, text)
    assert answer["decision"] != "record_only", answer
    assert [r for r in mirror.sent if r["action"] == "send_group_msg"], answer
    assert not [r for r in sender.sent if r["action"] == "send_group_msg"]
    both = "[CQ:at,qq=100002][CQ:at,qq=100001] 还有谁"
    assert (await _in(env, second, 92, both))["decision"] == "record_only"
    assert (await _in(env, first, 92, both))["decision"] != "record_only"
    assert (await _in(env, first, 93, "[CQ:reply,id=990] 找你"))["decision"] == "record_only"
    async with session_scope() as db:
        answered = sorted((r.native_id, r.window_id) for r in await db.scalars(
            select(GroupArrival).where(GroupArrival.admitted),
        ))
        assert answered == [("91", b), ("92", a)]


async def test_handoff_stops_old_dispatch_and_never_revives_a_delayed_event(logged_in):
    env = logged_in
    gid, a, b = await _pair(env)
    first, _ = _bot(False)
    second, _ = _bot(True)
    assert (await _in(env, first, 100))["decision"] == "deferred_attention"
    async with session_scope() as db:
        old = await db.scalar(select(GroupArrival.message_id).where(GroupArrival.window_id == a))
        assert old and await permitted(db, a, source_id=old)
    assert (await _change(env, gid, b))["primary"] == b
    async with session_scope() as db:
        assert not await permitted(db, a, source_id=old)
        assert not await db.scalar(select(Message.id).where(eligible(), Message.id == old))
        assert not await permitted(db, a, proactive=True) and await permitted(db, b, proactive=True)
    assert (await _in(env, second, 101, at=utcnow()-timedelta(minutes=1)))["decision"] == "record_only"
    assert (await _in(env, second, 102, at=utcnow()+timedelta(seconds=1)))["decision"] == "deferred_attention"
    assert (await _change(env, gid, b, paused=True))["paused"]
    assert (await _in(env, first, 103, "[CQ:at,qq=100001] 在吗"))["decision"] == "record_only"
    assert not (await _change(env, gid, a))["paused"]
    async with session_scope() as db:
        assert not await permitted(db, a, source_id=old)
        assert not await db.scalar(select(Message.id).where(eligible(), Message.window_id.in_([a,b])))


async def test_group_turn_slots_survive_handoff_and_concurrent_reservations(logged_in):
    env = logged_in
    gid, a, b = await _pair(env)

    async def reserve(wid, turn):
        async with session_scope() as db:
            return await reserve_turn(db, wid, turn, limit=1)

    assert await reserve(a, "first")
    await _change(env, gid, b)
    assert not await reserve(b, "second")
    async with session_scope() as db:
        assert (await participation_counts(db, b)).pending == 1
        await settle_turn(db, a, "first", confirmed=2, uncertain=False)
    async with session_scope() as db:
        counts = await participation_counts(db, b)
        assert (counts.turns, counts.parts, counts.pending) == (1, 2, 0)
        assert not await reserve_turn(db, a, "stale", limit="unlimited", exempt=True)
        assert await reserve_turn(db, b, "named", limit=1, exempt=True)
    async with session_scope() as db:
        assert (await participation_counts(db, a)).occupied == 2
    assert not any(await asyncio.gather(reserve(b, "race1"), reserve(b, "race2")))
