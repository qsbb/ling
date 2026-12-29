"""Coordinate a single private choice and a separate, bounded world observation."""

from __future__ import annotations

from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert

from ling.domains.agenda.nights import windows
from ling.domains.agenda.timeline import boundary_view, load_commitment_anchors, load_day_plan
from ling.domains.presence.body import Body, rest, sleep_span
from ling.domains.presence.outcomes import (
    BEDTIME,
    REST_ONSET,
    SIMULATE,
    Proposal,
    Result,
    intake_prompt,
)
from ling.domains.work import service as work
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    DayPlanRow,
    IdempotencyKey,
    OutboxEvent,
    ScheduleSegmentRow,
    utcnow,
)
from ling.infra.security import new_id
from ling.kernel import solitude
from ling.kernel.calendar_lineage import CalendarLineage
from ling.kernel.private_practice import emergency_stopped

TOPIC = "life.bedtime"


async def _sleep_limit(db, actor, segment, now):
    _, end = await sleep_span(db, actor, segment)
    # The morning plan may not have arrived yet. Only extend the evening slice
    # of the current routine, never a shortened anchor, a nap or an open night.
    plan = await db.get(DayPlanRow, segment.plan_id)
    if plan and end == plan.window_end_at and plan.night is None:
        tomorrow = plan.plan_day + timedelta(days=1)
        following = await load_day_plan(db, actor_id=actor, plan_day=tomorrow)
        if not following or not following.revision:
            view = await windows(db, actor, tomorrow, plan.timezone)
            if view.routine.revision == plan.routine_revision:
                end = next((a.end_at for a in view.anchors() if a.start_at == end), end)
    protected = await load_commitment_anchors(db, actor_id=actor, window_start=now, window_end=end)
    return min([end, *(a.start_at for a in protected if a.end_at > now)])


async def offer_bedtime(db, actor, segment, now, *, attempt=0, after=0, busy=0):
    if (await rest(db, actor, now)).occupied:
        return
    identity, end = await sleep_span(db, actor, segment)
    if now >= end and now >= await _sleep_limit(db, actor, segment, segment.start_at):
        return
    # One initial opportunity across both calendar slices, including after a restart.
    origin = [actor, identity, attempt]
    payload = {"segment": segment.segment_id, "attempt": attempt}
    if after:
        origin.append(after)
        payload["after"] = after
    if busy:
        origin.extend(["busy", busy])
        payload["busy"] = busy
    key = "bed_" + work.digest(origin)[:48]
    await db.execute(
        insert(OutboxEvent)
        .values(
            id=key,
            topic=TOPIC,
            payload=payload,
            available_at=now,
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.id])
    )


async def living(db, settings, cfg, now, title=""):
    body = Body(db, settings.actor_id, cfg.persona_id, cfg.life)
    return await body.view(now, movement=title)


async def work_context(db, actor, now):
    # Deliberately withhold the names, locations and reasons of private plans.
    scheduled = (await boundary_view(db, actor_id=actor, now=now)).sleep
    state = await rest(db, actor, now)
    return {
        "作息": "已到计划就寝时段，可以考虑收尾" if scheduled else "当前无就寝安排",
        "实际休息": state.mode,
    }


async def _source(db, actor, now, segment_id, activity_id):
    segment = await db.get(ScheduleSegmentRow, segment_id, populate_existing=True)
    if (
        not segment
        or segment.actor_id != actor
        or segment.status != "current"
        or not segment.start_at <= now < segment.end_at
    ):
        return False
    view = await boundary_view(db, actor_id=actor, now=now)
    if not activity_id:
        return bool(view.sleep and view.sleep.segment_id == segment_id)
    activity = await db.get(ActivityRow, activity_id, populate_existing=True)
    return bool(
        view.occurrence
        and view.occurrence.segment_id == segment_id
        and activity
        and activity.actor_id == actor
        and activity.state in {"proposed", "running"}
        and activity.schedule_segment_id == segment_id
        and activity.origin == "simulated"
        and not await CalendarLineage(db, actor).activity(activity)
    )


async def perform(
    settings, router, *, segment, activity, source, now, choice, cfg, baseline, focus,
    clock=utcnow, observation_fence=None, offered=None,
):
    from ling.kernel.independent_activity import _decision, _initiative_taken
    from ling.kernel.work import boundaries

    actor = settings.actor_id
    try:
        proposal = Proposal.model_validate(choice)
    except ValidationError:
        return
    if not activity and proposal.kind not in {"sleep", "rest"}:
        return
    if not focus or emergency_stopped(settings) or baseline["mode"] != "awake":
        return
    key = work.digest([actor, source])
    async with session_scope() as db:
        if observation_fence is not None and not await observation_fence(db, lock=True):
            return
        await work.serialize(db, "initiative:" + source)
        await work.serialize(db, actor)
        if await _initiative_taken(db, actor, source) or not await _source(
            db, actor, now, segment, activity
        ):
            return
        if (
            await boundaries.attention(db, actor, now) != focus
            or (await solitude.config(db, settings)).revision != cfg.revision
        ):
            return
        # A crashed call leaves an unresolved attempt. Never reroll its outcome.
        db.add(IdempotencyKey(id=new_id("idem"), scope="life.initiative", key=key))
        body = Body(db, actor, cfg.persona_id, cfg.life)
        inputs = await body.view(now, movement=proposal.movement + proposal.region)
        if inputs["generation"] != baseline["generation"]:
            return
        prompt = REST_ONSET if proposal.kind in {"sleep", "rest"} else SIMULATE
        context: dict = {"自己的模拟身体": inputs, "尝试的动作": proposal.model_dump()}
        if proposal.kind in {"eat", "drink"} and (
            not proposal.resume or any(event["id"] == proposal.resume for event in baseline["events"])
        ):
            remaining, _ = await body.serving(proposal, now)
            if remaining:
                context["本次开始时的余量（整份百分比）"] = remaining
                prompt = intake_prompt(remaining)
    async def recheck() -> None:
        from ling.kernel.life_association import Withdrawn

        async with session_scope() as db:
            if not await observation_fence(db):
                raise Withdrawn

    response = await _decision(
        settings, router, prompt, context, profile="life.action",
        **({"recheck_authorization": recheck} if observation_fence else {}),
    )
    try:
        result = Result.model_validate(response)
    except ValidationError:
        result = Result(subject="self", recipient="self", outcome="unknown")
    when = max(now, clock())
    async with session_scope() as db:
        if observation_fence is not None and not await observation_fence(db, lock=True):
            return
        await work.serialize(db, actor)
        effective = await solitude.config(db, settings)
        if (
            effective.revision != cfg.revision
            or effective.persona_id != cfg.persona_id
            or emergency_stopped(settings)
            or await boundaries.attention(db, actor, when) != focus
            or not await _source(db, actor, when, segment, activity)
        ):
            return
        sleep_until = None
        if not activity:
            anchor = await db.get_one(ScheduleSegmentRow, segment)
            sleep_until = await _sleep_limit(db, actor, anchor, when)
        elif offered and not await offered.resolve(db, actor, activity, "attempt", when):
            return
        await Body(db, actor, cfg.persona_id, cfg.life).record(
            sleep_until=sleep_until,
            key=key,
            now=when,
            generation=inputs["generation"],
            segment_id=segment,
            activity_id=activity,
            proposal=proposal,
            result=result,
        )


async def bedtime(settings, router, *, segment, attempt=0, after=0, busy=0, clock=utcnow):
    from ling.kernel.independent_activity import _decision, _initiative_taken
    from ling.kernel.work import boundaries

    actor = settings.actor_id
    now = clock()
    if router is None or emergency_stopped(settings):
        return
    async with session_scope() as db:
        sleep = (await boundary_view(db, actor_id=actor, now=now)).sleep
        if not sleep or (await rest(db, actor, now)).occupied:
            return
        identity, _ = await sleep_span(db, actor, sleep)
        if segment not in (sleep.segment_id, identity):
            return
        segment = sleep.segment_id
        origin = [actor, identity, attempt]
        if after:
            origin.append(after)
        source = "bed:" + work.digest(origin)[:48]
        limit = await _sleep_limit(db, actor, sleep, now)
        if now >= limit or await _initiative_taken(db, actor, source):
            return
        cfg = await solitude.config(db, settings)
        focus = await boundaries.attention(db, actor, now)
        if not focus:
            # A conversation in flight postpones an opportunity. Do not claim it
            # as a choice to stay up. Retries never outlive this sleep anchor.
            if not (await rest(db, actor, now)).occupied:
                await offer_bedtime(
                    db,
                    actor,
                    sleep,
                    now + timedelta(minutes=1),
                    attempt=attempt,
                    after=after,
                    busy=busy + 1,
                )
            return
        baseline = await living(db, settings, cfg, now)
        if after and baseline["generation"] != after:
            return
    choice = await _decision(
        settings,
        router,
        BEDTIME,
        {
            "自己的模拟身体": baseline,
            "刚才的休息已中断": bool(after),
            "时段剩余分钟": int((limit - now).total_seconds() / 60),
        },
        profile="life.action",
    )
    if choice.get("action") == "wait":
        minutes = choice.get("minutes", 15)
        if type(minutes) is int and 1 <= minutes <= 480:
            async with session_scope() as db:
                await work.serialize(db, "initiative:" + source)
                if (
                    await _initiative_taken(db, actor, source)
                    or await boundaries.attention(db, actor, clock()) != focus
                ):
                    return
                db.add(
                    IdempotencyKey(
                        id=new_id("idem"), scope="life.initiative", key=work.digest([actor, source])
                    )
                )
                reconsider = now + timedelta(minutes=minutes)
                if reconsider >= limit:
                    return
                await offer_bedtime(
                    db,
                    actor,
                    sleep,
                    reconsider,
                    attempt=attempt + 1,
                    after=after,
                )
        return
    await perform(
        settings,
        router,
        segment=segment,
        activity=None,
        source=source,
        now=now,
        choice=choice,
        cfg=cfg,
        baseline=baseline,
        focus=focus,
        clock=clock,
    )
