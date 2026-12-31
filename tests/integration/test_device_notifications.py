"""Real inbound, PostgreSQL and scripted local provider. No device or channel effects."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import AttentionTicketRow, Message, PhoneStateRow, ScheduleSegmentRow, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from tests.integration.test_attention_tickets import _say
from tests.integration.test_onebot_loop import GROUP, _event_body, _post
from tests.integration.test_phone_attention import LOOK, PASS, _enqueue, _prepare
from tests.integration.test_phone_schedule_fallback import _seed_ready_segment
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web


def _action(action, **values):
    return ({"content": json.dumps({"action": action, **values})}, "stop")


async def _plan(*, presenting=True, notices=True):
    async with session_scope() as db:
        row = (await db.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.title == "演示流程",
        ))).one()
        row.attention = {
            "importance": "检查不能漏掉任何一段", "situation": "投屏演示" if presenting else "等作品导出",
            "stop": "导出完成后回去检查",
            "phone": {"in_use": False, "available": False, "notices": False},
            "computer": {"in_use": True, "available": not presenting, "notices": notices},
        }


async def _mention(env, *, text="只有这一群能看的问题", mid=88101, offset=2):
    body = f"[CQ:at,qq=10001] {text}".strip()
    result = (await _post(env, _event_body(
        message_id=mid, message_type="group", sub_type="normal", group_id=int(GROUP) + offset,
        message=body, raw_message=body,
    ))).json()
    assert result["decision"] == "deferred_attention", result
    return result["message_id"]


async def _status(*ids):
    async with session_scope() as db:
        return [(await db.get(Message, mid)).attention_state for mid in ids]


def _data(endpoint, index=0):
    return json.loads(endpoint.requests[index]["messages"][1]["content"])


async def test_presentation_blocks_private_input_until_device_changes(logged_in, monkeypatch, endpoint):
    env = logged_in
    fake = await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    await _seed_ready_segment(kind="work", title="演示流程")
    await _plan()
    text = "这条私聊只有打开之后才可以读"
    mid = (await _say(env, text, 87001))["message_id"]
    now = utcnow() + timedelta(seconds=5)
    assert await process_due_tickets(env.app, now=now) == ["postponed"]
    assert await process_due_tickets(env.app, now=now + timedelta(minutes=10)) == []
    assert not endpoint.requests and await _status(mid) == ["unseen"]
    await _plan(presenting=False, notices=False)
    assert await process_due_tickets(env.app, now=now) == ["postponed"]
    assert not endpoint.requests
    await _plan(presenting=False)
    endpoint.script.extend([_action("leave")])
    assert await process_due_tickets(env.app, now=now) == ["postponed"]
    assert len(endpoint.requests) == 1 and await _status(mid) == ["unseen"]
    assert text not in str(endpoint.requests) and mid not in str(endpoint.requests)
    packet = _data(endpoint)
    assert packet["可选设备"] == ["computer"]
    assert packet["这一步的预期"]["situation"] == "等作品导出"
    assert "检查不能漏掉" in packet["这一步的预期"]["importance"]
    assert await process_due_tickets(env.app, now=now + timedelta(minutes=12)) == []
    assert len(endpoint.requests) == 1
    assert not any(item["action"].startswith("send_") for item in fake.sent)


async def test_priority_then_two_groups_with_no_cross_window_previews(logged_in, monkeypatch, endpoint):
    env = logged_in
    fake = await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    await _seed_ready_segment(kind="work", title="演示流程")
    await _plan(presenting=False)
    one, _ = await _enqueue(env)
    two, _ = await _enqueue(env, 1)
    mention = await _mention(env)
    await worker.handle_attention_tick({})
    assert not endpoint.requests
    assert await _status(one, two, mention) == ["unseen"] * 3
    endpoint.script.extend([_action("look", index=1, device="computer"), PASS, LOOK, PASS, LOOK, PASS])
    assert await process_due_tickets(env.app) == ["done"]
    assert _data(endpoint)["直接提醒"][0]["类型"] == "群里有人 @ 你"
    assert "只有这一群能看的问题" not in str(endpoint.requests[0])
    assert "只有这一群能看的问题" in str(endpoint.requests[1])
    assert await _status(one, two, mention) == ["unseen", "unseen", "seen"]
    await worker.handle_attention_tick({})
    await worker.handle_attention_tick({})
    await worker.handle_attention_tick({})
    assert len(endpoint.requests) == 6
    assert _data(endpoint, 2)["刚看完其他会话"] and _data(endpoint, 2)["刚才使用"] == "computer"
    assert _data(endpoint, 4)["刚看完其他会话"]
    assert "只有这一群能看的问题" not in str(endpoint.requests[2:])
    for i in (1, 3, 5):
        assert "检查不能漏掉" not in str(endpoint.requests[i])
    for i in (0, 2, 4):
        assert "仅供本群查看" not in str(endpoint.requests[i])
    assert await _status(one, two, mention) == ["seen"] * 3
    assert not any(item["action"].startswith("send_") for item in fake.sent)


async def test_leave_revisit_and_skip_do_not_count_as_reads(logged_in, monkeypatch, endpoint):
    env = logged_in
    await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    one, _ = await _enqueue(env)
    direct = await _mention(env)
    now = utcnow() + timedelta(seconds=5)
    at = now + timedelta(minutes=7, seconds=13)
    endpoint.script.extend([_action("later", at=at.isoformat()), _action("skip", index=1), LOOK, PASS])
    assert await process_due_tickets(env.app, now=now) == ["postponed"]
    for _ in range(2):
        assert await process_due_tickets(env.app, now=at - timedelta(seconds=1)) == []
        await worker.handle_attention_tick({})
    async with session_scope() as db:
        phone = await db.get(PhoneStateRow, env.settings.actor_id)
        assert phone.next_look_at == at and phone.last_looked_at is None
        assert (await db.scalar(select(AttentionTicketRow))).attempts == 0
    assert len(endpoint.requests) == 1 and await _status(direct, one) == ["unseen", "unseen"]
    assert await process_due_tickets(env.app, now=at) == ["skipped"]
    assert await process_due_tickets(env.app, now=at + timedelta(minutes=1)) == []
    await worker.handle_attention_tick({})
    assert len(endpoint.requests) == 4 and await _status(direct, one) == ["unseen", "seen"]
    assert "只有这一群能看的问题" not in str(endpoint.requests)


async def _ordinary(env, text, mid=88902, offset=2):
    receipt = (await _post(env, _event_body(
        message_id=mid, message_type="group", sub_type="normal", group_id=int(GROUP) + offset,
        message=text, raw_message=text,
    ))).json()
    assert receipt["decision"] == "deferred_attention", receipt
    return receipt["message_id"]


async def test_bare_mention_after_supplement_wait_still_requires_a_device(logged_in, monkeypatch, endpoint):
    from ling.infra.models import AttentionCursorRow

    env = logged_in
    await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    await _seed_ready_segment(kind="work", title="演示流程")
    await _plan()
    mid = await _mention(env, text="")
    await worker.handle_attention_tick({})
    async with session_scope() as db:
        msg = await db.get_one(Message, mid)
        cursor = await db.get_one(AttentionCursorRow, msg.window_id)
        assert cursor.mention_deadline > cursor.next_due_at
        cursor.next_due_at = utcnow() - timedelta(milliseconds=1)
    await worker.handle_attention_tick({})
    assert await _status(mid) == ["unseen"] and not endpoint.requests
    await _plan(presenting=False)
    endpoint.script.extend([LOOK, PASS])
    await worker.handle_attention_tick({})
    assert _data(endpoint)["直接提醒"][0]["类型"] == "群里有人 @ 你"
    assert len(endpoint.requests) == 2 and await _status(mid) == ["seen"]


async def test_bare_mention_and_supplement_have_one_choice_and_recheck_sources(logged_in, monkeypatch, endpoint):
    env = logged_in
    await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    bare = await _mention(env, text="")
    extra = await _ordinary(env, "补一句特定的问题")
    async with session_scope() as db:
        ticket = (await db.scalars(select(AttentionTicketRow))).one()
        assert ticket.message_ids == [bare, extra] and ticket.group_address == "at_self"
    endpoint.script.extend([LOOK, PASS])
    assert await process_due_tickets(env.app) == ["done"]
    await worker.handle_attention_tick({})
    assert len(endpoint.requests) == 2 and await _status(bare, extra) == ["seen", "seen"]
    assert _data(endpoint)["直接提醒"][0]["未读条数"] == 2
    assert "补一句特定的问题" not in str(endpoint.requests[0])
    assert "补一句特定的问题" in str(endpoint.requests[1])


async def test_private_then_optional_group_does_not_open_skipped_room(logged_in, monkeypatch, endpoint):
    env = logged_in
    fake = await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    await _seed_ready_segment(kind="work", title="演示流程")
    await _plan(presenting=False)
    skipped = await _mention(env)
    other_in_room = await _ordinary(env, "同一群后续消息也不能带出略过的提醒")
    group, _ = await _enqueue(env)
    private = (await _say(env, "只属于私聊的内容", 88502))["message_id"]
    endpoint.script.extend([
        _action("skip", index=1), LOOK, PASS, LOOK, PASS,
    ])
    assert await process_due_tickets(env.app, now=utcnow() + timedelta(seconds=5)) == ["skipped", "done"]
    assert [n["类型"] for n in _data(endpoint)["直接提醒"]] == ["群里有人 @ 你", "私聊"]
    assert await _status(skipped, other_in_room, group, private) == ["unseen", "unseen", "unseen", "seen"]
    await worker.handle_attention_tick({})
    await worker.handle_attention_tick({})
    assert await _status(skipped, other_in_room, group, private) == ["unseen", "unseen", "seen", "seen"]
    assert len(endpoint.requests) == 5 and _data(endpoint, 3)["刚才使用"] == "computer"
    assert "只属于私聊的内容" in str(endpoint.requests[2])
    assert "只属于私聊的内容" not in str(endpoint.requests[:2] + endpoint.requests[3:])
    assert "只有这一群能看的问题" not in str(endpoint.requests)
    assert not any(item["action"].startswith("send_") for item in fake.sent)


@pytest.mark.parametrize("change", ["presentation", "withdrawn", "account", "new_message"])
async def test_direct_open_rechecks_after_choice(logged_in, monkeypatch, endpoint, change):
    from ling.infra.models import Window

    env = logged_in
    fake = await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    await _seed_ready_segment(kind="work", title="演示流程")
    await _plan(presenting=False)
    mid = (await _say(env, "之前的私信", 89202))["message_id"] if change == "new_message" else await _mention(env)
    endpoint.script.append(LOOK)
    original = env.app.state.router.stream

    async def change_during_selection(*args, **kwargs):
        if change == "presentation":
            await _plan()
        elif change == "new_message":
            await _say(env, "刚补发的一句", 89203)
        else:
            async with session_scope() as db:
                msg = await db.get_one(Message, mid)
                if change == "withdrawn":
                    msg.retracted_at = utcnow()
                else:
                    (await db.get_one(Window, msg.window_id)).platform_account_ref = "another-receiver"
        async for item in original(*args, **kwargs):
            yield item

    monkeypatch.setattr(env.app.state.router, "stream", change_during_selection)
    assert await process_due_tickets(env.app, now=utcnow() + timedelta(seconds=5)) == []
    assert await _status(mid) == ["unseen"]
    assert len(endpoint.requests) == 1 and "只有这一群能看的问题" not in str(endpoint.requests)
    async with session_scope() as db:
        ticket = (await db.scalars(select(AttentionTicketRow))).one()
        assert ticket.state == "pending" and ticket.attempts == 0
        assert (await db.get_one(PhoneStateRow, env.settings.actor_id)).last_looked_at is None
    assert not any(item["action"].startswith("send_") for item in fake.sent)


async def test_putting_down_covers_pending_pages_and_a_new_mention_can_reopen(logged_in, monkeypatch, endpoint):
    from ling.domains.attention.service import MAX_WINDOWS_PER_TICK

    env = logged_in
    await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    older = [await _mention(env, mid=91000 + i, offset=20 + i) for i in range(MAX_WINDOWS_PER_TICK + 1)]
    endpoint.script.extend([_action("leave"), LOOK, PASS, _action("leave")])
    assert await process_due_tickets(env.app) == ["postponed"]
    assert await process_due_tickets(env.app) == []
    assert len(endpoint.requests) == 1
    latest = await _mention(env, mid=91999, offset=70, text="新的点名")
    assert await process_due_tickets(env.app) == ["done", "postponed"]
    assert await _status(latest, *older) == ["seen"] + ["unseen"] * len(older)
    assert len(_data(endpoint, 1)["直接提醒"]) == 1
    assert "新的点名" in str(endpoint.requests[2]) and _data(endpoint, 3)["刚看完其他会话"]
    assert "只有这一群能看的问题" not in str(endpoint.requests)


@pytest.mark.parametrize("remove", [False, True])
async def test_group_allowlist_preserves_addressed_only_permission(logged_in, monkeypatch, endpoint, remove):
    from tests.integration.test_onebot_loop import _replace_settings

    env = logged_in
    await _prepare(env, monkeypatch)
    group = str(int(GROUP) + 2)
    env.app.state.attention_tickets_active = True
    env.app.state.settings = _replace_settings(
        env, access_mode="whitelist", access_list=frozenset(), access_groups=frozenset({group}),
    )
    direct = await _mention(env)
    if remove:
        env.app.state.settings = _replace_settings(env, access_groups=frozenset())
    endpoint.script.extend([LOOK, PASS])
    result = await process_due_tickets(env.app)
    if remove:
        assert result == ["cancelled"] and not endpoint.requests
        assert await _status(direct) == ["unseen"]
    else:
        assert result == ["done"] and await _status(direct) == ["seen"]
        assert len(endpoint.requests) == 2


@pytest.mark.usefixtures("enabled_group_replies")
async def test_official_mention_keeps_its_platform_target_until_a_device_is_free(logged_in):
    from tests.integration import test_qqbot_loop as qq

    env = logged_in
    _, fake = qq._install(env)
    await qq._bind(env)
    env.app.state.attention_tickets_active = True
    await _seed_ready_segment(kind="work", title="演示流程")
    await _plan()
    res = await qq._post(env, qq._group_event(msg_id="direct-message-122"))
    assert res.status_code == 200 and not fake.sends
    assert await process_due_tickets(env.app) == ["postponed"]
    assert not fake.sends
    await _plan(presenting=False)
    assert await process_due_tickets(env.app) == ["done"]
    # The fixture's reply is split into two bubbles. Both belong to the one original.
    assert [item["body"]["msg_seq"] for item in fake.sends] == [1, 2]
    assert all(item["body"]["msg_id"] == "direct-message-122" for item in fake.sends)
    assert all(item["path"] == f"/v2/groups/{qq.GROUP_OPENID}/messages" for item in fake.sends)
    assert await process_due_tickets(env.app) == [] and len(fake.sends) == 2


async def test_real_view_reopens_a_previous_leave_without_implying_a_specific_device(logged_in, monkeypatch, endpoint):
    from ling.domains.phone.service import PhoneService

    env = logged_in
    await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    mid = await _mention(env)
    endpoint.script.extend([_action("leave"), _action("look", index=1, device="computer"), PASS])
    assert await process_due_tickets(env.app) == ["postponed"]
    assert await process_due_tickets(env.app) == []
    async with session_scope() as db:
        service = PhoneService(db, actor_id=env.settings.actor_id)
        await service.observe_qq_view(message_count=1)
        assert (await service.current()).last_device is None
    assert await process_due_tickets(env.app) == ["done"]
    assert _data(endpoint, 1)["刚看完其他会话"] and _data(endpoint, 1)["刚才使用"] is None
    assert await _status(mid) == ["seen"]
    async with session_scope() as db:
        state = await PhoneService(db, actor_id=env.settings.actor_id).current()
        assert state.last_device == "computer" and not state.next_look_at


async def test_private_arriving_before_group_opens_preempts_the_old_choice(logged_in, monkeypatch, endpoint):
    from ling.kernel.phone_attention import PhoneChoices

    env = logged_in
    await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    group, _ = await _enqueue(env)
    endpoint.script.extend([LOOK, LOOK, PASS, LOOK, PASS])
    choices = []

    async def hold(selection):
        choices.append(selection)

    jobs = PhoneChoices(hold)
    try:
        await worker.handle_attention_tick({"_notification": jobs})
        assert jobs.task is not None
        await jobs.task
    finally:
        await jobs.close()
    assert len(choices) == 1 and choices[0].status == "look"
    direct = (await _say(env, "刚发来的单独提醒", 89602))["message_id"]
    # Even during the short merge wait the stale group selection cannot open the window.
    await worker.handle_attention_tick({"_notification": choices[0]})
    assert len(endpoint.requests) == 1 and await _status(group, direct) == ["unseen", "unseen"]
    assert await process_due_tickets(env.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    assert await _status(group, direct) == ["unseen", "seen"]
    await worker.handle_attention_tick({})
    assert await _status(group, direct) == ["seen", "seen"]
    assert len(endpoint.requests) == 5 and _data(endpoint, 3)["刚看完其他会话"]
    assert "刚发来的单独提醒" in str(endpoint.requests[2])
    assert "刚发来的单独提醒" not in str(endpoint.requests[:2] + endpoint.requests[3:])


@pytest.mark.parametrize("direct", ["private", "mention"])
async def test_disabled_action_keeps_device_check_and_configured_dialogue(logged_in, monkeypatch, endpoint, direct):
    from tests.integration.test_speech_routes import read, save

    env = logged_in
    await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    await save(
        env.client, await read(env.client),
        profiles=[{"profile": "life.action", "mode": "slot", "enabled": False}],
    )
    await _seed_ready_segment(kind="work", title="演示流程")
    await _plan()
    text = "请帮忙看看这段话"
    mid = (await _say(env, text, 89701))["message_id"] if direct == "private" else await _mention(env, text=text)
    now = utcnow() + timedelta(seconds=5)
    assert await process_due_tickets(env.app, now=now) == ["postponed"]
    assert not endpoint.requests and await _status(mid) == ["unseen"]
    await _plan(presenting=False)
    endpoint.script.append(PASS)
    assert await process_due_tickets(env.app, now=now) == ["done"]
    assert len(endpoint.requests) == 1 and text in str(endpoint.requests[0])
    assert await _status(mid) == ["seen"]


@pytest.mark.parametrize("event", ["view", "revisit"])
async def test_unavailable_at_a_view_or_revisit_can_resume_when_the_step_changes(
    logged_in, monkeypatch, endpoint, event,
):
    from ling.domains.phone.service import PhoneService

    env = logged_in
    await _prepare(env, monkeypatch)
    env.app.state.attention_tickets_active = True
    await _seed_ready_segment(kind="work", title="演示流程")
    await _plan()
    async with session_scope() as db:
        phone = PhoneService(db, actor_id=env.settings.actor_id)
        if event == "view":
            await phone.observe_qq_view(message_count=1)
        else:
            await phone.schedule_next(minutes=1, now=utcnow() - timedelta(minutes=2))
    mid = await _mention(env)
    assert await process_due_tickets(env.app) == ["postponed"]
    assert await process_due_tickets(env.app) == []
    assert not endpoint.requests and await _status(mid) == ["unseen"]
    await _plan(presenting=False)
    endpoint.script.extend([LOOK, PASS])
    assert await process_due_tickets(env.app) == ["done"]
    assert await _status(mid) == ["seen"] and len(endpoint.requests) == 2
