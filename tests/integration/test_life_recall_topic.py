"""A slot can recall an earlier public remark without changing whom it belongs to."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import Message, Window, WorkRow
from ling.kernel import independent_activity
from tests.integration.test_life_association_worker import _line
from tests.integration.test_life_creation import private_days as private_days  # noqa: F401
from tests.integration.test_life_motives import motive_gap as motive_gap  # noqa: F401
from tests.integration.test_solitude import _desk, _start
from tests.integration.test_solitude import route as route  # noqa: F401
from tests.integration.test_work import Model, advance, get

pytestmark = pytest.mark.w0_web
BRIDGE = "我跟阿岚在落雨桥修琴，木匣上有一朵蔷薇。"
KITE = "站台上的红风筝落在屋檐下。"


async def _slot(e, route, title, decision):
    route.decision = decision
    await _start(e, route.now, title=title)
    event = await worker.claim_next_outbox_event(only_topic=independent_activity.CONSIDER)
    assert event and await worker._run_claim(event)
    return json.loads(route.last_observation)["本次可回想"]


async def test_topic_of_the_slot_can_bring_back_a_different_observed_source(
    logged_in, route, private_days,
):
    e = logged_in
    old = route.now - timedelta(days=3)
    mid = await _line(e, old, text=BRIDGE, seen=True)
    await _line(e, old + timedelta(hours=1), text=KITE, seen=True)
    for i in range(10):
        await _line(e, route.now - timedelta(minutes=i), text=f"新买的砚台 {i}", seen=True)

    # The same history, two different opportunities. Rest is always possible.
    first = await _slot(e, route, "看看站台上的红风筝", {"action": "rest"})
    assert first[0]["摘录"] == KITE
    async with session_scope() as db:
        assert await db.scalar(select(WorkRow.id)) is None
    route.now += timedelta(days=1)
    other = await _slot(e, route, "在落雨桥修琴", {"action": "work", "ref": "a1"})
    assert other[0]["摘录"] == BRIDGE and other[0]["id"] == "a1"
    assert other[0]["看到时间"] == old.isoformat()
    assert "对方" in other[0]["依据"]
    assert mid not in route.last_observation
    async with session_scope() as db:
        row = (await db.scalars(select(WorkRow))).one()
        wid = row.id
        assert row.source["inspiration"]["selected"] == "association:seen:" + mid
    model = Model(dict(action="write", text="雨落在木匣上。"))
    assert await advance(worker.get_settings(), model, clock=lambda: route.now)
    assert BRIDGE in model.inputs[0]["授权材料"] and KITE not in str(model.inputs)
    async with session_scope() as db:
        (await db.get_one(Message, mid)).retracted_at = route.now
    await get(e, wid, code=404)
    route.now += timedelta(days=1)
    await _slot(e, route, "在落雨桥修琴", {"action": "rest"})
    assert BRIDGE not in route.last_observation and wid not in route.last_observation


async def test_shared_words_cannot_replace_the_original_access_checks(logged_in, route, private_days):
    e = logged_in
    now = route.now
    eligible = await _line(e, now - timedelta(days=1), text=BRIDGE, seen=True)
    title = "阿岚在落雨桥修琴"
    await _line(e, now, text=title + "未读", seen=False)
    await _line(e, now, text=title + "私聊", seen=True, public=False)
    await _line(e, now - timedelta(days=15), text=title + "过期", seen=True)
    removed = await _line(e, now, text=title + "撤回", seen=True)
    indirect = await _line(e, now, text=title + "转述", seen=True)
    copied = await _line(e, now, text=title + "模拟", seen=True)
    reply = await _line(e, now, text=title + "引用", seen=True)
    unknown = await _line(e, now, text=title + "未知", seen=True)
    displayed = await _line(e, now, text=title + "附件说明", seen=True)
    attachments = [await _line(e, now, text=title + f"附图{i}", seen=True) for i in range(9)]
    async with session_scope() as db:
        direct = await db.get_one(Message, eligible)
        direct.context_sources = []
        direct.attachments_json = []
        (await db.get_one(Message, removed)).retracted_at = now
        (await db.get_one(Message, reply)).reply_to_message_id = removed
        (await db.get_one(Message, unknown)).sender_subject_id = None
        (await db.get_one(Message, displayed)).attachment_display = "照片"
        (await db.get_one(Message, indirect)).context_sources = ["message:" + removed]
        (await db.get_one(Message, copied)).origin = "simulated"
        for ident in attachments:
            (await db.get_one(Message, ident)).attachments_json = [{"kind": "image", "name": "a\x00b"}]
    cards = await _slot(e, route, title, {"action": "rest"})
    assert [card["摘录"] for card in cards] == [BRIDGE]


async def test_matching_public_source_can_coexist_with_own_work(logged_in, route, private_days):
    e = logged_in
    old = route.now - timedelta(days=1)
    await _line(e, old, text=BRIDGE, seen=True)
    # Words outside the excerpt must not outrank the visible part of the original.
    title = "木桥那次和落雨桥修琴"
    await _line(e, route.now, text="小" * 300 + title, seen=True)
    paths = _desk(e)
    cards = await _slot(e, route, title, {"action": "rest"})
    assert [card["摘录"] for card in cards] == [paths[0].read_text(), BRIDGE]


async def test_queued_public_source_can_go_private_before_request(logged_in, route, private_days):
    e = logged_in
    mid = await _line(e, route.now, text=BRIDGE, seen=True)
    attempts = []
    original = route.stream

    async def queued(*args, **kwargs):
        assert BRIDGE in kwargs["messages"][-1].content
        attempts.append("queued")
        async with session_scope() as db:
            msg = await db.get_one(Message, mid)
            (await db.get_one(Window, msg.window_id)).visibility = "subject_private"
        await kwargs["recheck_authorization"]()
        attempts.append("sent")
        async for item in original(*args, **kwargs):
            yield item

    route.stream = queued
    route.decision = {"action": "work", "ref": "a1"}
    await _start(e, route.now, title="在落雨桥修琴")
    event = await worker.claim_next_outbox_event(only_topic=independent_activity.CONSIDER)
    assert event and await worker._run_claim(event)
    assert attempts == ["queued"]
    async with session_scope() as db:
        assert await db.scalar(select(WorkRow.id)) is None
