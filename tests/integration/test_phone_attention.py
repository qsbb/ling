"""普通 QQ 群的查看机会。使用真实入站、调度、测试 PostgreSQL 和本地模型替身。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.phone import PhoneService, schedule_dependency
from ling.infra.db import session_scope
from ling.infra.models import AttentionCursorRow, Message, Window, utcnow
from ling.kernel import phone_attention
from tests.integration.test_onebot_loop import (
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
)
from tests.integration.test_phone_schedule_fallback import _seed_ready_segment
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _publish
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web

LOOK = ({"content": '{"action":"look","index":1}'}, "stop")
PASS = ({"content": '{"respond":false,"reason":"这次只看"}'}, "stop")


async def _prepare(env, monkeypatch):
    fake = FakeOneBot()
    _install(env, fake)
    await _bind(env)
    await _bind_model(env, enabled=False)
    await _publish(env, await _draft(env, {
        "profiles": [
            {"profile": role, "provider_id": "fixture", "model_id": "fixture-chat"}
            for role in ("dialogue.fast", "dialogue.group")
        ],
        "dialogue": {"group_reply_delivery_enabled": False},
    }))
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(worker, "_connector_for_window", AsyncMock(return_value=None))
    return fake


async def _enqueue(env, offset=0):
    text = f"仅供本群查看的讨论{offset}"
    result = (await _post(env, _event_body(
        message_id=45101 + offset, message_type="group", sub_type="normal",
        group_id=int(GROUP) + offset, message=text, raw_message=text,
    ))).json()
    assert result["decision"] == "deferred_attention", result
    async with session_scope() as db:
        msg = (await db.scalars(select(Message).where(Message.text == text))).one()
        window = await db.get(Window, msg.window_id)
        assert window.trusted_instance_key and msg.attention_state == "unseen"
        return msg.id, window.id


async def _phone(env):
    async with session_scope() as db:
        return await PhoneService(db, actor_id=env.settings.actor_id).current()


async def _meal_activity(env, *, end, brief=True):
    from ling.domains.presence.service import PresenceService
    from ling.infra.models import ActivityRow, ScheduleSegmentRow
    from ling.kernel.independent_activity import consider
    from tests.integration.test_work import Model

    await _seed_ready_segment(kind="meal", title="午饭")
    async with session_scope() as db:
        (await db.get_one(ScheduleSegmentRow, "seg_qa_now")).end_at = end
    await worker.handle_life_tick({})
    async with session_scope() as db:
        aid = await db.scalar(select(ActivityRow.id).where(ActivityRow.schedule_segment_id == "seg_qa_now"))
    model = Model(
        {"action": "body", "kind": "drink", "movement": "喝了一口水"},
        {"subject": "self", "recipient": "self", "outcome": "partial", "portion": 5},
    ) if brief else Model({"action": "simulate"})
    await consider(env.settings, model, source_activity_id=aid, now=utcnow())
    await worker.handle_life_tick({})
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        assert row.state == "running" and row.simulation_action == ("喝水（部分）" if brief else "午饭")
        presence = PresenceService(db, actor_id=env.settings.actor_id)
        if brief:
            scene = await presence.scene()
            assert scene.activity_id != aid and not scene.describe()
        else:
            assert (await presence.scene()).activity_id == aid
    return aid


@pytest.mark.parametrize("look", [True, False])
async def test_brief_action_leaves_group_available_until_meal_boundary(logged_in, monkeypatch, endpoint, look):
    from ling.kernel.group_focus import make_focused_readiness
    from tests.integration.test_phone_schedule_fallback import _dashboard, _phone_section

    env = logged_in
    await _prepare(env, monkeypatch)
    mid, wid = await _enqueue(env)
    end = utcnow() + timedelta(minutes=12, seconds=23)
    await _meal_activity(env, end=end)
    data = _phone_section(await _dashboard(env))["data"]
    assert data["fallback"]["source"] == "upstream" and not data.get("expected_devices")
    async with session_scope() as db:
        policy = SimpleNamespace(quiet_start=(0, 0), quiet_end=(0, 0), rest_may_skip=True)
        ready = make_focused_readiness(
            session=db, window=await db.get_one(Window, wid), policy=policy, timezone=None,
        )
        choice = await ready(utcnow())
        assert choice.can_look and choice.scene == "unknown"
    endpoint.script.extend([LOOK, PASS] if look else [({"content": '{"action":"leave"}'}, "stop")])
    await worker.handle_attention_tick({})
    info = json.loads(endpoint.requests[0]["messages"][1]["content"])
    assert info["当前计划类别"] == "meal" and "眼前" not in info and "喝水" not in str(info)
    phone = await _phone(env)
    assert phone.next_look_at is None
    assert datetime.fromisoformat(info["预计结束"]) == end
    assert (phone.last_looked_at is not None) is look
    async with session_scope() as db:
        assert (await db.get_one(Message, mid)).attention_state == ("seen" if look else "unseen")


async def test_momentary_action_does_not_delay_a_private_ticket(logged_in, monkeypatch):
    from ling.domains.presence.service import PresenceService
    from ling.infra.models import AttentionTicketRow
    from tests.integration import test_attention_tickets as tickets

    env = logged_in
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    await tickets._setup(env)
    aid = await _meal_activity(env, end=utcnow() + timedelta(minutes=40))
    async with session_scope() as db:
        # 升级前已提交的整段专注也应当立即失效。
        presence = PresenceService(db, actor_id=env.settings.actor_id)
        await presence.commit_scene(state="focus", activity_id=aid, source_event_ids=["schedule_segment:seg_qa_now"])
        scene = await presence.scene()
        assert scene.expired and not scene.describe()
    await tickets._say(env, "午安", 45601)
    async with session_scope() as db:
        ticket = (await db.scalars(select(AttentionTicketRow))).one()
        assert ticket.wait_reason == "burst" and not ticket.busy_kind
    assert await tickets.process_due_tickets(env.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    incoming, = await tickets._rows(["午安"])
    assert incoming.attention_state == "seen"


async def test_ongoing_meal_keeps_its_step_and_busy_state(logged_in, monkeypatch):
    from ling.infra.models import ScheduleSegmentRow
    from ling.kernel.attention_state import current_attention

    env = logged_in
    actor = env.settings.actor_id
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    end = utcnow() + timedelta(minutes=18)
    await _meal_activity(env, end=end, brief=False)
    async with session_scope() as db:
        now = utcnow()
        current = await current_attention(db, actor, now)
        _, schedule = await phone_attention.current_schedule(db, actor, now)
        assert current.availability.busy
        assert schedule.value.kind == "meal" and schedule.value.ends_at == end

        # 父段仍在进行，细化步骤有自己的类别和边界，不能沿用笼统的专注间隔。
        parent = await db.get_one(ScheduleSegmentRow, "seg_qa_now")
        parent.is_leaf = False
        await db.flush()
        step_end = end - timedelta(minutes=10)
        db.add(ScheduleSegmentRow(
            id="seg_qa_step", plan_id=parent.plan_id, actor_id=actor, parent_id=parent.id, parent_key=parent.id,
            layer="hour", kind="chore", title="收拾桌子", start_at=now, end_at=step_end, status="current",
            commitment_level="tentative", is_leaf=True, revision_created=parent.revision_created, source="rule",
        ))
        await db.flush()
        _, schedule = await phone_attention.current_schedule(db, actor, now)
        assert schedule.value.kind == "chore" and schedule.value.ends_at == step_end


@pytest.mark.parametrize(("selection", "finish"), [
    ('{"action":"leave"}', "stop"), ('{"action":"look","index":true}', "stop"),
    ('{"action":"look","index":2}', "stop"), ('{"action":"look","index":1}', "length"),
    ('{"action":"look","index":1,"send":true}', "stop"), ('invalid', "stop"),
])
async def test_no_valid_selection_never_reads_or_sends(logged_in, monkeypatch, endpoint, selection, finish, caplog):
    fake = await _prepare(logged_in, monkeypatch)
    await worker.handle_attention_tick({})
    assert not endpoint.requests
    mid, wid = await _enqueue(logged_in)
    endpoint.script.append(({"content": selection}, finish))
    await worker.handle_attention_tick({})
    status = "leave" if selection == '{"action":"leave"}' else "invalid"
    assert f"群通知暂未打开 status={status}" in caplog.text
    view = await _phone(logged_in)
    assert view.next_look_at is None and view.last_looked_at is None and view.last_result is None
    async with session_scope() as db:
        msg = await db.get(Message, mid)
        cursor = await db.get(AttentionCursorRow, wid)
        assert msg.attention_state == "unseen" and msg.seen_at is None and cursor.lease_until is None
        cursor.next_due_at = utcnow() - timedelta(seconds=1)
    await worker.handle_attention_tick({})
    assert len(endpoint.requests) == 1 and "群通知" in endpoint.requests[0]["messages"][1]["content"]
    assert "仅供本群" not in str(endpoint.requests) and not any("send_" in i["action"] for i in fake.sent)


async def test_pick_one_keeps_other_unseen_and_schedules_from_completion(logged_in, monkeypatch, endpoint):
    fake = await _prepare(logged_in, monkeypatch)
    first, first_wid = await _enqueue(logged_in)
    second, second_wid = await _enqueue(logged_in, 1)
    now = utcnow()
    async with session_scope() as db:
        from ling.domains.attention.service import GroupAttentionScheduler

        scheduler = GroupAttentionScheduler(db, actor_id=logged_in.settings.actor_id)
        for wid, age in ((first_wid, 2), (second_wid, 1)):
            cursor = await scheduler.ensure_cursor(wid)
            cursor.next_due_at = now - timedelta(minutes=age)
    await _seed_ready_segment(kind="reading", title="不会出现在通知里的日程标题")
    endpoint.script.extend([({"content": '{"action":"look","index":2}'}, "stop"), PASS])
    await worker.handle_attention_tick({})
    assert len(endpoint.requests) == 2
    info = json.loads(endpoint.requests[0]["messages"][1]["content"])
    assert "精力" not in info and "社交负担" in info and info["当前计划类别"] == "reading"
    assert [item["序号"] for item in info["群通知"]] == [1, 2]
    assert all(key not in str(info) for key in ("仅供本群", "日程标题", first_wid, second_wid, first, second))
    assert "仅供本群查看的讨论1" in str(endpoint.requests[1]) and "仅供本群查看的讨论0" not in str(endpoint.requests[1])
    sessions = (await logged_in.client.get("/v1/sessions")).json()["sessions"]
    counts = {s["session_id"]: s["unread_count"] for s in sessions}
    assert (counts[first_wid], counts[second_wid]) == (1, 0)
    async with session_scope() as db:
        assert (await db.get(Message, first)).attention_state == "unseen"
        assert (await db.get(Message, second)).attention_state == "seen"
    assert not any("send_" in i["action"] for i in fake.sent)
    view = await _phone(logged_in)
    assert view.last_looked_at >= now and view.next_look_at is None


@pytest.mark.parametrize("state", ["sleep", "quiet", "watching", "early"])
async def test_wait_does_not_advance_a_read(logged_in, monkeypatch, endpoint, state):
    await _prepare(logged_in, monkeypatch)
    mid, _ = await _enqueue(logged_in)
    if state == "sleep":
        from tests.integration.test_attention_tickets import _sleep
        from tests.integration.test_phone_schedule_fallback import _dashboard, _phone_section

        await _sleep(logged_in)
        data = _phone_section(await _dashboard(logged_in))["data"]
        assert not data.get("expected_devices") and not data.get("next_look_at")
    elif state == "quiet":
        from zoneinfo import ZoneInfo

        hour = utcnow().astimezone(ZoneInfo("Asia/Shanghai")).hour
        await _publish(logged_in, await _draft(logged_in, {
            "dialogue": {"quiet_start_minute": hour * 60, "quiet_end_minute": ((hour + 2) % 24) * 60},
        }))
    else:
        async with session_scope() as db:
            svc = PhoneService(db, actor_id=logged_in.settings.actor_id)
            if state == "watching":
                await svc.start_watching(app="另一个应用")
            else:
                await svc.schedule_next(minutes=25)
    before = await _phone(logged_in)
    await worker.handle_attention_tick({})
    async with session_scope() as db:
        assert (await db.get(Message, mid)).attention_state == "unseen"
    assert not endpoint.requests and await _phone(logged_in) == before


async def test_sleep_plan_is_a_reminder_while_awake(logged_in, monkeypatch, endpoint):
    from ling.kernel.ticket_availability import current_ticket_availability
    from tests.integration.test_attention_tickets import _set_scene
    from tests.integration.test_phone_schedule_fallback import _dashboard, _phone_section

    await _prepare(logged_in, monkeypatch)
    mid, _ = await _enqueue(logged_in)
    await _seed_ready_segment(kind="sleep", title="不会出现在通知里的寝室门禁时间")
    await _set_scene(logged_in, "rest")
    async with session_scope() as db:
        state = await current_ticket_availability(db, logged_in.settings.actor_id)
        assert not state.asleep
    data = _phone_section(await _dashboard(logged_in))["data"]
    assert data["fallback"]["source"] == "upstream" and not data.get("next_look_at")
    endpoint.script.extend([LOOK, PASS])
    await worker.handle_attention_tick({})
    info = json.loads(endpoint.requests[0]["messages"][1]["content"])
    assert info["当前计划类别"] == "sleep" and "寝室门禁" not in str(endpoint.requests)
    async with session_scope() as db:
        assert (await db.get(Message, mid)).attention_state == "seen"
    phone = await _phone(logged_in)
    assert phone.last_looked_at and phone.next_look_at is None


@pytest.mark.parametrize("waiting", [True, False])
async def test_actual_attention_beats_a_different_plan(logged_in, monkeypatch, endpoint, waiting):
    from ling.domains.activity.service import ActivityService
    from ling.infra.models import ScheduleSegmentRow
    from ling.kernel.ticket_availability import current_ticket_availability
    from tests.integration.test_phone_schedule_fallback import _dashboard, _phone_section

    actor = logged_in.settings.actor_id
    await _prepare(logged_in, monkeypatch)
    await _enqueue(logged_in)
    await _seed_ready_segment(kind="work" if waiting else "social", title="无关的安排")
    async with session_scope() as db:
        # An unrelated short plan must not truncate the real foreground interval.
        (await db.get_one(ScheduleSegmentRow, "seg_qa_now")).end_at = utcnow() + timedelta(minutes=3)
        tasks = ActivityService(db, actor_id=actor)
        item = await tasks.propose(kind="work", origin="tool_receipt", visibility="actor_private")
        await tasks.transition(item.activity_id, "running")
        await tasks.observe(
            item.activity_id, receipt_ref="edit:42", foreground=True, at=utcnow(),
            stopping_place="甲班同学录录到第二行", waiting_environment=waiting,
        )
        state = await current_ticket_availability(db, actor)
        assert state.kind == ("free" if waiting else "focus")
        assert not state.ordinary.busy
    data = _phone_section(await _dashboard(logged_in))["data"]
    assert not data.get("expected_devices") and not data.get("next_look_at")
    endpoint.script.extend([LOOK, PASS])
    await worker.handle_attention_tick({})
    info = json.loads(endpoint.requests[0]["messages"][1]["content"])
    assert info["眼前"]["等环境"] is waiting and info["眼前"]["有停点"]
    assert "甲班同学录" not in str(endpoint.requests)
    phone = await _phone(logged_in)
    assert phone.last_looked_at and phone.next_look_at is None


@pytest.mark.parametrize("reason", [
    "recalled", "lost_access", "archived", "new_look", "bad_verdict", "sleep", "new_task",
])
async def test_lost_source_or_failed_read_keeps_unread(logged_in, monkeypatch, endpoint, reason):
    await _prepare(logged_in, monkeypatch)
    mid, wid = await _enqueue(logged_in)
    endpoint.script.extend([LOOK, ({"content": "invalid"}, "stop")])
    original = phone_attention.request_behavior
    newer = utcnow() + timedelta(seconds=1)

    async def after_choice(*args, **kwargs):
        result = await original(*args, **kwargs)
        async with session_scope() as db:
            if reason == "archived":
                (await db.get(Window, wid)).archived = True
            elif reason == "recalled":
                (await db.get(Message, mid)).retracted_at = utcnow()
            elif reason == "lost_access":
                monkeypatch.setattr(phone_attention, "current_worker_source", AsyncMock(return_value=False))
            elif reason == "sleep":
                from tests.integration.test_attention_tickets import _sleep

                await _sleep(logged_in)
            elif reason == "new_task":
                from tests.integration.test_attention_tickets import _set_scene

                await _set_scene(logged_in, "focus", activity_id="new_task")
            elif reason == "new_look":
                await PhoneService(db, actor_id=logged_in.settings.actor_id).observe_qq_view(
                    message_count=2, now=newer, next_in_minutes=30,
                )
        return result

    monkeypatch.setattr(phone_attention, "request_behavior", after_choice)
    await worker.handle_attention_tick({})
    assert len(endpoint.requests) == (2 if reason == "bad_verdict" else 1)
    async with session_scope() as db:
        assert (await db.get(Message, mid)).attention_state == "unseen"
    assert (await _phone(logged_in)).last_looked_at == (newer if reason == "new_look" else None)


async def test_two_workers_share_one_opportunity_and_old_view_cannot_overwrite(web_env):
    now = utcnow()

    async def reserve():
        async with session_scope() as db:
            from ling.domains.phone import opportunity

            turn = opportunity.Opportunity("scene", "scene")
            return bool(await opportunity.reserve(db, "actor_ling", turn, now=now, hold=timedelta(seconds=20), direct=False))

    assert sorted(await asyncio.gather(reserve(), reserve())) == [False, True]
    async with session_scope() as db:
        svc = PhoneService(db)
        assert (await svc.current()).last_looked_at is None
        await svc.observe_qq_view(message_count=3, now=now, next_in_minutes=5)
        await svc.observe_qq_view(message_count=2, now=now - timedelta(minutes=1), next_in_minutes=45)
        await svc.observe_qq_view(message_count=0, now=now + timedelta(minutes=1), next_in_minutes=15)
        state = await svc.current()
        assert state.last_looked_at == now and state.next_look_at == now + timedelta(minutes=5)
        watching = await svc.start_watching(app="继续阅读")
        await svc.observe_qq_view(message_count=1, now=now + timedelta(minutes=2), next_in_minutes=15)
        assert await svc.current() == watching


def test_schedule_detail_outranks_parent_and_expired_or_replaced_details():
    now = utcnow()
    parent = SimpleNamespace(kind="work", is_leaf=False, layer="block", start_at=now, end_at=now + timedelta(hours=1))
    detail = SimpleNamespace(kind="walk", is_leaf=True, layer="hour", start_at=now, end_at=now + timedelta(minutes=5))
    gone = SimpleNamespace(kind="sleep", status="superseded", start_at=now, end_at=parent.end_at)
    for order in ((parent, detail, gone), (gone, detail, parent)):
        day = SimpleNamespace(state="ready", segments=order)
        assert schedule_dependency(day, now=now).value.kind == "walk"
        assert schedule_dependency(day, now=detail.end_at).value.kind == "work"
        assert schedule_dependency(day, now=parent.end_at).value is None


@pytest.mark.parametrize("length", [5, 501])
async def test_only_messages_in_decision_prompt_are_counted(logged_in, monkeypatch, endpoint, length):
    await _prepare(logged_in, monkeypatch)
    first, wid = await _enqueue(logged_in)
    from tests.integration.test_attention_polling import _seed_unseen

    second, = await _seed_unseen(wid, ["下一条只在放得下时出现"], start_seq=500)
    async with session_scope() as db:
        (await db.get(Message, first)).text = "读" * length
    endpoint.script.extend([LOOK, PASS])
    await worker.handle_attention_tick({})
    assert len(endpoint.requests) == 2
    request = str(endpoint.requests[1]["messages"])
    assert "读读读" in request
    assert ("下一条只在放得下时出现" in request) == (length == 5)
    async with session_scope() as db:
        assert (await db.get(Message, first)).attention_state == "seen"
        assert (await db.get(Message, second)).attention_state == ("seen" if length == 5 else "unseen")
    assert (await _phone(logged_in)).last_result == f"查看了 {2 if length == 5 else 1} 条 QQ 消息"


async def test_denied_only_candidate_cannot_consume_the_actors_opportunity(logged_in, monkeypatch, endpoint):
    await _prepare(logged_in, monkeypatch)
    mid, _ = await _enqueue(logged_in)
    monkeypatch.setattr(phone_attention, "current_worker_source", AsyncMock(return_value=False))
    await worker.handle_attention_tick({})
    view = await _phone(logged_in)
    assert view.last_looked_at is None and view.next_look_at is None and not endpoint.requests
    async with session_scope() as db:
        assert (await db.get(Message, mid)).attention_state == "unseen"

@pytest.mark.parametrize("enabled", [False, True])
async def test_only_a_selected_reply_with_permission_can_enter_delivery(logged_in, monkeypatch, endpoint, enabled):
    await _prepare(logged_in, monkeypatch)
    await _publish(logged_in, await _draft(logged_in, {
        "dialogue": {"group_reply_delivery_enabled": enabled},
    }))
    mid, wid = await _enqueue(logged_in)
    reply = AsyncMock(return_value=(True, ""))
    monkeypatch.setattr(worker, "_reply_in_group_window", reply)
    endpoint.script.extend([LOOK, ({"content": '{"respond":true,"reason":"想接话"}'}, "stop")])
    await worker.handle_attention_tick({"shadow": enabled})
    assert len(endpoint.requests) == 2
    assert reply.await_count == int(enabled)
    if enabled:
        assert reply.await_args.kwargs["window"].id == wid
        assert reply.await_args.kwargs["result"].target_message_id == mid
    async with session_scope() as db:
        assert (await db.get(Message, mid)).attention_state == "seen"
    assert (await _phone(logged_in)).last_looked_at


@pytest.mark.parametrize("global_defer,local_defer", [(True, True), (False, True), (True, False)])
async def test_phone_opens_only_under_its_window_policy(
    logged_in, monkeypatch, endpoint, global_defer, local_defer,
):
    from tests.integration.test_window_dialogue_policy import preview_operation, save_operation

    fake = await _prepare(logged_in, monkeypatch)
    mid, wid = await _enqueue(logged_in)
    req = {"set": {"group_attention_deferred": local_defer}, "clear": []}
    preview = await preview_operation(logged_in, wid, req)
    saved = await save_operation(logged_in, wid, req, preview.json()["preview_token"])
    assert saved.status_code == 200, saved.text
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"group_attention_deferred": global_defer}}))
    effective = (await logged_in.client.get(f"/v1/sessions/{wid}/dialogue-policy")).json()["fields"]
    assert effective["group_attention_deferred"]["source"] == "session"
    if local_defer:
        text = "这张画册只在打开群聊后可见"
        response = await _post(logged_in, _event_body(
            message_id=45991, message_type="group", sub_type="normal",
            group_id=int(GROUP), message=text, raw_message=text,
        ))
        assert response.json()["decision"] == "deferred_attention"
        endpoint.script.append(({"content": '{"action":"leave"}'}, "stop"))
    endpoint.script.append(PASS)
    await worker.handle_attention_tick({})
    inputs = [json.dumps(r["messages"], ensure_ascii=False) for r in endpoint.requests]
    assert inputs and ("群通知" in inputs[0]) == local_defer
    if local_defer:
        assert all(text not in prompt for prompt in inputs)
    async with session_scope() as session:
        row = await session.get(Message, mid)
        assert row.attention_state == ("unseen" if local_defer else "seen")
    assert not any("send_" in i["action"] for i in fake.sent)


@pytest.mark.parametrize("route", ["default", "explicit", "primary_only"])
async def test_group_notification_uses_only_configured_action_backup(logged_in, monkeypatch, endpoint, route, caplog):
    from tests.integration.test_speech_routes import read, save

    fake = await _prepare(logged_in, monkeypatch)
    main = {"provider_id": "fixture", "model_id": "action-main"}
    pair = {**main, "fallback_provider_id": "fixture", "fallback_model_id": "action-backup"}
    selected = {"default": {"mode": "default"}, "explicit": pair, "primary_only": main}[route]
    client = logged_in.client
    await save(
        client, await read(client),
        model_routing={"default_model": pair},
        profiles=[{"profile": "life.action", **selected}],
    )
    mid, _ = await _enqueue(logged_in)
    endpoint.fail_request = 1
    endpoint.script.extend([PASS, LOOK, PASS])
    await worker.handle_attention_tick({})
    expected = route != "primary_only"
    assert ("群通知暂未打开 status=error" in caplog.text) == (not expected)
    attempts = [req for req in endpoint.requests if "群通知" in req["messages"][1]["content"]]
    assert [req["model"] for req in attempts] == (["action-main", "action-backup"] if expected else ["action-main"])
    if expected:
        assert attempts[0]["messages"] == attempts[1]["messages"]
    assert all("仅供本群" not in str(req) for req in attempts)
    async with session_scope() as db:
        message = await db.get(Message, mid)
        assert message.attention_state == ("seen" if expected else "unseen")
    assert bool((await _phone(logged_in)).last_looked_at) == expected
    assert not any(item["action"].startswith("send_") for item in fake.sent)


async def test_notification_uses_action_timeout_and_returns_ordinary_cursors(logged_in, monkeypatch, endpoint):
    await _prepare(logged_in, monkeypatch)
    mid, wid = await _enqueue(logged_in)
    original = phone_attention.request_behavior
    active = []

    async def during_choice(router, effective, **kwargs):
        async with session_scope() as db:
            cursor = await db.get(AttentionCursorRow, wid, with_for_update={"nowait": True})
            timeout = effective.model_timeout("life.action")
            active.append((kwargs.get("timeout", timeout), timeout, cursor.lease_until))
        return await original(router, effective, **kwargs)

    monkeypatch.setattr(phone_attention, "request_behavior", during_choice)
    endpoint.script.extend([LOOK, PASS])
    await worker.handle_attention_tick({})
    assert len(active) == 1 and active[0][0] == active[0][1] and active[0][2] is None, active
    async with session_scope() as db:
        assert (await db.get(Message, mid)).attention_state == "seen"


@pytest.mark.parametrize("outcome", ["slow_success", "timeout", "new_mention", "shutdown", "expired", "new_view"])
async def test_notification_wait_is_independent_and_resumes_only_its_own_choice(
    logged_in, monkeypatch, endpoint, outcome, caplog,
):
    from ling.infra.models import PhoneStateRow
    from ling.models.openai_compatible import OpenAICompatibleProvider

    env = logged_in
    await _prepare(env, monkeypatch)
    seconds = 1 if outcome == "timeout" else 12
    await _publish(env, await _draft(env, {
        "request_policy": {"timeout_seconds": seconds, "first_response_seconds": seconds},
    }))
    mid, wid = await _enqueue(env)
    entered, release = asyncio.Event(), asyncio.Event()
    original_stream = OpenAICompatibleProvider.stream

    async def delayed(self, request):
        if request.profile == "life.action":
            assert request.timeout_seconds == seconds
            entered.set()
            await release.wait()
            if outcome == "slow_success":
                await asyncio.sleep(5.1)
        async for item in original_stream(self, request):
            yield item

    monkeypatch.setattr(OpenAICompatibleProvider, "stream", delayed)
    endpoint.script.extend([LOOK, PASS])
    finished = []

    async def resume(selection):
        finished.append(selection.status)
        await worker.handle_attention_tick({"_notification": selection})

    jobs = phone_attention.PhoneChoices(resume)
    try:
        await worker.handle_attention_tick({"_notification": jobs})
        await asyncio.wait_for(entered.wait(), 2)
        assert jobs.busy
        async with session_scope() as db:
            cursor = await db.get(AttentionCursorRow, wid, with_for_update={"nowait": True})
            assert cursor.lease_until is None
            cursor.next_due_at = utcnow()
            assert (await db.get(Message, mid)).attention_state == "unseen"
        # Another worker has no access to this process's pending task.
        await worker.handle_attention_tick({})
        assert not endpoint.requests
        async with session_scope() as db:
            phone = await db.get(PhoneStateRow, env.settings.actor_id)
            cursor = await db.get(AttentionCursorRow, wid)
            if outcome == "new_mention":
                cursor.mention_deadline = utcnow() + timedelta(minutes=1)
            if outcome == "expired":
                newer = utcnow() + timedelta(minutes=5)
                phone.next_look_at = newer
                cursor.lease_until = newer
            if outcome == "new_view":
                await PhoneService(db, actor_id=env.settings.actor_id).observe_qq_view(message_count=1)
        if outcome != "shutdown":
            if outcome != "timeout":
                release.set()
            await asyncio.wait_for(jobs.task, timeout=15)
    finally:
        await jobs.close()
    assert not jobs.busy
    if outcome == "timeout":
        assert finished == ["timeout"] and "群通知暂未打开 status=timeout" in caplog.text
        assert (await _phone(env)).next_look_at is None
        async with session_scope() as db:
            row = await db.get(PhoneStateRow, env.settings.actor_id)
            assert "retry_at" in row.opportunity and "closed" not in row.opportunity
    elif outcome == "shutdown":
        assert not finished
    else:
        assert finished == ["look"]
    async with session_scope() as db:
        assert (await db.get(Message, mid)).attention_state == ("seen" if outcome == "slow_success" else "unseen")
        if outcome == "expired":
            assert (await db.get(AttentionCursorRow, wid)).lease_until == newer
            assert (await db.get(PhoneStateRow, env.settings.actor_id)).next_look_at == newer
    assert len(endpoint.requests) == (2 if outcome == "slow_success" else 0 if outcome in {"timeout", "shutdown"} else 1)
