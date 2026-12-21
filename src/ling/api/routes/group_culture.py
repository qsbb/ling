"""Owner control plane for OneBot group culture."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import select

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWriteAction
from ling.contracts.v1 import ErrorCode
from ling.domains.memory.group_advice import address, read_advice
from ling.domains.memory.group_jargon import (
    JargonVisibility,
    PokePreference,
    delete_jargon,
    effective_weight,
    list_cultures,
    list_jargon,
    normalize_term,
    save_culture_settings,
    save_manual_jargon,
)
from ling.infra.group_jargon import GroupWindowAdvice
from ling.infra.models import Window, utcnow
from ling.infra.security import new_id
from ling.kernel.visibility import group_id_from_window_ref

router = APIRouter(prefix="/group-culture", tags=["group-culture"])
GroupId = Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")]
Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)]


class JargonInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    term: Term
    meaning: str = Field(min_length=1, max_length=400)
    usage_example: str = Field(default="", max_length=240)
    tone: str = Field(default="", max_length=48)
    weight: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    visibility: JargonVisibility = "group_only"
    enabled: bool = True

    @field_validator("term")
    @classmethod
    def normalized_term(cls, value: str) -> str:
        value = normalize_term(value)
        if len(value) > 96:
            raise ValueError("归一化后的词条过长")
        return value


class JargonOut(JargonInput):
    model_config = ConfigDict(from_attributes=True)

    id: str
    group_id: str
    source: str
    created_at: datetime
    updated_at: datetime
    effective_weight: float


class CultureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jargon_learning_enabled: bool = False
    allow_cross_group_export: bool = True
    activity_level: float = Field(default=0.5, ge=0, le=1)
    repeat_willingness: float = Field(default=0.2, ge=0, le=1)
    poke_preference: PokePreference = "auto"


class GroupAccount(BaseModel):
    session_id: str
    instance_id: str


class Advice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    instance_id: str = Field(min_length=1, max_length=16)
    revision: str | None = Field(max_length=64)
    text: str = Field(max_length=400)


class CultureOut(CultureInput):
    model_config = ConfigDict(from_attributes=True)

    group_id: str
    accounts: list[GroupAccount] = Field(default_factory=list)
    updated_at: datetime | None = None


def _jargon_out(row, now: datetime) -> JargonOut:
    return JargonOut(
        id=row.id, group_id=row.group_id, term=row.term, meaning=row.meaning,
        usage_example=row.usage_example, tone=row.tone, weight=row.weight, source=row.source,
        visibility=row.visibility, enabled=row.enabled, created_at=row.created_at,
        updated_at=row.updated_at, effective_weight=effective_weight(row, now),
    )


@router.get("/groups", response_model=list[CultureOut])
async def groups(_auth: OwnerAuth, session: DbSession, settings: SettingsDep):
    output = []
    accounts: dict[str, list[GroupAccount]] = {}
    windows = await session.scalars(select(Window).where(
        Window.actor_id == settings.actor_id, Window.channel == "onebot", Window.archived.is_(False),
        Window.visibility == "group_scope", Window.origin_status == "known",
    ).order_by(Window.origin_instance_id, Window.id))
    for window in windows:
        group_id = group_id_from_window_ref(window.connector_window_ref)
        key = address(window)
        if group_id and key:
            accounts.setdefault(group_id, []).append(GroupAccount(session_id=window.id, instance_id=key[2]))
    for row in await list_cultures(session, actor_id=settings.actor_id):
        item = CultureOut.model_validate(row) if row.updated_at is not None else CultureOut(group_id=row.group_id)
        item.accounts = accounts.get(row.group_id, [])
        output.append(item)
    return output


async def _group_window(session: DbSession, actor_id: str, session_id: str, *, lock: bool = False) -> Window:
    query = select(Window).where(Window.id == session_id, Window.actor_id == actor_id)
    window = await session.scalar((query.with_for_update() if lock else query).execution_options(populate_existing=True))
    if not window or not address(window):
        raise not_found("找不到能确认接收账号的群聊")
    return window


@router.get("/windows/{session_id}/advice", response_model=Advice)
async def get_advice(session_id: str, _auth: OwnerAuth, session: DbSession, settings: SettingsDep):
    window = await _group_window(session, settings.actor_id, session_id)
    row = await read_advice(session, window)
    return Advice(instance_id=window.origin_instance_id or "", revision=row.revision if row else None,
                  text=row.text if row else "")


@router.put("/windows/{session_id}/advice", response_model=Advice)
async def put_advice(
    session_id: str, body: Advice, _auth: OwnerWriteAction, session: DbSession, settings: SettingsDep,
):
    window = await _group_window(session, settings.actor_id, session_id, lock=True)
    old = await read_advice(session, window)
    if body.instance_id != window.origin_instance_id or body.revision != (old.revision if old else None):
        raise LingError(ErrorCode.conflict, "账号或群背景已更改，请重新打开后再编辑", status_code=409)
    revision = new_id("advice")
    await session.merge(GroupWindowAdvice(
        window_id=window.id, actor_id=window.actor_id, scope=window.channel, instance_id=body.instance_id,
        group_ref=window.connector_window_ref, text=body.text, revision=revision,
    ))
    await session.flush()
    return Advice(instance_id=body.instance_id, revision=revision, text=body.text)


@router.get("/{group_id}/jargon", response_model=list[JargonOut])
async def jargon(group_id: GroupId, _auth: OwnerAuth, session: DbSession):
    now = utcnow()
    return [_jargon_out(row, now) for row in await list_jargon(session, group_id)]


@router.post("/{group_id}/jargon", response_model=JargonOut)
async def save_jargon(group_id: GroupId, body: JargonInput, _auth: OwnerWriteAction, session: DbSession):
    row = await save_manual_jargon(
        session, group_id, body.term, body.model_dump(exclude={"term"}, exclude_unset=True),
    )
    return _jargon_out(row, utcnow())


@router.delete("/{group_id}/jargon/{jargon_id}", status_code=204)
async def remove_jargon(
    group_id: GroupId, jargon_id: Annotated[str, Path(min_length=1, max_length=64)],
    _auth: OwnerWriteAction, session: DbSession,
) -> Response:
    if not await delete_jargon(session, group_id, jargon_id):
        raise not_found("该群没有这个词条")
    return Response(status_code=204)


@router.patch("/{group_id}/settings", response_model=CultureOut)
async def patch_settings(
    group_id: GroupId, body: CultureInput, _auth: OwnerWriteAction, session: DbSession,
):
    return await save_culture_settings(session, group_id, body.model_dump(exclude_unset=True))
