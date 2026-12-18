"""Owner-only authored observations and the optional schedule contact switch."""

from __future__ import annotations

import math
from typing import Literal

from fastapi import APIRouter, Query
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    model_validator,
)
from sqlalchemy import func, select

from ling.api.deps import CurrentAuth, DbSession, SettingsDep
from ling.api.errors import LingError
from ling.api.routes.life_timeline import viewer_is_owner
from ling.contracts.v1 import ErrorCode
from ling.domains.agenda.observation_sources import lock_agenda_observation
from ling.infra.agenda_source_refs import ACTOR_FACT_LIMIT
from ling.infra.models import (
    AgendaObservationControlRow,
    AgendaObservationItemRow,
    OutboxEvent,
    utcnow,
)
from ling.infra.security import new_id
from ling.settings.user_preferences import owner_subject_id

router = APIRouter(prefix="/life/observations", tags=["life"])


class AuthorObservationBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    key: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_.:-]{1,128}$")
    expected_revision: int | None = Field(default=None, ge=1)
    label: str = Field(default="", max_length=80)
    text: str = Field(default="", max_length=300)
    value: StrictBool | StrictInt | StrictFloat | StrictStr | None = None
    unit: str = Field(default="", max_length=24)
    explanation: str = Field(default="", max_length=160)
    status: Literal["known", "unknown", "missing"] = "known"
    enabled: StrictBool = True
    valid_from: AwareDatetime | None = None
    valid_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def semantic_value(self) -> AuthorObservationBody:
        if not (self.label or self.text):
            raise ValueError("请写一句话，或提供值的名称和含义")
        if self.value is not None and (not self.label or self.status != "known"):
            raise ValueError("只给有名称的已知状态填写值")
        if isinstance(self.value, str) and len(self.value) > 300:
            raise ValueError("状态文字过长")
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise ValueError("状态值必须是有限数")
        if self.status == "known" and not self.text and self.value is None:
            raise ValueError("还不知道时请选择未知，不能填成零或否")
        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError("有效期结束必须晚于开始")
        return self


class ContactPauseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: StrictBool
    expected_revision: int | None = Field(default=None, ge=0)


async def _authorize(auth: CurrentAuth, session: DbSession) -> None:
    if not viewer_is_owner(
        role=auth.user.role, subject_id=auth.user.subject_id,
        owner_subject=await owner_subject_id(session),
    ):
        raise LingError(ErrorCode.forbidden, "状态只对角色所有者开放", status_code=403)


async def _lock(session: DbSession, actor_id: str) -> None:
    # Serializes both creation-vs-creation and the bounded collection count.
    await lock_agenda_observation(session, actor_id)


def _conflict() -> LingError:
    return LingError(ErrorCode.conflict, "状态已有新版本，请刷新后再改", status_code=409)


def _item(row: AgendaObservationItemRow) -> dict[str, object]:
    return {
        "key": row.key, "revision": row.revision, "enabled": row.enabled,
        **row.content, "valid_from": row.valid_from, "valid_until": row.valid_until,
        "updated_at": row.updated_at,
    }


def _wake(session: DbSession, actor_id: str) -> None:
    # The queued version scan sees precisely a committed change; never put private material in the event.
    session.add(OutboxEvent(
        id=new_id("outbox"), topic="schedule.observation-replan", payload={"actor_id": actor_id},
    ))


@router.get("")
async def list_observations(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    await _authorize(auth, session)
    rows = (await session.scalars(select(AgendaObservationItemRow).where(
        AgendaObservationItemRow.actor_id == settings.actor_id,
    ).order_by(AgendaObservationItemRow.updated_at.desc()).limit(ACTOR_FACT_LIMIT))).all()
    control = await session.get(AgendaObservationControlRow, settings.actor_id)
    return {
        "items": [_item(row) for row in rows],
        "contact_paused": bool(control and control.contact_paused),
        "autonomous_paused": bool(control and control.autonomous_paused),
        "autonomous_life_enabled": settings.autonomous_life_enabled,
        "revision": int(control.revision if control else 0),
    }


@router.put("")
async def write_observation(
    body: AuthorObservationBody, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    await _authorize(auth, session)
    actor = settings.actor_id
    await _lock(session, actor)
    key = body.key or new_id("fact")
    row = await session.get(AgendaObservationItemRow, (actor, key), populate_existing=True)
    if (row is None and body.expected_revision is not None) or (
        row is not None and row.revision != body.expected_revision
    ):
        raise _conflict()
    fields = {
        "content": body.model_dump(include={"label", "text", "value", "unit", "explanation", "status"}),
        "enabled": body.enabled, "valid_from": body.valid_from, "valid_until": body.valid_until,
    }
    if row is None:
        count = await session.scalar(select(func.count()).select_from(AgendaObservationItemRow).where(
            AgendaObservationItemRow.actor_id == actor,
        ))
        if int(count or 0) >= ACTOR_FACT_LIMIT:
            raise LingError(ErrorCode.invalid_request, "供感知条目已到上限，请先清理不用的条目", status_code=422)
        row = AgendaObservationItemRow(actor_id=actor, key=key, revision=1, **fields)
        session.add(row)
    elif any(getattr(row, key) != value for key, value in fields.items()):
        for key, value in fields.items():
            setattr(row, key, value)
        row.revision += 1
        row.updated_at = utcnow()
    else:
        return _item(row)
    if settings.agenda_observation_enabled:
        _wake(session, actor)
    await session.flush()
    return _item(row)


@router.delete("/{key}")
async def forget_observation(
    key: str, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
    expected_revision: int = Query(ge=1),
) -> dict:
    await _authorize(auth, session)
    await _lock(session, settings.actor_id)
    row = await session.get(AgendaObservationItemRow, (settings.actor_id, key), populate_existing=True)
    if row is None or row.revision != expected_revision:
        raise _conflict()
    await session.delete(row)
    if settings.agenda_observation_enabled:
        _wake(session, settings.actor_id)
    await session.flush()
    return {"forgotten": True}


@router.put("/contact-pause")
async def set_contact_pause(
    body: ContactPauseBody, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    await _authorize(auth, session)
    actor = settings.actor_id
    await _lock(session, actor)
    control = await session.get(AgendaObservationControlRow, actor, populate_existing=True)
    rev = int(control.revision if control else 0)
    if body.expected_revision is not None and body.expected_revision != rev:
        raise _conflict()
    if control is None:
        control = AgendaObservationControlRow(actor_id=actor, contact_paused=False, revision=0)
        session.add(control)
    if control.contact_paused != body.paused:
        control.contact_paused = body.paused
        control.revision += 1
    await session.flush()
    return {"contact_paused": bool(control.contact_paused), "revision": control.revision}


@router.put("/autonomous-pause")
async def set_autonomous_life_pause(
    body: ContactPauseBody, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    await _authorize(auth, session)
    actor = settings.actor_id
    await _lock(session, actor)
    control = await session.get(AgendaObservationControlRow, actor, with_for_update=True, populate_existing=True)
    revision = int(control.revision if control else 0)
    if body.expected_revision is not None and body.expected_revision != revision:
        raise _conflict()
    if control is None:
        control = AgendaObservationControlRow(
            actor_id=actor, autonomous_paused=False, autonomous_epoch=0, revision=0,
        )
        session.add(control)
    if control.autonomous_paused != body.paused:
        control.autonomous_paused = body.paused
        control.revision += 1
        control.autonomous_epoch += 1
    await session.flush()
    return {"autonomous_paused": bool(control.autonomous_paused), "revision": control.revision}
