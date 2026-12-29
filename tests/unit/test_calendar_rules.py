from datetime import UTC, date, datetime, timedelta

import pytest

from ling.domains.agenda.calendar_rules import Adjustment, Schedule, ScheduleState, Slot

MON = date(2030, 1, 7)
DAY = timedelta(days=1)


def slot(key="main", days=(0,), start=540, end=1020, **kwargs):
    return Slot(
        id=key if key.isascii() else key.encode().hex(), title=key, weekdays=days, start_minute=start, end_minute=end,
        preparation_minutes=30, **kwargs,
    )


def schedule(*slots, **kwargs):
    definition = Schedule(
        id="s", title="春季", category="school", revision=1, date_start=MON,
        date_end=MON + DAY * 160, timezone=kwargs.pop("timezone", "UTC"),
        slots=slots or (slot(),), **kwargs,
    )
    definition.check()
    return definition


def edit(action, day=MON, end=None, *, key=None, **kwargs):
    return Adjustment(
        id=key or action, action=action, schedule_id="s", source="确认的安排",
        date_start=day, date_end=end or day, **kwargs,
    )


def times(state, day=MON):
    return [(i.title, i.start_at.hour, i.end_at.hour) for i in state.day(day)]


def test_opposite_school_weeks_and_borrow_the_original_template_despite_a_holiday():
    target = MON + 20 * DAY  # week 3 Sunday
    origin = MON + 29 * DAY  # week 5 Tuesday
    rule = schedule(
        slot("周日", (6,)),
        slot("实验", (1,), week_from=5, week_to=9, parity="odd", location="实验楼"),
        slot("制图", (1,), parity="even"),
        week_start=MON,
    )
    holiday = edit("holiday", origin, origin + 6 * DAY, scope="region")
    transfer = edit("borrow", origin, target_day=target, replace_target=True)
    state = ScheduleState(rule, (holiday, transfer))
    assert not times(state, origin)
    assert times(state, target) == [("实验", 9, 17)]
    assert times(state, origin - 7 * DAY) == [("制图", 9, 17)]
    instance, = state.day(target)
    assert instance.teaching_week == 5
    assert instance.location == "实验楼" and instance.origin_day == origin
    assert instance.prepare_at == datetime(2030, 1, 27, 8, 30, tzinfo=UTC)
    skip = edit("skip", target, occurrence_id=instance.source_id)
    for changes in ((holiday, transfer, skip), (skip, transfer, holiday)):
        assert not times(ScheduleState(rule, changes), target)
    assert times(ScheduleState(rule, (holiday,)), target) == [("周日", 9, 17)]


def test_rotation_can_pause_for_the_union_of_holidays_and_leave_does_not_pause_it():
    rule = schedule(
        slot("night", (), 1320, 360, cycle_days=(1, 2)), cycle_length=4, cycle_start=MON,
    )
    first = edit("holiday", MON + DAY, MON + DAY * 2, pause_cycle=True)
    second = edit("holiday", MON + DAY * 2, MON + DAY * 3, pause_cycle=True, key="b")
    state = ScheduleState(rule, (first, second))
    assert times(state, MON + DAY * 4) == [("night", 22, 6)]
    assert not times(state, MON + DAY * 5)
    assert times(ScheduleState(rule), MON + DAY * 5)
    beginning = datetime(2030, 1, 8, tzinfo=UTC)
    tail, = state.expand(beginning, beginning + DAY)
    head, = state.expand(beginning - DAY, beginning)
    assert head.source_id == tail.source_id and tail.end_at - head.start_at == timedelta(hours=8)
    leave = edit("leave", MON + DAY, start_minute=120, end_minute=720, scope="personal")
    assert times(ScheduleState(rule, (first, second, leave))) == [("night", 22, 2)]


def test_lunch_leave_splits_only_affected_slot_and_only_first_part_needs_preparation():
    rule = schedule(slot(), slot("evening", start=1080, end=1260))
    leave = edit("leave", slot_id="main", start_minute=690, end_minute=840, scope="personal")
    result = list(ScheduleState(rule, (leave,)).day(MON))
    assert len({i.source_id for i in result}) == 3
    assert [(i.start_at.hour, i.end_at.hour) for i in result] == [(9, 11), (14, 17), (18, 21)]
    assert result[0].end_at.minute == 30
    assert [i.preparation_minutes for i in result] == [30, 0, 30]
    assert result[2].adjustment_ids == ()
    assert times(ScheduleState(rule, (edit("leave", start_minute=720, end_minute=1080),))) == [
        ("main", 9, 12), ("evening", 18, 21),
    ]


def test_add_during_vacation_and_one_off_override_or_move_keep_the_origin():
    target = MON + DAY * 6
    rule = schedule()
    holiday = edit("holiday", MON, MON + DAY * 27)
    extra = edit("add", title="报到", start_minute=570, end_minute=600)
    assert times(ScheduleState(rule, (holiday, extra))) == [("报到", 9, 10)]
    move = edit("move", slot_id="main", target_day=target)
    state = ScheduleState(rule, (move,))
    original, = ScheduleState(rule).day(MON)
    transferred, = state.day(target)
    assert original.source_id == transferred.source_id
    assert not times(state)
    replacement = edit(
        "override", target, slot_id="main", location="线上", preparation_minutes=0,
        start_minute=480, end_minute=660,
    )
    current, = ScheduleState(rule, (move, replacement)).day(target)
    assert current.prepare_at is None and current.location == "线上"
    assert current.source_id == original.source_id
    assert current.start_at.hour == 8 and current.end_at.hour == 11


def test_wall_minutes_follow_dst_and_repeated_times_do_not_duplicate_a_shift():
    rule = schedule(slot("night", (5,), 1320, 360), timezone="America/New_York")
    before_gap = date(2030, 3, 9)
    shift, = ScheduleState(rule).day(before_gap)
    assert shift.end_at - shift.start_at == timedelta(hours=7)
    autumn = rule.model_copy(update={"date_end": date(2030, 12, 1)})
    shift, = ScheduleState(autumn).day(date(2030, 11, 2))
    assert shift.end_at - shift.start_at == timedelta(hours=9)


def test_reject_invalid_dates_and_ambiguous_changes():
    with pytest.raises(ValueError, match="有效的时区"):
        schedule(timezone="Somewhere")
    with pytest.raises(ValueError, match="独立的编号"):
        schedule(slot(), slot())
    with pytest.raises(ValueError, match="第一教学周"):
        schedule(slot(parity="odd"))
    with pytest.raises(ValueError, match="周期"):
        schedule(slot(days=(), cycle_days=(5,)), cycle_length=4, cycle_start=MON)
    for invalid in (
        edit("move", target_day=MON),
        edit("leave", end_minute=120),
        edit("override", slot_id="missing"),
        edit("add", title="临时安排", start_minute=540, end_minute=540),
        edit("holiday", target_day=MON),
        edit("skip", MON, MON + DAY),
    ):
        with pytest.raises(ValueError):
            invalid.check(schedule())


def test_history_preserves_elapsed_hours_and_no_restart_when_an_unrelated_notice_arrives():
    from ling.domains.agenda.calendar_book import calendar_book
    from ling.infra.models import ScheduleCalendarChangeRow

    def change(tag, instant, revision, model=None, adjustment_id=None):
        return ScheduleCalendarChangeRow(
            action=tag, schedule_id="s", revision=revision, effective_at=instant,
            adjustment_id=adjustment_id,
            payload=model.model_dump(mode="json", exclude={"id", "schedule_id", "revision"}) if model else {},
        )

    start = datetime(2030, 1, 7, tzinfo=UTC)
    rules = schedule(slot("night", (0,), 1320, 360))
    save = change("save", start, 1, rules)
    unrelated = change(
        "adjust", start + DAY + timedelta(hours=1), 2, edit("holiday", MON + 7 * DAY), "off",
    )
    resume = change("restore", start + DAY + timedelta(hours=2), 3, adjustment_id="off")
    book = calendar_book([save, unrelated, resume])
    full, = book.expand(start + DAY, start + 2 * DAY)
    assert full.start_at == start + timedelta(hours=22)
    assert full.end_at == start + DAY + timedelta(hours=6)
    cancellation = change("cancel", start + DAY + timedelta(hours=3), 4)
    book = book.changed(cancellation)
    elapsed, = book.expand(start, start + 2 * DAY)
    assert elapsed.start_at == full.start_at and elapsed.end_at == cancellation.effective_at
    assert book.current("s") is None
    assert not list(book.expand(start + 7 * DAY, start + 8 * DAY))


def test_pause_preserves_monday_week_boundaries_after_a_midweek_return():
    rule = schedule(slot(days=tuple(range(7))), week_start=MON)
    holiday = edit("holiday", MON + 7 * DAY, MON + 11 * DAY, pause_cycle=True)
    state = ScheduleState(rule, (holiday,))
    assert state.teaching_week(MON + 14 * DAY) == 2
    assert state.teaching_week(MON + 20 * DAY) == 2
    assert state.teaching_week(MON + 21 * DAY) == 3


def test_dated_closure_wins_independently_of_delivery_order_but_does_not_cancel_another_job():
    rule = schedule(slot())
    target = MON + 5 * DAY
    change = edit("move", target_day=target, scope="region")
    cancel = edit("skip", target, slot_id="main", scope="organization")
    for notifications in ((change, cancel), (cancel, change)):
        assert not times(ScheduleState(rule, notifications), target)
    other = ScheduleState(schedule(slot("second", days=(5,))))
    assert times(other, target) == [("second", 9, 17)]


def test_single_instance_edits_follow_the_move_but_a_borrow_uses_the_template():
    rule = schedule(slot())
    original, = ScheduleState(rule).day(MON)
    target = MON + DAY
    changed = edit("override", occurrence_id=original.source_id, start_minute=690, end_minute=840)
    transfer = edit("move", target_day=target)
    copied = edit("borrow", target_day=MON + 2 * DAY)
    state = ScheduleState(rule, (changed, transfer, copied))
    assert times(state, target) == [("main", 11, 14)]
    assert times(state, MON + 2 * DAY) == [("main", 9, 17)]
    precise = edit("move", slot_id="main", target_day=target, start_minute=960, end_minute=1200)
    assert times(ScheduleState(rule, (changed, precise)), target) == [("main", 16, 20)]


def test_a_replacement_without_a_remaining_source_or_target_cannot_erase_a_regular_slot():
    target = MON + 6 * DAY
    rule = schedule(slot(), slot("sunday", days=(6,)))
    moved = edit("move", target_day=target, replace_target=True)
    shortened = rule.model_copy(update={"date_end": MON + 5 * DAY})
    assert times(ScheduleState(shortened, (moved,))) == [("main", 9, 17)]
    missing = rule.model_copy(update={"slots": (rule.slots[1],)})
    assert times(ScheduleState(missing, (moved,)), target) == [("sunday", 9, 17)]


def test_an_explicit_personal_change_survives_a_less_specific_replacement():
    target = MON + 6 * DAY
    rule = schedule(slot(), slot("sunday", days=(6,)))
    changed = edit("override", target, scope="personal", slot_id="sunday", title="专项值班")
    region = edit("borrow", target_day=target, replace_target=True, scope="region")
    for changes in [(changed, region), (region, changed)]:
        assert sorted(times(ScheduleState(rule, changes), target)) == sorted([
            ("main", 9, 17), ("专项值班", 9, 17),
        ])


def test_single_shift_edited_before_a_split_keeps_its_changes_on_both_pieces():
    rule = schedule(slot())
    original, = ScheduleState(rule).day(MON)
    first = edit("override", occurrence_id=original.source_id, location="食堂")
    leave = edit("leave", scope="personal", start_minute=720, end_minute=780)
    before, after = ScheduleState(rule, (first, leave)).day(MON)
    assert before.location == after.location == "食堂"
    changed = edit("override", key="later", occurrence_id=after.source_id, start_minute=750, end_minute=900)
    left, right = ScheduleState(rule, (first, leave, changed)).day(MON)
    assert left == before
    assert right.source_id == after.source_id
    assert (right.start_at.hour, right.start_at.minute, right.end_at.hour) == (13, 0, 15)
    # A withdrawn leave must not redirect the afternoon edit to the whole shift.
    restored, = ScheduleState(rule, (first, changed)).day(MON)
    assert restored.start_at == original.start_at and restored.end_at == original.end_at


def test_override_one_part_after_midnight_uses_the_day_of_its_visible_start():
    rule = schedule(slot(start=1320, end=360))
    leave = edit("leave", MON + DAY, scope="personal", start_minute=60, end_minute=120)
    before, after = ScheduleState(rule, (leave,)).day(MON)
    changed = edit("override", occurrence_id=after.source_id, start_minute=180, end_minute=300)
    first, second = ScheduleState(rule, (leave, changed)).day(MON)
    assert first == before
    assert second.source_id == after.source_id
    assert second.start_at.date() == MON + DAY
    assert (second.start_at.hour, second.end_at.hour) == (3, 5)
