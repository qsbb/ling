"""独立验收的活动与主动分享场景。只在冻结的验收快照执行。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.activity.service import ActivityService
from ling.infra.db import session_scope
from ling.infra.models import DeliveryReceiptRow, Message, ProactiveOpportunity, Window, WorldPlace
from ling.infra.security import SecretBox
from ling.kernel.continuity_sharing import share_decision
from ling.kernel.proactive.dispatch import dispatch_pending
from ling.settings.service import ConfigService
from tests.integration.conftest import TestEnv
from tests.integration.test_onebot_loop import CFG, FakeOneBot, _bind
from tests.integration.test_proactive_dispatch_policy import _publish_dialogue

from .test_independent_onebot import _completed_prompt, _consent, _install, _qq, _row

pytestmark = pytest.mark.w0_web
FACT = "我喜欢青桐街。"


class _SharingModel:
    def __init__(self, action: str = "share") -> None:
        self.action = action
        self.prompts: list[str] = []
        self.expressions: list[str] = []

    async def stream(self, *_args, messages, **_kwargs):
        from ling.models.router import StreamOutcome
        from ling.ports.model import ModelChunk

        if any("此刻自己的意愿" in message.content for message in messages):
            self.expressions.append("\n".join(message.content for message in messages))
            text = "青桐街让我想起了你。" if len(self.prompts) == 1 else "又想起了青桐街的梧桐。"
            if self.prompts and json.loads(self.prompts[-1]).get("地点") == "房间":
                text = "刚在房间走了一圈。"
        else:
            self.prompts.append(messages[-1].content)
            result = {"action": self.action}
            if self.action == "later":
                result["after_minutes"] = 15
            text = json.dumps(result, ensure_ascii=False)
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)


class _Platform(FakeOneBot):
    def __init__(self) -> None:
        super().__init__()
        self.result = "success"
        self.confirmed: list[dict] = []
        self.receipt_requested = 0
        self.sending: asyncio.Event | None = None
        self.resume: asyncio.Event | None = None

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/get_friend_msg_history":
            self.receipt_requested += 1
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"messages": self.confirmed}})
        response = await super().handler(request)
        if request.url.path != "/send_private_msg":
            return response
        if self.sending is not None and self.resume is not None:
            self.sending.set()
            await self.resume.wait()
        if self.result == "timeout":
            raise httpx.ReadTimeout("fixture: request received but response lost", request=request)
        if self.result == "failure":
            return httpx.Response(200, json={"status": "failed", "retcode": 100, "data": None})
        return httpx.Response(
            200, json={"status": "ok", "retcode": 0, "data": {"message_id": 9000 + len(self.sent)}},
        )


async def _base(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, *, quiet_at: datetime | None = None,
    route_id: str = CFG.instance_id, fact: str = FACT,
) -> tuple[_Platform, str]:
    transport = _Platform()
    connector = await _install(
        logged_in, transport, config=replace(CFG, supports_proactive=True), route_instance=route_id,
    )
    await _bind(logged_in)
    await _consent(logged_in, "proactive_contact")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", None)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    preferences = {"proactive_daily_limit": 5}
    if quiet_at is not None:
        local = quiet_at.astimezone(ZoneInfo("Asia/Shanghai"))
        minute = local.hour * 60 + local.minute
        preferences.update(quiet_start_minute=(minute - 1) % 1440, quiet_end_minute=(minute + 1) % 1440)
    await _publish_dialogue(logged_in, preferences)
    result = await _qq(logged_in, 682001, fact, instance_id=route_id)
    await _completed_prompt(result)
    source = await _row(fact)
    async with session_scope() as session:
        window = await session.get(Window, source.window_id)
        assert window is not None
        past = datetime.now(UTC) - timedelta(days=1)
        window.last_message_at = past
        for message in await session.scalars(select(Message).where(Message.window_id == window.id)):
            message.created_at = past
        session.add(WorldPlace(id="qa-qingtong", actor_id=logged_in.settings.actor_id, name="青桐街"))
        session.add(WorldPlace(id="qa-room", actor_id=logged_in.settings.actor_id, name="房间"))
    assert await worker.drain_outbox(limit=3, only_topic="memory.extract") == 1

    async def for_draft(window: Window):
        assert window.id == source.window_id
        return connector

    async def for_dispatch(*_args, **_kwargs):
        return connector

    monkeypatch.setattr(worker, "_connector_for_window", for_draft)
    monkeypatch.setattr(worker, "_group_reply_connector", for_dispatch)
    return transport, source.window_id


async def _activity(
    env: TestEnv, *, place_id: str, state: str, evidence_kind: str | None = None,
) -> str:
    async with session_scope() as session:
        service = ActivityService(session, actor_id=env.settings.actor_id)
        activity = await service.propose(kind="walking", place_id=place_id, origin="simulated")
        if state != "cancelled":
            await service.transition(activity.activity_id, "running")
        kwargs = {}
        if state == "completed":
            kwargs["completion_evidence"] = (
                "完成青桐街散步" if place_id == "qa-qingtong" else "在房间独自走了一圈"
            )
        if evidence_kind:
            kwargs["evidence_kind"] = evidence_kind
        await service.transition(activity.activity_id, state, **kwargs)
        return activity.activity_id


async def _activity_history(env: TestEnv) -> dict[str, dict]:
    response = await env.client.get("/v1/activity")
    assert response.status_code == 200, response.text
    return {entry["activity_id"]: entry for entry in response.json()["history"]}


async def _candidates() -> list[ProactiveOpportunity]:
    async with session_scope() as session:
        return list(await session.scalars(
            select(ProactiveOpportunity).where(ProactiveOpportunity.reason_code == "activity_done")
        ))


async def _proactive_history(env: TestEnv, candidate_id: str) -> dict:
    response = await env.client.get("/v1/proactive")
    assert response.status_code == 200, response.text
    result = response.json()
    rows = result["recent"] + result["pending"]
    return next(row for row in rows if row["opportunity_id"] == candidate_id)


@pytest.mark.parametrize("context", ["one", "several", "changed", "direct", "unrelated", "other_preference"])
async def test_a_place_reference_is_a_clue_and_does_not_change_the_preference(logged_in, monkeypatch, context):
    from ling.infra.models import MemoryRow
    from ling.kernel.continuity_sharing import _share_context_now, share_evidence
    from tests.integration.test_w0_web import _new_session, _send

    env = logged_in
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", None)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    await _consent(env, "proactive_contact")
    window = await _new_session(env.client)
    earlier = "上次去青桐街的白鲸旧书店，拿到一张蓝绣球书签。"
    if context == "several":
        earlier = "上次走过青桐街和琉璃街，拿到一张蓝绣球书签。"
    await _send(env.client, window, earlier)
    if context == "changed":
        await _send(env.client, window, "换个话题吧。")
    elif context == "unrelated":
        await _send(env.client, window, "我今天喝了两杯热茶。")
    elif context == "other_preference":
        await _send(env.client, window, "我喜欢乌龙茶。")
    preference = "青桐街" if context == "direct" else "那条街"
    await _send(env.client, window, f"我喜欢的是{preference}，书店是哪家我其实记不清。")
    await worker.drain_outbox(limit=4, only_topic="memory.extract")
    async with session_scope() as db:
        likes = list(await db.scalars(select(MemoryRow.value).where(
            MemoryRow.slot == "likes", MemoryRow.retracted.is_(False), MemoryRow.superseded_by.is_(None),
        )))
        assert sorted(likes) == sorted([preference, "乌龙茶"] if context == "other_preference" else [preference])
        db.add(WorldPlace(id="qa-qingtong", actor_id=env.settings.actor_id, name="青桐街"))
        db.add(WorldPlace(id="qa-liuli", actor_id=env.settings.actor_id, name="琉璃街"))
    await _activity(env, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    if context in {"changed", "unrelated", "other_preference"}:
        assert not await _candidates()
        return
    share, = await _candidates()
    now = datetime.now(UTC)
    async with session_scope() as db:
        item = await share_evidence(db, share, now=now)
        assert item and item.window.id == window
        decision = await _share_context_now(db, share, item, persona=None, now=now)
        clue = decision.context["当时聊过"]
        assert preference in clue and "蓝绣球" not in clue and "旧书店" not in clue
        from ling.kernel.proactive.bound_draft import _initiative

        assert decision.context["模拟活动"] == "散步"
        wish, raw, _ = _initiative(share, decision)
        story = json.loads(raw)
        assert "新的见闻" not in wish
        assert story["我的模拟经历"]["模拟活动"] == "散步"
        assert story["以前聊过"] == clue
        if context == "direct":
            assert "我还不确定的事" not in decision.context and "我还不确定的事" not in story
        else:
            assert "青桐街" not in clue
            uncertainty = decision.context["我还不确定的事"]
            assert "青桐街" in uncertainty and story["我还不确定的事"] == uncertainty
        # A withdrawal affects only the associations that actually used this source.
        previous = await db.scalar(select(Message).where(Message.window_id == window, Message.text == earlier))
        previous.retracted_at = now
        await db.flush()
        assert bool(await share_evidence(db, share, now=now)) == (context == "direct")


async def test_only_related_completed_activity_enters_shares(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _transport, window_id = await _base(logged_in, monkeypatch)
    relevant = await _activity(
        logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome",
    )
    independent = await _activity(
        logged_in, place_id="qa-room", state="completed", evidence_kind="simulated_outcome",
    )
    cancelled = await _activity(logged_in, place_id="qa-qingtong", state="cancelled")
    clock_only = await _activity(logged_in, place_id="qa-qingtong", state="completed")

    timeline = await _activity_history(logged_in)
    assert timeline[relevant]["state"] == timeline[independent]["state"] == "completed"
    assert timeline[cancelled]["state"] == "cancelled"
    assert timeline[clock_only]["state"] == "completed"
    await worker.handle_proactive_collect({})
    await worker.handle_proactive_collect({})
    candidates = await _candidates()
    assert len(candidates) == 1, [(row.id, row.source_event_id) for row in candidates]
    share = candidates[0]
    assert share.subject_id == logged_in.subject_id and not share.reply_expected
    assert share.source_event_id and relevant in share.source_event_id
    assert share.best_until and share.not_before and share.best_until > share.not_before
    web = await _proactive_history(logged_in, share.id)
    assert web.get("activity_id") == relevant and web.get("target_window_id") == window_id, web
    assert web.get("related_memory_id"), web


async def _dispatch_at(env: TestEnv, now: datetime) -> dict:
    async with session_scope() as session:
        config = ConfigService(
            session, SecretBox(env.settings), test_mode_default=env.settings.test_mode,
            persona_id=env.settings.persona_id,
        )
        return await dispatch_pending(
            session, actor_id=env.settings.actor_id, connector=None, config_reader=config,
            subject_timezone="Asia/Shanghai", connector_for_window=worker._group_reply_connector,
            deliver_to_web=True, now=now,
            review_share=lambda row, moment: share_decision(session, row, now=moment),
        )


@pytest.mark.parametrize("result", ["late_confirmation", "revoked_after_send"])
async def test_delivery_completion_keeps_actual_result_and_uses_default_bot_route(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, result: str,
) -> None:
    transport, window_id = await _base(logged_in, monkeypatch, route_id="default")
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", _SharingModel())
    await worker.handle_proactive_draft({})
    candidate, = await _candidates()
    initial_calls = len(transport.sent)
    if result == "late_confirmation":
        from ling.infra.models import Operation

        transport.result = "timeout"
        await worker.handle_proactive_dispatch({})
        assert transport.receipt_requested == 1
        async with session_scope() as session:
            row = await session.get(ProactiveOpportunity, candidate.id)
            assert row is not None and row.state == "uncertain" and row.sent_at is None
            operation = await session.get_one(Operation, row.delivery_operation_id)
            assert operation.payload.get("reconcile_next_at")
            operation.payload = {**operation.payload, "reconcile_next_at": None}
        transport.confirmed = [{
            "message_id": 901282, "sender": {"user_id": int(CFG.self_id)},
            "message": transport.sent[-1]["body"]["message"], "time": int(datetime.now(UTC).timestamp()),
        }]
        from ling.domains.goals import delivery_reconcile

        monkeypatch.setattr(delivery_reconcile, "RECONCILE_PAUSE_SECONDS", 0)
        resolver = worker._group_reply_connector

        async def reconcile_connector(channel, window_ref, *, instance_key=None):
            assert (channel, instance_key) == ("onebot", ("onebot", "default"))
            assert window_ref.startswith(f"{CFG.instance_id}:private:")
            return await resolver(channel, window_ref, instance_key=instance_key)

        monkeypatch.setattr(worker, "_group_reply_connector", reconcile_connector)
        await worker.handle_delivery_reconcile({})
        await worker.handle_delivery_reconcile({})
        assert transport.receipt_requested == 2
    else:
        transport.sending, transport.resume = asyncio.Event(), asyncio.Event()
        async with asyncio.TaskGroup() as group:
            group.create_task(worker.handle_proactive_dispatch({}))
            try:
                await asyncio.wait_for(transport.sending.wait(), timeout=5)
                await _consent(logged_in, "proactive_contact", granted=False)
            finally:
                transport.resume.set()
        await worker.handle_proactive_collect({})
        await worker.handle_proactive_dispatch({})

    assert len(transport.sent) == initial_calls + 1
    async with session_scope() as session:
        row = await session.get(ProactiveOpportunity, candidate.id)
        assert row is not None and row.state == "sent" and row.sent_at and row.delivery_operation_id
        receipt = await session.scalar(select(DeliveryReceiptRow).where(
            DeliveryReceiptRow.operation_id == row.delivery_operation_id,
            DeliveryReceiptRow.state.in_(("sent", "delivered")),
        ))
        assert receipt is not None
        history = list(await session.scalars(select(Message).where(
            Message.window_id == window_id, Message.role == "actor", Message.text == row.draft_text,
        )))
        assert len(history) == 1
        if result == "revoked_after_send":
            from ling.kernel.continuity_sharing import share_context

            window = await session.get(Window, window_id)
            assert window is not None
            assert await share_context(session, window=window, subject_id=row.subject_id, text="青桐街") == ""


async def test_qq_user_reminder_is_delivered_during_share_pause(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.domains.goals.service import GoalsService
    from ling.infra.models import CommitmentRow

    transport, window_id = await _base(logged_in, monkeypatch, route_id="default")
    due = datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(hours=2)
    content = "查看青桐街的演出时间"
    request = f"请在 {due:%Y-%m-%d %H:%M} 提醒我{content}"
    before = len(transport.sent)
    booked = await _qq(logged_in, 682004, request, instance_id="default")
    assert booked["delivered"] and "已约好" in str(transport.sent[before:])
    before = len(transport.sent)
    paused = await _qq(logged_in, 682005, "暂停主动联系", instance_id="default")
    assert paused["delivered"] and "约好的提醒仍会处理" in str(transport.sent[before:])
    async with session_scope() as session:
        reminder = await session.scalar(select(CommitmentRow).where(CommitmentRow.text == content))
        assert reminder is not None and reminder.window_id == window_id and reminder.state == "active"
        reminder_id = reminder.id
        assert reminder.reserved_until == reminder.due_at
        await GoalsService(session).reschedule(reminder.id, datetime.now(UTC) - timedelta(seconds=1))

    original_count = len(transport.sent)
    await worker.handle_commitment_dispatch({})
    await worker.handle_commitment_dispatch({})
    assert len(transport.sent) == original_count + 1
    assert transport.sent[-1]["action"] == "send_private_msg" and content in str(transport.sent[-1]["body"])
    async with session_scope() as session:
        reminder = await session.get(CommitmentRow, reminder_id)
        assert reminder is not None and reminder.state == "delivered" and reminder.delivery_operation_id
        assert await session.scalar(select(DeliveryReceiptRow.id).where(
            DeliveryReceiptRow.operation_id == reminder.delivery_operation_id,
            DeliveryReceiptRow.state.in_(("sent", "delivered")),
        ))


@pytest.mark.parametrize("mode", ["success", "quiet", "topic", "paused", "failure", "timeout"])
async def test_same_activity_candidate_reaches_only_allowed_qq_delivery(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    quiet_at = datetime.now(UTC) + timedelta(minutes=5) if mode == "quiet" else None
    transport, window_id = await _base(logged_in, monkeypatch, quiet_at=quiet_at)
    await _activity(
        logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome",
    )
    await worker.handle_proactive_collect({})
    candidate, = await _candidates()
    assert not candidate.draft_text
    model = _SharingModel()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert len(model.prompts) == 1
    assert len(model.expressions) == 1 and "青桐街" in model.expressions[0]
    context = json.loads(model.prompts[0])
    assert context["地点"] == "青桐街" and context["模拟活动"] == "散步"
    assert context["最近的话题"] == FACT and "青桐街" in context["当时聊过"]
    async with session_scope() as session:
        before = await session.get(ProactiveOpportunity, candidate.id)
        assert before is not None and before.draft_text, before
        share_text = before.draft_text
    assert "青桐街" in share_text and "想起" in share_text, share_text
    assert "怀表" not in share_text and "铜铃" not in share_text, share_text

    if mode == "topic":
        await _qq(logged_in, 682002, "别再提青桐街")
    elif mode == "paused":
        await _qq(logged_in, 682003, "暂停主动联系")
    elif mode in {"failure", "timeout"}:
        transport.result = mode
    baseline_platform_calls = len(transport.sent)
    if quiet_at is None:
        await worker.handle_proactive_dispatch({})
        await worker.handle_proactive_dispatch({})
    else:
        await _dispatch_at(logged_in, quiet_at)
        assert len(transport.sent) == baseline_platform_calls
        async with session_scope() as session:
            deferred = await session.get(ProactiveOpportunity, candidate.id)
            assert deferred is not None and deferred.state in {"candidate", "bound_candidate"}
            assert deferred.last_gate_allowed is False and deferred.sent_at is None
        awake_at = quiet_at + timedelta(minutes=3)
        await _dispatch_at(logged_in, awake_at)
        assert not deferred.draft_text and len(transport.sent) == baseline_platform_calls
        await worker.handle_proactive_draft({})
        assert len(model.prompts) == 2
        share_text = "又想起了青桐街的梧桐。"
        await _dispatch_at(logged_in, awake_at)
    platform_calls = len(transport.sent) - baseline_platform_calls
    blocked = mode in {"topic", "paused"}
    assert platform_calls == (0 if blocked else 1), transport.sent[baseline_platform_calls:]

    delivered = mode in {"success", "quiet"}
    if platform_calls:
        assert share_text in str(transport.sent[-1]["body"]), transport.sent[-1]
    async with session_scope() as session:
        after = await session.get(ProactiveOpportunity, candidate.id)
        assert after is not None
        if delivered:
            assert after.sent_at is not None and after.delivery_operation_id and after.state == "sent"
            receipt = await session.scalar(select(DeliveryReceiptRow).where(
                DeliveryReceiptRow.operation_id == after.delivery_operation_id,
            ))
            assert receipt is not None and receipt.state in {"delivered", "sent"}
        elif mode == "timeout":
            assert after.sent_at is None and after.delivery_state == "uncertain"
        else:
            assert after.sent_at is None and after.state != "sent"
        visible = list(await session.scalars(select(Message).where(
            Message.window_id == window_id, Message.role == "actor", Message.text == share_text,
        )))
        assert bool(visible) is delivered, [(m.id, m.text) for m in visible]
        assert len(visible) <= 1


@pytest.mark.parametrize("first_kind,first_title", [
    ("walk", "去青桐街散步"),
    ("reading", "去青桐街读一会儿小说"),
    ("reading", "青桐街树荫下读一会儿小说"),
])
async def test_calendar_advances_offline_and_uses_only_a_simulated_outcome(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, first_kind: str, first_title: str,
) -> None:
    from ling.infra.models import ActivityRow, ScheduleSegmentRow
    from tests.integration.test_activity_boundaries import _insert_segment
    from tests.integration.test_life_timeline import _insert_plan

    _transport, _window_id = await _base(logged_in, monkeypatch)
    # Choose an afternoon earlier than the test clock. The source exchange was
    # one day earlier, so both the forward and replayed worker see the facts.
    local = datetime.now(ZoneInfo("Asia/Shanghai"))
    if local.hour < 10:
        local = (local - timedelta(days=1)).replace(hour=11)
    else:
        local = local.replace(hour=8)
    base = local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
    plan = await _insert_plan(local.date())
    inputs = [
        (first_title, "qa-qingtong"),
        ("去房间走一圈", "qa-room"),
        ("再去青桐街散步", "qa-qingtong"),
        ("准备去青桐街散步", "qa-qingtong"),
    ]
    segments = []
    for index, (title, place) in enumerate(inputs):
        start = base + timedelta(minutes=25 * index)
        end = start + timedelta(minutes=20)
        segment = await _insert_segment(
            plan, start_at=start, end_at=end, title=title, kind=first_kind if index == 0 else "walk",
        )
        async with session_scope() as session:
            row = await session.get(ScheduleSegmentRow, segment)
            assert row is not None
            row.place_id = place
        segments.append((segment, start, end))

    async def tick(moment: datetime) -> None:
        monkeypatch.setattr(worker, "utcnow", lambda: moment)
        await worker.handle_life_tick({})

    async def activities() -> dict[str, ActivityRow]:
        async with session_scope() as session:
            rows = list(await session.scalars(select(ActivityRow)))
            return {row.schedule_segment_id: row for row in rows if row.schedule_segment_id}

    for index, (segment, start, end) in enumerate(segments):
        await tick(start + timedelta(minutes=1))
        running = await activities()
        assert running[segment].state == "proposed", (segment, running)
        from tests.integration.test_activity_boundaries import _choose_simulation

        await _choose_simulation(logged_in, start + timedelta(minutes=1))
        assert (await activities())[segment].state == "running"
        if index < 3:
            await tick(start + timedelta(minutes=12))
        if index == 2:
            async with session_scope() as session:
                stopped = await session.get(ScheduleSegmentRow, segment)
                assert stopped is not None
                stopped.status = "cancelled"
            await tick(start + timedelta(minutes=13))
        await tick(end + timedelta(minutes=1))

    expected = await activities()
    keys = [row_id for row_id, _start, _end in segments]
    assert expected[keys[0]].state == expected[keys[1]].state == "completed", {
        key: entry.state for key, entry in expected.items()
    }
    assert expected[keys[2]].state == "cancelled", expected[keys[2]].state
    assert expected[keys[3]].state in {"paused", "cancelled"}, expected[keys[3]].state
    with pytest.MonkeyPatch.context() as replay:
        replay.setattr(worker, "utcnow", lambda: segments[-1][2] + timedelta(minutes=2))
        await worker.handle_life_tick({})
    assert {key: row.id for key, row in (await activities()).items()} == {
        key: row.id for key, row in expected.items()
    }

    await worker.handle_proactive_collect({})
    share, = await _candidates()
    assert expected[keys[0]].id in share.source_event_id
    if first_kind == "reading":
        from ling.kernel.continuity_sharing import _share_context_now, share_context, share_evidence

        moment = worker.utcnow()
        monkeypatch.setattr("ling.kernel.continuity_sharing.utcnow", lambda: moment)
        async with session_scope() as db:
            item = await share_evidence(db, share, now=moment)
            assert item
            decision = await _share_context_now(db, share, item, persona=None, now=moment)
            reply = await share_context(db, window=item.window, subject_id=share.subject_id, text="青桐街怎么样？")
            for material in (str(decision.context), reply):
                assert "阅读" in material and "青桐街" in material
                assert "经过青桐街" not in material and "小说" not in material


async def test_place_can_bring_up_a_nonwalking_activity_without_inventing_an_outing(logged_in, monkeypatch):
    from ling.kernel.continuity_sharing import share_context

    transport, target = await _base(logged_in, monkeypatch)
    before = len(transport.sent)
    async with session_scope() as db:
        service = ActivityService(db, actor_id=logged_in.settings.actor_id)
        for visibility in ("actor_private", "subject_private"):
            activity = await service.propose(kind="写生", place_id="qa-qingtong", visibility=visibility)
            await service.transition(activity.activity_id, "running")
            await service.transition(
                activity.activity_id, "completed", evidence_kind="simulated_outcome",
                completion_evidence="在街边画了会儿素描",
            )
    model = _SharingModel("chat")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_collect({})
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    share, = await _candidates()
    assert share.source_event_id == f"activity:{activity.activity_id}"
    assert len(model.prompts) == 1 and len(transport.sent) == before
    assert json.loads(model.prompts[0])["模拟活动"] == "写生"

    async with session_scope() as db:
        window = await db.get_one(Window, target)
        reply = await share_context(db, window=window, subject_id=share.subject_id, text="聊聊青桐街吧。")
        assert "写生" in reply and "青桐街" in reply
        assert "经过" not in reply and "散步" not in reply and "素描" not in reply


async def _accepted_share(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> tuple[_Platform, str]:
    transport, _window_id = await _base(logged_in, monkeypatch)
    await _activity(
        logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome",
    )
    await worker.handle_proactive_collect({})
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", _SharingModel())
    await worker.handle_proactive_draft({})
    candidate, = await _candidates()
    assert candidate.state == "bound_candidate" and candidate.draft_text
    return transport, candidate.id


@pytest.mark.parametrize(
    "text,level,summary",
    [
        ("青桐街我看到了。", "received", "对方说已收到"),
        ("青桐街我明白你的意思。", "understood", "对方表示理解"),
        ("青桐街，我同意。", "agreed", "对方明确认可"),
        ("关于青桐街，我之前理解错了。", "misunderstood", "不同的理解"),
    ],
)
async def test_acknowledgement_requires_an_explicit_user_message(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, text: str, level: str, summary: str,
) -> None:
    _transport, candidate_id = await _accepted_share(logged_in, monkeypatch)
    await worker.handle_proactive_dispatch({})
    before = await _completed_prompt(await _qq(logged_in, 686001, "你给我发过青桐街的事吗？"))
    assert "已确认发出" in str(before["messages"]), before["messages"]
    assert "是否阅读、理解或认可仍未知" in str(before["messages"]), before["messages"]

    result = await _qq(logged_in, 686002, text)
    await _completed_prompt(result)
    user_message = await _row(text)
    async with session_scope() as session:
        row = await session.get(ProactiveOpportunity, candidate_id)
        assert row is not None and row.state == "sent", row
        assert row.acknowledgement == level and row.acknowledged_message_id == user_message.id
    after = await _completed_prompt(await _qq(logged_in, 686003, "我们后来怎么聊青桐街的？"))
    assert summary in str(after["messages"]), after["messages"]


async def test_user_can_revoke_queued_share_before_platform_call(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport, candidate_id = await _accepted_share(logged_in, monkeypatch)
    calls = len(transport.sent)
    await _consent(logged_in, "proactive_contact", granted=False)
    await worker.handle_proactive_dispatch({})
    await _consent(logged_in, "proactive_contact")
    await worker.handle_proactive_dispatch({})
    assert len(transport.sent) == calls
    async with session_scope() as session:
        row = await session.get(ProactiveOpportunity, candidate_id)
        assert row is not None and row.sent_at is None
        assert row.state == "rejected" and row.draft_text is None
    history = await _proactive_history(logged_in, candidate_id)
    assert "主动联系授权已失效" in str(history), history


async def test_related_chat_can_share_then_consume_candidate_without_duplicate(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.models.router import StreamOutcome
    from ling.ports.model import ModelChunk

    transport, candidate_id = await _accepted_share(logged_in, monkeypatch)
    unrelated = await _completed_prompt(await _qq(logged_in, 687001, "刚才跟同事吵架了，有点烦。"))
    assert "在模拟活动中经过青桐街" not in str(unrelated["messages"])
    before = len(transport.sent)
    await worker.handle_proactive_dispatch({})
    assert len(transport.sent) == before
    async with session_scope() as session:
        item = await session.get(ProactiveOpportunity, candidate_id)
        assert item is not None and item.state == "candidate" and item.sent_at is None

    router = logged_in.app.state.router
    original_stream = router.stream
    naturally_shared = "我刚才在青桐街走了一圈，想起你聊过这条街。"

    async def generate(config, *, profile, messages, **kwargs):
        evidence = "\n".join(str(entry.content) for entry in messages)
        if profile == "dialogue.fast" and "在模拟活动中经过青桐街" in evidence:
            yield ModelChunk(delta=naturally_shared), StreamOutcome()
            yield ModelChunk(done=True), StreamOutcome(text=naturally_shared)
            return
        async for chunk in original_stream(config, profile=profile, messages=messages, **kwargs):
            yield chunk

    monkeypatch.setattr(router, "stream", generate)
    related = await _completed_prompt(await _qq(logged_in, 687002, "聊聊青桐街吧，你有想到什么吗？"))
    assert "在模拟活动中经过青桐街" in str(related["messages"]), related["messages"]
    assert any(naturally_shared in str(record["body"]) for record in transport.sent[before:])
    async with session_scope() as session:
        item = await session.get(ProactiveOpportunity, candidate_id)
        assert item is not None and item.state == "continued" and item.sent_at is None
    after = len(transport.sent)
    await worker.handle_proactive_dispatch({})
    assert len(transport.sent) == after


@pytest.mark.parametrize("action", ["keep", "later", "chat", "invalid", "no_model", "revoke"])
async def test_activity_can_remain_private_or_wait_for_conversation(logged_in, monkeypatch, action):
    transport, _ = await _base(logged_in, monkeypatch)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    model = _SharingModel(action)
    if action != "no_model":
        monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    if action == "revoke":
        await _consent(logged_in, "proactive_contact", granted=False)
    before = len(transport.sent)
    for _ in range(2):
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
    row, = await _candidates()
    assert not row.draft_text and not row.sent_at and len(transport.sent) == before
    assert len(model.prompts) == (0 if action in {"no_model", "revoke"} else 1)
    assert not model.expressions
    if action == "chat":
        assert row.state == "candidate" and row.not_before == row.expires_at
        prompt = await _completed_prompt(await _qq(logged_in, 687099, "聊聊青桐街吧。"))
        assert "在模拟活动中经过青桐街" in str(prompt["messages"])
    elif action == "later":
        assert row.state == "candidate" and datetime.now(UTC) < row.not_before < row.expires_at
    elif action == "no_model":
        assert row.state == "candidate"
    else:
        assert row.state == "rejected"


@pytest.mark.parametrize("choice", ["share", "keep", "later", "limit", "unconfirmed"])
async def test_a_different_outing_after_silence_is_a_new_choice(logged_in, monkeypatch, choice):
    transport, _ = await _base(logged_in, monkeypatch, fact="我喜欢青桐街和房间。")
    model = _SharingModel()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    first, = await _candidates()
    assert first.state == "sent" and first.sent_at and not first.acknowledged_message_id
    before = len(transport.sent)
    zone = ZoneInfo("Asia/Kathmandu")
    async with session_scope() as db:
        from ling.settings.user_preferences import save_user_timezone

        await save_user_timezone(db, subject_id=first.subject_id, raw=zone.key)
    if choice == "limit":
        await _publish_dialogue(logged_in, {"proactive_daily_limit": 1})
    elif choice == "unconfirmed":
        async with session_scope() as db:
            prior = await db.get_one(ProactiveOpportunity, first.id)
            prior.delivery_operation_id = None
        model.action = "keep"
    else:
        model.action = choice
    second = await _activity(logged_in, place_id="qa-room", state="completed", evidence_kind="simulated_outcome")
    for _ in range(2):
        await worker.handle_proactive_collect({})
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
    rows = await _candidates()
    assert len(rows) == 2
    row, = [r for r in rows if r.source_event_id == f"activity:{second}"]
    if choice == "limit":
        assert len(model.prompts) == 1 and len(transport.sent) == before and not row.sent_at
        return
    assert len(model.prompts) == 2
    prompt = json.loads(model.prompts[1])
    assert prompt["地点"] == "房间"
    if choice == "unconfirmed":
        assert "上次在这里分享活动" not in prompt and row.state == "rejected"
        assert len(transport.sent) == before
        return
    previous = prompt["上次在这里分享活动"]
    assert previous["发出时间"] == first.sent_at.astimezone(zone).isoformat()
    for key in ("当前时间", "最近交谈时间", "结束时间"):
        assert prompt[key].endswith("+05:45")
    assert "阅读、理解或认可仍未知" in previous["回应"]
    assert first.draft_text not in model.prompts[1]
    assert len(transport.sent) == before + int(choice == "share")
    assert row.state == {"share": "sent", "keep": "rejected", "later": "candidate"}[choice]
    if choice == "share":
        assert "刚在房间走了一圈" in str(transport.sent[-1]["body"])
        assert "上次在这里分享活动" not in model.expressions[-1]
        material = json.loads(model.expressions[-1].splitlines()[-1])
        assert material["我的模拟经历"] == {key: prompt[key] for key in ("模拟活动", "地点", "结束时间")}
        assert material["对方在这段私聊里说过"] == {"原话": prompt["最近的话题"], "当时": prompt["最近交谈时间"]}
        assert material["以前聊过"] == prompt["当时聊过"]
    if choice == "later":
        assert row.not_before > datetime.now(UTC)


async def test_activity_choice_can_see_the_end_of_a_recently_finished_exchange(logged_in, monkeypatch):
    transport, _ = await _base(logged_in, monkeypatch)
    note = FACT + "街边有店铺和旧书摊。" * 31 + "我刚说的那条街下周才开放。"
    async with session_scope() as db:
        source = await db.scalar(select(Message).where(Message.text == FACT, Message.role == "user"))
        source.text = note
        source.created_at = datetime.now(UTC) - timedelta(minutes=1)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    before = len(transport.sent)
    model = _SharingModel("keep")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    assert len(model.prompts) == 1
    context = json.loads(model.prompts[0])
    assert context["最近的话题"] == note
    assert context["最近交谈时间"] == source.created_at.astimezone(ZoneInfo("Asia/Shanghai")).isoformat()
    assert not model.expressions and len(transport.sent) == before


async def test_stale_choice_requires_another_decision_before_contact(logged_in, monkeypatch):
    transport, oid = await _accepted_share(logged_in, monkeypatch)
    before = len(transport.sent)
    await _dispatch_at(logged_in, datetime.now(UTC) + timedelta(hours=1))
    assert len(transport.sent) == before
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, oid)
        assert row.state == "candidate" and not row.draft_text
    model = _SharingModel("keep")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    assert model.prompts and len(transport.sent) == before


async def test_share_reconsideration_reads_current_state_only_for_its_audience(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.domains.affect.service import AffectService
    from ling.domains.presence.service import PresenceService

    transport, window_id = await _base(logged_in, monkeypatch)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    before = len(transport.sent)
    actor = logged_in.settings.actor_id
    async with session_scope() as session:
        affect = AffectService(session, actor_id=actor)
        await affect.nudge("warm", 0.85, cause="全局私有起因")
        await affect.nudge("curious", 0.9, scope="window", window_id=window_id, cause="不复制私聊原因")
        await affect.nudge("uneasy", 1, scope="window", window_id="other-window", cause="别处的私事")
        presence = await PresenceService(session, actor_id=actor).settle()
        presence.energy = 10
    model = _SharingModel("later")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    row, = await _candidates()
    assert row.state == "candidate" and not row.draft_text and row.not_before > datetime.now(UTC)
    await worker.handle_proactive_draft({})
    assert len(model.prompts) == 1

    async with session_scope() as session:
        current = await session.get(ProactiveOpportunity, row.id)
        current.not_before = datetime.now(UTC) - timedelta(seconds=1)
        affect = AffectService(session, actor_id=actor)
        await affect.nudge("content", 1, scope="window", window_id=window_id, cause="新的私人起因")
        presence = await PresenceService(session, actor_id=actor).settle()
        presence.energy, presence.social_load = 90, 10
    model.action = "keep"
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    earlier, later = [json.loads(prompt) for prompt in model.prompts]
    assert earlier["当前精力"] == "当前模拟精力较低" and later["当前精力"] == "当前交流状态正常"
    assert "好奇" in earlier["当前心情"] and "心情不错" in later["当前心情"]
    assert "好奇" not in later["当前心情"]
    for prompt in model.prompts:
        assert "语气偏暖" in prompt and "青桐街" in prompt
        assert not any(s in prompt for s in ("有点不安", "别处的私事", "起因", "不复制私聊原因"))
    final, = await _candidates()
    assert final.state == "rejected" and not final.draft_text and len(transport.sent) == before


async def test_unknown_energy_still_allows_a_share_decision(logged_in, monkeypatch):
    from ling.domains.presence.service import PresenceService

    await _base(logged_in, monkeypatch)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})

    async def unavailable(self, **kwargs):
        raise RuntimeError("状态读取失败")

    monkeypatch.setattr(PresenceService, "snapshot", unavailable)
    model = _SharingModel("share")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert json.loads(model.prompts[0])["当前精力"] == "状态未知"
    row, = await _candidates()
    assert row.draft_text


@pytest.mark.parametrize("choice", ["chat", "share"])
async def test_other_places_never_hide_a_relevant_outing(logged_in, monkeypatch, choice):
    from ling.kernel.continuity_sharing import acknowledge_share, share_context

    transport, target = await _base(logged_in, monkeypatch, fact="我喜欢青桐街和房间。")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", _SharingModel(choice))
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    first, = await _candidates()
    assert first.state == ("sent" if choice == "share" else "candidate")
    before = len(transport.sent)
    for _ in range(9):
        await _activity(logged_in, place_id="qa-room", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    await worker.handle_proactive_collect({})
    rows = await _candidates()
    assert len(rows) == len({row.source_event_id for row in rows}) == 10
    assert len({row.related_memory_id for row in rows}) == 1

    async with session_scope() as db:
        window = await db.get_one(Window, target)
        related = await share_context(db, window=window, subject_id=first.subject_id, text="青桐街呢？")
        assert "青桐街" in related and "房间" not in related
        assert not await share_context(db, window=window, subject_id=first.subject_id, text="今天吃了什么？")
    if choice == "share":
        await _completed_prompt(await _qq(logged_in, 686003, "我看到了。"))
        source = await _row("我看到了。")
        async with session_scope() as db:
            window = await db.get_one(Window, target)
            row = await db.get_one(ProactiveOpportunity, first.id)
            receipt = await db.scalar(select(DeliveryReceiptRow).where(
                DeliveryReceiptRow.operation_id == first.delivery_operation_id,
            ))
            assert receipt and receipt.platform_message_id
            for ref in ("other-message", receipt.platform_message_id):
                await acknowledge_share(db, window=window, subject_id=first.subject_id, source=source,
                                        quoted_platform_id=ref)
                await db.refresh(row)
                assert row.acknowledged_message_id == (None if ref == "other-message" else source.id)
    else:
        assert len(transport.sent) == before


@pytest.mark.parametrize("setting,allowed", [
    ("暂停主动联系", True), ("别主动提青桐街了", True), ("别再提青桐街了", False),
])
async def test_initiating_is_separate_from_answering_about_an_outing(logged_in, monkeypatch, setting, allowed):
    transport, oid = await _accepted_share(logged_in, monkeypatch)
    await _qq(logged_in, 686004, setting)
    before = len(transport.sent)
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, oid)
        assert not row.sent_at and len(transport.sent) == before
        assert await share_decision(db, row, now=datetime.now(UTC))
    turn = await _completed_prompt(await _qq(logged_in, 686005, "青桐街呢，你经过那里了吗？"))
    materials = str(turn["messages"])
    assert ("在模拟活动中经过青桐街" in materials) == allowed
    assert "当时想把这个经历说给对方" not in materials
    assert "刚在模拟活动中经过青桐街" not in materials
    if allowed:
        assert "结束时间" in materials and "+08:00" in materials


async def test_several_memories_of_one_place_do_not_hide_other_activities(logged_in, monkeypatch):
    from ling.infra.models import MemoryRow

    _, target = await _base(logged_in, monkeypatch)
    source = await _row(FACT)
    flowers = ["木槿", "栀子", "茶花", "茉莉", "兰花", "山茶", "月季", "海棠", "桂花"]
    async with session_scope() as db:
        message = await db.get_one(Message, source.id)
        message.text += "".join(f"我喜欢房间的{name}。" for name in flowers)
        for pos, name in enumerate(flowers):
            db.add(MemoryRow(
                id=f"room-{pos}", subject_id=source.sender_subject_id, kind="assertion", text=f"喜欢房间的{name}",
                slot="likes", value=f"房间的{name}", origin="user_statement", visibility="subject_private",
                source_window_id=target, source_message_id=source.id, valid_from=source.created_at,
            ))

    expected = set()
    for place in ["qa-qingtong", *(["qa-room"] * 9)]:
        uid = await _activity(logged_in, place_id=place, state="completed", evidence_kind="simulated_outcome")
        expected.add(f"activity:{uid}")
    await asyncio.gather(worker.handle_proactive_collect({}), worker.handle_proactive_collect({}))
    rows = await _candidates()
    assert len(rows) == len(expected)
    assert {row.source_event_id for row in rows} == expected


@pytest.mark.parametrize("first_choice", ["chat", "later"])
async def test_waiting_for_one_outing_does_not_decide_the_next(logged_in, monkeypatch, first_choice):
    transport, _ = await _base(logged_in, monkeypatch, fact="我喜欢青桐街和房间。")
    await _publish_dialogue(logged_in, {"proactive_daily_limit": 1})
    before = len(transport.sent)
    model = _SharingModel(first_choice)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    first, = await _candidates()
    assert first.state == "candidate" and first.not_before > datetime.now(UTC)
    assert not first.sent_at and len(transport.sent) == before

    model.action = "share"
    await _activity(logged_in, place_id="qa-room", state="completed", evidence_kind="simulated_outcome")
    for _ in range(2):
        await worker.handle_proactive_collect({})
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
    rows = await _candidates()
    waiting, = [row for row in rows if row.id == first.id]
    sent, = [row for row in rows if row.id != first.id]
    assert waiting.state == "candidate" and waiting.not_before == first.not_before
    assert waiting.related_memory_id == sent.related_memory_id
    assert sent.state == "sent" and sent.sent_at
    assert [json.loads(data)["地点"] for data in model.prompts] == ["青桐街", "房间"]
    assert len(transport.sent) == before + 1 and "刚在房间走了一圈" in str(transport.sent[-1]["body"])
