"""A scheduled sleep anchor must replace a preceding awake rest, not renew it."""
from datetime import timedelta

from ling import worker
from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import ScheduleSegmentRow, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from tests.integration import test_attention_tickets as tickets
from tests.integration.test_phone_schedule_fallback import _seed_ready_segment


async def test_sleep_after_awake_rest_keeps_an_ordinary_notification_unread(logged_in, monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    peer = await tickets._setup(logged_in)
    await _seed_ready_segment(kind="rest", title="坐下歇会")
    await worker.handle_life_tick({})
    actor = logged_in.settings.actor_id
    now = utcnow()
    async with session_scope() as session:
        scene = await PresenceService(session, actor_id=actor).scene()
        assert scene.state == "rest" and scene.activity_id
        previous = await session.get(ScheduleSegmentRow, "seg_qa_now")
        assert previous is not None
        boundary = now - timedelta(seconds=1)
        previous.end_at = boundary
        session.add(ScheduleSegmentRow(
            id="seg_adjacent_sleep", plan_id=previous.plan_id, actor_id=actor,
            parent_id=None, parent_key="", layer="block", kind="sleep", anchor_kind="sleep",
            title="睡眠", start_at=boundary, end_at=now + timedelta(hours=2),
            commitment_level="confirmed", status="current", is_leaf=True,
            revision_created=previous.revision_created, source="rule",
        ))

    # Repeated ticks must keep the sleep anchor detached from the ended activity.
    await worker.handle_life_tick({})
    await worker.handle_life_tick({})
    async with session_scope() as session:
        scene = await PresenceService(session, actor_id=actor).scene()
        assert scene.state == "rest" and scene.activity_id is None
    note = await tickets._say(logged_in, "饭后散步吗", 97602)
    assert note["decision"] == "deferred_attention"
    assert await process_due_tickets(logged_in.app, now=now + timedelta(minutes=40)) == ["postponed"]
    assert not tickets._sends(peer)
    assert (await tickets._rows(["饭后散步吗"]))[0].attention_state == "unseen"
