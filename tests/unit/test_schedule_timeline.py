"""她的一天（阶段 1.5）的**纯函数**闸门：日界、生成时刻、DST、时间轴校验。

这一组不碰数据库、不调模型——它们守的是最容易写错、也最难在集成里
一次覆盖全的东西：

- 计划日是本地 ``[D 00:00, D+1 00:00)``，在 DST 当天是 **23/25 小时**（不能用 +24h）；
- 生成到期时刻与日界分离：D 的大纲在 **D−1 本地 21:00** 到期（``outline_due_at``）；
- catch-up 三档判据（``outline_due_decision``）：21:00 到期 / 醒前补跑 / 醒后晚到；
- 不存在的本地时刻要顺延、重复的本地时刻取第一次（``fold=0``）；
- 睡眠锚点是"作息非清醒区间 ∩ D 的午夜窗口"，至多两段且都完全归属 D；
- 锚点冲突由**代码**裁决（``resolve_anchor_conflicts``）：承诺裁到 D 内、
  同级硬约定两边都留、承诺压睡眠时保留承诺并标原因码；
- 时间轴左闭右开、允许空档、父子段有意重叠、叶段不许重叠、锚点不可移动；
- 模型输出只接受一个形状，任何越界/过去/未知地点/非分钟精度都整份拒收。
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ling.domains.agenda.timeline import (
    MIN_SLEEP_MINUTES,
    OUTLINE_MAX_BLOCKS,
    OUTLINE_RESERVED_INPUT_TOKENS,
    PHASE_CATCHUP,
    PHASE_DUE,
    PHASE_LATE,
    REASON_NEEDS_REVIEW,
    REASON_PREPARATION_UNPLACED,
    REASON_ROUTINE_CONFLICT,
    Anchor,
    FutureIntent,
    FutureIntentZone,
    OutlineValidationError,
    RoutineSnapshot,
    build_outline_prompt,
    contains,
    display_day_for,
    display_day_window,
    find_claim_marker,
    fit_future_intents,
    fit_memory_zone,
    has_hedge_marker,
    local_minute_instant,
    outline_due_at,
    outline_due_decision,
    overlaps,
    parse_outline_output,
    parse_outline_payload,
    plan_day_for,
    plan_day_length,
    plan_day_window,
    plan_preparations,
    resolve_anchor_conflicts,
    rule_outline,
    sleep_anchors_for_day,
    validate_intention_proposals,
    validate_outline,
)

NY = "America/New_York"
SHANGHAI = "Asia/Shanghai"


def _utc(hour: int, minute: int = 0, day: int = 7) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def _routine(wake_hour: int, rest_hour: int, *, minute: int = 0) -> RoutineSnapshot:
    """作息快照：wake/rest 是规范时区的本地分钟。"""
    return RoutineSnapshot(
        wake_minute=wake_hour * 60 + minute,
        rest_minute=rest_hour * 60 + minute,
        revision=1,
        timezone=SHANGHAI,
    )


# ---------------------------------------------------------------- 两个日


def test_plan_day_window_is_midnight_to_midnight_in_utc() -> None:
    start, end = plan_day_window(date(2026, 11, 7), SHANGHAI)
    # 上海 00:00 = UTC 前一日 16:00
    assert start == datetime(2026, 11, 6, 16, 0, tzinfo=UTC)
    assert end == datetime(2026, 11, 7, 16, 0, tzinfo=UTC)
    assert end - start == timedelta(hours=24)


def test_plan_day_is_23_hours_on_spring_forward() -> None:
    """2026-03-08 美东春季跳变：这一天的计划日只有 23 小时。"""
    assert plan_day_length(date(2026, 3, 8), NY) == timedelta(hours=23)


def test_plan_day_is_25_hours_on_fall_back() -> None:
    assert plan_day_length(date(2026, 11, 1), NY) == timedelta(hours=25)


def test_plan_day_boundaries_use_local_wall_clock_not_plus_24h() -> None:
    """注意：+24h 会得到 23:00/01:00 的错误边界；这里必须是本地午夜。"""
    for day, hours in (
        (date(2026, 3, 8), 23),
        (date(2026, 11, 1), 25),
        (date(2026, 6, 1), 24),
    ):
        start, end = plan_day_window(day, NY)
        local_start = start.astimezone(ZoneInfoNY())
        local_end = end.astimezone(ZoneInfoNY())
        assert (local_start.hour, local_start.minute) == (0, 0), local_start
        assert (local_end.hour, local_end.minute) == (0, 0), local_end
        assert end - start == timedelta(hours=hours)


def ZoneInfoNY():  # noqa: N802 - 测试辅助
    return ZoneInfo(NY)


def test_plan_day_for_boundary_is_local_midnight() -> None:
    zone = ZoneInfoNY()
    assert plan_day_for(datetime(2026, 11, 6, 23, 59, tzinfo=zone), NY) == date(
        2026, 11, 6
    )
    assert plan_day_for(datetime(2026, 11, 7, 0, 0, tzinfo=zone), NY) == date(
        2026, 11, 7
    )


def test_plan_day_for_does_not_shift_early_morning_to_previous_day() -> None:
    """旧 04:00 日界会把 03:59 算到前一天；午夜日界下它就是当天。"""
    zone = ZoneInfoNY()
    assert plan_day_for(datetime(2026, 11, 7, 3, 59, tzinfo=zone), NY) == date(
        2026, 11, 7
    )


def test_plan_day_for_uses_given_timezone() -> None:
    """同一瞬时在不同规范时区可能属于不同计划日——这正是"时区变更"要处理的。"""
    instant = datetime(2026, 11, 7, 23, 30, tzinfo=ZoneInfoNY())  # NY 11-07 23:30
    assert plan_day_for(instant, NY) == date(2026, 11, 7)
    # 同一瞬时的上海本地时间是 11-08 12:30 → 属于 11-08 计划日
    assert plan_day_for(instant, SHANGHAI) == date(2026, 11, 8)


# ---------------------------------------------------------------- 生成到期时刻


def test_outline_due_at_is_previous_day_2100_local() -> None:
    """① 目标日 D 的大纲在 **D−1 本地 21:00** 到期，与午夜日界分开。"""
    due = outline_due_at(date(2026, 11, 7), SHANGHAI)
    # 上海 11-06 21:00 = UTC 11-06 13:00
    assert due == datetime(2026, 11, 6, 13, 0, tzinfo=UTC)
    local = due.astimezone(ZoneInfo(SHANGHAI))
    assert (local.date(), local.hour, local.minute) == (date(2026, 11, 6), 21, 0)
    # 早于 D 的窗口起点：21:00–24:00 仍属于 D−1 的生活，不是日界
    window_start, _window_end = plan_day_window(date(2026, 11, 7), SHANGHAI)
    assert due < window_start


def test_outline_due_at_follows_wall_clock_across_dst() -> None:
    """到期点按 **D−1 的本地墙钟**组合：跨 DST 仍是那天 21:00，不会漂成 20/22 点。"""
    due = outline_due_at(date(2026, 11, 2), NY)
    local = due.astimezone(ZoneInfoNY())
    assert (local.date(), local.hour, local.minute) == (date(2026, 11, 1), 21, 0)
    assert local.utcoffset() == timedelta(hours=-5), "11-01 21:00 已是 EST"
    assert due == datetime(2026, 11, 2, 2, 0, tzinfo=UTC)
    # 春季跳变那一侧的 D−1：
    spring = outline_due_at(date(2026, 3, 8), NY)
    spring_local = spring.astimezone(ZoneInfoNY())
    assert (spring_local.date(), spring_local.hour, spring_local.minute) == (
        date(2026, 3, 7),
        21,
        0,
    )
    assert spring_local.utcoffset() == timedelta(hours=-5)
    # 无论如何，到期点都早于 D 的窗口起点（21:00–24:00 仍属于 D−1 的生活）
    window_start, _window_end = plan_day_window(date(2026, 11, 2), NY)
    assert due < window_start


# ---------------------------------------------------------------- catch-up 三档


def test_outline_due_decision_due_right_after_2100_targets_tomorrow() -> None:
    """21:00（含）之后到期 → 目标日 D = 本地日 + 1，相位 due。"""
    day = date(2026, 11, 6)
    for minute in (21 * 60, 21 * 60 + 1, 23 * 60 + 59):
        now = local_minute_instant(day, minute, SHANGHAI)
        assert outline_due_decision(now, timezone=SHANGHAI, wake_minute=8 * 60) == (
            date(2026, 11, 7),
            PHASE_DUE,
        )


def test_outline_due_decision_one_minute_before_2100_is_not_due_yet() -> None:
    """20:59 还不到 21:00，但今天的计划如果还没 ready 就是**晚到**（醒点已过）。"""
    now = local_minute_instant(date(2026, 11, 6), 20 * 60 + 59, SHANGHAI)
    assert outline_due_decision(now, timezone=SHANGHAI, wake_minute=8 * 60) == (
        date(2026, 11, 6),
        PHASE_LATE,
    )


def test_outline_due_decision_catchup_before_wake() -> None:
    """错过 21:00、但还在 D 的醒点之前 → 同一目标日 catch-up。"""
    day = date(2026, 11, 7)
    for minute in (0, 3 * 60, 7 * 60 + 59):
        now = local_minute_instant(day, minute, SHANGHAI)
        assert outline_due_decision(now, timezone=SHANGHAI, wake_minute=8 * 60) == (
            day,
            PHASE_CATCHUP,
        )


def test_outline_due_decision_is_late_at_exact_wake_minute() -> None:
    """"已到/过了醒点"含**醒点那一刻**：08:00 起不再补造早晨。"""
    day = date(2026, 11, 7)
    for minute in (8 * 60, 10 * 60, 20 * 60 + 59):
        now = local_minute_instant(day, minute, SHANGHAI)
        assert outline_due_decision(now, timezone=SHANGHAI, wake_minute=8 * 60) == (
            day,
            PHASE_LATE,
        )
    # 21:00 之后"今天的计划还晚着"这件事被"明天到期"盖过（设计 §3：21:00 是
    # 生成时刻）；要复核今天只能显式传 plan_day。
    now = local_minute_instant(day, 23 * 60 + 30, SHANGHAI)
    assert outline_due_decision(now, timezone=SHANGHAI, wake_minute=8 * 60) == (
        date(2026, 11, 8),
        PHASE_DUE,
    )


def test_outline_due_decision_explicit_plan_day_wins() -> None:
    """显式传 D 时用它：同一瞬时（本地 23:30）能判成"今天晚到"或"明天到期"。"""
    now = local_minute_instant(date(2026, 11, 6), 23 * 60 + 30, SHANGHAI)
    assert outline_due_decision(
        now, timezone=SHANGHAI, wake_minute=8 * 60, plan_day=date(2026, 11, 6)
    ) == (date(2026, 11, 6), PHASE_LATE)
    assert outline_due_decision(
        now, timezone=SHANGHAI, wake_minute=8 * 60, plan_day=date(2026, 11, 7)
    ) == (date(2026, 11, 7), PHASE_DUE)


def test_outline_due_decision_without_sleep_window_is_late_after_midnight() -> None:
    """``wake == rest``（没有有效睡眠窗）→ 午夜之后没有"醒前"，直接晚到。"""
    now = local_minute_instant(date(2026, 11, 7), 1, SHANGHAI)
    assert outline_due_decision(now, timezone=SHANGHAI, wake_minute=None) == (
        date(2026, 11, 7),
        PHASE_LATE,
    )
    # 还没到午夜（D−1 21:00 之后）仍然是正常到期
    assert outline_due_decision(
        local_minute_instant(date(2026, 11, 6), 21 * 60, SHANGHAI),
        timezone=SHANGHAI,
        wake_minute=None,
    ) == (date(2026, 11, 7), PHASE_DUE)


def test_outline_due_decision_follows_local_wall_clock_across_dst() -> None:
    """21:00 是**本地墙钟**：美东秋季回拨当天的 21:00 已按 EST 落成 02:00Z。"""
    assert outline_due_decision(
        datetime(2026, 11, 2, 2, 0, tzinfo=UTC), timezone=NY, wake_minute=8 * 60
    ) == (date(2026, 11, 2), PHASE_DUE)
    assert outline_due_decision(
        datetime(2026, 11, 2, 1, 59, tzinfo=UTC), timezone=NY, wake_minute=8 * 60
    ) == (date(2026, 11, 1), PHASE_LATE)


def test_display_day_window_uses_local_midnight() -> None:
    start, end = display_day_window(date(2026, 11, 7), SHANGHAI)
    assert start == datetime(2026, 11, 6, 16, 0, tzinfo=UTC)
    assert end - start == timedelta(hours=24)
    assert display_day_for(start, SHANGHAI) == date(2026, 11, 7)
    assert display_day_for(end, SHANGHAI) == date(2026, 11, 8)


def test_display_day_is_23_or_25_hours_on_dst() -> None:
    spring = display_day_window(date(2026, 3, 8), NY)
    fall = display_day_window(date(2026, 11, 1), NY)
    assert spring[1] - spring[0] == timedelta(hours=23)
    assert fall[1] - fall[0] == timedelta(hours=25)


# ---------------------------------------------------------------- DST 的本地时刻


def test_nonexistent_local_time_shifts_to_next_valid_minute() -> None:
    """春季跳变里不存在的 02:30 → 顺延到 03:00（不是报错，也不是照抄）。"""
    instant = local_minute_instant(date(2026, 3, 8), 2 * 60 + 30, NY)
    back = instant.astimezone(ZoneInfoNY())
    assert (back.hour, back.minute) == (3, 0), back


def test_ambiguous_local_time_uses_fold_zero() -> None:
    """秋季回拨里重复的 01:30 → 取第一次出现的瞬时（fold=0，EDT）。"""
    instant = local_minute_instant(date(2026, 11, 1), 90, NY)
    back = instant.astimezone(ZoneInfoNY())
    assert (back.hour, back.minute) == (1, 30)
    assert back.utcoffset() == timedelta(hours=-4), "应当取第一次（EDT）"


def test_skipped_calendar_date_is_an_empty_window_at_the_first_real_minute() -> None:
    # The local calendar advanced directly from Dec 29 to Dec 31.
    day = date(2011, 12, 30)
    boundary = datetime(2011, 12, 30, 10, tzinfo=UTC)
    assert display_day_window(day, "Pacific/Apia") == (boundary, boundary)
    assert display_day_window(day - timedelta(days=1), "Pacific/Apia")[1] == boundary
    assert display_day_window(day + timedelta(days=1), "Pacific/Apia")[0] == boundary


def test_arbitrary_minute_is_allowed() -> None:
    """粒度 1 分钟：03:31 这种非整点也必须能精确落成 UTC。"""
    instant = local_minute_instant(date(2026, 11, 7), 3 * 60 + 31, SHANGHAI)
    assert instant == datetime(2026, 11, 6, 19, 31, tzinfo=UTC)


# ---------------------------------------------------------------- 区间语义


def test_half_open_overlap_endpoints_touch_but_do_not_overlap() -> None:
    a = (_utc(8), _utc(9))
    b = (_utc(9), _utc(10))
    assert overlaps(*a, *b) is False, "端点相接不算重叠（左闭右开）"
    assert overlaps(_utc(8), _utc(10), _utc(9), _utc(11)) is True


def test_child_must_fit_inside_parent() -> None:
    assert contains(_utc(8), _utc(12), _utc(9), _utc(10)) is True
    assert contains(_utc(8), _utc(10), _utc(9), _utc(11)) is False
    assert contains(_utc(8), _utc(12), _utc(8), _utc(12)) is True


# ---------------------------------------------------------------- 睡眠锚点


def test_sleep_anchors_are_two_segments_fully_inside_plan_day() -> None:
    """wake=08:00 / rest=23:00 → ``[00:00,08:00)`` 与 ``[23:00,24:00)``，都在 D 内。

    D 的 00:00–08:00 由 **D 自己的计划**产出，不再"来自 D−1 的跨夜锚点"；
    两段都不越过午夜，所以不会与 D−1 / D+1 的行抢同一个区间。
    """
    plan_day = date(2026, 11, 7)
    anchors = sleep_anchors_for_day(plan_day, SHANGHAI, _routine(8, 23))
    window_start, window_end = plan_day_window(plan_day, SHANGHAI)

    assert len(anchors) == 2
    assert anchors[0].start_at == window_start
    assert anchors[0].end_at == window_start + timedelta(hours=8)
    # [23:00, 24:00)：end 是 D+1 的 00:00 瞬时，不是 D 的 23:59
    assert anchors[1].start_at == window_start + timedelta(hours=23)
    assert anchors[1].end_at == window_end
    for anchor in anchors:
        assert anchor.kind == "sleep"
        assert anchor.start_at < anchor.end_at, "单段必须 start < end"
        assert contains(window_start, window_end, anchor.start_at, anchor.end_at)


def test_sleep_anchor_is_early_morning_only_when_rest_before_wake() -> None:
    """② wake=10:00 / rest=02:00 → 只有 ``[02:00,10:00)``；午夜到 02:00 是清醒。"""
    plan_day = date(2026, 11, 7)
    anchors = sleep_anchors_for_day(plan_day, SHANGHAI, _routine(10, 2))
    window_start, _window_end = plan_day_window(plan_day, SHANGHAI)

    assert len(anchors) == 1, "rest < wake 时只有单段睡眠"
    assert anchors[0].start_at == window_start + timedelta(hours=2)
    assert anchors[0].end_at == window_start + timedelta(hours=10)


def test_sleep_anchor_is_empty_when_wake_equals_rest() -> None:
    """③ wake == rest：现有作息语义是"没有有效睡眠窗"，不凭空造睡眠段。"""
    assert sleep_anchors_for_day(date(2026, 11, 7), SHANGHAI, _routine(9, 9)) == []


# ---------------------------------------------------------------- 锚点冲突裁决


PLAN_DAY = date(2026, 11, 7)
WINDOW_START, WINDOW_END = plan_day_window(PLAN_DAY, SHANGHAI)


def _at(minute: int) -> datetime:
    return local_minute_instant(PLAN_DAY, minute, SHANGHAI)


def _commitment(
    start_minute: int, end_minute: int, *, title: str = "约定", source_id: str = ""
) -> Anchor:
    return Anchor(
        kind="commitment",
        start_at=_at(start_minute),
        end_at=_at(end_minute),
        title=title,
        protective=True,
        source_id=source_id,
    )


def _resolve(
    anchors: list[Anchor], *, routine: RoutineSnapshot | None = None
) -> tuple[list[Anchor], list]:
    return resolve_anchor_conflicts(
        anchors,
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        routine=routine or _routine(8, 23),
    )


def test_resolve_clips_commitment_protective_window_to_plan_day() -> None:
    """承诺保护窗裁到 D 内：23:30 的约定不能伸进次日凌晨。"""
    anchors, _conflicts = _resolve([_commitment(23 * 60 + 30, 24 * 60 + 30)])
    assert len(anchors) == 1
    assert anchors[0].start_at == _at(23 * 60 + 30)
    assert anchors[0].end_at == WINDOW_END, "保护窗必须在 D 的午夜边界截止"


def test_resolve_drops_commitment_entirely_outside_plan_day() -> None:
    outside = Anchor(
        kind="commitment",
        start_at=WINDOW_START - timedelta(hours=3),
        end_at=WINDOW_START - timedelta(hours=2),
        title="昨天的约定",
    )
    anchors, conflicts = _resolve([outside])
    assert anchors == []
    assert conflicts == []


def test_resolve_keeps_both_same_level_commitments_with_needs_review() -> None:
    """同级硬约定冲突：两边都留、两边都带 needs_review，不选赢家。"""
    left = _commitment(9 * 60, 10 * 60, title="A", source_id="commitment:a")
    right = _commitment(9 * 60 + 30, 10 * 60 + 30, title="B", source_id="commitment:b")
    anchors, conflicts = _resolve([left, right])

    assert [item.title for item in anchors] == ["A", "B"], "两边都必须保留"
    assert all(REASON_NEEDS_REVIEW in item.reason_codes for item in anchors)
    assert len(conflicts) == 1
    assert conflicts[0].reason_code == REASON_NEEDS_REVIEW
    assert conflicts[0].anchor_ids == ("commitment:a", "commitment:b")


def test_resolve_identical_intervals_by_source_instead_of_start_time() -> None:
    """保留两个独立来源的冲突，同一来源被读到两次时只记一次。"""
    anchors, conflicts = _resolve(
        [
            _commitment(9 * 60, 10 * 60, title="A", source_id="commitment:a"),
            _commitment(9 * 60, 10 * 60, title="B", source_id="agenda_plan:b"),
            _commitment(9 * 60, 10 * 60, title="A", source_id="commitment:a"),
        ]
    )
    assert len(anchors) == 2
    assert len(conflicts) == 1
    assert conflicts[0].anchor_ids == ("commitment:a", "agenda_plan:b")
    assert all(REASON_NEEDS_REVIEW in item.reason_codes for item in anchors)


def test_resolve_keeps_commitment_and_shortens_expected_sleep() -> None:
    """承诺压睡眠：**保留承诺**、睡眠缩短并标 routine_conflict（不移动承诺）。"""
    sleep = sleep_anchors_for_day(PLAN_DAY, SHANGHAI, _routine(8, 23))
    assert len(sleep) == 2
    commitment = _commitment(7 * 60, 8 * 60, title="叫醒", source_id="commitment:wake")
    anchors, conflicts = _resolve([*sleep, commitment])

    kept = [item for item in anchors if item.kind == "commitment"]
    assert [(item.start_at, item.end_at) for item in kept] == [
        (commitment.start_at, commitment.end_at)
    ], "承诺本身既不动、也不带冲突码"
    assert kept[0].reason_codes == ()

    morning = [item for item in anchors if item.kind == "sleep" and item.start_at == WINDOW_START]
    assert len(morning) == 1
    assert morning[0].end_at == _at(7 * 60), "预计睡眠被裁到 07:00"
    assert REASON_ROUTINE_CONFLICT in morning[0].reason_codes
    assert REASON_NEEDS_REVIEW not in morning[0].reason_codes, (
        "总睡眠还有 7h+1h，未低于下限"
    )
    assert [item.reason_code for item in conflicts] == [REASON_ROUTINE_CONFLICT]


def test_resolve_splits_expected_sleep_around_commitment() -> None:
    """睡眠可以**分裂**：01:00–03:00 的约定把凌晨睡眠切成两段，两段都带码。"""
    sleep = sleep_anchors_for_day(PLAN_DAY, SHANGHAI, _routine(8, 23))
    anchors, _conflicts = _resolve([*sleep, _commitment(60, 180, title="早课")])

    morning = [
        item for item in anchors if item.kind == "sleep" and item.end_at <= _at(8 * 60)
    ]
    assert [(item.start_at, item.end_at) for item in morning] == [
        (_at(0), _at(60)),
        (_at(180), _at(8 * 60)),
    ]
    assert all(REASON_ROUTINE_CONFLICT in item.reason_codes for item in morning)


def test_resolve_marks_needs_review_when_remaining_sleep_below_floor() -> None:
    """剩余预计睡眠 < 420 分钟 → 再加 needs_review（仍不取消承诺）。"""
    sleep = sleep_anchors_for_day(PLAN_DAY, SHANGHAI, _routine(8, 23))
    commitment = _commitment(0, 8 * 60, title="通宵", source_id="commitment:allnight")
    anchors, conflicts = _resolve([*sleep, commitment])

    assert [item for item in anchors if item.kind == "commitment"] == [commitment]
    sleep_left = [item for item in anchors if item.kind == "sleep"]
    # 凌晨那段被完全覆盖 → 不写零长度锚点；只剩夜里的 [23:00,24:00)
    assert [(item.start_at, item.end_at) for item in sleep_left] == [
        (_at(23 * 60), WINDOW_END)
    ]
    assert REASON_NEEDS_REVIEW in sleep_left[0].reason_codes
    assert {item.reason_code for item in conflicts} == {
        REASON_ROUTINE_CONFLICT,
        REASON_NEEDS_REVIEW,
    }
    floor_conflict = next(
        item for item in conflicts if item.reason_code == REASON_NEEDS_REVIEW
    )
    assert str(MIN_SLEEP_MINUTES) in floor_conflict.detail


def test_resolve_does_not_invent_sleep_when_wake_equals_rest() -> None:
    """wake == rest：作息没有有效睡眠窗，不造睡眠（调用方传进来也不照抄）。"""
    bogus = sleep_anchors_for_day(PLAN_DAY, SHANGHAI, _routine(9, 9))
    assert bogus == []
    anchors, conflicts = _resolve(
        [
            Anchor(
                kind="sleep",
                start_at=_at(0),
                end_at=_at(9 * 60),
                title="睡觉",
            ),
            _commitment(12 * 60, 13 * 60),
        ],
        routine=_routine(9, 9),
    )
    assert [item.kind for item in anchors] == ["commitment"]
    assert conflicts == []


# ---------------------------------------------------------------- 模型输出校验


def _segment(
    start: str,
    end: str,
    *,
    kind: str = "work",
    title: str = "写代码",
    place_id: object = None,
    **extra: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "kind": kind,
        "title": title,
        "start_at": start,
        "end_at": end,
        "place_id": place_id,
        "flexibility": "flexible",
    }
    payload.update(extra)
    return payload


def _validate(segments: list[object], *, anchors: list[Anchor] | None = None, places=()):
    start, end = plan_day_window(date(2026, 11, 7), SHANGHAI)
    return validate_outline(
        segments,
        window_start=start,
        window_end=end,
        not_before=start + timedelta(hours=1),
        anchors=anchors or [],
        valid_place_ids=set(places),
    )


def test_valid_outline_accepts_gaps_and_reorders() -> None:
    start, _ = plan_day_window(date(2026, 11, 7), SHANGHAI)
    local = lambda hour, minute=0: (  # noqa: E731
        start + timedelta(hours=hour, minutes=minute)
    ).isoformat()
    blocks = _validate(
        [
            _segment(local(3), local(4), title="下午写代码"),
            _segment(local(1), local(2), title="吃早饭"),
        ]
    )
    assert [block.title for block in blocks] == ["下午写代码", "吃早饭"]
    assert blocks[1].start_at < blocks[0].start_at


def test_outline_keeps_independent_devices_and_rejects_a_frequency() -> None:
    start, _ = plan_day_window(date(2026, 11, 7), SHANGHAI)
    item = _segment((start + timedelta(hours=1)).isoformat(), (start + timedelta(hours=2)).isoformat())
    plan = {
        "importance": "演示中不能打断", "situation": "正在投屏", "stop": "等到答疑结束",
        "phone": {"available": True, "in_use": False, "notices": False},
        "computer": {"available": False, "in_use": True, "notices": True, "purpose": "投屏"},
    }
    assert _validate([{**item, "attention": plan}])[0].attention == plan
    assert _validate([item])[0].attention is None
    for invalid in ({"phone": {"notices": "false"}}, {"computer": {"available": 1}},
                    {"importance": 5}, {"interval": 60}, {"phone": {"minutes": 30}}):
        with pytest.raises(OutlineValidationError, match="attention"):
            _validate([{**item, "attention": invalid}])


def test_outline_rejects_sibling_overlap() -> None:
    start, _ = plan_day_window(date(2026, 11, 7), SHANGHAI)
    t = lambda hour, minute=0: (start + timedelta(hours=hour, minutes=minute)).isoformat()  # noqa: E731
    with pytest.raises(OutlineValidationError) as excinfo:
        _validate(
            [
                _segment(t(2), t(4)),
                _segment(t(3), t(5)),
            ]
        )
    assert any("重叠" in item for item in excinfo.value.problems)


def test_outline_rejects_past_and_out_of_window() -> None:
    start, end = plan_day_window(date(2026, 11, 7), SHANGHAI)
    with pytest.raises(OutlineValidationError) as excinfo:
        validate_outline(
            [_segment(start.isoformat(), (start + timedelta(minutes=30)).isoformat())],
            window_start=start,
            window_end=end,
            not_before=start + timedelta(hours=2),
            anchors=[],
            valid_place_ids=set(),
        )
    assert any("过去" in item or "可变起点" in item for item in excinfo.value.problems)

    with pytest.raises(OutlineValidationError) as excinfo:
        _validate([_segment(end.isoformat(), (end + timedelta(minutes=30)).isoformat())])
    assert any("越出" in item for item in excinfo.value.problems)


def test_outline_rejects_anchor_overlap() -> None:
    start, _ = plan_day_window(date(2026, 11, 7), SHANGHAI)
    t = lambda hour, minute=0: (start + timedelta(hours=hour, minutes=minute)).isoformat()  # noqa: E731
    # 锚点都在 D 内（午夜日界后没有跨夜锚点）：[19:00,23:00) 那段预计睡眠
    sleep = Anchor(
        kind="sleep",
        start_at=start + timedelta(hours=19),
        end_at=start + timedelta(hours=23),
        title="睡觉",
    )
    with pytest.raises(OutlineValidationError) as excinfo:
        _validate([_segment(t(20), t(21))], anchors=[sleep])
    assert any("不可移动锚点" in item for item in excinfo.value.problems)


def test_outline_rejects_unknown_place_and_kind() -> None:
    start, _ = plan_day_window(date(2026, 11, 7), SHANGHAI)
    t = lambda hour: (start + timedelta(hours=hour)).isoformat()  # noqa: E731
    with pytest.raises(OutlineValidationError) as excinfo:
        _validate([_segment(t(2), t(3), place_id="place_ghost")])
    assert any("未知地点" in item for item in excinfo.value.problems)

    with pytest.raises(OutlineValidationError) as excinfo:
        _validate([_segment(t(2), t(3), kind="sleep")])
    assert any("白名单" in item for item in excinfo.value.problems)


@pytest.mark.parametrize("change", [
    {"start_at": "2026-11-07T22:00:00+08:00"}, {"end_at": "2026-11-08T00:01:00+08:00"},
    {"title": "早些休息"}, {"kind": "nap"}, {"place_id": "home"}, {"contact": {}},
    {"intention_id": "i1"}, {"detail": "想做一件事"}, {"start_at": "23:00"},
])
def test_only_an_unchanged_sleep_anchor_can_be_repeated(change) -> None:
    anchors = sleep_anchors_for_day(PLAN_DAY, SHANGHAI, _routine(8, 23))
    work = _segment(_at(10 * 60).isoformat(), _at(11 * 60).isoformat())
    repeated = anchors[-1].as_dict()
    with pytest.raises(OutlineValidationError):
        _validate([work, {**repeated, **change}], anchors=anchors)


def test_sleep_echo_cannot_replace_daytime_choice_or_override_sleep() -> None:
    anchors = sleep_anchors_for_day(PLAN_DAY, SHANGHAI, _routine(8, 23))
    repeated = anchors[-1].as_dict()
    overlap = _segment(_at(22 * 60).isoformat(), _at(23 * 60 + 5).isoformat())
    with pytest.raises(OutlineValidationError):
        _validate([repeated], anchors=anchors)
    with pytest.raises(OutlineValidationError):
        _validate([overlap, repeated], anchors=anchors)


def test_outline_rejects_non_minute_and_naive_times() -> None:
    start, _ = plan_day_window(date(2026, 11, 7), SHANGHAI)
    t = (start + timedelta(hours=2)).isoformat()
    with pytest.raises(OutlineValidationError) as excinfo:
        _validate([_segment(t, (start + timedelta(hours=2, seconds=30)).isoformat())])
    assert any("分钟" in item for item in excinfo.value.problems)

    with pytest.raises(OutlineValidationError) as excinfo:
        _validate([_segment(t, "2026-11-07T12:00:00")])
    assert any("时区偏移" in item for item in excinfo.value.problems)


def test_outline_rejects_empty_and_extra_fields() -> None:
    with pytest.raises(OutlineValidationError) as excinfo:
        _validate([])
    assert any("为空" in item for item in excinfo.value.problems)

    start, _ = plan_day_window(date(2026, 11, 7), SHANGHAI)
    t = lambda hour: (start + timedelta(hours=hour)).isoformat()  # noqa: E731
    with pytest.raises(OutlineValidationError) as excinfo:
        _validate([_segment(t(2), t(3), completed=True)])
    assert any("未定义字段" in item for item in excinfo.value.problems)


def test_parse_payload_is_strict() -> None:
    assert parse_outline_payload('{"segments": []}') == []
    with pytest.raises(OutlineValidationError, match="重复"):
        parse_outline_payload('{"segments":[{}],"segments":[]}')
    with pytest.raises(OutlineValidationError):
        parse_outline_payload("```json\n{\"segments\": []}\n```")
    with pytest.raises(OutlineValidationError):
        parse_outline_payload('{"segments": [], "note": "hi"}')
    with pytest.raises(OutlineValidationError):
        parse_outline_payload("[]")
    with pytest.raises(OutlineValidationError):
        parse_outline_payload("")


# ---------------------------------------------------------------- 规则大纲


def test_rule_outline_only_uses_anchors_and_skips_past() -> None:
    start, end = plan_day_window(date(2026, 11, 7), SHANGHAI)
    sleep = sleep_anchors_for_day(date(2026, 11, 7), SHANGHAI, _routine(8, 23))
    assert len(sleep) == 2
    past_commitment = Anchor(
        kind="commitment",
        start_at=start + timedelta(minutes=10),
        end_at=start + timedelta(minutes=70),
        title="约定：早就过去了",
    )
    future_commitment = Anchor(
        kind="commitment",
        start_at=start + timedelta(hours=6),
        end_at=start + timedelta(hours=6, minutes=60),
        title="约定：下午见",
    )
    drafts = rule_outline(
        anchors=[past_commitment, future_commitment, *sleep],
        window_start=start,
        window_end=end,
        not_before=start + timedelta(hours=2),
    )
    titles = [draft.title for draft in drafts]
    assert "约定：早就过去了" not in titles
    assert "约定：下午见" in titles
    assert "睡觉" in titles
    # 规则大纲不编可选活动：只会有锚点
    assert all(draft.anchor_kind for draft in drafts)
    # 锚点是不可移动段：不是叶段
    assert all(draft.is_leaf is False for draft in drafts)


# ---------------------------------------------------------------- 未来意向输入（§3A）

PLAN_DAY = date(2026, 11, 7)
HORIZON_END = date(2026, 11, 14)


def _intent(
    *,
    short_id: str = "i0a1b2c",
    intention_id: str = "intent_0a1b2c3d4e5f6071829304a5",
    state: str = "confirmed",
    prep_ready: bool = False,
    title: str = "周五去杭州看展",
    start_day: date = date(2026, 11, 11),
    end_day: date | None = None,
) -> FutureIntent:
    return FutureIntent(
        short_id=short_id,
        intention_id=intention_id,
        kind="travel",
        title=title,
        target_start_day=start_day,
        target_end_day=end_day or start_day,
        state=state,
        source_kind="user",
        priority=50,
        prep_ready=prep_ready,
    )


def _zone(*items: FutureIntent) -> FutureIntentZone:
    return FutureIntentZone(
        items=tuple(items), horizon_start=PLAN_DAY, horizon_end=HORIZON_END
    )


def _validate_with_intents(
    segments: list[object], *, zone: FutureIntentZone, anchors: list[Anchor] | None = None
):  # noqa: ANN201
    start, end = plan_day_window(PLAN_DAY, SHANGHAI)
    return validate_outline(
        segments,
        window_start=start,
        window_end=end,
        not_before=start + timedelta(hours=1),
        anchors=anchors or [],
        valid_place_ids=set(),
        future_intents=zone,
    )


@pytest.mark.parametrize(
    "title",
    ["已经去了杭州", "答应了陪她看展", "一定要早点睡", "必须去一趟", "票买好了"],
)
def test_outline_rejects_completion_and_promise_claims(title: str) -> None:
    """计划段不是事实、也不是承诺：声称完成/承诺的标题整份拒收。"""
    start, _ = plan_day_window(PLAN_DAY, SHANGHAI)
    t = lambda hour: (start + timedelta(hours=hour)).isoformat()  # noqa: E731
    with pytest.raises(OutlineValidationError) as excinfo:
        _validate([_segment(t(2), t(3), title=title)])
    assert any("完成或承诺" in item for item in excinfo.value.problems)


def test_claim_markers_ignore_negations_and_hedges() -> None:
    """否定形式（不一定/不保证）不算声称；"可能/打算"是允许的语气。"""
    assert find_claim_marker("不一定去") is None
    assert find_claim_marker("不保证能到") is None
    assert find_claim_marker("可能去杭州") is None
    assert find_claim_marker("已经回来了") == "已经"
    assert find_claim_marker("整理已经读过的书，已经写完报告") == "已经"
    assert find_claim_marker("我已经完成了我的报告") == "已经"
    assert find_claim_marker("票订妥了") == "订妥了"
    for ordinary in ("整理已经读过的书", "整理已经拍好的照片", "退保证金", "预留一定时间练琴"):
        assert find_claim_marker(ordinary) is None
    assert has_hedge_marker("也许去看看") is True
    assert has_hedge_marker("去杭州看展") is False


def test_outline_rejects_unknown_intention_short_id() -> None:
    """引用意向只能用输入给出的短 ID；编造的 ID 与自由文本都不通过。"""
    start, _ = plan_day_window(PLAN_DAY, SHANGHAI)
    t = lambda hour: (start + timedelta(hours=hour)).isoformat()  # noqa: E731
    zone = _zone(_intent())
    with pytest.raises(OutlineValidationError) as excinfo:
        _validate_with_intents(
            [_segment(t(2), t(3), intention_id="i_not_given")], zone=zone
        )
    assert any("不在本次输入里" in item for item in excinfo.value.problems)

    with pytest.raises(OutlineValidationError) as excinfo:
        _validate_with_intents(
            [_segment(t(2), t(3), intention_id="周五去杭州看展")], zone=zone
        )
    assert any("不在本次输入里" in item for item in excinfo.value.problems)


def test_outline_rejects_citing_confirmed_target_without_prep_source() -> None:
    """确认了目标 ≠ 确认了准备事项：没有 prep_source_ref 就不许为它写准备段。"""
    start, _ = plan_day_window(PLAN_DAY, SHANGHAI)
    t = lambda hour: (start + timedelta(hours=hour)).isoformat()  # noqa: E731
    zone = _zone(_intent(state="confirmed", prep_ready=False))
    with pytest.raises(OutlineValidationError) as excinfo:
        _validate_with_intents(
            [_segment(t(2), t(3), title="为周五的旅行买票", intention_id="i0a1b2c")],
            zone=zone,
        )
    assert any("还没有准备资格" in item for item in excinfo.value.problems)


def test_outline_requires_hedge_when_citing_candidate() -> None:
    """引用 proposed/planned 的候选时，标题必须带"可能/打算"语气。"""
    start, _ = plan_day_window(PLAN_DAY, SHANGHAI)
    t = lambda hour: (start + timedelta(hours=hour)).isoformat()  # noqa: E731
    zone = _zone(_intent(state="proposed", prep_ready=False))

    with pytest.raises(OutlineValidationError) as excinfo:
        _validate_with_intents(
            [_segment(t(2), t(3), title="去杭州看展", intention_id="i0a1b2c")],
            zone=zone,
        )
    assert any("候选不能写成既成事实" in item for item in excinfo.value.problems)

    blocks = _validate_with_intents(
        [_segment(t(2), t(3), title="可能去杭州看展", intention_id="i0a1b2c")],
        zone=zone,
    )
    # 候选引用只是来源链接：短 ID 回查到了内部 id，但**没有**准备资格。
    assert blocks[0].intention_short_id == "i0a1b2c"
    assert blocks[0].intention_id == "intent_0a1b2c3d4e5f6071829304a5"
    assert blocks[0].preparation is False


def test_outline_marks_confirmed_prep_ready_citation() -> None:
    """已确认 + 有可信依据的引用才带上"准备"资格（还要过空档门才落库）。"""
    start, _ = plan_day_window(PLAN_DAY, SHANGHAI)
    t = lambda hour: (start + timedelta(hours=hour)).isoformat()  # noqa: E731
    zone = _zone(_intent(state="confirmed", prep_ready=True))
    blocks = _validate_with_intents(
        [_segment(t(2), t(3), title="给周五的旅行做准备", intention_id="i0a1b2c")],
        zone=zone,
    )
    assert blocks[0].preparation is True
    assert blocks[0].intention_id == "intent_0a1b2c3d4e5f6071829304a5"


# ---------------------------------------------------------------- 模型新提议


def _proposal(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "theme": "周末想去杭州看展",
        "target_start_day": "2026-11-11",
        "target_end_day": "2026-11-12",
        "source_ref": "i0a1b2c",
    }
    payload.update(overrides)
    return payload


def test_proposals_reject_state_escalation_and_unknown_fields() -> None:
    """模型只能提议候选：给 state/priority/可见范围一律拒收（越权）。"""
    zone = _zone(_intent(state="proposed"))
    for extra in ({"state": "confirmed"}, {"priority": 90}, {"visibility": "public"}):
        with pytest.raises(OutlineValidationError) as excinfo:
            validate_intention_proposals(
                [_proposal(**extra)],
                future_intents=zone,
                memory=None,
                plan_day=PLAN_DAY,
                today=PLAN_DAY,
            )
        assert any("未定义字段" in item for item in excinfo.value.problems)


def test_proposals_reject_free_text_source_but_accept_multiple_valid_targets() -> None:
    zone = _zone(_intent(state="proposed"))
    with pytest.raises(OutlineValidationError) as excinfo:
        validate_intention_proposals(
            [_proposal(source_ref="用户昨天说想去杭州")],
            future_intents=zone,
            memory=None,
            plan_day=PLAN_DAY,
            today=PLAN_DAY,
        )
    assert any("自由文本来源不通过" in item for item in excinfo.value.problems)

    proposals = [
        _proposal(target_start_day=f"2027-0{month}-01", target_end_day="2027-12-31")
        for month in (1, 2, 3)
    ]
    accepted = validate_intention_proposals(
        proposals, future_intents=zone, memory=None, plan_day=PLAN_DAY, today=PLAN_DAY,
    )
    assert [item.target_start_day.month for item in accepted] == [1, 2, 3]


def test_proposals_map_short_id_to_upstream_intention() -> None:
    """短 ID 落库时换成上游**内部 id**：撤回才能沿 source_ref 递归传播。"""
    zone = _zone(_intent(state="proposed"))
    memory = fit_memory_zone(
        experiences=["上午在窗边读书，阳光很好"],
        relationship_notes=[],
        core_memories=[],
        owner_summaries=[],
    )
    accepted = validate_intention_proposals(
        [_proposal(), _proposal(source_ref="e1", theme="想在下午去书店")],
        future_intents=zone,
        memory=memory,
        plan_day=PLAN_DAY,
        today=PLAN_DAY,
    )
    assert accepted[0].upstream_intention_id == "intent_0a1b2c3d4e5f6071829304a5"
    assert accepted[0].source_ref == "intent_0a1b2c3d4e5f6071829304a5"
    # 记忆来源没有内部 id 可指，用可回查、无正文的引用串。
    assert accepted[1].upstream_intention_id is None
    assert accepted[1].source_ref == "outline:2026-11-07:e1"
    # prep_hint 只作候选提示，**不进**数据模型（更不会成为 prep_source_ref）。
    hinted = validate_intention_proposals(
        [_proposal(prep_hint="提前买票")],
        future_intents=zone,
        memory=None,
        plan_day=PLAN_DAY,
        today=PLAN_DAY,
    )
    assert not hasattr(hinted[0], "prep_source_ref")


def test_parse_outline_output_accepts_optional_proposals_only() -> None:
    output = parse_outline_output('{"segments": [], "intention_proposals": []}')
    assert output.segments == []
    assert output.proposals == []
    # 旧名仍然只返回 segments（既有调用点按数组用）。
    assert parse_outline_payload('{"segments": [], "intention_proposals": []}') == []
    with pytest.raises(OutlineValidationError):
        parse_outline_output('{"segments": [], "intention_proposals": {}}')
    with pytest.raises(OutlineValidationError):
        parse_outline_output('{"segments": [], "intention_proposals": [], "x": 1}')


# ---------------------------------------------------------------- 两块输入的上限


def test_fit_future_intents_drops_lowest_priority_first() -> None:
    """超预算时**从尾部整条删**（尾部就是列表里优先级最低的），不截半句。"""
    items = [
        _intent(
            short_id=f"i{index:06x}",
            intention_id=f"intent_{index:024x}",
            title="周末去杭州看展",
            start_day=date(2026, 11, 7) + timedelta(days=index),
        )
        for index in range(10)
    ]
    full = fit_future_intents(items, horizon_start=PLAN_DAY, horizon_end=HORIZON_END)
    assert len(full.items) == 10, "10 条短字段必须装得进意向区预算"
    assert full.truncated is False

    small = fit_future_intents(
        items, horizon_start=PLAN_DAY, horizon_end=HORIZON_END, token_limit=80
    )
    assert 0 < len(small.items) < 10
    assert small.truncated is True
    assert [item.short_id for item in small.items] == [
        item.short_id for item in items[: len(small.items)]
    ]
    assert small.omitted == 10 - len(small.items)


def test_fit_memory_zone_keeps_experiences_before_owner_summaries() -> None:
    """预算紧时先删低优先级桶：经历 > 关系 > 核心记忆 > owner 摘要。"""
    zone = fit_memory_zone(
        experiences=["上午在窗边读书，阳光很好，心情不错"],
        relationship_notes=["当前主要对话者：很熟"],
        core_memories=["称呼：主人叫我灵"],
        owner_summaries=["like：看书"],
        token_limit=60,
    )
    assert [item.text for item in zone.evidenced_experiences] == [
        "上午在窗边读书，阳光很好，心情不错"
    ]
    assert zone.owner_summaries == ()
    assert zone.truncated is True
    assert [item.short_id for item in zone.evidenced_experiences] == ["e1"]


def test_ample_window_keeps_eligible_intentions_and_core_condition_after_long_experiences() -> None:
    import json

    start, end = plan_day_window(PLAN_DAY, SHANGHAI)
    items = [
        _intent(
            short_id=f"i{index}", intention_id=f"intent_{index:024x}",
            title=f"到城北看展的第{index}种打算" + "，还没有买票" * 4,
        )
        for index in range(18)
    ]
    memory = fit_memory_zone(
        experiences=[f"第{i}天" + "观察到院子里的橘猫在窗边晒太阳。" * 10 for i in range(3)],
        relationship_notes=[], core_memories=["周末喜欢速写，但考试前暂停"], owner_summaries=[],
    )
    prompt = build_outline_prompt(
        persona={}, plan_day=PLAN_DAY, timezone=SHANGHAI, now=start,
        window_start=start, window_end=end, not_before=start, routine=_routine(8, 23),
        anchors=[], experiences=[], presence=None, places=[], intents=fit_future_intents(items),
        memory=memory, input_budget=100000,
    )
    snapshot = json.loads(prompt.split("输入快照（JSON）：\n", 1)[1])
    assert [item["id"] for item in snapshot["future_intents"]["items"]] == [item.short_id for item in items]
    assert [item["text"] for item in snapshot["memory"]["core_memories"]] == ["周末喜欢速写，但考试前暂停"]
    assert not snapshot["memory"]["truncated"]


def test_outline_actual_window_preserves_short_conditions_and_rebuilds_reference_lists() -> None:
    import json

    from ling.domains.agenda.timeline import fits_planning_input

    start, end = plan_day_window(PLAN_DAY, SHANGHAI)
    memory = fit_memory_zone(
        experiences=["很长的经历" * 500, "上次停在签名处"], relationship_notes=[],
        core_memories=["周末喜欢写生，但不占用备考时间"], owner_summaries=[],
    )
    captured, place_ids = [], set()
    prompt = build_outline_prompt(
        persona={"name": "金雨", "boundaries": ["不谈及其他人的联系方式"]},
        plan_day=PLAN_DAY, timezone=SHANGHAI, now=start, window_start=start, window_end=end,
        not_before=start, routine=_routine(8, 23), anchors=[], experiences=[], presence=None,
        places=[{"id": "p1", "name": "长地点" * 900}, {"id": "p2", "name": "客厅"}],
        intents=_zone(_intent(title="星期五前完成准备", prep_ready=True)),
        memory=memory, input_budget=1800, on_places=place_ids.update,
        on_material=lambda goals, history: captured.append((goals, history)),
    )
    assert fits_planning_input(prompt, 1800)
    snapshot = json.loads(prompt.split("输入快照（JSON）：\n", 1)[1])
    assert {p["id"] for p in snapshot["valid_places"]} == place_ids == {"p2"}
    assert len(captured) == 1
    goals, history = captured[0]
    assert goals.as_dict() == snapshot["future_intents"] and goals.prep_ready_ids == ("i0a1b2c",)
    assert history.as_dict() == snapshot["memory"] and history.reference_ids == ("e2",)
    assert "不谈及其他人的联系方式" in prompt and "周末喜欢写生，但不占用备考时间" in prompt
    assert "很长的经历" not in prompt and history.truncated


def test_outline_under_pressure_skips_one_whole_preference_including_its_exception():
    from ling.domains.agenda.timeline import fits_planning_input

    start, end = plan_day_window(PLAN_DAY, SHANGHAI)
    prompt = build_outline_prompt(
        persona={"name": "柳", "boundaries": ["绝不展示别人的便条"],
                 "interests": ["我喜欢出门" + "在车站" * 500 + "，除非明天有考试", "下午想写一段歌"]},
        plan_day=PLAN_DAY, timezone=SHANGHAI, now=start, window_start=start, window_end=end,
        not_before=start, routine=_routine(8, 23), anchors=[], experiences=[], presence=None, places=[],
        input_budget=1200,
    )
    assert fits_planning_input(prompt, 1200)
    assert "我喜欢出门" not in prompt and "明天有考试" not in prompt
    assert "下午想写一段歌" in prompt and "绝不展示别人的便条" in prompt and '"truncated": true' in prompt


def test_oversized_optional_memory_cannot_starve_later_complete_items() -> None:
    zone = fit_memory_zone(
        experiences=["很长的经历" * 300, "第二天又去了"], relationship_notes=[],
        core_memories=["留意天气"], owner_summaries=[], token_limit=100,
    )
    assert zone.truncated and zone.reference_ids == ("e2",)
    assert zone.core_memories[0].text == "留意天气"


def test_outline_omits_only_the_offer_that_does_not_fit() -> None:
    import json

    from ling.domains.agenda.contacts import PlanningContext
    from ling.domains.agenda.timeline import _fit_planning
    from ling.kernel.context import estimate_tokens

    full = "之前聊过这个话题。" * 30 + "不过只聊到周五。"
    large = "不应把这句话读一半。" * 1000
    other = "也可以找我讨论木雕。"
    topics = {"t1": ("a", full), "t2": ("b", large), "t3": ("c", other)}
    context = PlanningContext(
        people={"p1": {}, "p2": {}}, topics=topics, strict_contact=True,
        scoped_topics={"t1": "p1", "t2": "p1", "t3": "p2"},
    )

    def render(view):
        return json.dumps(view.snapshot(), ensure_ascii=False)

    prompt, admitted = _fit_planning(context, render, OUTLINE_RESERVED_INPUT_TOKENS)
    assert estimate_tokens(prompt) <= OUTLINE_RESERVED_INPUT_TOKENS
    assert full in prompt and other in prompt and large[:20] not in prompt
    assert set(admitted.topics) == {"t1", "t3"}
    assert set(json.loads(prompt)["topics"]) == set(admitted.topics)


@pytest.mark.parametrize(("day", "zone"), [
    (PLAN_DAY, SHANGHAI), (date(2027, 3, 14), NY), (date(2027, 11, 7), NY),
])
def test_outline_during_sleep_shows_the_real_local_opening_and_only_available_references(day, zone):
    start, end = plan_day_window(day, zone)
    now = start + timedelta(minutes=5)
    routine = RoutineSnapshot(480, 1380, 1, zone)
    sleep = sleep_anchors_for_day(day, zone, routine)
    wake = sleep[0].end_at
    busy = Anchor("commitment", wake, wake + timedelta(minutes=35, seconds=15), "私人约定")
    prompt = build_outline_prompt(
        persona={}, plan_day=day, timezone=zone, now=now,
        window_start=start, window_end=end, not_before=now, routine=routine,
        anchors=[*sleep, busy], experiences=[], places=[], presence=None, night_help="今晚可调整休息时间。",
    )
    rules, data = prompt.split("输入快照（JSON）：\n")
    snapshot = json.loads(data)
    local = ZoneInfo(zone)
    # The next minute after the commitment must not overlap the last 15 seconds.
    assert (wake + timedelta(minutes=36)).astimezone(local).isoformat(timespec="minutes") in rules
    assert end.astimezone(local).isoformat(timespec="minutes") in rules
    fixed, expected = snapshot["immutable_anchors"], snapshot["expected_evening_rest"]
    assert fixed[0]["start_at"] == start.astimezone(local).isoformat()
    assert fixed[0]["end_at"] == wake.astimezone(local).isoformat()
    assert fixed[1]["end_at"] == busy.end_at.astimezone(local).isoformat()
    assert expected[0]["end_at"] == end.astimezone(local).isoformat()
    assert "私人约定" not in prompt
    assert f"{OUTLINE_MAX_BLOCKS}" in rules and "segments" in rules
    assert all(key not in rules for key in ("place_id", "intention_id", "intention_proposals", "calendar_target"))
    assert "keep" not in rules and "need_info" not in rules


def test_observed_outline_explains_choice_values_and_only_offers_available_actions():
    from unittest.mock import AsyncMock

    from ling.domains.agenda.contacts import PlanningContext
    from ling.domains.agenda.observation import Observation

    planning = PlanningContext(
        observation=Observation((), "empty"), people={"p1": {"称呼": "小雨"}},
        strict_contact=True, register_window=AsyncMock(),
    )
    prompt = build_outline_prompt(
        persona={}, plan_day=PLAN_DAY, timezone=SHANGHAI, now=WINDOW_START,
        window_start=WINDOW_START, window_end=WINDOW_END, not_before=WINDOW_START,
        routine=_routine(8, 23), anchors=[], experiences=[], places=[], presence=None, planning=planning,
    )
    rules, data = prompt.split("输入快照（JSON）：\n")
    assert json.loads(data)["mode"] == "outline"
    assert "consider_contact" not in rules and "reserve_time" in rules
    for code in ("revise", "keep", "leave_open", "need_info"):
        assert f'"{code}"' in rules
    for code in ("keep", "leave_open", "need_info"):
        raw = json.dumps({"decision": code, "items": [], "reason": "目前不想定下来。" * 30})
        result = parse_outline_output(raw, planning=planning)
        assert result.choice == code and result.segments == []
    for decision, items in (("保留原状", []), ("keep", [{"op": "reserve_time"}]), ("revise", [])):
        raw = json.dumps({"decision": decision, "items": items})
        with pytest.raises(OutlineValidationError) as error:
            parse_outline_output(raw, planning=planning)
        assert error.value.issue == "decision"
        assert "decision" in str(error.value.problems) and "revise" in str(error.value.problems)


def test_observation_repair_distinguishes_a_future_idea_from_a_current_fact():
    from ling.domains.agenda.contacts import PlanningContext
    from ling.domains.agenda.observation import Observation

    planning = PlanningContext(observation=Observation((), "empty"))
    goal = _intent(title="私下计划的旅行")
    segment = {
        "op": "reserve_time", "title": "也许可以选个水杯", "kind": "errand",
        "window": [_at(9 * 60).isoformat(), _at(10 * 60).isoformat()], "based_on": [goal.short_id],
    }
    body = {"decision": "revise", "items": [segment]}
    with pytest.raises(OutlineValidationError) as error:
        parse_outline_output(json.dumps(body), planning=planning, future_intents=_zone(goal))
    feedback = str(error.value.problems)
    assert "based_on" in feedback and "facts" in feedback and "for" in feedback
    assert "私下计划的旅行" not in feedback and goal.short_id not in feedback
    segment.update(based_on=[], **{"for": goal.short_id})
    result = parse_outline_output(json.dumps(body), planning=planning, future_intents=_zone(goal))
    assert result.segments[0]["intention_id"] == goal.short_id


@pytest.mark.parametrize("form", ["items", "window", "full"])
def test_retaining_an_outline_with_a_read_only_echo_does_not_recreate_an_intention(form):
    from ling.domains.agenda.contacts import PlanningContext
    from ling.domains.agenda.observation import Observation

    planning = PlanningContext(observation=Observation((), "empty"))
    zone = _zone(_intent())
    view = zone.as_dict()
    echo = {"items": view["items"], "window": {"items": view["items"], "window": view["window"]}, "full": view}
    body = {"decision": "keep", "items": [], "future_intents": echo[form]}
    kept = parse_outline_output(json.dumps(body), planning=planning, future_intents=zone)
    assert kept.choice == "keep" and not kept.proposals and not kept.segments and not kept.day_focus
    for edited in (
        {"future_intents": [{**zone.items[0].as_dict(), "title": "改去别处"}]},
        {"future_intents": {**view, "confirmed": True}},
        {"intention_proposals": [{}]}, {"night": {}}, {"items": [{"op": "consider_contact"}]},
    ):
        with pytest.raises(OutlineValidationError):
            parse_outline_output(json.dumps({**body, **edited}), planning=planning, future_intents=zone)
    with pytest.raises(OutlineValidationError):
        parse_outline_output(json.dumps(body), planning=planning)


def test_outline_prompt_carries_zones_and_stays_inside_input_budget() -> None:
    """两块都要进 prompt，且**总输入**不许超过预算行预留的 token。"""
    start, end = plan_day_window(PLAN_DAY, SHANGHAI)
    now = start.replace(minute=10)
    routine = _routine(8, 23)
    zone = _zone(
        _intent(state="confirmed", prep_ready=True),
        _intent(
            short_id="i0a1b2d",
            intention_id="intent_0a1b2c3d4e5f6071829304b6",
            state="proposed",
            title="也许想去看海",
            start_day=date(2026, 11, 13),
        ),
    )
    memory = fit_memory_zone(
        experiences=["上午在窗边读书，阳光很好"] * 5,
        relationship_notes=["当前主要对话者：很熟"],
        core_memories=["称呼：主人叫我灵"] * 6,
        owner_summaries=["like：看书"] * 4,
    )
    from ling.kernel.context import estimate_tokens

    persona = {"name": "灵", "identity": "称呼：灵"}
    for key in ("personality", "values", "habits", "interests", "boundaries"):
        persona[key] = [("内容" * 14)[:30]] * 4
    persona["scenario_rules"] = ["私聊：更亲密，可以说想你"]
    persona["relationships"] = ["当前主要对话者：很熟；边界 2 条，例如 不问隐私"]
    persona["situation"] = ["此刻：在聊天（模拟）"]

    prompt = build_outline_prompt(
        persona=persona,
        plan_day=PLAN_DAY,
        timezone=SHANGHAI,
        now=now,
        window_start=start,
        window_end=end,
        not_before=max(now, start),
        routine=routine,
        anchors=sleep_anchors_for_day(PLAN_DAY, SHANGHAI, routine),
        experiences=[item.text for item in memory.evidenced_experiences],
        presence={"satiety": 60},
        places=[{"id": f"place_{index}", "name": "书房里的落地窗边"} for index in range(12)],
        intents=zone,
        memory=memory,
    )
    rules = prompt.split("输入快照（JSON）：\n")[0]
    assert all(key in rules for key in ("place_id", "intention_id", "intention_proposals", "source_ref", "prep_ready"))
    assert "可能/打算/也许" in rules
    assert '"future_intents"' in prompt
    assert "i0a1b2c" in prompt and "i0a1b2d" in prompt
    assert '"prep_ready": [' in prompt
    assert "周五去杭州看展" in prompt
    assert "也许想去看海" in prompt
    assert '"memory"' in prompt
    assert "上午在窗边读书" in prompt
    # 总输入预算是硬上限（预算行按它预留，超了就等于拿"应该够"当事实）。
    assert estimate_tokens(prompt) <= OUTLINE_RESERVED_INPUT_TOKENS


# ---------------------------------------------------------------- 准备段的空档门


def _planning_anchor(start: datetime, end: datetime, title: str = "约定：上午有事") -> Anchor:
    return Anchor(kind="commitment", start_at=start, end_at=end, title=title, protective=True)


def test_plan_preparations_requires_a_usable_gap() -> None:
    start, end = plan_day_window(PLAN_DAY, SHANGHAI)
    not_before = start
    zone = _zone(_intent(state="confirmed", prep_ready=True))
    block = validate_outline(
        [
            _segment(
                (start + timedelta(hours=10)).isoformat(),
                (start + timedelta(hours=11)).isoformat(),
                title="给周五的旅行做准备",
                intention_id="i0a1b2c",
            )
        ],
        window_start=start,
        window_end=end,
        not_before=not_before,
        anchors=[],
        valid_place_ids=set(),
        future_intents=zone,
    )
    links, reason = plan_preparations(
        block,
        future_intents=zone,
        anchors=sleep_anchors_for_day(PLAN_DAY, SHANGHAI, _routine(8, 23)),
        window_start=start,
        window_end=end,
        not_before=not_before,
    )
    assert reason is None
    assert len(links) == 1
    assert links[0].intention_id == "intent_0a1b2c3d4e5f6071829304a5"
    assert links[0].preparation_for_day == date(2026, 11, 11)

    # 一整天被约定塞满（只剩 20 分钟的碎片缝）：不算"有空档"。
    busy = [
        _planning_anchor(start + timedelta(hours=8), start + timedelta(hours=10)),
        _planning_anchor(start + timedelta(hours=10, minutes=20), end),
    ]
    links, reason = plan_preparations(
        block,
        future_intents=zone,
        anchors=busy,
        window_start=start,
        window_end=end,
        not_before=not_before,
    )
    assert links == []
    assert reason == REASON_PREPARATION_UNPLACED


def test_plan_preparations_skips_citations_without_qualification() -> None:
    """引用了但意向不够格（没准备依据）：不绑定，只记原因码。"""
    start, end = plan_day_window(PLAN_DAY, SHANGHAI)
    zone = _zone(_intent(state="proposed"))
    block = validate_outline(
        [
            _segment(
                (start + timedelta(hours=10)).isoformat(),
                (start + timedelta(hours=11)).isoformat(),
                title="可能去看展",
                intention_id="i0a1b2c",
            )
        ],
        window_start=start,
        window_end=end,
        not_before=start,
        anchors=[],
        valid_place_ids=set(),
        future_intents=zone,
    )
    links, reason = plan_preparations(
        block,
        future_intents=zone,
        anchors=sleep_anchors_for_day(PLAN_DAY, SHANGHAI, _routine(8, 23)),
        window_start=start,
        window_end=end,
        not_before=start,
    )
    assert links == []
    # 没有"准备资格"的引用不算"落不下去"：它是普通可选块。
    assert reason is None
