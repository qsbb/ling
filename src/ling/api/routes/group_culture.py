"""Owner control plane for OneBot group culture."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import not_found
from ling.api.guards import OwnerAuth, OwnerWriteAction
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
from ling.infra.models import utcnow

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


class CultureOut(CultureInput):
    model_config = ConfigDict(from_attributes=True)

    group_id: str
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
    return [
        CultureOut.model_validate(row) if row.updated_at is not None else CultureOut(group_id=row.group_id)
        for row in await list_cultures(session, actor_id=settings.actor_id)
    ]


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
