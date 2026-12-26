"""The actor's private planning data and the action recheck use the same occurrence."""

from datetime import UTC, date, datetime, timedelta

from ling.domains.agenda.calendar import calendar_context, load_occurrence
from ling.infra.db import session_scope
from ling.infra.models import ScheduleCalendarChangeRow


async def test_planning_uses_the_same_overnight_event_and_actual_preparation_as_action(web_env):
    actor = web_env.settings.actor_id
    start = datetime(2030, 1, 7, 16, tzinfo=UTC)  # Jan 8 local midnight
    query = dict(window_start=start, window_end=start + timedelta(days=1))
    rule = {
        "title": "冬季班表", "category": "work", "timezone": "Asia/Shanghai",
        "date_start": "2030-01-01", "date_end": "2030-01-31", "source": "虚构班表",
        "slots": [{
            "id": "night", "title": "晚班", "weekdays": [0], "start_minute": 1320,
            "end_minute": 360, "location": "一楼", "preparation_minutes": 45,
        }],
    }
    async with session_scope() as session:
        empty = await calendar_context(session, actor_id=actor, **query)
        assert not empty
        session.add(ScheduleCalendarChangeRow(
            actor_id=actor, request_key="request", request_hash="h", action="save",
            schedule_id="shop", subject_id="owner", revision=1, payload=rule,
            effective_at=start - timedelta(days=5),
        ))
        first = await calendar_context(session, actor_id=actor, timezone="Asia/Shanghai", **query)
        event, = first["events"]
        assert event["prepare_at"] == "2030-01-07T21:15:00+08:00"
        assert event["location"] == "一楼"
        assert event["start_at"] == "2030-01-07T22:00:00+08:00"
        assert event["end_at"] == "2030-01-08T06:00:00+08:00"
        key = event["source_id"]
        item = await load_occurrence(session, actor_id=actor, source_id=key, **query)
        assert item and item.occurrence_day == date(2030, 1, 7)
        assert item.start_at == start - timedelta(hours=2)
        assert not await load_occurrence(session, actor_id="another", source_id=key, **query)
        assert not await calendar_context(session, actor_id="another", **query)
        session.add(ScheduleCalendarChangeRow(
            actor_id=actor, request_key="cancel", request_hash="h", action="adjust",
            schedule_id="shop", subject_id="owner", revision=2, adjustment_id="a",
            payload={"date_start": "2030-01-07", "date_end": "2030-01-07", "action": "skip", "source": "休班"},
            effective_at=start - timedelta(days=1),
        ))
        assert not await load_occurrence(session, actor_id=actor, source_id=key, **query)
        assert not await calendar_context(session, actor_id=actor, **query)
