"""Owner-only, non-cacheable simulation history and versioned corrections."""

from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import Field

from ling.api.deps import DbSession, RouterDep, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.contracts.v1 import ErrorCode
from ling.domains.agenda.timeline import boundary_view, resolve_plan_timezone, resolve_zone
from ling.domains.presence.body import Body
from ling.domains.presence.outcomes import BodyProfile, Strict
from ling.domains.work.service import serialize
from ling.infra.models import utcnow
from ling.kernel.solitude import config


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(tags=["simulation"], dependencies=[Depends(private)])


class Change(Strict):
    action: Literal["gentle_wake", "interrupt", "profile", "withdraw", "clear_interpretation"]
    generation: int = Field(ge=0)
    stimulus_id: str | None = Field(default=None, min_length=1, max_length=64)
    event: str = Field(default="", max_length=64)
    profile: BodyProfile | None = None


async def _body(db, settings):
    cfg = await config(db, settings)
    return Body(db, settings.actor_id, cfg.persona_id, cfg.life)


@router.get("/life/body")
async def current(db: DbSession, auth: OwnerAuth, settings: SettingsDep):
    now = utcnow()
    zone = resolve_zone((await resolve_plan_timezone(db))[0])
    view = await (await _body(db, settings)).view(now, owner=True, zone=zone)
    plan = await boundary_view(db, actor_id=settings.actor_id, now=now)
    return {**view, "bedtime": bool(plan.sleep)}


@router.post("/life/body")
async def change(data: Change, db: DbSession, auth: OwnerWrite, settings: SettingsDep, model: RouterDep):
    if data.action == "gentle_wake":
        from ling.kernel.sleep_interrupt import gentle_wake

        result = await gentle_wake(
            settings, model, actor=settings.actor_id, generation=data.generation, reason="gentle",
            stimulus="有人在旁边轻声叫她。", stimulus_id=data.stimulus_id,
        )
        if result == "stale":
            raise LingError(ErrorCode.conflict, "这次睡眠已变化，请刷新后重试", status_code=409)
        return {**await current(db, auth, settings), "wake_result": result}
    await serialize(db, settings.actor_id)
    body = await _body(db, settings)
    now = utcnow()
    if data.action == "profile":
        applied = data.profile and await body.configure(now, data.generation, data.profile)
    elif data.action == "interrupt":
        applied = await body.interrupt(now, data.generation)
        if applied:
            from ling.kernel.simulated_life import offer_bedtime

            plan = await boundary_view(db, actor_id=settings.actor_id, now=now)
            if plan.sleep:
                await offer_bedtime(
                    db, settings.actor_id, plan.sleep, now, after=data.generation + 1
                )
    else:
        applied = data.event and await body.correct(
            now,
            data.generation,
            data.event,
            interpretation_only=data.action == "clear_interpretation",
        )
    if not applied:
        raise LingError(ErrorCode.conflict, "记录已变化或不可更改，请刷新后重试", status_code=409)
    return await current(db, auth, settings)
