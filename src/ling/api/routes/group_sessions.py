"""Group navigation keeps sends, receipts and corrections on the selected original route."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select

from ling.api.deps import (
    ConversationDep,
    CurrentAuth,
    DbSession,
    SettingsDep,
    authorize_message_view,
)
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.api.routes.group_context import router as context_router
from ling.audit import audit_event
from ling.contracts.v1 import ErrorCode, IdStr
from ling.domains.conversation.group_directory import directory, timeline
from ling.infra import group_identity as groups
from ling.infra.group_routing import assignment
from ling.infra.memory_privacy import verified_archive
from ling.infra.models import MemoryRow, Window
from ling.kernel import group_forget

router = APIRouter(prefix="/groups", tags=["groups"])
router.include_router(context_router)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)


class SourceChange(Change):
    excluded: StrictBool
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)


class Participation(Change):
    primary: IdStr | None
    paused: StrictBool


def changed() -> LingError:
    return LingError(ErrorCode.conflict, "群来源或接入状态有变，请刷新后再核对", status_code=409)


@router.get("/{group_id}")
async def detail(
    request: Request, response: Response, group_id: str, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    from ling.api.routes.sessions import _platform_sender

    response.headers["Cache-Control"] = "private, no-store"
    subject = auth.user.subject_id
    group, entries = await directory(session, subject=subject, actor=settings.actor_id, group_id=group_id)
    counts = {wid: total for wid, total in await session.execute(select(
        MemoryRow.source_window_id, func.count(),
    ).where(
        MemoryRow.source_window_id.in_({r.window.id for r in entries}), MemoryRow.subject_id == subject,
        MemoryRow.visibility == "group_scope", MemoryRow.source_visibility == "group_scope",
        MemoryRow.import_key.is_not(None), MemoryRow.retracted.is_(False),
        MemoryRow.archived_at.is_(None), MemoryRow.superseded_by.is_(None), verified_archive(subject),
    ).group_by(MemoryRow.source_window_id))}
    selected = groups.primary(group, entries)
    sources = []
    for entry in entries:
        w, s = entry.window, entry.source
        _, reason = _platform_sender(request, w)
        if s.through_sequence is not None or s.excluded or s.evidence != "native":
            reason = "此来源只供查阅"
        elif not entry.enabled:
            reason = "接入已停用"
        elif entry.held:
            reason = "换接期间此账号只留档"
        sources.append({
            "id": s.id, "window_id": w.id, "receiver": s.receiver,
            "instance": s.instance, "generation": entry.generation, "origin_generation": s.generation,
            "evidence": s.evidence, "excluded": s.excluded, "enabled": entry.enabled,
            "start": s.from_sequence, "end": s.through_sequence,
            "valid_from": s.valid_from, "valid_to": s.valid_to,
            "contact": w.contact_unavailable_reason, "send_unavailable_reason": reason,
            "can_participate": entry.usable, "imports": counts.pop(w.id, 0),
            "persona": w.persona_id, "name": w.display_name_override or w.title,
        })
    return {
        "id": group.id, "external_id": group.external_id, "namespace": group.namespace,
        "revision": group.revision, "primary": selected.window.id if selected else None,
        "preferred": group.primary_window if group.primary_window in {r.window.id for r in entries} else None,
        "paused": group.paused, "sources": sources, "ended_at": group.ended_at,
    }


@router.get("/{group_id}/messages")
async def history(
    group_id: str, conversation: ConversationDep, auth: CurrentAuth, settings: SettingsDep, response: Response,
    before: IdStr | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50,
    search: Annotated[str, Query(max_length=128)] = "", source: IdStr | None = None,
    speaker: IdStr | None = None, view: str = "participant",
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return await timeline(
        conversation, group_id=group_id, subject=auth.user.subject_id, actor=settings.actor_id,
        operator=authorize_message_view(auth, view), limit=limit, before=before, search=search.strip(), source=source,
        speaker=speaker,
    )


@router.put("/{group_id}/sources/{source_id}")
async def amend(
    group_id: str, source_id: str, body: SourceChange, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    group, entries = await directory(
        session, subject=auth.user.subject_id, actor=settings.actor_id, group_id=group_id, edit=True,
    )
    if source_id not in {r.source.id for r in entries}:
        raise not_found("未找到该来源")
    if group.revision != body.revision or not await groups.correct(
        session, group, source_id, excluded=body.excluded, start=body.start, end=body.end, subject=auth.user.subject_id,
    ):
        raise changed()
    await assignment(session, group, await groups.routes(session, group.id), change=True)
    audit_event("group_source_changed", actor=auth.user.id, target_type="group", target_id=group.id,
                attributes={"source": source_id, "revision": group.revision, "excluded": body.excluded})
    return {"revision": group.revision}


@router.put("/{group_id}/participation")
async def participate(
    group_id: str, body: Participation, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    group, entries = await directory(
        session, subject=auth.user.subject_id, actor=settings.actor_id, group_id=group_id, edit=True,
    )
    if (group.revision != body.revision or group.ended_at
            or ((group.settings or {}).get("handover", {}).get("state") in ("preparing", "offline")
                and body.primary != group.primary_window)
            or (body.primary and body.primary not in {r.window.id for r in entries if r.usable})):
        raise changed()
    if group.primary_window != body.primary or group.paused != body.paused:
        group.primary_window, group.paused = body.primary, body.paused
        group.revision += 1
        await session.flush()
        await assignment(session, group, await groups.routes(session, group.id), change=True)
        audit_event("group_participation_changed", actor=auth.user.id, target_type="group", target_id=group.id,
                    attributes={"primary": body.primary, "paused": body.paused, "revision": group.revision})
    selected = groups.primary(group, entries)
    return {"primary": selected.window.id if selected else None, "paused": group.paused, "revision": group.revision}


class ForgetConfirmation(Change):
    token: str = Field(min_length=64, max_length=64)
    confirm_group: str = Field(min_length=1, max_length=128)


@router.get("/{group_id}/forget")
async def preview_forget(
    group_id: str, auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    subject = auth.user.subject_id
    group, entries = await directory(session, subject=subject, actor=settings.actor_id, group_id=group_id)
    scope = group_forget.scope_for(entries, subject)
    if not scope.windows or group.ended_at:
        raise not_found("没有可处理的本群来源")
    return await group_forget.review(session, group, entries, scope)


@router.post("/{group_id}/forget")
async def forget(
    group_id: str, body: ForgetConfirmation, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    subject = auth.user.subject_id
    group, entries = await directory(session, subject=subject, actor=settings.actor_id, group_id=group_id, edit=True)
    scope = group_forget.scope_for(entries, subject)
    if (not scope.windows or group.ended_at or group.revision != body.revision
            or body.confirm_group != group.external_id):
        raise changed()
    # Never wait in reverse lock order for a window currently recording a receipt.
    held = set(await session.scalars(select(Window.id).where(
        Window.id.in_(scope.windows), Window.subject_id == subject, Window.archived.is_(False),
    ).order_by(Window.id).with_for_update(skip_locked=True)))
    if held != scope.windows:
        raise changed()
    review = await group_forget.review(session, group, entries, scope)
    if body.token != review["token"]:
        raise changed()
    result = await group_forget.erase(session, group, scope)
    audit_event("group_memory_forgotten", actor=auth.user.id, target_type="group", target_id=group.id,
                attributes={"generation": result["generation"], "windows": len(scope.windows)})
    return result
