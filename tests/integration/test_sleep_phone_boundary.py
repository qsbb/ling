"""Only actual sleep delays a ticket across a scheduled sleep boundary."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.attention import tickets as ticket_claims
from ling.domains.presence.service import PresenceService
from ling.infra import models
from ling.infra.db import session_scope
from ling.kernel import attention_tickets_runtime, ticket_availability
from ling.kernel.attention_tickets_runtime import process_due_tickets
from ling.settings.user_preferences import save_user_timezone
from tests.integration import test_activity_boundaries as agenda
from tests.integration import test_attention_tickets as tickets
from tests.integration.test_life_schedule_worker import _insert_day_plan


@pytest.mark.parametrize(("continuation", "asleep"), [
    ("same_day", True), ("same_day", False), ("sleep", True), ("sleep", False),
    ("awake", False), ("missing", False),
])
async def test_sleep_after_awake_rest_keeps_an_ordinary_notification_unread(
    logged_in, monkeypatch, continuation, asleep,
):
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    peer = await tickets._setup(logged_in)
    actor = logged_in.settings.actor_id
    # The same 40-minute check crosses Shanghai midnight except in the same-day cases.
    boundary = agenda._at((21 if continuation == "same_day" else 23) * 60 + 30)
    check = boundary + timedelta(minutes=40)
    wake = check + timedelta(minutes=11, seconds=3)
    now = boundary - timedelta(minutes=35)
    async with session_scope() as session:
        await save_user_timezone(session, subject_id=logged_in.subject_id, raw=agenda.TZ)
    # The worker, lease checks before delivery and final settlement must share the simulated day.
    for module in (worker, models, ticket_availability, ticket_claims, attention_tickets_runtime):
        monkeypatch.setattr(module, "utcnow", lambda: now)

    plan = await _insert_day_plan(agenda.DAY, state="ready", revision=1)
    await agenda._insert_segment(
        plan, start_at=now, end_at=boundary, kind="rest", title="坐下歇会",
    )
    # Only the missing-plan counterexample has a stale row extending past midnight.
    await agenda._insert_segment(
        plan, start_at=boundary,
        end_at=wake if continuation == "missing" else min(wake, agenda.WINDOW_END),
        kind="sleep", anchor_kind="sleep", title="睡眠",
    )
    if continuation in {"sleep", "awake"}:
        tomorrow = await _insert_day_plan(agenda.DAY + timedelta(days=1), state="ready", revision=1)
        sleeping = continuation == "sleep"
        await agenda._insert_segment(
            tomorrow, start_at=agenda.WINDOW_END, end_at=wake,
            kind="sleep" if sleeping else "free", anchor_kind="sleep" if sleeping else "",
            title="睡眠" if sleeping else "自由时间",
        )

    await worker.handle_life_tick({})
    await agenda._choose_simulation(logged_in, now)
    async with session_scope() as session:
        scene = await PresenceService(session, actor_id=actor).scene(now=now)
        assert scene.state == "rest" and scene.activity_id

    text = "饭后散步吗"
    if continuation == "sleep":
        # A notification queued in awake rest is due by the sleep boundary.
        note = await tickets._say(logged_in, text, 97602)
        assert note["decision"] == "deferred_attention"

    # Awake rest remains attributable only until the half-open schedule boundary.
    now = boundary - timedelta(seconds=1)
    await worker.handle_life_tick({})
    async with session_scope() as session:
        previous = await PresenceService(session, actor_id=actor).scene(now=now)
        assert previous.state == "rest" and previous.activity_id == scene.activity_id
        assert (await PresenceService(session, actor_id=actor).scene(now=boundary)).expired
    now = boundary
    await worker.handle_life_tick({})
    await worker.handle_life_tick({})
    async with session_scope() as session:
        scene = await PresenceService(session, actor_id=actor).scene(now=now)
        assert scene.state == "unknown" and scene.activity_id is None
        planned = await ticket_availability.current_ticket_availability(session, actor, now=now)
        assert not planned.asleep
        if asleep:
            state = await session.get_one(models.PresenceState, actor)
            state.body = {
                **state.body, "mode": "sleep", "since": boundary.isoformat(), "until": wake.isoformat(),
            }
    if continuation == "sleep":
        if asleep:
            assert await process_due_tickets(logged_in.app, now=now) == ["postponed"]
    else:
        note = await tickets._say(logged_in, text, 97602)
        assert note["decision"] == "deferred_attention"
    original, = await tickets._rows([text])
    assert original.attention_state == "unseen" and not tickets._sends(peer)

    now = check
    if asleep:
        expected = [] if continuation == "sleep" else ["postponed"]
        assert await process_due_tickets(logged_in.app, now=now) == expected
        assert not tickets._sends(peer)
        unread, = await tickets._rows([text])
        assert unread.id == original.id and unread.attention_state == "unseen" and not unread.turn_id
        async with session_scope() as session:
            ticket = (await session.scalars(select(models.AttentionTicketRow))).one()
            assert ticket.state == "pending" and ticket.wait_context and ticket.due_at <= now
            before = await ticket_availability.current_ticket_availability(
                session, actor, now=wake - timedelta(microseconds=1),
            )
            assert before.asleep
        now = wake

    assert await process_due_tickets(logged_in.app, now=now) == ["done"]
    seen, = await tickets._rows([text])
    assert seen.id == original.id and seen.attention_state == "seen" and seen.turn_id
    sends = tickets._sends(peer)
    assert sends
    assert await process_due_tickets(logged_in.app, now=now + timedelta(hours=1)) == []
    assert tickets._sends(peer) == sends
