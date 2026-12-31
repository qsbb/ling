"""A reproducible, fictional hypnogram for confirmed sleep, never a sensor reading.

The generator knows neither the planned end nor the future duration. It only
consumes elapsed sleep. Stage timing is illustrative and carries no score.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from datetime import datetime, timedelta
from random import Random
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.delivery_keys import digest
from ling.infra.models import BodyEpisode, ScheduleSegmentRow

VERSION = "sleep-1"
KINDS = {"main": "主睡", "nap": "小睡", "doze": "打盹", "catch_up": "补觉"}
WAKE_REASONS = {"owner", "immediate", "gentle", "call"}
_BLOCK = tuple[str, float]
_CYCLE = ("N1", "N2", "N3", "N2", "REM")


def _cycles(seed: str, short: bool) -> Iterator[list[_BLOCK]]:
    rng = Random(seed)
    i = 0
    while True:
        # Vary both occupancy and order. A short nap is simply clipped, with
        # no minimum percentage or obligation to finish a cycle.
        length = rng.randint(76, 102) if i == 0 else rng.randint(86, 116)
        if short and not i:
            length = rng.randint(53, 103)
        light = rng.randint(2, 7) if not i else rng.randint(0, 3)
        depth = (30, 24, 16, 10, 6)[min(i, 4)]
        chance = (0.96, 0.9, 0.65, 0.34, 0.15)[min(i, 4)]
        deep = rng.randint(depth - 5, depth + 6) if rng.random() < chance else 0
        if short and not i:
            deep //= 2
        rem = rng.randint(6, 14) if not i else rng.randint(12, 24) + 5 * min(i - 1, 3)
        middle = length - light - deep - rem
        first = min(middle - 4, rng.randint(11, 26))
        yield [
            (stage, minutes * 60)
            for stage, minutes in zip(
                _CYCLE, (light, first, deep, middle - first, rem), strict=True
            )
            if minutes
        ]
        i += 1


class Phases:
    def __init__(self, actor: str, root: str, kind: str):
        self.seed = digest([VERSION, actor, root])
        self.short = kind in ("nap", "doze")
        self.stream = _cycles(self.seed, self.short)
        self.pending: deque[_BLOCK] = deque()

    def resume(self, gap: timedelta, event_id: str) -> None:
        """Blend the unfinished cycle with a fresh start, using the actual awake gap."""
        if gap <= timedelta(0):
            return
        seed = digest([self.seed, event_id])
        carry = 2 ** (-gap.total_seconds() / 3600)
        if not self.pending:
            self.pending.extend(next(self.stream))

        def shape(blocks: list[_BLOCK]) -> list[float]:
            result = [0.0] * 5
            for phase, seconds in blocks:
                index = 3 if phase == "N2" and result[2] else _CYCLE.index(phase)
                result[index] += seconds
            return result

        old = shape(list(self.pending))
        old[0] = max(120, old[0])
        old[1] = max(240, old[1])
        fresh = _cycles(seed, self.short)
        new = shape(next(fresh))
        self.pending.clear()
        for code, a, b in zip(_CYCLE, old, new, strict=True):
            minutes = round((a * carry + b * (1 - carry)) / 60)
            if minutes:
                self.pending.append((code, minutes * 60))
        if Random(seed).random() >= carry:
            self.stream = fresh

    def take(self, start: datetime, end: datetime) -> Iterator[tuple[str, datetime, datetime]]:
        while start < end:
            if not self.pending:
                self.pending.extend(next(self.stream))
            code, seconds = self.pending.popleft()
            boundary = start + timedelta(seconds=seconds)
            stop = min(end, boundary)
            yield code, start, stop
            if stop < boundary:
                self.pending.appendleft((code, (boundary - stop).total_seconds()))
            start = stop


def _kind(event: BodyEpisode) -> str:
    value = event.result.get("sleep_kind")
    return value if value in KINDS else ("nap" if event.activity_id else "main")


def _text(kind: str, periods: list[BodyEpisode], now: datetime, zone: ZoneInfo) -> str:
    start = periods[0].occurred_at.astimezone(zone)
    last = periods[-1]
    gaps = [
        (a, b)
        for a, b in zip(periods, periods[1:], strict=False)
        if a.until and a.until < b.occurred_at
    ]
    if last.until is None or last.until > now:
        if gaps:
            return "中途醒过，后来又睡着了，现在还在睡。"
        return {"doze": "刚打起盹来。", "nap": "正在小睡。", "catch_up": "正在补觉。"}.get(
            kind, "已经睡着了。"
        )
    end = last.until.astimezone(zone)
    yesterday = now.astimezone(zone).date() - timedelta(days=1)
    if kind == "main":
        if start.hour >= 18 and start.date() == now.astimezone(zone).date():
            label = "今晚"
        elif start.date() == yesterday and start.hour >= 18:
            label = "昨晚"
        elif start.hour < 6:
            label = "凌晨"
        elif start.hour < 18:
            label = "白天"
        else:
            label = "那天晚上"
        if not gaps:
            if last.result.get("interrupted"):
                return label + "睡到一半被叫醒了。"
            if start.hour >= 18 and start.date() == end.date():
                return label + "睡了一觉，还没过午夜就醒了。"
            if start.hour >= 18 and start.date() != end.date() and 5 <= end.hour < 12:
                return label + "睡着后，一觉睡到了早上。"
            if start.hour < 6 and 5 <= end.hour < 12:
                return "凌晨睡着，早上醒了。"
            if start.hour < 12 and 12 <= end.hour < 18:
                return "上午睡着，一直睡到了下午。"
            return label + "睡了一觉，后来醒了。"
        label += "睡到中途"
    else:
        label = {"nap": "小睡", "doze": "打盹", "catch_up": "补觉"}[kind]
        if not gaps:
            if last.result.get("interrupted"):
                return label + "时被叫醒了。"
            return {
                "nap": "小睡了一会儿，已经醒了。",
                "doze": "打了个盹，已经醒了。",
                "catch_up": "补了一觉，已经醒了。",
            }[kind]
        label += "时"
    if len(gaps) > 1:
        text = "醒过几回，睡得断断续续。"
    else:
        first, following = gaps[0]
        assert first.until is not None
        gap = following.occurred_at - first.until
        # Compare the interruption with the surrounding sleep, not a person's condition.
        pause = (
            "很快又睡着了"
            if gap < min(first.until - first.occurred_at, last.until - last.occurred_at) / 10
            else "过了一阵才又睡着"
        )
        text = "醒过一回，" + pause + "。"
    if last.result.get("interrupted"):
        text += "后来又被叫醒了。"
    elif kind == "main" and 5 <= end.hour < 12 and start.date() != end.date():
        text += "最后睡到了早上。"
    return label + text


def _report(periods: list[BodyEpisode], now: datetime, zone: ZoneInfo, *, detail: bool) -> dict:
    first, last = periods[0], periods[-1]
    kind = _kind(first)
    assert last.until is not None
    through = min(now, last.until)
    finished = last.until <= now
    feeling = last.result.get("wake_feeling") if finished else None
    if feeling and (
        last.result.get("feeling_sources") != [e.id for e in periods]
        or datetime.fromisoformat(last.result["felt_at"]) > now
    ):
        feeling = None
    spans: list[timedelta] = []
    previous = first.occurred_at
    for event in periods:
        assert event.until
        if not spans or event.occurred_at > previous:
            spans.append(timedelta())
        previous = min(now, event.until)
        spans[-1] += previous - event.occurred_at
    slept = sum(spans, timedelta())
    report = dict(
        id=first.id,
        kind=kind,
        day=through.astimezone(zone).date().isoformat(),
        started_at=first.occurred_at,
        ended_at=last.until if finished else None,
        through=through,
        interrupted=finished and bool(last.result.get("interrupted")),
        wake_reason=last.result.get("wake_reason") if finished else None,
        summary=_text(kind, periods, now, zone),
        feeling=feeling,
        awakenings=len(spans) - 1,
        sleep_seconds=int(slept.total_seconds()),
        awake_seconds=int((through - first.occurred_at - slept).total_seconds()),
        longest_seconds=int(max(spans).total_seconds()),
    )
    # Keep the actual wake date in the diary. Last night's main sleep may
    # already have ended before midnight and still belong in today's recap.
    local_start = first.occurred_at.astimezone(zone)
    today = now.astimezone(zone).date()
    if (
        kind == "main"
        and local_start.hour >= 18
        and local_start.date() == today - timedelta(days=1)
    ):
        report["recap_day"] = today.isoformat()
    if not detail:
        report["sources"] = [e.id for e in periods]
        return report
    rows: list[dict] = []

    def add(code: str, start: datetime, end: datetime) -> None:
        if end <= start:
            return
        if rows and rows[-1]["stage"] == code and rows[-1]["ended_at"] == start:
            rows[-1]["ended_at"] = end
        else:
            rows.append(dict(stage=code, started_at=start, ended_at=end))

    phases = Phases(first.actor_id, first.id, kind)
    previous = first.occurred_at
    for index, item in enumerate(periods):
        assert item.until is not None
        start, end = item.occurred_at, min(now, item.until)
        if previous < start:
            add("W", previous, start)
            if reason := periods[index - 1].result.get("wake_reason"):
                rows[-1]["wake_reason"] = reason
        if item.result.get("stage_version") == VERSION:
            if index and periods[index - 1].result.get("stage_version") != VERSION:
                phases = Phases(first.actor_id, item.id, kind)
            else:
                phases.resume(start - previous, item.id)
            for code, a, b in phases.take(start, end):
                add(code, a, b)
        else:
            # Legacy and non-human episodes carry time only.
            add("S", start, end)
        previous = end

    report["stages"] = rows
    return report


async def sessions(
    db: AsyncSession,
    actor: str,
    persona: str,
    now: datetime,
    zone: ZoneInfo,
    *,
    detail: bool = True,
) -> list[dict]:
    """Only explicit resumptions in the same sleep opportunity can form a wake gap."""
    event = BodyEpisode
    since = now - timedelta(days=8)
    rows = await db.scalars(
        select(event)
        .join(ScheduleSegmentRow, ScheduleSegmentRow.id == event.segment_id)
        .where(
            event.actor_id == actor,
            event.persona_id == persona,
            event.invalidated_at.is_(None),
            event.occurred_at <= now,
            event.until > since,
            event.until > event.occurred_at,
            event.proposal["kind"].astext == "sleep",
            event.result["outcome"].astext == "done",
            ScheduleSegmentRow.actor_id == actor,
            ScheduleSegmentRow.status == "current",
        )
        .order_by(event.occurred_at, event.id)
    )
    groups: list[list[BodyEpisode]] = []
    for item in rows:
        previous = groups[-1][-1] if groups else None
        if (
            previous
            and item.result.get("sleep_after") == previous.id
            and previous.until
            and item.occurred_at >= previous.until
        ):
            groups[-1].append(item)
        else:
            groups.append([item])
    first_day = (now.astimezone(zone).date() - timedelta(days=6)).isoformat()
    return [
        r
        for group in reversed(groups)
        if (r := _report(group, now, zone, detail=detail))["day"] >= first_day
    ]


def recent(reports: list[dict], now: datetime, zone: ZoneInfo, *, private: bool = False) -> str:
    """A life cue, not the monitoring chart. Avoid carrying an old feeling into a new day."""
    today = now.astimezone(zone).date().isoformat()
    same_day = [r for r in reports if today in (r["day"], r.get("recap_day"))]
    main = next((r for r in same_day if r["kind"] == "main"), None)
    # Keep the main sleep in the account even when there are several naps.
    latest = [r for r in same_day if r["kind"] != "main"][:1]
    if main:
        latest.append(main)
    notes = []
    for report in sorted(latest, key=lambda r: r["started_at"]):
        text = report["summary"]
        if private and report.get("feeling"):
            text += "那时的感受是「" + report["feeling"] + "」"
        notes.append(text)
    return " ".join(notes)


def history(reports: list[dict]) -> list[dict]:
    """The actor can consider several shorter nights alongside naps. Missing days stay unknown."""
    days: dict[str, dict] = {}
    for item in reversed(reports):
        if not item["ended_at"]:
            continue
        day = days.setdefault(item["day"], {})
        name = KINDS[item["kind"]]
        day[name] = day.get(name, 0) + item["sleep_seconds"]
        if item["awakenings"]:
            day["中途清醒"] = day.get("中途清醒", 0) + item["awake_seconds"]
    return [
        {"醒来日期": date, **{name: _duration(value) for name, value in parts.items()}}
        for date, parts in days.items()
    ]


def _duration(seconds: int) -> str:
    hours, minutes = divmod(seconds // 60, 60)
    return (
        (f"{hours}小时" if hours else "") + (f"{minutes}分钟" if minutes else "")
    ) or "不到一分钟"


async def offer_reflection(db: AsyncSession, event: BodyEpisode) -> None:
    """An early wake and a scheduled end may race. The consumer checks the exact end."""
    from sqlalchemy.dialects.postgresql import insert

    from ling.infra.models import OutboxEvent

    if not event.until or event.until <= event.occurred_at or event.proposal.get("kind") != "sleep":
        return
    payload = {"episode": event.id, "end": event.until.isoformat()}
    await db.execute(
        insert(OutboxEvent)
        .values(
            id="wake_" + digest(payload)[:48],
            topic="life.wake_reflection",
            payload=payload,
            available_at=event.until,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.id])
    )
