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
from ling.infra.models import ActorAccount, ConnectorInstance, GroupArrival, Message, utcnow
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


async def _in(env, bot, number, text="在河边等你", *, sender=23001, at=None, instance=None):
    second = bot.configured_account_id == "100002"
    body = json.loads(_event_body(
        message_type="group", sub_type="normal", group_id=97888, user_id=sender,
        message_id=number, self_id=int(bot.configured_account_id), message=text, raw_message=text,
        time=int((at or utcnow()).timestamp()),
    ))
    result = await process_inbound_payload(
        env.app, bot, body, trusted_instance_key=("onebot", instance or ("other" if second else "default")),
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


@pytest.mark.parametrize("first_is_other", [False, True])
async def test_first_receipt_on_another_account_does_not_cancel_the_active_reader(logged_in, first_is_other):
    from tests.integration.test_platform_window_identity import _install_slots

    env = logged_in
    await _install_slots()
    first, _ = _bot(first_is_other)
    second, _ = _bot(not first_is_other)
    # No group window exists until the first bot actually receives something.
    assert (await _in(env, first, 401))["decision"] == "deferred_attention"
    async with session_scope() as db:
        arrival = (await db.scalars(select(GroupArrival))).one()
        gid, chosen, mid = arrival.group_id, arrival.window_id, arrival.message_id
        assert mid and await permitted(db, chosen, source_id=mid)
    assert (await _in(env, second, 402))["decision"] == "record_only"
    async with session_scope() as db:
        assert await permitted(db, chosen, source_id=mid)
        assert list(await db.scalars(select(Message.id).where(eligible()))) == [mid]
        mirror = (await db.scalars(select(GroupArrival).where(GroupArrival.window_id != chosen))).one()
        assert not mirror.admitted
    details = (await env.client.get(f"/v1/groups/{gid}")).json()
    assert details["primary"] == chosen
    summary = next(row for row in (await env.client.get("/v1/sessions")).json()["sessions"] if row.get("group_id") == gid)
    assert summary["session_id"] == chosen and summary["unread_count"] == 1
    assert summary["message_count"] == 2
    # Making a real change must still invalidate the initial reader.
    await _change(env, gid, mirror.window_id)
    async with session_scope() as db:
        assert not await permitted(db, chosen, source_id=mid)
        assert not await db.scalar(select(Message.id).where(eligible(), Message.id == mid))


async def _three(env, monkeypatch, *, last_account="100003"):
    from tests.integration.test_platform_window_identity import _install_slots

    await _install_slots()
    async with session_scope() as db:
        db.add(ConnectorInstance(scope="onebot", instance_id="third", display_name="三号", enabled=True))
    fake = FakeOneBot()
    last = OneBotV11Connector(
        replace(CFG, self_id=last_account, instance_id="third"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
    )
    group = {"default": _bot(False), "other": _bot(True), "third": (last, fake)}
    runtime = env.app.state.connector_runtime
    for key, (bot, _) in group.items():
        bot._ling_instance_key = ("onebot", key)
        bot._ling_config_generation = 0
        monkeypatch.setitem(runtime._instances, ("onebot", key), {"onebot_connector": bot})
    assert (await _in(env, group["default"][0], 500))["decision"] == "deferred_attention"
    return group


@pytest.mark.parametrize("order", [("third", "default", "other"), ("other", "third", "default")])
async def test_only_one_addressed_secondary_even_at_first_receipt(logged_in, monkeypatch, order):
    env = logged_in
    bots = await _three(env, monkeypatch)
    text = "[CQ:at,qq=100003][CQ:at,qq=100002] 你们好"
    for i, key in enumerate(order):
        answer = await _in(env, bots[key][0], 510 + i, text, instance=key)
        assert (answer["decision"] != "record_only") == (key == "other"), answer
    assert {key for key, (_, fake) in bots.items()
            for item in fake.sent if item["action"] == "send_group_msg"} == {"other"}
    async with session_scope() as db:
        copies = list(await db.scalars(select(GroupArrival).where(GroupArrival.native_id != "500")))
        assert len(copies) == 3 and sum(item.admitted for item in copies) == 1
        (await db.get_one(ConnectorInstance, ("onebot", "other"))).enabled = False
    # The old higher-ranked route is no longer usable. Do not silence a named, eligible receiver.
    next_answer = await _in(env, bots["third"][0], 520, text, instance="third")
    assert next_answer["decision"] != "record_only", next_answer


async def test_one_named_account_on_two_live_instances_has_one_handler(logged_in, monkeypatch):
    env = logged_in
    bots = await _three(env, monkeypatch, last_account="100002")
    text = "[CQ:at,qq=100002] 今天见"
    late = await _in(env, bots["third"][0], 551, text, instance="third")
    early = await _in(env, bots["other"][0], 552, text, instance="other")
    assert late["decision"] == "record_only"
    assert early["decision"] != "record_only"
    assert {key for key, (_, fake) in bots.items()
            for item in fake.sent if item["action"] == "send_group_msg"} == {"other"}


@pytest.mark.parametrize("state", ["disabled", "held", "replaced"])
async def test_unusable_unseen_receiver_does_not_block_another_addressee(logged_in, monkeypatch, state):
    from ling.infra.models import ConnectorConfigHead, GroupIdentity

    env = logged_in
    bots = await _three(env, monkeypatch)
    async with session_scope() as db:
        if state == "disabled":
            (await db.get_one(ConnectorInstance, ("onebot", "other"))).enabled = False
        elif state == "held":
            group = (await db.scalars(select(GroupIdentity))).one()
            group.settings = {**(group.settings or {}), "held_instances": ["other"]}
        else:
            await db.merge(ConnectorConfigHead(scope="onebot", instance_id="other", generation=1))
    text = "[CQ:at,qq=100002][CQ:at,qq=100003] 看到了吗"
    result = await _in(env, bots["third"][0], 530, text, instance="third")
    assert result["decision"] != "record_only", result
    assert any(msg["action"] == "send_group_msg" for msg in bots["third"][1].sent)


async def test_new_mirror_cannot_hide_replacement_of_an_existing_generation(logged_in):
    from ling.infra.models import ConnectorConfigHead
    from tests.integration.test_platform_window_identity import _install_slots

    env = logged_in
    await _install_slots()
    first, _ = _bot(False)
    second, _ = _bot(True)
    assert (await _in(env, first, 600))["decision"] == "deferred_attention"
    async with session_scope() as db:
        arrival = (await db.scalars(select(GroupArrival))).one()
        wid, mid = arrival.window_id, arrival.message_id
        head = await db.get(ConnectorConfigHead, ("onebot", "default"))
        if head is None:
            db.add(ConnectorConfigHead(scope="onebot", instance_id="default", generation=1))
        else:
            head.generation += 1
    assert (await _in(env, second, 601))["decision"] == "record_only"
    async with session_scope() as db:
        assert mid and not await permitted(db, wid, source_id=mid)
        assert not await db.scalar(select(Message.id).where(eligible(), Message.id == mid))
