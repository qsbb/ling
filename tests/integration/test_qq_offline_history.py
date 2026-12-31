"""Same-login history can fill a verified outage without replaying live intake."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from ling.infra.db import session_scope
from ling.infra.models import (
    IdempotencyKey,
    Message,
    MessageAttachment,
    OneBotConnection,
    Window,
    utcnow,
)
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE
from tests.integration.test_group_directory import _add
from tests.integration.test_onebot_gap import _counts, _row
from tests.integration.test_onebot_group_transfer import _two
from tests.integration.test_onebot_loop import QQ_USER, _bind, _event_body, _install, _post
from tests.integration.test_platform_attachment_timeline import PreviewBot

pytestmark = pytest.mark.w0_web


async def _outage(env, wid, now, *, previous="100002"):
    start = now - timedelta(seconds=180)
    old = await _add(env, wid, "此前已收", start)
    async with session_scope() as db:
        (await db.get_one(Window, wid)).created_at = start
        (await db.get_one(Message, old)).platform_received_at = start
        db.add(IdempotencyKey(id="original", scope=PLATFORM_MESSAGE_ID_SCOPE, key=old, result_ref="987"))
        db.add(IdempotencyKey(id="source", scope=ONEBOT_VIEW_SOURCE_SCOPE, key=old, result_ref="100002:987:"))
        for offset, close, account in [(300, 100, previous), (30, None, "100002")]:
            at = now - timedelta(seconds=offset)
            db.add(OneBotConnection(
                id=f"conn-{offset}", actor_id=env.settings.actor_id, instance_id="other",
                generation=0, receiver=account, opened_at=at, verified_at=at,
                closed_at=now - timedelta(seconds=close) if close else None,
            ))


@pytest.mark.parametrize("same", [True, False])
async def test_group_gap_must_match_login_and_skip_connected_time(logged_in, monkeypatch, same):
    env = logged_in
    gid, _, wid, _, bot, _ = await _two(env, monkeypatch)
    now = utcnow().replace(microsecond=0)
    await _outage(env, wid, now, previous="100002" if same else "100001")
    moment = now - timedelta(seconds=70)
    rows = [_row(100, moment, "离线收到"), _row(101, now - timedelta(seconds=30), "重连边界"),
            _row(102, moment, "已被撤回", recalled=True), _row(103, moment, "不同群", group_id=98765),
            _row(104, now - timedelta(seconds=100), "断开边界"), _row(105, now - timedelta(seconds=200))]
    calls = []

    async def history(action, args):
        assert action == "get_group_msg_history" and args["group_id"] == 97888
        calls.append(action)
        return {"messages": rows}

    monkeypatch.setattr(bot, "_call", history)
    path = f"/v1/sessions/{wid}/qq-history"
    before = await _counts()
    auto = await env.client.post(path, json={})
    if same:
        assert auto.status_code == 200, auto.text
        assert [it["text"] for it in auto.json()["messages"]] == ["离线收到"]
        assert auto.json()["eligible"] == 1 and "no-store" in auto.headers["cache-control"]
    else:
        assert auto.status_code == 409 and not calls, auto.text
    period = {"start": (now - timedelta(seconds=140)).isoformat(), "end": now.isoformat()}
    resp = await env.client.post(path, json=period)
    assert resp.status_code == 200, resp.text
    preview = resp.json()
    assert [(it["text"], it["archivable"]) for it in preview["messages"]] == [
        ("断开边界", False), ("离线收到", same), ("重连边界", False),
    ]
    assert preview["eligible"] == int(same) and await _counts() == before
    if not same:
        return
    body = {**period, "token": preview["token"], "candidates": None}
    archive = f"/v1/onebot/instances/other/handover/{gid}/history/archive"
    result = await env.client.post(archive, json=body)
    assert result.status_code == 200, result.text
    assert result.json()["added"] == 1 and "离线收到" not in result.text
    assert (await env.client.post(path, json={})).json()["messages"] == []
    assert await _counts() == before
    async with session_scope() as db:
        stored = (await db.scalars(select(Message).where(Message.text == "离线收到"))).one()
        assert stored.recovery_record_only and stored.handled_reason == "onebot_history"


async def test_offline_group_video_binds_confirmation_to_the_file_and_stores_no_links(logged_in, monkeypatch):
    env = logged_in
    gid, _, wid, _, bot, _ = await _two(env, monkeypatch)
    now = utcnow().replace(microsecond=0)
    await _outage(env, wid, now)
    file = {"file": "旧片.mp4", "file_id": "original", "file_size": 1024}
    item = _row(381, now - timedelta(seconds=60), message=[
        {"type": "file", "data": {"file": "其他.zip", "file_id": "not-video"}},
        {"type": "file", "data": file},
        {"type": "video", "data": {"url": "https://gchat.qpic.cn/temporary?key=secret"}},
    ])

    async def history(action, args):
        assert action == "get_group_msg_history"
        return {"messages": [item]}

    monkeypatch.setattr(bot, "_call", history)
    result = await env.client.post(f"/v1/sessions/{wid}/qq-history", json={})
    assert result.status_code == 200 and "secret" not in result.text
    proof = result.json()
    archive = f"/v1/onebot/instances/other/handover/{gid}/history/archive"
    body = {"start": proof["period"][0], "end": proof["period"][1], "token": proof["token"]}
    file["file_id"] = "changed"
    assert (await env.client.post(archive, json=body)).status_code == 409
    file["file_id"] = "original"
    assert (await env.client.post(archive, json=body)).json()["added"] == 1
    async with session_scope() as db:
        cards = (await db.scalars(select(MessageAttachment).where(
            MessageAttachment.window_id == wid,
        ).order_by(MessageAttachment.ordinal))).all()
        assert [(c.ordinal, c.kind) for c in cards] == [(1, "file"), (2, "video")]
        assert all(c.read_state == "not_requested" and "secret" not in str(c.platform_ref) for c in cards)
        assert cards[0].platform_ref["file_id"] == "original"
        assert (await db.get_one(Message, cards[0].message_id)).recovery_record_only


async def test_private_history_bound_to_sender_deduplicated_and_preview_only(logged_in, monkeypatch):
    env = logged_in
    fake = PreviewBot()
    bot = _install(env, fake)
    await _bind(env)
    live = await _post(env, _event_body())
    assert live.json()["accepted"]
    async with session_scope() as db:
        wid = (await db.scalars(select(Window.id).where(Window.channel == "onebot"))).one()
        total = await db.scalar(select(func.count()).select_from(Message))
    now = utcnow()
    t = int(now.timestamp()) - 90
    before = await _counts()
    original = bot._call
    changed = False

    async def history(action, args):
        if action == "get_login_info":
            return await original(action, args)
        assert action == "get_friend_msg_history" and args["user_id"] == int(QQ_USER)
        if changed:
            fake.login = 10099
        return {"messages": [
            json.loads(_event_body(message_id=99, time=t, message="私聊补查")),
            json.loads(_event_body(message_id=100, time=t, user_id=30003, message="其他联系人")),
            json.loads(_event_body(message_id=101, time=t, self_id=10099, message="另一个接收号")),
            json.loads(_event_body(message_id=102, time=t, recalled=True)),
            json.loads(_event_body(time=t)),
        ]}

    monkeypatch.setattr(bot, "_call", history)
    path = f"/v1/sessions/{wid}/qq-history"
    body = {"start": (now - timedelta(minutes=2)).isoformat(), "end": now.isoformat()}
    result = await env.client.post(path, json=body)
    assert result.status_code == 200, result.text
    data = result.json()
    assert [m["text"] for m in data["messages"]] == ["私聊补查"]
    assert not data["eligible"] and "token" not in data
    assert data["coverage"] == "partial" and data["counts"]["received"] == 1
    assert await _counts() == before
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(Message)) == total
    changed = True
    result = await env.client.post(path, json=body)
    assert result.status_code == 409 and "私聊补查" not in result.text
