"""Simulated body. World observations stay private and cannot grant real capabilities."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.activity.service import ActivityService
from ling.domains.presence import sleep
from ling.domains.presence.availability import Rest as Rest
from ling.domains.presence.availability import rest as rest
from ling.domains.presence.clock import adjust, interval, project
from ling.domains.presence.outcomes import BodyProfile, Proposal, Result
from ling.domains.presence.service import MEAL_SATIETY_GAIN, PresenceService
from ling.infra.models import (
    ActivityRow,
    BodyEpisode,
    DayPlanRow,
    PresenceState,
    ScheduleSegmentRow,
)
from ling.ports.config import LifePolicy


async def sleep_span(db: AsyncSession, actor: str, segment) -> tuple[str, datetime]:
    """Join only touching sleep anchors clipped at a plan's local midnight."""
    key = getattr(segment, "segment_id", None) or segment.id
    plan = await db.get(DayPlanRow, segment.plan_id)
    if not plan or plan.actor_id != actor or segment.anchor_kind != "sleep":
        return key, segment.end_at
    query = select(ScheduleSegmentRow).where(
        ScheduleSegmentRow.actor_id == actor, ScheduleSegmentRow.plan_id != plan.id,
        ScheduleSegmentRow.status == "current", ScheduleSegmentRow.anchor_kind == "sleep",
    )
    if segment.start_at == plan.window_start_at:
        earlier = await db.scalar(query.where(ScheduleSegmentRow.end_at == segment.start_at)
                                  .order_by(ScheduleSegmentRow.start_at.desc(), ScheduleSegmentRow.id).limit(1))
        if earlier:
            key = earlier.id
    if segment.end_at == plan.window_end_at:
        later = await db.scalar(query.where(ScheduleSegmentRow.start_at == segment.end_at)
                                .order_by(ScheduleSegmentRow.end_at, ScheduleSegmentRow.id).limit(1))
        if later:
            return key, later.end_at
    return key, segment.end_at


def _advance(row: PresenceState, **values) -> None:
    row.body = {**row.body, **values, "generation": row.body.get("generation", 0) + 1}
    row.revision += 1


def experienced(event: BodyEpisode) -> bool:
    return event.invalidated_at is None and event.result.get("outcome") in {"done", "partial"}


def _visible(event: BodyEpisode, now: datetime) -> bool:
    r = event.result
    return bool(r.get("noticed_at") and datetime.fromisoformat(r["noticed_at"]) <= now)


def _record(event: BodyEpisode, now: datetime) -> dict:
    r = event.result
    p = event.proposal
    result = {
        "id": event.id,
        "at": event.occurred_at.isoformat(),
        "kind": p["kind"],
        "movement": p["movement"],
        "meal": p["meal"] if p["kind"] == "eat" else None,
        "region": p["region"],
        "method": p["method"],
        "outcome": r["outcome"],
        "portion": r.get("portion", 0),
        "remaining": r.get("remaining"),
        "interrupted": bool(r.get("interrupted")),
        "until": event.until.isoformat() if event.until else None,
    }
    if _visible(event, now):
        result.update(
            sensation=r["sensation"],
            interpretation=r.get("interpretation", ""),
            valid_until=r["valid_until"],
            current=now < datetime.fromisoformat(r["valid_until"]),
        )
    return result


def _profile(data: dict, persona: str) -> BodyProfile:
    profile = BodyProfile.model_validate(data.get("profile", {}))
    if data.get("profile_owner") != persona:
        # The same actor can change persona. Never give a new persona the former author's notes.
        profile = profile.model_copy(update={"traits": ""})
    return profile


class Body:
    def __init__(self, db: AsyncSession, actor: str, persona: str, policy: LifePolicy):
        self.db, self.actor, self.persona, self.policy = db, actor, persona, policy
        self.presence = PresenceService(db, actor_id=actor, policy=policy)

    def _events(self, now: datetime):
        return (
            select(BodyEpisode)
            .join(ScheduleSegmentRow, BodyEpisode.segment_id == ScheduleSegmentRow.id)
            .where(
                BodyEpisode.actor_id == self.actor,
                BodyEpisode.persona_id == self.persona,
                BodyEpisode.invalidated_at.is_(None),
                BodyEpisode.occurred_at <= now,
                ScheduleSegmentRow.actor_id == self.actor,
                ScheduleSegmentRow.status.not_in(("cancelled", "superseded")),
            )
            .order_by(BodyEpisode.occurred_at.desc(), BodyEpisode.id.desc())
        )

    async def view(
        self, now: datetime, *, movement: str = "", owner: bool = False, zone: ZoneInfo | None = None,
    ) -> dict:
        row = await self.db.get(PresenceState, self.actor, populate_existing=True)
        current = project(row, now, self.policy) if row else None
        data = current.body if current else {}
        profile = _profile(data, self.persona)
        mode = interval(data, now)
        state = dict(
            mode=mode,
            since=data.get("since") if mode != "awake" else None,
            until=data.get("until") if mode != "awake" else None,
            generation=data.get("generation", 0),
            profile=profile.model_dump(),
            satiety=(current.satiety if current else 70) if profile.food else None,
            water=round(data.get("water", 70)) if profile.water else None,
        )
        zone = zone or ZoneInfo("UTC")
        reports = await sleep.sessions(self.db, self.actor, self.persona, now, zone, detail=owner)
        if owner:
            state.update(timezone=zone.key, sleep_sessions=reports)
        elif reports:
            if note := sleep.recent(reports, now, zone, private=True):
                state.update(sleep_summary=note)
            if history := sleep.history(reports):
                state.update(sleep_history=history)
        events = []
        for event in await self.db.scalars(self._events(now).limit(64)):
            p = event.proposal
            item = _record(event, now)
            if owner:
                item.update(activity=event.activity_id, segment=event.segment_id)
            else:
                if not experienced(event):
                    continue
                related = movement and any(
                    token and token in movement
                    for token in (p["movement"], p["region"], p["method"])
                )
                if item.get("remaining") and now - event.occurred_at > timedelta(days=1):
                    item["remaining"] = None
                if not related and not item.get("remaining"):
                    continue
                if (
                    p["kind"] == "voice"
                    and not profile.voice
                    or p["kind"] == "eat"
                    and not profile.food
                    or p["kind"] == "drink"
                    and not profile.water
                ):
                    continue
            events.append(item)
            if len(events) >= (40 if owner else 6):
                break
        return {**state, "events": events}

    async def sleep_stage(self, now: datetime) -> str | None:
        reports = await sleep.sessions(self.db, self.actor, self.persona, now, ZoneInfo("UTC"))
        if not reports or reports[0]["ended_at"] or not reports[0]["stages"]:
            return None
        stage = reports[0]["stages"][-1]["stage"]
        return stage if stage in {"N1", "N2", "N3", "REM"} else None

    async def interrupt(
        self, now: datetime, generation: int, *, wake_reason: str = "owner"
    ) -> bool:
        if wake_reason not in sleep.WAKE_REASONS:
            raise ValueError("未知唤醒来源")
        row = await self.presence.settle(now=now)
        if generation != row.body.get("generation", 0) or interval(row.body, now) == "awake":
            return False
        if key := row.body.get("episode"):
            event = await self.db.get(BodyEpisode, key, with_for_update=True, populate_existing=True)
            # Occupancy follows the actor across a persona switch. Only the
            # episode bound to this exact interval can be ended here.
            if (not event or event.actor_id != self.actor
                    or event.proposal.get("kind") != row.body["mode"]
                    or event.occurred_at != datetime.fromisoformat(row.body["since"])
                    or event.until != datetime.fromisoformat(row.body["until"])
                    or event.invalidated_at or not event.until or not event.occurred_at <= now < event.until):
                return False
            event.until = now
            event.result = {**event.result, "interrupted": True, "wake_reason": wake_reason}
            if event.persona_id == self.persona:
                await sleep.offer_reflection(self.db, event)
        _advance(row, until=now.isoformat())
        await self.db.flush()
        return True

    async def configure(self, now: datetime, generation: int, profile: BodyProfile) -> bool:
        row = await self.presence.settle(now=now)
        if generation != row.body.get("generation", 0):
            return False
        _advance(row, profile=profile.model_dump(), profile_owner=self.persona)
        await self.db.flush()
        return True

    async def correct(
        self, now: datetime, generation: int, event_id: str, *, interpretation_only: bool
    ) -> bool:
        row = await self.presence.settle(now=now)
        if generation != row.body.get("generation", 0):
            return False
        event = await self.db.scalar(
            self._events(now).where(BodyEpisode.id == event_id).with_for_update(of=BodyEpisode)
        )
        if not event:
            return False
        if interpretation_only:
            event.result = {**event.result, "interpretation": ""}
        else:
            if event.until and event.until > now and not await self.interrupt(now, generation):
                return False
            event.invalidated_at = now
            # Invalidate only derived condition notices, not independent self reports.
            for related in await self.db.scalars(
                self._events(now).where(BodyEpisode.result["noticed_by"].astext == event.id)
            ):
                related.result = {**related.result, "noticed_at": None, "noticed_by": None}
            # Only a successful intake changed the original portion. A blocked
            # or unknown attempt may name any ID and must not touch its balance.
            if event.result.get("gain") and event.proposal.get("resume"):
                original = await self.db.get(BodyEpisode, event.proposal["resume"])
                if original and original.actor_id == self.actor and original.invalidated_at is None:
                    original.result = {
                        **original.result,
                        "remaining": original.result["remaining"] + event.result["portion"],
                    }
            if event.result.get("gain"):
                await self._replay_portions(row, event, now)
            if event.activity_id:
                await self.db.flush()
                await ActivityService(self.db, actor_id=self.actor).refresh_simulation(
                    event.activity_id
                )
        _advance(row)
        await self.db.flush()
        return True

    async def _replay_portions(
        self, row: PresenceState, original: BodyEpisode, now: datetime
    ) -> None:
        """Undo an intake through later saturation and depletion; never subtract it twice."""
        kind = original.proposal["kind"]
        amount = original.result["before"]
        last = original.result["after"]
        for later in await self.db.scalars(
            select(BodyEpisode)
            .where(
                BodyEpisode.actor_id == self.actor,
                BodyEpisode.occurred_at > original.occurred_at,
                BodyEpisode.invalidated_at.is_(None),
                BodyEpisode.proposal["kind"].astext == kind,
            )
            .order_by(BodyEpisode.occurred_at, BodyEpisode.id)
        ):
            if later.result.get("gain"):
                before = later.result["before"]
                amount = max(0, amount + before - last)
                last = later.result["after"]
                rebased = min(100, amount + later.result["gain"])
                later.result = {**later.result, "before": amount, "after": rebased}
                amount = rebased
        current = row.body.get("water", 70) if kind == "drink" else row.body["balance"]["satiety"]
        corrected = max(0, min(100, amount + current - last))
        if kind == "drink":
            row.body = {**row.body, "water": corrected}
        else:
            adjust(row, "satiety", corrected - current)

    async def _notice(self, proposal: Proposal, now: datetime, attempt: str) -> None:
        for event in await self.db.scalars(self._events(now).limit(64)):
            r = event.result
            if (
                not experienced(event)
                or not r.get("sensation")
                or r.get("noticed_at")
                or not datetime.fromisoformat(r["onset"])
                <= now
                < datetime.fromisoformat(r["valid_until"])
                or event.proposal["region"] != proposal.region
                or (r.get("condition") and r["condition"] != proposal.movement)
            ):
                continue
            event.result = {**r, "noticed_at": now.isoformat(), "noticed_by": attempt}

    async def record(
        self,
        *,
        key: str,
        now: datetime,
        generation: int,
        segment_id: str,
        activity_id: str | None,
        proposal: Proposal,
        result: Result,
        sleep_until: datetime | None = None,
    ) -> BodyEpisode | None:
        """Apply a witnessed world result at most once, under the actor's settlement lock."""
        row = await self.presence.settle(now=now)
        prior = await self.db.get(BodyEpisode, key, populate_existing=True)
        if prior:
            return (
                prior
                if (prior.actor_id, prior.persona_id, prior.segment_id, prior.activity_id)
                == (self.actor, self.persona, segment_id, activity_id)
                else None
            )
        if (
            generation != row.body.get("generation", 0)
            or interval(row.body, now) != "awake"
            or row.settled_at > now + timedelta(seconds=1)
        ):
            return None
        segment = await self.db.get(ScheduleSegmentRow, segment_id, populate_existing=True)
        if (
            not segment
            or segment.actor_id != self.actor
            or segment.status != "current"
            or not segment.start_at <= now < segment.end_at
        ):
            return None
        activity = None
        if activity_id:
            activity = await self.db.get(
                ActivityRow, activity_id, populate_existing=True, with_for_update=True
            )
            if (
                not activity
                or activity.actor_id != self.actor
                or activity.state != "running"
                or activity.origin != "simulated"
                or activity.schedule_segment_id != segment_id
                or not activity.started_at
                or activity.started_at > now
            ):
                return None
        elif segment.anchor_kind != "sleep" or proposal.kind not in {"sleep", "rest"}:
            return None
        kind = proposal.kind
        profile = _profile(row.body, self.persona)
        outcome = result.outcome
        if (
            result.subject != "self"
            or result.recipient != "self"
            or kind == "voice"
            and not profile.voice
            or kind == "drink"
            and not profile.water
            or kind == "eat"
            and not profile.food
        ):
            outcome = "blocked"
        until = None
        facts: dict = {"outcome": outcome}
        if kind in {"rest", "sleep"} and outcome == "partial":
            facts["outcome"] = outcome = "unknown"
        if outcome in {"done", "partial"}:
            if kind in {"eat", "drink"}:
                if not await self._consume(row, key, proposal, result, now, facts):
                    return None
            elif result.portion:
                return None
            if kind in {"sleep", "rest"}:
                limit = segment.end_at
                if not activity_id:
                    limit = sleep_until or (await sleep_span(self.db, self.actor, segment))[1]
                if limit <= now:
                    return None
                until = min(limit, now + timedelta(minutes=proposal.minutes))
                if kind == "sleep":
                    purpose = proposal.sleep_kind or ("nap" if activity_id else "main")
                    facts.update(sleep_kind=purpose, stage_version=sleep.VERSION if profile.sleep_stages else None)
                    if not activity_id:
                        root, _ = await sleep_span(self.db, self.actor, segment)
                        facts["sleep_anchor"] = root
                        if previous_id := row.body.get("episode"):
                            previous = await self.db.get(BodyEpisode, previous_id)
                            if (previous and previous.actor_id == self.actor
                                    and previous.persona_id == self.persona and experienced(previous)
                                    and previous.until and previous.occurred_at < previous.until <= now
                                    and previous.result.get("sleep_anchor") == root
                                    and not previous.result.get("got_up")):
                                facts["sleep_after"] = previous.id
                _advance(
                    row, mode=kind, since=now.isoformat(), until=until.isoformat(), episode=key
                )
            if kind in {"practice", "voice", "notice"}:
                await self._notice(proposal, now, key)
            if result.sensation:
                onset = now + timedelta(minutes=result.delay_minutes)
                noticed = not result.delay_minutes and not result.condition
                facts.update(
                    sensation=result.sensation,
                    condition=result.condition,
                    onset=onset.isoformat(),
                    valid_until=(onset + timedelta(minutes=result.lasts_minutes)).isoformat(),
                    noticed_at=now.isoformat() if noticed else None,
                    interpretation=result.interpretation if noticed else "",
                )
        event = BodyEpisode(
            id=key,
            actor_id=self.actor,
            persona_id=self.persona,
            activity_id=activity_id,
            segment_id=segment_id,
            occurred_at=now,
            until=until,
            proposal=proposal.model_dump(),
            result=facts,
        )
        self.db.add(event)
        await self.db.flush()
        if kind == "sleep" and until:
            await sleep.offer_reflection(self.db, event)
        if activity:
            await ActivityService(self.db, actor_id=self.actor).refresh_simulation(activity.id)
            await self.db.flush()
        return event

    async def serving(self, proposal: Proposal, now: datetime) -> tuple[int, BodyEpisode | None]:
        """The scale for this attempt, checked again when the observation returns."""
        if not proposal.resume:
            return 100, None
        original = await self.db.scalar(self._events(now).where(BodyEpisode.id == proposal.resume))
        if (
            not original
            or original.proposal["kind"] != proposal.kind
            or original.proposal["meal"] != proposal.meal
            or not original.result.get("remaining")
            or original.proposal["resume"]
            or now - original.occurred_at > timedelta(days=1)
        ):
            return 0, None
        return original.result["remaining"], original

    async def _consume(self, row, key, proposal, result, now, facts) -> bool:
        remaining, original = await self.serving(proposal, now)
        portion = result.portion
        if not 0 < portion <= remaining or (result.outcome == "done") != (portion == remaining):
            return False
        if original is not None:
            original.result = {**original.result, "remaining": remaining - portion}
        food = proposal.kind == "eat"
        before = (
            row.body.get("balance", {}).get("satiety", row.satiety)
            if food
            else row.body.get("water", 70)
        )
        gain = (MEAL_SATIETY_GAIN[proposal.meal] if food else 25) * portion / 100
        if food:
            adjust(row, "satiety", gain)
        else:
            row.body = {**row.body, "water": min(100, before + gain)}
        row.revision += 1
        facts.update(
            portion=portion,
            remaining=0 if proposal.resume else remaining - portion,
            root=proposal.resume or key,
            before=before,
            after=min(100, before + gain),
            gain=gain,
        )
        return True
