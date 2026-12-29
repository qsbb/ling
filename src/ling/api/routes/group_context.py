"""Pick shared author fields explicitly, after comparing individual receiving accounts."""

from __future__ import annotations

import unicodedata

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.audit import audit_event
from ling.contracts.v1 import ErrorCode
from ling.domains.conversation.group_directory import directory
from ling.domains.group_context import FIELDS, apply_context, inspect_context
from ling.infra.models import Window

router = APIRouter()


class AuthorFields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, hide_input_in_errors=True)

    revision: str = Field(min_length=64, max_length=64)
    relationship: str | None = Field(max_length=280)
    impression: str | None = Field(max_length=280)
    advice: str | None = Field(max_length=400)

    @field_validator("relationship", "impression", "advice")
    @classmethod
    def plain(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(c not in "\r\n" and unicodedata.category(c) in {"Cc", "Cs", "Cf"} for c in value):
            raise ValueError("请填写普通文字")
        return value.replace("\r\n", "\n").replace("\r", "\n")


@router.get("/{group_id}/context/{window_id}")
async def group_context(
    group_id: str, window_id: str, auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    group, entries = await directory(session, subject=auth.user.subject_id, actor=settings.actor_id, group_id=group_id)
    data = await inspect_context(session, group, entries, window_id=window_id)
    if not data:
        raise not_found("无法确认该接入在本群使用的人设")
    return data


@router.put("/{group_id}/context/{window_id}")
async def change_context(
    group_id: str, window_id: str, body: AuthorFields, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    group, entries = await directory(
        session, subject=auth.user.subject_id, actor=settings.actor_id, group_id=group_id, edit=True,
    )
    # The legacy single-account editors take this same window lock.
    await session.execute(select(Window.id).where(
        Window.id.in_({r.window.id for r in entries}),
    ).order_by(Window.id).with_for_update())
    current = await inspect_context(session, group, entries, window_id=window_id)
    if not current or current["revision"] != body.revision:
        raise LingError(ErrorCode.conflict, "接入、人设或原设定已变化，请重新核对", status_code=409)
    fields = body.model_dump(exclude={"revision"})
    if apply_context(group, current, fields):
        await session.flush()
        audit_event(
            "group_context_changed", actor=auth.user.id, target_type="group", target_id=group.id,
            attributes={"window": window_id, "revision": group.revision,
                        "fields": [k for k in FIELDS if current["shared"][k] != fields[k]]},
        )
    updated = await inspect_context(session, group, entries, window_id=window_id)
    if not updated:
        raise LingError(ErrorCode.conflict, "接入已变化，请重新核对", status_code=409)
    return updated
