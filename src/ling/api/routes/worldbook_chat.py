"""Explicit consent to use one selected worldbook entry in one ordinary Web chat."""

from dataclasses import asdict
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from ling.api.deps import ConfigDep, DbSession, RouterDep, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.contracts.v1 import ErrorCode
from ling.domains.role_inheritance.worldbook_chat import (
    WorldbookUnavailable,
    candidates,
    model_pin,
    recent_grants,
    scope_for,
    valid,
    validate_expiry,
)
from ling.infra.models import Window
from ling.infra.worldbook_scope import WorldbookChatGrant as Grant
from ling.kernel.audience import AudienceSnapshot
from ling.settings.window_policy import runtime_window_snapshot

router = APIRouter(prefix="/sessions", tags=["ordinary worldbook"])
Id = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Ref = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch_id: Id
    claim_id: Id
    expected_revision: int = Field(ge=0)
    enabled: bool
    source_revision: int | None = Field(default=None, ge=1)
    model_ref: Ref | None = None
    expires_at: datetime | None = None


def _closed(code: str = "scope_unavailable") -> LingError:
    return LingError(
        ErrorCode.conflict, "此普通聊天授权不可用，请检查窗口、人设、模型或条目修订",
        status_code=409, detail=code,
    )


async def _owned_window(session: DbSession, auth: OwnerAuth, settings: SettingsDep, window_id: str, *, lock: bool):
    stmt = select(Window.id).where(
        Window.id == window_id, Window.subject_id == auth.user.subject_id, Window.actor_id == settings.actor_id,
        Window.channel == "web", Window.visibility.in_(("subject_private", "window_private")),
        Window.archived.is_(False),
    )
    if lock:
        stmt = stmt.with_for_update()
    if not await session.scalar(stmt):
        raise _closed()


@router.get("/{window_id}/worldbook")
async def list_worldbook(
    window_id: Id, response: Response, auth: OwnerAuth, session: DbSession,
    settings: SettingsDep, config: ConfigDep, models: RouterDep,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    await _owned_window(session, auth, settings, window_id, lock=False)
    old = [g for g in await recent_grants(session, window_id)
           if g.owner_user_id == auth.user.id and g.subject_id == auth.user.subject_id and g.actor_id == settings.actor_id]
    result: dict = {
        "window_id": window_id, "items": [], "target": None, "reason": None,
        "grants": [
            {"batch_id": g.batch_id, "claim_id": g.claim_id, "revision": g.revision,
             "expires_at": g.expires_at, "enabled": g.enabled} for g in old
        ],
    }
    try:
        runtime = await runtime_window_snapshot(config, window_id)
        scope = await scope_for(
            session, freeze_audience=AudienceSnapshot.freeze, window_id=window_id,
            subject_id=auth.user.subject_id, actor_id=settings.actor_id,
            persona_id=runtime.resolved.persona_id.value or "", persona_revision=runtime.persona_revision,
            window_revision=runtime.session_revision, owner_user=auth.user.id,
        )
        pin = model_pin(models, runtime.config)
        if not scope.readable:
            raise WorldbookUnavailable("sealed")
        result["target"] = asdict(pin)
        by_ref = {(g.batch_id, g.claim_id): g for g in old}
        result["items"] = [
            {**asdict(item), "revision": previous.revision if previous else 0,
             "enabled": bool(previous and valid(previous, scope, item, pin))}
            for item in await candidates(session, scope)
            for previous in (by_ref.get((item.batch_id, item.claim_id)),)
        ]
    except WorldbookUnavailable as exc:
        result["reason"] = str(exc)
    return result


@router.put("/{window_id}/worldbook")
async def change_worldbook(
    window_id: Id, body: Change, response: Response, auth: OwnerWrite, session: DbSession,
    settings: SettingsDep, config: ConfigDep, models: RouterDep,
) -> dict[str, int]:
    response.headers["Cache-Control"] = "no-store"
    await _owned_window(session, auth, settings, window_id, lock=True)
    existing = await session.get(Grant, (window_id, body.batch_id, body.claim_id))
    if existing and (existing.owner_user_id != auth.user.id or existing.actor_id != settings.actor_id
                     or existing.subject_id != auth.user.subject_id):
        raise _closed()
    if body.expected_revision != (existing.revision if existing else 0):
        raise _closed("stale_grant")
    if not body.enabled:
        if existing is None:
            raise _closed()
        existing.enabled = False
        existing.revision += 1
        return {"revision": existing.revision}

    try:
        runtime = await runtime_window_snapshot(config, window_id)
        scope = await scope_for(
            session, freeze_audience=AudienceSnapshot.freeze, window_id=window_id,
            subject_id=auth.user.subject_id, actor_id=settings.actor_id,
            persona_id=runtime.resolved.persona_id.value or "", persona_revision=runtime.persona_revision,
            window_revision=runtime.session_revision, owner_user=auth.user.id,
        )
        pin = model_pin(models, runtime.config)
        if pin.model_ref != body.model_ref or body.expires_at is None:
            raise WorldbookUnavailable("model_or_expiry_changed")
        validate_expiry(body.expires_at)
        match = next((v for v in await candidates(session, scope) if (
            v.batch_id == body.batch_id and v.claim_id == body.claim_id and v.source_revision == body.source_revision
        )), None)
        if match is None:
            raise WorldbookUnavailable("source_unavailable")
    except WorldbookUnavailable as exc:
        raise _closed(str(exc)) from exc
    if existing is None:
        existing = Grant(window_id=window_id, batch_id=body.batch_id, claim_id=body.claim_id, revision=0)
        session.add(existing)
    existing.actor_id, existing.owner_user_id, existing.subject_id = scope.actor, scope.owner_user, scope.subject
    existing.persona_id, existing.persona_revision = scope.persona, scope.persona_revision
    existing.window_revision, existing.policy_revision = scope.window_revision, scope.policy_revision
    existing.forget_generation, existing.worldline, existing.source_revision = scope.generation, match.worldline, match.source_revision
    existing.model_ref, existing.expires_at, existing.enabled = pin.model_ref, body.expires_at, True
    existing.revision += 1
    return {"revision": existing.revision}
