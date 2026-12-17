"""Revision-bound, subject-owned views of private experiences."""

from __future__ import annotations

import base64
import hmac
import json
from datetime import datetime
from typing import Literal

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ling.api.deps import CurrentAuth, DbSession
from ling.api.errors import LingError
from ling.api.guards import SameOriginWrite
from ling.contracts.v1 import ErrorCode
from ling.domains.memory import gist_library as library
from ling.domains.memory.forget_source import forget_source
from ling.domains.memory.gist_proposal import validate_proposal
from ling.infra.gist_privacy import available_batch
from ling.infra.models import MemoryEpisode, MemoryGist, MemoryGistBatch, Message, utcnow
from ling.infra.security import load_signing_root_key, new_id
from ling.settings.service import published_memory_policy

router = APIRouter(prefix="/memory/gists", tags=["memory"])


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


def _missing() -> LingError:
    return LingError(ErrorCode.not_found, "这段经历已不可用", status_code=404)


async def _current(
    db: DbSession, subject: str, key: str, revision: int, *, lock: bool = False,
) -> tuple[MemoryGist, MemoryGistBatch]:
    result = await library.find(db, subject, await published_memory_policy(db), key, lock=lock)
    if not result:
        raise _missing()
    if result[1].version != revision:
        raise LingError(ErrorCode.conflict, "这段经历已变更，请重新打开", status_code=409)
    return result


@router.get("")
async def index(
    auth: CurrentAuth, session: DbSession, response: Response, request: Request,
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=2147483647),
    q: str = Query("", max_length=200), cursor: str | None = Query(None, max_length=512),
    start: datetime | None = Query(None, alias="from"), end: datetime | None = Query(None, alias="to"),
) -> dict:
    from ling.api.routes.memory_graph import disable_memory_read_jit

    _private(response)
    policy = await published_memory_policy(session)
    if policy.gist_mode != "active":
        raise _missing()
    await disable_memory_read_jit(session)
    subject = auth.user.subject_id
    zone = await library.display_zone(session, subject)
    if start and start.tzinfo is None:
        start = start.replace(tzinfo=zone)
    if end and end.tzinfo is None:
        end = end.replace(tzinfo=zone)
    if start and end and start >= end:
        raise LingError(ErrorCode.invalid_request, "结束时间需要晚于开始时间", status_code=422)
    # Bind the continuation to the reader and filters. The sort key carries
    # an exact timestamp, while the ordinary library discloses only the day.
    scope = await library.paging_scope(session, subject)
    filters = json.dumps(
        [auth.user.id, subject, scope, policy.max_retention_days, zone.key, q.strip(), start, end], default=str,
    ).encode()
    through = utcnow()
    key = hmac.digest(load_signing_root_key(request.app.state.settings), b"ling:gists:page:v2:" + filters, "sha256")
    cipher = Fernet(base64.urlsafe_b64encode(key))

    def encode(at: datetime, item_id: str) -> str:
        return cipher.encrypt(f"{through.isoformat()}|{at.isoformat()}|{item_id}".encode()).decode()

    after = None
    if cursor is not None:
        try:
            if offset:
                raise ValueError
            token = cursor.encode("ascii")
            if base64.urlsafe_b64encode(base64.urlsafe_b64decode(token)) != token:
                raise ValueError
            first, stamp, last_id = cipher.decrypt(token).decode().split("|", 2)
            through = datetime.fromisoformat(first)
            after = (datetime.fromisoformat(stamp), last_id)
        except (ValueError, InvalidToken):
            raise LingError(ErrorCode.invalid_request, "翻页位置已失效，请从头浏览", status_code=422) from None
    return await library.page(
        session, subject, policy, limit=limit, offset=offset, query=q.strip(), start=start, end=end,
        through=through, after=after, cursor=encode,
    )


class Consolidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["history", "retry"]


@router.post("/refresh")
async def refresh(body: Consolidate, auth: SameOriginWrite, session: DbSession) -> dict:
    policy = await published_memory_policy(session)
    if not policy.can_consolidate:
        raise _missing()
    operation = library.retry_pending if body.action == "retry" else library.prepare_history
    return {"queued": await operation(session, auth.user.subject_id, policy)}


class Scan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["start", "pause", "resume", "cancel"]
    run: str | None = None


@router.get("/history")
async def preview_history(auth: CurrentAuth, session: DbSession, response: Response) -> dict:
    from ling.domains.memory.gist_history import preview

    _private(response)
    policy = await published_memory_policy(session)
    if policy.gist_mode not in {"active", "shadow"}:
        raise _missing()
    return await preview(session, auth.user.subject_id, policy)


@router.post("/history")
async def history(body: Scan, auth: SameOriginWrite, session: DbSession) -> dict:
    from ling.domains.memory.gist_history import control

    if body.action in {"start", "resume"} and not (await published_memory_policy(session)).can_consolidate:
        raise _missing()
    result = await control(session, auth.user.subject_id, body.action, body.run)
    if result is None:
        raise _missing()
    return result


@router.get("/{key}")
async def detail(
    key: str, auth: CurrentAuth, session: DbSession, response: Response, revision: int = Query(ge=1),
) -> dict:
    _private(response)
    item, batch = await _current(session, auth.user.subject_id, key, revision)
    return await library.detail(
        session, auth.user.subject_id, await published_memory_policy(session), item, batch,
    )


@router.get("/{key}/source/{position}")
async def original(
    key: str, position: int, auth: CurrentAuth, session: DbSession, response: Response,
    revision: int = Query(ge=1),
) -> dict:
    _private(response)
    item, batch = await _current(session, auth.user.subject_id, key, revision)
    refs = library.references(item)
    if not 0 <= position < len(refs):
        raise _missing()
    message = await session.scalar(select(Message).where(
        Message.id == refs[position], Message.window_id == batch.window_id,
        available_batch(), MemoryGistBatch.id == batch.id, MemoryGistBatch.version == revision,
    ).select_from(Message).join(MemoryGistBatch, MemoryGistBatch.window_id == Message.window_id))
    if not message:
        raise _missing()
    return {"role": message.role, "text": message.text, "at": message.created_at.isoformat()}


class Retain(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    revision: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=120)
    gist: str = Field(min_length=1, max_length=240)
    ticket: str | None = Field(None, pattern=r"^[0-9]{1,12}\.[0-9a-f]{64}$")


@router.post("/{key}/retain")
async def only_gist(
    key: str, body: Retain, auth: SameOriginWrite, session: DbSession, response: Response, request: Request,
) -> dict:
    from ling.domains.memory.gist_retain import retain

    _private(response)
    item, batch = await _current(session, auth.user.subject_id, key, body.revision, lock=True)
    policy = await published_memory_policy(session)
    result = await retain(
        session, item, batch, body.title, body.gist, body.ticket, policy.max_retention_days,
        user_id=auth.user.id, signing_key=load_signing_root_key(request.app.state.settings),
    )
    if result is None:
        raise _invalid()
    return result


class Preview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["remove", "forget"]
    position: int | None = Field(None, ge=0, le=255)
    revision: int = Field(ge=1)


@router.post("/{key}/impact")
async def preview_change(
    key: str, body: Preview, auth: SameOriginWrite, session: DbSession, request: Request, response: Response,
) -> dict:
    from ling.domains.memory.gist_retain import impact

    _private(response)
    item, batch = await _current(session, auth.user.subject_id, key, body.revision, lock=True)
    result = await impact(
        session, item, batch, action=body.action, position=body.position, user_id=auth.user.id,
        signing_key=load_signing_root_key(request.app.state.settings),
        retention_days=(await published_memory_policy(session)).max_retention_days,
    )
    if result is None:
        raise _invalid()
    return result.review


class Piece(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=120)
    gist: str = Field(min_length=1, max_length=240)
    sources: list[int] = Field(min_length=1, max_length=256)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    revision: int = Field(ge=1)
    action: Literal["correct", "mute", "resume", "remove", "split", "forget"]
    title: str | None = Field(None, min_length=1, max_length=120)
    gist: str | None = Field(None, min_length=1, max_length=240)
    position: int | None = Field(None, ge=0, le=255)
    pieces: list[Piece] | None = Field(None, min_length=2, max_length=8)
    ticket: str | None = Field(None, pattern=r"^[0-9]{1,12}\.[0-9a-f]{64}$")


def _invalid() -> LingError:
    return LingError(ErrorCode.invalid_request, "请核对大意与所选来源", status_code=422)


@router.post("/{key}")
async def change(key: str, body: Change, auth: SameOriginWrite, session: DbSession, request: Request) -> dict:
    subject = auth.user.subject_id
    item, batch = await _current(session, subject, key, body.revision, lock=True)
    refs = library.references(item)
    messages = {m.id: m for m in await session.scalars(select(Message).where(Message.id.in_(refs)))}
    if set(refs) != messages.keys():
        raise _missing()
    if body.action in {"forget", "remove"}:
        from ling.domains.memory.gist_retain import impact

        if not body.ticket or not await impact(
            session, item, batch, action=body.action, position=body.position, ticket=body.ticket,
            user_id=auth.user.id, signing_key=load_signing_root_key(request.app.state.settings),
            retention_days=(await published_memory_policy(session)).max_retention_days,
        ):
            raise LingError(ErrorCode.invalid_request, "请重新预览影响，再确认操作", status_code=422)
    if batch.kind == "period" and body.action == "split":
        raise _invalid()
    if body.action == "forget":
        if body.position is None or body.position >= len(refs):
            raise _invalid()
        msg = messages[refs[body.position]]
        episode = await session.scalar(select(MemoryEpisode.id).where(
            MemoryEpisode.subject_id == subject, MemoryEpisode.window_id == batch.window_id,
            MemoryEpisode.source_message_id == msg.id, MemoryEpisode.archived_at.is_(None),
        ))
        if not episode or not await forget_source(session, subject_id=subject, memory_id=episode):
            raise _missing()
        return {"forgotten": True}
    from ling.domains.memory.gist_decisions import remember_decision

    await remember_decision(session, item, batch, body.action, refs)
    if batch.kind == "confirmed" and body.action == "correct":
        if not body.title or not body.gist:
            raise _invalid()
        item.title, item.gist = body.title, body.gist
    elif body.action in {"correct", "split"}:
        pieces = body.pieces
        if body.action == "correct" and body.title and body.gist:
            pieces = [Piece(title=body.title, gist=body.gist, sources=list(range(len(refs))))]
        elif body.action != "split" or not pieces:
            raise _invalid()
        for piece in pieces:
            if any(i < 0 or i >= len(refs) for i in piece.sources):
                raise _invalid()
            ids = [refs[i] for i in piece.sources]
            try:
                validate_proposal({"recent": None, "events": [{
                    "previous": None, "title": {"text": piece.title, "refs": ids},
                    "gist": [{"text": piece.gist, "refs": ids}], "detail": None,
                }]}, {mid: messages[mid].text for mid in ids}, set())
            except ValueError:
                raise _invalid() from None
            target = item if body.action == "correct" else MemoryGist(
                id=new_id("gist"), batch_id=batch.id, muted=item.muted,
            )
            target.title, target.gist = piece.title, piece.gist
            target.edited, target.detail = True, None
            target.mentioned_at = max(messages[mid].created_at for mid in ids)
            relation = item.evidence.get("relationship")
            links = {
                k: item.evidence[k] for k in ("events", "since")
                if k in item.evidence and body.action == "correct"
            }
            target.evidence = {"title": ids, "gist": [ids], "detail": [], **links}
            if relation and batch.kind == "period":
                target.evidence["relationship"] = relation
            session.add(target)
    if body.action in {"mute", "resume"}:
        item.muted = body.action == "mute"
    from ling.domains.memory.gist_store import invalidate_periods, queue_period, withdraw_shares

    await invalidate_periods(session, batch)
    if body.action in {"remove", "split"}:
        await withdraw_shares(session, MemoryGist.id == item.id, erase=True)
        await session.delete(item)
    # Keep coverage to prevent a replay or a history import from undoing the user's choice.
    batch.version += 1
    batch.processed = batch.version
    batch.recent = batch.recent_until = None
    batch.sealed = True
    if (await published_memory_policy(session)).can_consolidate:
        await queue_period(session, batch)
    return {"revision": batch.version}
