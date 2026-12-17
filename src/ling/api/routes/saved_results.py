"""An authenticated pull of a final, save-only commission in its original chat."""

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select

from ling.api.deps import CurrentAuth, DbSession, SettingsDep
from ling.api.errors import not_found
from ling.api.guards import SameOriginWrite
from ling.domains.work import grants, service
from ling.infra.models import WorkRow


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
async def listing(sid: str, auth: CurrentAuth, db: DbSession, settings: SettingsDep):
    actor, user = settings.actor_id, auth.user
    win = await service.private(db, actor, user.subject_id, sid)
    if not win or win.channel != "web":
        raise not_found("没有可取阅的作品")
    items = []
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
):
    user = auth.user
    w = await db.scalar(
        _eligible(settings.actor_id, user.subject_id, sid)
        .where(WorkRow.id == wid, WorkRow.revision == revision)
        .with_for_update(read=True)
    )
    ev = await _verified(db, w, user)
    if not ev or ev.seq != ref:
        raise not_found("作品不可用或版本已变化")
    return {"body": ev.data["body"], "ref": ev.seq}


@router.post("/sessions/{sid}/saved-results/{wid}/{revision}/{ref}/withdraw")
async def withdraw(
    sid: str,
    wid: str,
    revision: int,
    ref: int,
    auth: SameOriginWrite,
    db: DbSession,
    settings: SettingsDep,
):
    user = auth.user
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
