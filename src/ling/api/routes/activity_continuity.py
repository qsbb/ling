"""Schedule work and promises independently without creating a new executor."""

from datetime import timedelta
from typing import Annotated, Self

from fastapi import APIRouter, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import select

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.contracts.v1 import ErrorCode
from ling.domains.activity.service import InvalidTransition
from ling.domains.desktop import local_workshop
from ling.domains.desktop import service as desktop
from ling.domains.understanding import motives
from ling.domains.understanding import solitude as thoughts
from ling.domains.work import service as work
from ling.infra.models import ActivityCompletionNotice as Notice
from ling.infra.models import utcnow
from ling.kernel import activity_continuity as continuity
from ling.kernel import activity_device_review as device_review
from ling.kernel import life_creation, life_motives, solitude, solitude_sources
from ling.settings.window_policy import lock_dialogue_config

router = APIRouter(tags=["activity"])


class PrivateThought(BaseModel):
    activity_id: str
    kind: str
    text: str


class EditedThought(PrivateThought):
    updated_at: AwareDatetime
    source_types: list[str]


class ClearThought(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_activity_id: str = Field(min_length=1, max_length=64)


class EditThought(ClearThought):
    text: str = Field(min_length=1, max_length=320)


@router.get("/life/reflection")
async def latest_thought(
    auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
) -> EditedThought | PrivateThought | None:
    response.headers["Cache-Control"] = "no-store"
    cfg = await solitude.config(session, settings)
    now = utcnow()
    note = await thoughts.current(
        session, settings, cfg, now, prune=False, include_shelved=True,
        validate=lambda refs: solitude_sources.available(session, settings, refs, now=now),
    )
    if not note:
        return None
    if any(key.startswith("gap:") for key in note.sources):
        return EditedThought(activity_id=note.activity_id, kind=note.kind, text=note.text, updated_at=note.updated_at,
                             source_types=solitude_sources.source_types(note.sources))
    return PrivateThought(activity_id=note.activity_id, kind=note.kind, text=note.text)


@router.post("/life/reflection/clear", status_code=204)
async def clear_thoughts(
    body: ClearThought, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> None:
    # Serialize with the worker's final check and resolve the active persona only
    # after taking the lock. A stale tab cannot delete a later revision.
    await lock_dialogue_config(session)
    cfg = await solitude.config(session, settings)
    now = utcnow()
    note = await thoughts.current(
        session, settings, cfg, now, prune=False, include_shelved=True,
        validate=lambda refs: solitude_sources.available(session, settings, refs, lock=True, now=now),
    )
    if not note or note.activity_id != body.expected_activity_id or not await thoughts.clear(
        session, actor=settings.actor_id, persona_id=cfg.persona_id, expected_activity_id=note.activity_id,
    ):
        raise LingError(ErrorCode.conflict, "想法已更新或不再可见，请刷新后再确认。", status_code=409)


@router.put("/life/reflection")
async def edit_thought(
    body: EditThought, auth: OwnerWrite, session: DbSession, settings: SettingsDep, response: Response,
) -> EditedThought:
    response.headers["Cache-Control"] = "no-store"
    await lock_dialogue_config(session)
    cfg = await solitude.config(session, settings)
    now = utcnow()
    note = await thoughts.correct(
        session, settings=settings, cfg=cfg, now=now, expected_activity_id=body.expected_activity_id,
        text=body.text, validate=lambda refs: solitude_sources.available(session, settings, refs, lock=True, now=now),
    )
    if not note:
        raise LingError(ErrorCode.conflict, "想法已更新、不再可见或文字无效。", status_code=409)
    return EditedThought(activity_id=note.activity_id, kind=note.kind, text=note.text, updated_at=note.updated_at,
                         source_types=solitude_sources.source_types(note.sources))


class LifeMotiveView(BaseModel):
    id: str
    revision: int
    state: str
    text: str
    tension: str | None
    updated_at: AwareDatetime
    source_types: list[str]


class PrivateDraft(BaseModel):
    activity_id: str
    version: int
    title: str
    started_at: AwareDatetime | None
    state: str


@router.get("/life/drafts")
async def list_private_drafts(
    auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
) -> list[PrivateDraft]:
    response.headers["Cache-Control"] = "no-store"
    result = []
    for row, text in await life_creation.owner_drafts(session, settings, utcnow()):
        heading = text.lstrip().splitlines()[0]
        title = heading.lstrip("# ").strip()[:48] if heading.startswith("#") else ""
        result.append(PrivateDraft(
            activity_id=row.id, version=row.checkpoint["step"], title=title or "未题名的私稿",
            started_at=row.started_at, state=row.state,
        ))
    return result


@router.get("/life/drafts/{activity_id}")
async def read_private_draft(
    activity_id: str, version: Annotated[int, Query(ge=0)], auth: OwnerAuth,
    session: DbSession, settings: SettingsDep, response: Response,
) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    rows = await life_creation.owner_drafts(session, settings, utcnow(), activity_id=activity_id)
    if not rows or rows[0][0].checkpoint["step"] != version:
        raise not_found("私稿已变化或不可用")
    return {"text": rows[0][1]}


class PrivateCreationOptions(BaseModel):
    """Local configuration only. A worker decision and a saved work require their own evidence."""

    autonomous_life: bool
    motives: bool
    automatic_memory: bool
    records_on_request: bool
    reflection: bool
    action: bool
    ongoing: bool
    workshop: bool


class LifeMotivesView(BaseModel):
    enabled: bool
    creation: PrivateCreationOptions
    items: list[LifeMotiveView]


class MotiveCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1, strict=True)
    text: str = Field(min_length=1, max_length=motives.NOTE_CHARS)
    tension: str | None = Field(default=None, min_length=1, max_length=motives.TENSION_CHARS)


def _motive_view(row) -> LifeMotiveView:
    return LifeMotiveView(
        id=row.id, revision=row.revision, state=row.state, text=row.text,
        tension=row.tension, updated_at=row.updated_at, source_types=solitude_sources.source_types(row.sources),
    )


@router.get("/life/motives")
async def list_motives(
    auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
) -> LifeMotivesView:
    response.headers["Cache-Control"] = "no-store"
    cfg = await solitude.config(session, settings)
    _, policy = await work.policy(session, settings.actor_id)
    options = PrivateCreationOptions(
        autonomous_life=settings.autonomous_life_enabled,
        motives=settings.life_motives_enabled,
        automatic_memory=life_motives.can_retain(cfg),
        records_on_request=cfg.memory.records_on_request,
        reflection=cfg.reflection_mode in {"follow", "explicit"},
        action=cfg.resolve_profile("life.action").usable,
        ongoing=policy.enabled,
        workshop=local_workshop.writable(settings.data_dir, settings.actor_id),
    )
    if not life_motives.enabled(settings) or not life_motives.can_retain(cfg):
        return LifeMotivesView(enabled=False, creation=options, items=[])
    now = utcnow()
    rows = await motives.live_rows(
        session, actor=settings.actor_id, persona=cfg.persona_id,
        since=now - timedelta(days=cfg.memory.max_retention_days),
    )
    return LifeMotivesView(enabled=True, creation=options, items=[
        _motive_view(row) for row in rows if row.sources and row.updated_at <= now
        and await solitude_sources.available(session, settings, row.sources, now=now) is True
    ])


def _stale_motive() -> LingError:
    return LingError(ErrorCode.conflict, "牵挂已更新或无法核验，请刷新后再操作。", status_code=409)


@router.put("/life/motives/{ident}")
async def correct_motive(
    ident: str, body: MotiveCorrection, auth: OwnerWrite, session: DbSession,
    settings: SettingsDep, response: Response,
) -> LifeMotiveView:
    response.headers["Cache-Control"] = "no-store"
    await lock_dialogue_config(session)
    cfg = await solitude.config(session, settings)
    now = utcnow()
    text = motives.statement(body.text)
    tension = None if body.tension is None else motives.statement(body.tension, limit=motives.TENSION_CHARS)
    row = await motives.exact(session, actor=settings.actor_id, persona=cfg.persona_id, ident=ident, lock=True)
    if (
        not text or (body.tension is not None and tension is None)
        or not life_motives.enabled(settings) or not life_motives.can_retain(cfg)
        or row is None or row.state not in motives.VISIBLE or row.revision != body.expected_revision
        or row.created_at < now - timedelta(days=cfg.memory.max_retention_days) or row.updated_at > now
        or not row.sources or await solitude_sources.available(session, settings, row.sources, now=now, lock=True) is not True
    ):
        raise _stale_motive()
    if "tension" not in body.model_fields_set:
        tension = row.tension
    if (row.text, row.tension) != (text, tension):
        row.text, row.tension = text, tension
        row.revision += 1
        row.privacy_revision += 1
        row.prior_sources = None
        row.updated_at = now
        # A previous self reference represented the superseded words, not a
        # dependency on some other party. Keep the independently checked basis.
        row.sources = {k: v for k, v in row.sources.items() if k != life_motives.BASIS_PREFIX + ident}
    return _motive_view(row)


@router.delete("/life/motives/{ident}", status_code=204)
async def erase_motive(
    ident: str, expected_revision: Annotated[int, Query(ge=1)], auth: OwnerWriteAction,
    session: DbSession, settings: SettingsDep,
) -> None:
    # Erasure is permitted for a known id even after the feature is off or the
    # source can no longer be read; no need to expose its prior content.
    await lock_dialogue_config(session)
    cfg = await solitude.config(session, settings)
    row = await motives.exact(session, actor=settings.actor_id, persona=cfg.persona_id, ident=ident, lock=True)
    if row is None or row.revision != expected_revision:
        raise _stale_motive()
    if row.state != "erased":
        motives.erase(row, now=utcnow())


class Amendment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    not_before: AwareDatetime | None = None
    cancel: StrictBool = False

    def selections(self):
        return int(self.cancel) + int(self.not_before is not None)

    @model_validator(mode="after")
    def exclusive(self) -> Self:
        if self.selections() != 1:
            raise ValueError("请选择一种更改")
        return self


class WorkAmendment(Amendment):
    reassess: StrictBool = False

    def selections(self):
        return super().selections() + int(self.reassess)


def notice_view(notice):
    return {
        "notice_id": notice.id,
        "activity_id": notice.activity_id,
        "window_id": notice.window_id,
        "message_id": notice.message_id,
        "not_before": notice.not_before,
        "cancelled_at": notice.cancelled_at,
    }


@router.get("/activity/{activity_id}/notices")
async def list_notices(
    activity_id: str, auth: OwnerAuth, session: DbSession, settings: SettingsDep
):
    try:
        await continuity.work_row(session, settings.actor_id, activity_id)
    except KeyError as exc:
        raise not_found("活动不存在") from exc
    return {
        "notices": [
            notice_view(n)
            for n in await session.scalars(select(Notice).where(Notice.activity_id == activity_id))
        ]
    }


@router.patch("/activity/{activity_id}/schedule")
async def move_work(
    activity_id: str,
    body: WorkAmendment,
    auth: OwnerWrite,
    session: DbSession,
    settings: SettingsDep,
):
    try:
        await desktop.lock_device(session, settings.actor_id)
        row = await continuity.work_row(session, settings.actor_id, activity_id)
        if body.reassess:
            await continuity.reassess(session, row, utcnow())
        else:
            await continuity.move_work(
                session, row, due=body.not_before, cancel=body.cancel, now=utcnow()
            )
    except KeyError as exc:
        raise not_found("活动不存在") from exc
    except InvalidTransition as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    return {
        "activity_id": row.id,
        "state": row.state,
        "step": row.checkpoint["step"],
        "not_before": row.checkpoint.get("not_before"),
    }


@router.patch("/activity/{activity_id}/notices/{notice_id}")
async def move_notice(
    activity_id: str,
    notice_id: str,
    body: Amendment,
    auth: OwnerWrite,
    session: DbSession,
    settings: SettingsDep,
):
    try:
        row = await continuity.work_row(session, settings.actor_id, activity_id)
        notice = await continuity.move_notice(
            session, row, notice_id, due=body.not_before, cancel=body.cancel, now=utcnow()
        )
    except KeyError as exc:
        raise not_found("承诺不存在") from exc
    except InvalidTransition as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    return notice_view(notice)


# A device can only check a local file the operator chose. It never receives text to write.


class FileReadback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step: int = Field(ge=0)
    challenge: str = Field(min_length=32, max_length=64)
    file: str = Field(min_length=1, max_length=160)
    sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


async def _review_pair(request, session, settings, activity_id):
    from ling.api.routes.desktop import _companion

    device = await _companion(request, session, settings.actor_id)
    if device.paused:
        raise LingError(ErrorCode.conflict, "设备已暂停", status_code=409)
    try:
        row = await continuity.work_row(session, settings.actor_id, activity_id)
    except KeyError as exc:
        raise not_found("活动不存在") from exc
    return device, row


@router.post("/desktop/companion/checkpoints/{activity_id}/challenge")
async def challenge(activity_id: str, request: Request, session: DbSession, settings: SettingsDep):
    device, row = await _review_pair(request, session, settings, activity_id)
    try:
        return device_review.challenge(row, device, utcnow())
    except InvalidTransition as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc


@router.post("/desktop/companion/checkpoints/{activity_id}/verify")
async def verify(
    activity_id: str,
    body: FileReadback,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
):
    device, row = await _review_pair(request, session, settings, activity_id)
    try:
        return device_review.confirm(session, row, device, body, utcnow())
    except InvalidTransition as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
