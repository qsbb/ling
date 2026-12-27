"""Revision-bound, subject-owned views of private experiences."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ling.api.deps import ConfigDep, CurrentAuth, DbSession
from ling.api.errors import LingError
from ling.api.guards import SameOriginWrite
from ling.api.routes import memory_paging
from ling.contracts.v1 import ErrorCode
from ling.domains.memory import archive_model
from ling.domains.memory import gist_library as library
from ling.domains.memory.gist_proposal import validate_proposal
from ling.infra.gist_privacy import available_batch
from ling.infra.models import MemoryEpisode, MemoryGist, MemoryGistBatch, MemoryRow, Message
from ling.infra.security import load_signing_root_key, new_id
from ling.kernel.forget_source import apply_source_forget, forget_source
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
    q: str = Query("", max_length=200), cursor: str | None = Query(None, max_length=4096),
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
    if cursor is not None and offset:
        raise memory_paging.expired()
    page = await memory_paging.position(
        request, session, auth, policy, view="library", token=cursor,
        start=start, end=end, zone=zone.key, query=q.strip(),
    )
    return await library.page(
        session, subject, policy, limit=limit, offset=offset, query=q.strip(), start=start, end=end,
        through=page.through, after=page.after, cursor=page.cursor,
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
    scope: Literal["all", "messages", "imports"] = "all"
    window_id: str | None = Field(None, min_length=1, max_length=64)
    model_ref: str | None = Field(None, min_length=64, max_length=64)
    scope_ref: str | None = Field(None, min_length=64, max_length=64)
    allow_model_transfer: bool = Field(False, strict=True)


async def _approved(config: ConfigDep, ref: str | None, allow: bool) -> dict[str, str]:
    if not allow:
        raise LingError(ErrorCode.forbidden, "请先确认整理模型和发送范围", status_code=403)
    model = archive_model.destination(await config.effective())
    if not model or model["model_ref"] != ref:
        raise LingError(ErrorCode.conflict, "整理模型已变更，请重新核对接收方", status_code=409)
    return model


@router.get("/history")
async def preview_history(
    auth: CurrentAuth, session: DbSession, response: Response, config: ConfigDep,
    window_id: str | None = Query(None, min_length=1, max_length=64),
) -> dict:
    from ling.domains.memory.gist_history import preview

    _private(response)
    policy = await published_memory_policy(session)
    if policy.gist_mode not in {"active", "shadow"}:
        raise _missing()
    return await preview(
        session, auth.user.subject_id, policy, window_id, model=archive_model.destination(await config.effective()),
    )


@router.post("/history")
async def history(body: Scan, auth: SameOriginWrite, session: DbSession, config: ConfigDep) -> dict:
    from ling.domains.memory.gist_history import control

    policy = await published_memory_policy(session)
    if body.action in {"start", "resume"} and not policy.can_consolidate:
        raise _missing()
    if body.model_ref or body.allow_model_transfer or body.scope_ref:
        if body.action != "start" or not body.window_id or body.scope == "messages":
            raise LingError(ErrorCode.invalid_request, "请选择接续导入记录的私聊", status_code=422)
        await _approved(config, body.model_ref, body.allow_model_transfer)
    result = await control(
        session, auth.user.subject_id, body.action, body.run, scope=body.scope, window_id=body.window_id,
        model_ref=body.model_ref, scope_ref=body.scope_ref, policy=policy,
    )
    if result is None:
        if body.model_ref:
            raise LingError(ErrorCode.conflict, "可整理的旧摘要已变化，请重新核对", status_code=409)
        raise _missing()
    return result


@router.get("/imports/{key}")
async def imported(
    key: str, auth: CurrentAuth, session: DbSession, config: ConfigDep, response: Response,
    window_id: str | None = Query(None, min_length=1, max_length=64),
) -> dict:
    from ling.domains.memory.archive_inspector import inspect

    _private(response)
    result = await inspect(
        session, auth.user.subject_id, await published_memory_policy(session),
        key, window_id, archive_model.destination(await config.effective()),
    )
    if not result:
        raise _missing()
    return result


class ProjectImport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    window_id: str = Field(min_length=1, max_length=64)
    scope_ref: str = Field(min_length=64, max_length=64)
    model_ref: str | None = Field(None, min_length=64, max_length=64)
    allow_model_transfer: bool = False


@router.post("/imports/{key}")
async def project_import(
    key: str, body: ProjectImport, auth: SameOriginWrite, session: DbSession, config: ConfigDep, response: Response,
) -> dict:
    from ling.domains.memory.archive_inspector import project_one

    _private(response)
    model = None
    if body.model_ref or body.allow_model_transfer:
        model = await _approved(config, body.model_ref, body.allow_model_transfer)
    result = await project_one(
        session, auth.user.subject_id, await published_memory_policy(session),
        key, body.window_id, body.scope_ref, model,
    )
    if not result:
        raise LingError(ErrorCode.conflict, "记忆或整理范围已变化，请刷新后核对", status_code=409)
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


@router.get("/{key}/review")
async def comparison_options(
    key: str, auth: CurrentAuth, session: DbSession, config: ConfigDep, response: Response,
    revision: int = Query(ge=1), q: str = Query("", max_length=200), limit: int = Query(50, ge=1, le=200),
) -> dict:
    from ling.domains.memory.archive_review import candidates

    _private(response)
    policy = await published_memory_policy(session)
    if policy.gist_mode != "active" or not policy.can_consolidate:
        raise _missing()
    model = archive_model.destination(await config.effective())
    options = await candidates(
        session, auth.user.subject_id, policy.max_retention_days, key, revision, q.strip(), limit,
        model["model_ref"] if model else None,
    )
    if options is None:
        raise _missing()
    return {"items": options, "model": model}


class Compare(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=1)
    other_id: str = Field(min_length=1, max_length=64)
    other_revision: int = Field(ge=1)
    model_ref: str = Field(min_length=64, max_length=64)
    allow_model_transfer: bool = False


@router.post("/{key}/review")
async def compare(key: str, body: Compare, auth: SameOriginWrite, session: DbSession, config: ConfigDep) -> dict:
    from ling.domains.memory.archive_review import submit

    policy = await published_memory_policy(session)
    if policy.gist_mode != "active" or not policy.can_consolidate:
        raise _missing()
    await _approved(config, body.model_ref, body.allow_model_transfer)
    result = await submit(
        session, auth.user.subject_id, policy.max_retention_days,
        {key: body.revision, body.other_id: body.other_revision}, body.model_ref,
    )
    if not result:
        raise LingError(
            ErrorCode.conflict, "请选择同一私聊中仍可使用、来源独立的两段经历，至少一段来自导入",
            status_code=409,
        )
    return result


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
    if refs[position] in batch.import_ids:
        source = await session.scalar(select(MemoryRow).join(
            MemoryGistBatch, MemoryGistBatch.subject_id == MemoryRow.subject_id,
        ).where(
            MemoryRow.id == refs[position], MemoryGistBatch.id == batch.id,
            MemoryGistBatch.version == revision, available_batch(
                retention_days=(await published_memory_policy(session)).max_retention_days,
            ),
        ))
        if not source:
            raise _missing()
        return {
            "role": "archive", "text": source.text, "at": source.created_at.isoformat(),
            "memory_id": source.id, "corrected": bool(source.supersedes),
            "source": (source.import_source or {}).get("source"),
            "span": item.evidence.get("span") if not item.edited else None,
        }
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
        withdraw=apply_source_forget,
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
    action: Literal["correct", "mute", "resume", "remove", "split", "forget", "unmerge"]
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
    if body.action == "unmerge":
        originals = await library.related_events(session, subject, await published_memory_policy(session), item, batch)
        if not library.can_unmerge(item, batch, originals):
            raise _invalid()
    refs = library.references(item)
    messages: dict[str, Message | MemoryRow] = {
        m.id: m for m in await session.scalars(select(Message).where(Message.id.in_(set(refs) & set(batch.message_ids))))
    }
    if batch.import_ids:
        messages.update({r.id: r for r in await session.scalars(select(MemoryRow).where(
            MemoryRow.id.in_(set(refs) & set(batch.import_ids)), MemoryRow.subject_id == subject,
        ))})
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
        if isinstance(msg, MemoryRow):
            if not await forget_source(session, subject_id=subject, memory_id=msg.id):
                raise _missing()
            return {"forgotten": True}
        episode = await session.scalar(select(MemoryEpisode.id).where(
            MemoryEpisode.subject_id == subject, MemoryEpisode.window_id == batch.window_id,
            MemoryEpisode.source_message_id == msg.id, MemoryEpisode.archived_at.is_(None),
        ))
        if not episode or not await forget_source(session, subject_id=subject, memory_id=episode):
            raise _missing()
        return {"forgotten": True}
    from ling.domains.memory.gist_decisions import remember_decision
    from ling.domains.memory.gist_links import cues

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
            target.cues = cues(piece.title, piece.gist)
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
    if body.action in {"remove", "split", "unmerge"}:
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
