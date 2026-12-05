from datetime import UTC, date, datetime

import pytest

from ling.domains.agenda.calendar import expand_occurrences
from ling.domains.agenda.timeline import (
    Anchor,
    FutureIntent,
    FutureIntentZone,
    OutlineValidationError,
    validate_outline,
)
from ling.infra.models import ScheduleRecurrenceExceptionRow, ScheduleRecurrenceRuleRow


def test_weekly_dst_and_single_local_day_exception() -> None:
    rule = ScheduleRecurrenceRuleRow(
        id="rr", weekday=6, timezone="America/New_York", title="固定课程",
        start_local_minute=90, end_local_minute=150, revision=1, state="active",
        effective_start_day=date(2026, 10, 25), effective_end_day=date(2026, 11, 8),
    )
    skipped = date(2026, 10, 25)
    items = expand_occurrences(
        rule, {skipped: ScheduleRecurrenceExceptionRow(rule_id=rule.id, occurrence_day=skipped)},
        window_start=datetime(2026, 10, 25, tzinfo=UTC), window_end=datetime(2026, 11, 9, tzinfo=UTC),
    )
    assert [item.occurrence_day.isoformat() for item in items] == ["2026-11-01", "2026-11-08"]
    assert [item.start_at.hour for item in items] == [5, 6]
    assert [item.end_at.hour for item in items] == [7, 7]


def test_calendar_model_may_skip_but_cannot_double_book_or_cross_target_date() -> None:
    start = datetime(2026, 12, 1, 16, tzinfo=UTC)  # Dec 2 in Shanghai
    end = datetime(2026, 12, 2, 16, tzinfo=UTC)
    intent = FutureIntent(
        short_id="s", intention_id="long_id", kind="other", title="逛商场", state="planned",
        target_start_day=date(2026, 12, 2), target_end_day=date(2026, 12, 2),
        source_kind="user", priority=50, calendar_timezone="Asia/Shanghai",
    )
    hard = Anchor(
        kind="commitment", title="工作",
        start_at=datetime(2026, 12, 2, 1, tzinfo=UTC),
        end_at=datetime(2026, 12, 2, 9, tzinfo=UTC),
    )

    def block(start_at, end_at):
        return {
            "kind": "leisure", "title": "打算逛商场", "start_at": start_at,
            "end_at": end_at, "place_id": None, "intention_id": "s",
        }

    def validate(values, window_start=start, window_end=end):
        return validate_outline(
            values, window_start=window_start, window_end=window_end, not_before=window_start,
            anchors=[hard], valid_place_ids=set(), future_intents=FutureIntentZone(items=(intent,)),
        )

    after_work = block("2026-12-02T09:00:00Z", "2026-12-02T10:00:00Z")
    assert validate([]) == []
    assert validate([after_work])[0].calendar_target
    with pytest.raises(OutlineValidationError, match="同一个日历意向"):
        validate([after_work, block("2026-12-02T10:00:00Z", "2026-12-02T11:00:00Z")])
    with pytest.raises(OutlineValidationError, match="不可移动锚点"):
        validate([block("2026-12-02T08:30:00Z", "2026-12-02T09:30:00Z")])
    with pytest.raises(OutlineValidationError, match="超出日历意向日期"):
        validate([block("2026-12-02T15:30:00Z", "2026-12-02T16:30:00Z")],
                 window_end=datetime(2026, 12, 3, tzinfo=UTC))
