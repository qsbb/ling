"""Sleep structure is derived from elapsed sleep, independently of a plan or a score."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ling.domains.presence.sleep import KINDS, VERSION, Phases, _report, history, recent
from ling.infra.models import BodyEpisode

START = datetime(2026, 11, 1, 3, tzinfo=UTC)
ZONE = ZoneInfo("America/New_York")  # local 23:00, before the repeated hour


def period(key, start, end, *, kind="main", staged=True, **facts):
    return BodyEpisode(
        actor_id="test",
        id=key,
        occurred_at=start,
        until=end,
        result={"sleep_kind": kind, "stage_version": VERSION if staged else None, **facts},
    )


@pytest.mark.parametrize("kind", KINDS)
def test_sleep_prefix_is_stable_at_arbitrary_observation_times(kind):
    end = START + timedelta(hours=9)
    first = period("first", START, end, kind=kind)
    whole = _report([first], end, ZONE, detail=True)
    assert whole["sleep_seconds"] == 9 * 3600
    assert whole["day"] == "2026-11-01"
    assert (
        whole["stages"]
        != _report(
            [period("other", START, end, kind=kind)],
            end,
            ZONE,
            detail=True,
        )["stages"]
    )
    for elapsed in (0.5, 88, 600.2, 7200, 20420, 32399.75):
        now = START + timedelta(seconds=elapsed)
        partial = _report([first], now, ZONE, detail=True)
        assert partial["ended_at"] is None and partial["through"] == now
        assert partial["sleep_seconds"] == int(elapsed)
        assert partial["stages"] == [
            {**block, "ended_at": min(now, block["ended_at"])}
            for block in whole["stages"]
            if block["started_at"] < now
        ]
    assert not any(c.isdigit() for c in whole["summary"])


def test_fractional_boundary_and_zero_gap_do_not_invent_an_awakening():
    end = START + timedelta(hours=8)
    whole = list(Phases("test", "a", "main").take(START, end))
    split = whole[0][2] - timedelta(microseconds=10)
    result = _report([period("a", START, split), period("b", split, end)], end, ZONE, detail=True)
    assert result["awakenings"] == result["awake_seconds"] == 0
    assert result["sleep_seconds"] == result["longest_seconds"] == 8 * 3600
    assert "中途" not in result["summary"]
    assert result["stages"] == _report([period("a", START, end)], end, ZONE, detail=True)["stages"]


def test_gap_changes_reentry_without_affecting_the_previous_sleep():
    stop = START + timedelta(hours=4)
    first = period("a", START, stop, interrupted=True, wake_reason="call")
    prefix = _report([first], stop, ZONE, detail=True)["stages"]
    tails = []
    for gap in (timedelta(seconds=25), timedelta(hours=2)):
        start = stop + gap
        end = start + timedelta(hours=3)
        periods = [first, period("b", start, end)]
        report = _report(periods, end, ZONE, detail=True)
        brief = _report(periods, end, ZONE, detail=False)
        assert report["sleep_seconds"] == brief["sleep_seconds"] == 7 * 3600
        assert report["awake_seconds"] == brief["awake_seconds"] == gap.total_seconds()
        assert "stages" not in brief and "call" not in str(brief)
        assert report["stages"][: len(prefix)] == prefix
        pause = report["stages"][len(prefix)]
        assert pause == {"stage": "W", "started_at": stop, "ended_at": start, "wake_reason": "call"}
        tail = report["stages"][len(prefix) + 1 :]
        assert tail[0]["stage"] == "N1" and tail[-1]["ended_at"] == end
        tails.append([(row["stage"], row["ended_at"] - row["started_at"]) for row in tail])
    assert tails[0] != tails[1]


def test_history_keeps_naps_separate_and_does_not_assume_missing_days():
    start = START + timedelta(days=3)
    now = start + timedelta(hours=16)
    reports = [
        _report(
            [period("c", now - timedelta(minutes=25), now, kind="catch_up")],
            now,
            ZONE,
            detail=False,
        ),
        _report([period("b", start, start + timedelta(hours=5))], now, ZONE, detail=False),
        _report([period("a", START, START + timedelta(hours=4))], now, ZONE, detail=False),
    ]
    assert history(reports) == [
        {"醒来日期": "2026-11-01", "主睡": "4小时"},
        {"醒来日期": "2026-11-04", "主睡": "5小时", "补觉": "25分钟"},
    ]
    text = recent(reports, now, ZONE)
    assert "昨晚" in text and "补" in text
    assert recent(reports, now + timedelta(days=1), ZONE) == ""
