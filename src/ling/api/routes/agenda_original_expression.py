"""The owner can authorize a native expression, not relabel or export a private note."""

from __future__ import annotations

from datetime import timedelta
from typing import Literal

from fastapi import APIRouter
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select

from ling.api.deps import CurrentAuth, DbSession, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerWrite, OwnerWriteAction
from ling.api.routes.agenda_state import _authorize, _wake
from ling.contracts.v1 import ErrorCode
from ling.domains.agenda.observation_sources import lock_agenda_observation
from ling.domains.agenda.original_expression import (
    content_digest,
    origin_key,
    retire_pending_original_drafts,
)
from ling.infra.models import AgendaOriginalExpressionRow, utcnow
from ling.infra.security import new_id
from ling.kernel.scheduled_contact import original_expression_recipient

router = APIRouter(prefix="/life/original-expressions", tags=["life"])


class OriginalExpressionApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    subject_id: str = Field(min_length=1, max_length=64)
    window_id: str = Field(min_length=1, max_length=64)
    original_text: str = Field(min_length=4, max_length=220)
    confirm: Literal["independent_original_for_this_private_window"]
    starts_at: AwareDatetime
    expires_at: AwareDatetime


def _view(row: AgendaOriginalExpressionRow) -> dict:
    return {
        "id": row.id, "subject_id": row.subject_id, "window_id": row.window_id,
        "original_text": row.approved_text or None, "starts_at": row.starts_at,
        "expires_at": row.expires_at, "revoked_at": row.revoked_at,
    }


@router.get("")
async def list_original_expressions(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    await _authorize(auth, session)
    rows = await session.scalars(select(AgendaOriginalExpressionRow).where(
        AgendaOriginalExpressionRow.actor_id == settings.actor_id,
        AgendaOriginalExpressionRow.revoked_at.is_(None),
        AgendaOriginalExpressionRow.expires_at > utcnow(),
    ).order_by(AgendaOriginalExpressionRow.starts_at).limit(32))
    return {"items": [_view(row) for row in rows]}


@router.post("", status_code=201)
async def approve_original_expression(
    body: OriginalExpressionApproval, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    await _authorize(auth, session)
    now = utcnow()
    if not settings.autonomous_life_enabled or not settings.agenda_observation_enabled:
        raise LingError(ErrorCode.invalid_request, "自主生活尚未启用", status_code=422)
    if not (now <= body.starts_at < body.expires_at <= now + timedelta(days=7)):
        raise LingError(ErrorCode.invalid_request, "只允许明确的未来分享时段（七天内）", status_code=422)
    if body.expires_at - body.starts_at > timedelta(days=2):
        raise LingError(ErrorCode.invalid_request, "有效时段不得超过两天", status_code=422)
    if any(moment.second or moment.microsecond for moment in (body.starts_at, body.expires_at)):
        raise LingError(ErrorCode.invalid_request, "原表达的时段需精确到整分钟", status_code=422)
    actor = settings.actor_id
    await lock_agenda_observation(session, actor)
    recipient = await original_expression_recipient(
        session, actor=actor, window_id=body.window_id, subject_id=body.subject_id, now=now,
    )
    if recipient is None:
        raise LingError(ErrorCode.invalid_request, "这不是可主动联系的已验证原私聊", status_code=422)
    key = origin_key(body.original_text)
    live = select(AgendaOriginalExpressionRow).where(
        AgendaOriginalExpressionRow.actor_id == actor,
        AgendaOriginalExpressionRow.revoked_at.is_(None),
        AgendaOriginalExpressionRow.expires_at > now,
    )
    rows = list(await session.scalars(live.limit(33)))
    for item in rows:
        if item.window_id == body.window_id and item.origin_key == key:
            if (
                item.subject_id == body.subject_id and item.consent_revision == recipient.revision
                and item.target_fingerprint == recipient.fingerprint
                and item.starts_at == body.starts_at and item.expires_at == body.expires_at
            ):
                return _view(item)
            raise LingError(ErrorCode.conflict, "同一原表达已有许可，请先撤回", status_code=409)
    if len(rows) >= 32:
        raise LingError(ErrorCode.invalid_request, "同时有效的原表达已到上限", status_code=422)
    row = AgendaOriginalExpressionRow(
        id=new_id("original"), actor_id=actor, subject_id=body.subject_id, window_id=body.window_id,
        approved_text=body.original_text, origin_key=key, content_digest=content_digest(body.original_text),
        consent_revision=recipient.revision, target_fingerprint=recipient.fingerprint,
        starts_at=body.starts_at, expires_at=body.expires_at,
    )
    session.add(row)
    await session.flush()
    _wake(session, actor)
    return _view(row)


@router.delete("/{grant_id}")
async def revoke_original_expression(
    grant_id: str, auth: OwnerWriteAction, session: DbSession, settings: SettingsDep,
) -> dict:
    await _authorize(auth, session)
    row = await session.scalar(select(AgendaOriginalExpressionRow).where(
        AgendaOriginalExpressionRow.id == grant_id,
        AgendaOriginalExpressionRow.actor_id == settings.actor_id,
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise LingError(ErrorCode.not_found, "原表达许可不存在", status_code=404)
    if row.revoked_at is None:
        row.revoked_at = utcnow()
        row.approved_text = ""
        await retire_pending_original_drafts(session, row)
        _wake(session, settings.actor_id)
    return _view(row)
