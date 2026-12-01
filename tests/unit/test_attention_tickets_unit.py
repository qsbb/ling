"""私聊待看票据的纯函数部分：有空度判定、到期时刻、处境说明。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.attention.availability import (
    FREE,
    GLANCE_DELAYS,
    MIN_GLANCE,
    SLEEP_RECHECK,
    Availability,
    glance_delay,
    read_availability,
)
from ling.domains.attention.tickets import MAX_BURST_COUNT, MAX_BURST_WAIT, _schedule
from ling.kernel.attention_tickets_runtime import attention_note_for

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------ 有空度


@pytest.mark.parametrize(
    ("presence", "scene", "activity", "expired", "kind"),
    [
        ("available", "chat", None, False, "free"),
        ("low", "unknown", None, False, "free"),
        ("available", "focus", "act_1", False, "focus"),
        ("available", "errand", "act_1", False, "errand"),
        ("available", "rest", "act_1", False, "rest"),
        # 睡眠锚点 / 作息外：worker 只提交 rest、不挂活动
        ("available", "rest", None, False, "asleep"),
        ("resting", "chat", None, False, "resting"),
        # 场景过期 = 未知，不能拿旧场景当"她还在忙"
        ("available", "focus", "act_1", True, "free"),
        # 读不到精力也不猜她在忙
        (None, None, None, False, "free"),
    ],
)
def test_read_availability(presence, scene, activity, expired, kind) -> None:  # noqa: ANN001
    got = read_availability(
        presence_availability=presence,
        scene_state=scene,
        scene_activity_id=activity,
        scene_expired=expired,
    )
    assert got.kind == kind
    assert got.busy is (kind != "free")


def test_glance_delay_free_is_zero_and_asleep_is_recheck() -> None:
    assert glance_delay(FREE, pending_count=3, window_id="w") == timedelta(0)
    # 睡着时连发也不缩短（静音），只是定时复查醒没醒
    asleep = Availability("asleep")
    assert glance_delay(asleep, pending_count=1, window_id="w") == SLEEP_RECHECK
    assert glance_delay(asleep, pending_count=9, window_id="w") == SLEEP_RECHECK


def test_glance_delay_shrinks_with_repeated_messages_but_has_a_floor() -> None:
    focus = Availability("focus")
    delays = [glance_delay(focus, pending_count=n, window_id="win_x") for n in range(1, 8)]
    base = GLANCE_DELAYS["focus"]
    assert base * 0.8 <= delays[0] <= base * 1.2
    # 每多一条大致减半（抖动 ±20% 之内单调不增要求太强，只比较隔一条）
    assert delays[2] < delays[0]
    assert delays[4] < delays[2]
    assert min(delays) >= MIN_GLANCE
    assert delays[-1] == MIN_GLANCE


def test_glance_delay_is_reproducible_per_window() -> None:
    focus = Availability("focus")
    assert glance_delay(focus, pending_count=1, window_id="a") == glance_delay(
        focus, pending_count=1, window_id="a"
    )


# ------------------------------------------------------------------ 到期时刻


def _due(**kw):  # noqa: ANN003, ANN202
    base = {
        "now": NOW,
        "first_at": NOW,
        "count": 1,
        "channel": "onebot",
        "window_id": "win_a",
        "availability": FREE,
        "reply_when_available": True,
        "urgent": False,
        "previous_due": None,
        "previous_reason": None,
    }
    base.update(kw)
    return _schedule(**base)


def test_burst_quiet_matches_the_aggregator_debounce() -> None:
    """领域层不能 import kernel，两份取值靠这条断言保持一致。"""
    from ling.domains.attention.tickets import BURST_QUIET_MS
    from ling.kernel.bridge import _TICKET_CHANNELS
    from ling.kernel.inbound_aggregator import DEFAULT_DEBOUNCE_MS

    async_channels = {k: v for k, v in DEFAULT_DEBOUNCE_MS.items() if v > 0}
    assert async_channels == BURST_QUIET_MS
    assert set(BURST_QUIET_MS) == set(_TICKET_CHANNELS)


def test_burst_waits_for_quiet_after_the_latest_message() -> None:
    due, reason = _due()
    assert reason == "burst"
    assert due == NOW + timedelta(seconds=1)


def test_burst_never_waits_past_the_cap_from_the_first_message() -> None:
    first = NOW - timedelta(seconds=2.5)
    due, _ = _due(first_at=first, count=2)
    assert due == first + MAX_BURST_WAIT


def test_burst_stops_waiting_once_enough_messages_arrived() -> None:
    due, _ = _due(first_at=NOW - timedelta(seconds=1), count=MAX_BURST_COUNT)
    assert due == NOW


def test_busy_waits_for_a_glance_and_urgent_never_waits() -> None:
    focus = Availability("focus")
    due, reason = _due(availability=focus)
    assert reason == "busy"
    assert due - NOW >= GLANCE_DELAYS["focus"] * 0.8
    due, reason = _due(availability=focus, urgent=True)
    assert (due, reason) == (NOW, "urgent")
    # 一旦有一条紧急，后面再来的普通消息也不会把它推回去
    due, reason = _due(
        availability=focus, previous_due=NOW - timedelta(seconds=1), previous_reason="urgent"
    )
    assert reason == "urgent" and due == NOW - timedelta(seconds=1)


def test_busy_is_ignored_when_reply_when_available_is_off() -> None:
    due, reason = _due(availability=Availability("focus"), reply_when_available=False)
    assert reason == "burst"
    assert due == NOW + timedelta(seconds=1)


def test_more_messages_while_busy_bring_the_glance_earlier() -> None:
    focus = Availability("focus")
    first = NOW - timedelta(minutes=1)
    one, _ = _due(availability=focus, first_at=first, count=1)
    three, _ = _due(availability=focus, first_at=first, count=3)
    assert three < one


# ------------------------------------------------------------------ 处境说明


def test_note_for_a_glance_while_busy_states_facts_only() -> None:
    note = attention_note_for(
        availability=Availability("errand"),
        waited_kind="errand",
        first_at=NOW - timedelta(minutes=12),
        now=NOW,
        count=3,
    )
    assert "在外面办事" in note and "瞄了一眼" in note
    assert "这 3 条消息" in note and "12 分钟前" in note
    # 只陈述事实，不规定语气（ATTENTION-DESIGN §0）
    for word in ("应该", "道歉", "冷淡", "热情", "必须"):
        assert word not in note


def test_note_after_she_is_free_mentions_how_late_and_why() -> None:
    note = attention_note_for(
        availability=FREE,
        waited_kind="asleep",
        first_at=NOW - timedelta(minutes=95),
        now=NOW,
        count=1,
    )
    assert note.startswith("你刚有空看手机")
    assert "1 小时 35 分钟前" in note and "在睡觉" in note


def test_note_for_a_plain_burst() -> None:
    assert attention_note_for(
        availability=FREE, waited_kind=None, first_at=NOW, now=NOW, count=3
    ) == "对方连着发了 3 条，你一起看到了。"
    # 单条、没耽搁：不往提示词里塞废话
    assert attention_note_for(
        availability=FREE, waited_kind=None, first_at=NOW, now=NOW, count=1
    ) == ""
