"""An authenticated pull of a verified commission or an invited private edition."""

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select

from ling.api.deps import CurrentAuth, DbSession, SettingsDep
from ling.api.errors import LingError, invalid, not_found
from ling.api.guards import OwnerWrite, OwnerWriteAction, SameOriginWrite
from ling.contracts.v1 import ErrorCode
from ling.domains.work import grants, service
from ling.infra.models import WorkRow, utcnow
from ling.kernel.work import invitation, invitation_context, trial


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(tags=["sessions"], dependencies=[Depends(private)])


def _eligible(actor, subject, sid):
    return select(WorkRow).where(
        WorkRow.actor_id == actor,
        WorkRow.subject_id == subject,
        WorkRow.window_id == sid,
        WorkRow.state == "completed",
        WorkRow.source["kind"].astext == "chat",
        WorkRow.delivery["mode"].astext == "none",
        WorkRow.delivery["state"].astext == "none",
    )


async def _verified(db, w, user):
    if not w or not w.source.get("messages") or not w.source.get("reader"):
        return None
    if w.source["reader"] != await grants.reader(db, user.subject_id, user.id):
        return None
    if not await service.current(db, w):
        return None
    ref = w.progress.get("verified")
    if not ref or ref != w.progress.get("latest"):
        return None
    result = await service.artifact(db, w, ref)
    if not result or not service.satisfies(w, result):
        return None
    return result


@router.get("/sessions/{sid}/saved-results")
async def listing(
    sid: str, auth: CurrentAuth, db: DbSession, settings: SettingsDep, invitations_only: bool = False,
):
    actor, user = settings.actor_id, auth.user
    win = await service.private(db, actor, user.subject_id, sid)
    if not win or win.channel != "web":
        raise not_found("没有可取阅的作品")
    items = []
    async for edition, message, expires in invitation.readings(db, settings, user, sid, utcnow()):
        items.append(dict(
            id=edition.work.id, revision=edition.work.revision, ref=edition.draft.seq,
            title=message.text, at=message.created_at, invitation=edition.event.seq,
            grant=edition.grant, message_id=message.id, expires_at=expires,
        ))
    if invitations_only:
        return items
    rows = await db.scalars(
        _eligible(actor, user.subject_id, sid).order_by(WorkRow.updated_at.desc())
    )
    for w in rows:
        ev = await _verified(db, w, user)
        if ev:
            items.append(
                dict(id=w.id, title=w.objective[:96], ref=ev.seq, revision=w.revision, at=ev.at)
            )
    return items


@router.get("/sessions/{sid}/saved-results/{wid}/{revision}/{ref}")
async def read(
    sid: str,
    wid: str,
    revision: int,
    ref: int,
    auth: CurrentAuth,
    db: DbSession,
    settings: SettingsDep,
    grant: str | None = None,
):
    user = auth.user
    if grant is not None:
        now = utcnow()
        async for edition, message, _ in invitation.readings(
            db, settings, user, sid, now, target=(wid, revision, ref, grant),
        ):
            body = edition.draft.data["body"]
            result = {"body": body, "ref": edition.draft.seq}
            if quote := await invitation_context.last_quote(db, message, user.subject_id, body, now):
                result["last_quote"], result["last_quote_message_id"] = quote
            if edition.bookmark:
                result["bookmark"] = edition.bookmark
            return result
        raise not_found("作品不可用或版本已变化")
    w = await db.scalar(
        _eligible(settings.actor_id, user.subject_id, sid)
        .where(WorkRow.id == wid, WorkRow.revision == revision)
        .with_for_update(read=True)
    )
    ev = await _verified(db, w, user)
    if not ev or ev.seq != ref:
        raise not_found("作品不可用或版本已变化")
    return {"body": ev.data["body"], "ref": ev.seq}


@router.put("/sessions/{sid}/saved-results/{wid}/{revision}/{ref}/bookmark")
async def bookmark(
    sid: str, wid: str, revision: int, ref: int, grant: str,
    change: invitation.BookmarkChange, auth: OwnerWrite, db: DbSession, settings: SettingsDep,
):
    async for edition, _, _ in invitation.readings(
        db, settings, auth.user, sid, utcnow(), target=(wid, revision, ref, grant), write=True,
    ):
        try:
            await invitation.set_bookmark(db, edition, change)
        except service.Conflict as exc:
            raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
        except ValueError as exc:
            raise invalid(str(exc)) from exc
        return {"bookmark": change.bookmark}
    raise not_found("作品不可用或版本已变化")


async def _trial(db, settings, user, sid, target, *, command=None, cancel=None):
    now = utcnow()
    async for edition, message, expires in invitation.readings(
        db, settings, user, sid, now, target=target, write=bool(command or cancel),
    ):
        now = utcnow()
        if expires <= now:
            break
        try:
            if cancel:
                return await trial.withdraw(db, user, edition, cancel)
            if command:
                return await trial.allow(db, settings, user, edition, message, expires, now, command)
            return await trial.inspect(db, settings, user, edition, message, now)
        except service.Conflict as exc:
            raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    raise not_found("本次取阅不可用或稿件已变化")


_TRIAL = "/sessions/{sid}/saved-results/{wid}/{revision}/{ref}/trial"


@router.get(_TRIAL)
async def read_trial(
    sid: str, wid: str, revision: int, ref: int, grant: str,
    auth: CurrentAuth, db: DbSession, settings: SettingsDep,
):
    return await _trial(db, settings, auth.user, sid, (wid, revision, ref, grant))


@router.post(_TRIAL, status_code=202)
async def allow_trial(
    sid: str, wid: str, revision: int, ref: int, grant: str,
    command: trial.Approval, auth: OwnerWrite, db: DbSession, settings: SettingsDep,
):
    return await _trial(db, settings, auth.user, sid, (wid, revision, ref, grant), command=command)


@router.delete(_TRIAL + "/{trial_id}")
async def cancel_trial(
    sid: str, wid: str, revision: int, ref: int, grant: str, trial_id: str,
    auth: OwnerWriteAction, db: DbSession, settings: SettingsDep,
):
    return await _trial(db, settings, auth.user, sid, (wid, revision, ref, grant), cancel=trial_id)


@router.post("/sessions/{sid}/saved-results/{wid}/{revision}/{ref}/withdraw")
async def withdraw(
    sid: str,
    wid: str,
    revision: int,
    ref: int,
    auth: SameOriginWrite,
    db: DbSession,
    settings: SettingsDep,
    grant: str | None = None,
):
    user = auth.user
    if grant is not None:
        async for edition, _, _ in invitation.readings(
            db, settings, user, sid, utcnow(), target=(wid, revision, ref, grant), write=True,
        ):
            if await invitation.withdraw(db, edition.work, grant):
                return {"withdrawn": True}
        raise not_found("作品不可用或版本已变化")
    w = await db.scalar(
        _eligible(settings.actor_id, user.subject_id, sid)
        .where(WorkRow.id == wid, WorkRow.revision == revision)
        .with_for_update()
    )
    ev = await _verified(db, w, user)
    if not ev or ev.seq != ref:
        raise not_found("作品不可用或版本已变化")
    w.source = {**w.source, "reader": None}
    service.record(db, w, "read_withdrawn", {"ref": ref})
    return {"withdrawn": True}
