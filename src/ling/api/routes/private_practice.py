"""Owner-scoped one-shot private study tasks; no chat or publication route."""
from __future__ import annotations

import hmac
from datetime import UTC, datetime, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Response
from pydantic import (
    UUID4,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
)
from sqlalchemy import select

from ling.api.deps import AuthContext, DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.contracts.private_study import StudyOptions, StudyRetry, StudyView
from ling.contracts.v1 import ErrorCode
from ling.domains.private_study import Notebook, previous_method
from ling.infra.models import User, utcnow
from ling.infra.private_practice import PrivatePracticeRow
from ling.kernel import private_practice as practice
from ling.kernel import private_study

router = APIRouter(prefix="/private-practice", tags=["private-practice"])
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Excerpt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]


class SourceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: ShortText
    excerpt: Excerpt


class ProposalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID4
    title: ShortText
    timezone: str = Field(min_length=1, max_length=64)
    begins_at: AwareDatetime
    ends_at: AwareDatetime
    sources: list[SourceInput] = Field(max_length=2)
    study: StudyOptions | None = None


class ApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    allow_model_to_read_supplied_public_excerpts: StrictBool
    allow_private_study: StrictBool = False


class PrivatePracticeView(BaseModel):
    id: str
    state: str
    title: str
    timezone: str
    begins_at: datetime
    ends_at: datetime
    scheduled_at: datetime | None
    granted_at: datetime | None
    finished_at: datetime | None
    source_labels_and_hashes: list[dict[str, str]]
    proposal_sha256: str | None
    artifact_text: str | None
    artifact_sha256: str | None
    error_code: str | None
    study: StudyView | None


def _conflict(detail: str, message: str) -> LingError:
    return LingError(ErrorCode.conflict, message, status_code=409, detail=detail)


def _invalid(detail: str, message: str) -> LingError:
    return LingError(ErrorCode.invalid_request, message, status_code=422, detail=detail)


def _private_response(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _view(row: PrivatePracticeRow) -> PrivatePracticeView:
    zone = ZoneInfo(row.timezone)
    study = Notebook.model_validate(row.study).view(row) if row.study else None
    invalid = bool(study and row.state == "verified" and study.stage != "done")
    running = row.state == "scheduled" and row.lease_until and row.lease_until > utcnow()
    return PrivatePracticeView(
        id=row.id,
        state="failed" if invalid else "running" if running else row.state,
        title=row.title, timezone=row.timezone,
        begins_at=row.begins_at.astimezone(zone), ends_at=row.ends_at.astimezone(zone),
        scheduled_at=row.scheduled_at.astimezone(zone) if row.scheduled_at else None,
        granted_at=row.granted_at, finished_at=row.finished_at,
        source_labels_and_hashes=[{k: v for k, v in s.items() if k != "excerpt"} for s in row.sources],
        proposal_sha256=practice.approval_digest(row) if row.state in {"proposed", "scheduled"} else None,
        artifact_text=None if invalid else row.artifact, artifact_sha256=row.artifact_sha256,
        error_code="receipt_changed" if invalid else row.error_code, study=study,
    )


def _scoped(actor_id: str, user: AuthContext) -> tuple:
    return (
        PrivatePracticeRow.actor_id == actor_id, PrivatePracticeRow.owner_id == user.user.id,
        PrivatePracticeRow.subject_id == user.user.subject_id,
    )


async def _read(session: DbSession, settings: SettingsDep, auth: AuthContext,
                task_id: UUID4, *, lock: bool = False) -> PrivatePracticeRow:
    query = select(PrivatePracticeRow).where(
        PrivatePracticeRow.id == str(task_id), *_scoped(settings.actor_id, auth),
    )
    row = await session.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise not_found("找不到这项私有练习")
    return row


def _validated_window(body: ProposalInput) -> tuple[datetime, datetime]:
    try:
        zone = ZoneInfo(body.timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise _invalid("invalid_timezone", "请使用 IANA 时区，例如 Asia/Shanghai") from exc
    for timestamp in (body.begins_at, body.ends_at):
        local = timestamp.astimezone(zone)
        if (
            local.replace(tzinfo=None) != timestamp.replace(tzinfo=None)
            or local.utcoffset() != timestamp.utcoffset() or timestamp.second or timestamp.microsecond
        ):
            raise _invalid("wall_clock_mismatch", "请提供与时区相符的当地分钟和 UTC 偏移")
    if any("\n" in t or "\r" in t or any(ord(c) < 32 for c in t)
           for t in (body.title, *(s.label for s in body.sources))):
        raise _invalid("invalid_label", "目标和材料名须为纯文本单行")
    if any(any(ord(c) < 32 and c not in "\n\r\t" for c in s.excerpt) for s in body.sources):
        raise _invalid("invalid_excerpt", "材料须为纯文本")
    begin = body.begins_at.astimezone(UTC)
    end = body.ends_at.astimezone(UTC)
    if not practice.MIN_WINDOW <= end - begin <= practice.MAX_WINDOW:
        raise _invalid("invalid_window", "窗口应为 5 分钟至 8 小时")
    return begin, end


@router.post("", status_code=201)
async def propose(body: ProposalInput, response: Response, auth: OwnerWrite,
                  session: DbSession, settings: SettingsDep) -> PrivatePracticeView:
    _private_response(response)
    begin, end = _validated_window(body)
    task_id = str(body.request_id)
    sources = [
        {"id": f"S{i}", "label": s.label, "excerpt": s.excerpt, "sha256": practice.sha256(s.excerpt)}
        for i, s in enumerate(body.sources, 1)
    ]
    book = Notebook.new(body.study) if body.study else None
    if book and book.previous:
        previous = await previous_method(
            session, book.previous, actor=settings.actor_id, owner=auth.user.id, subject=auth.user.subject_id,
        )
        if not previous:
            raise not_found("这份研习成果不可用，请重新选择")
        sources.append({
            "id": "P1", "label": f"上次做法 · {previous[0].title}", "sha256": practice.sha256(previous[1]),
        })
    if not sources:
        raise _invalid("source_required", "请至少提供一份材料")
    fingerprint = practice.request_digest(body.title, body.timezone, begin, end, sources, book)
    # One outstanding task per owner. Lock the stable owner row rather than an empty result.
    owner = await session.get(User, auth.user.id, with_for_update=True)
    if owner is None or owner.disabled or owner.role != "owner" or owner.subject_id != auth.user.subject_id:
        raise _conflict("authorization_withdrawn", "所有者权限已变更")
    prior = await session.get(PrivatePracticeRow, task_id)
    if prior is not None:
        if (prior.owner_id, prior.subject_id, prior.actor_id) != (
            auth.user.id, auth.user.subject_id, settings.actor_id,
        ):
            raise not_found("找不到这项私有练习")
        if prior.fingerprint != fingerprint:
            raise _conflict("request_id_conflict", "同一编号不能改写任务")
        return _view(prior)
    now = utcnow()
    if not now + timedelta(minutes=2) <= begin or end > now + timedelta(days=7):
        raise _invalid("invalid_window", "开始至少两分钟后，结束最晚七天后")
    if practice.emergency_stopped(settings):
        raise _conflict("emergency_stop", "全局工具急停已开启")
    current = await session.scalar(select(PrivatePracticeRow.id).where(
        *_scoped(settings.actor_id, auth), PrivatePracticeRow.state.in_(practice.ACTIVE_STATES),
        PrivatePracticeRow.ends_at > now,
    ).limit(1))
    if current is not None:
        raise _conflict("practice_in_progress", "请先完成或撤销现有练习")
    row = PrivatePracticeRow(
        id=task_id, owner_id=auth.user.id, subject_id=auth.user.subject_id,
        actor_id=settings.actor_id, title=body.title, timezone=body.timezone, begins_at=begin,
        ends_at=end, fingerprint=fingerprint, sources=sources, state="proposing", created_at=now,
        study=book.model_dump(mode="json", exclude_none=True) if book else None,
    )
    session.add(row)
    practice.enqueue(session, row, phase=private_study.PLAN if book else "plan", available_at=now, now=now)
    practice.enqueue(session, row, phase="expire", available_at=end, now=now)
    await session.commit()
    return _view(row)


@router.get("")
async def list_practices(response: Response, auth: OwnerAuth, session: DbSession,
                         settings: SettingsDep) -> list[PrivatePracticeView]:
    _private_response(response)
    rows = await session.scalars(select(PrivatePracticeRow).where(
        *_scoped(settings.actor_id, auth),
    ).order_by(PrivatePracticeRow.created_at.desc(), PrivatePracticeRow.id).limit(20))
    return [_view(row) for row in rows]


@router.get("/{task_id}")
async def read_practice(task_id: UUID4, response: Response, auth: OwnerAuth, session: DbSession,
                        settings: SettingsDep) -> PrivatePracticeView:
    _private_response(response)
    return _view(await _read(session, settings, auth, task_id))


@router.post("/{task_id}/approve")
async def approve(task_id: UUID4, body: ApprovalInput, response: Response, auth: OwnerWrite,
                  session: DbSession, settings: SettingsDep) -> PrivatePracticeView:
    _private_response(response)
    row = await _read(session, settings, auth, task_id, lock=True)
    if not body.allow_model_to_read_supplied_public_excerpts:
        raise _invalid("approval_required", "必须单独批准模型读取本次提供的公开摘录")
    if body.allow_private_study != (row.study is not None):
        raise _invalid("study_approval_required", "请核对练习方式、所选材料和用途，再批准这一项")
    if row.state not in {"proposed", "scheduled"} or row.scheduled_at is None:
        raise _conflict("not_proposed", "这项练习没有可批准的提案")
    if not hmac.compare_digest(body.proposal_sha256, practice.approval_digest(row)):
        raise _conflict("proposal_changed", "请刷新并检查原提案再批准")
    if row.state == "scheduled":
        return _view(row)
    now = utcnow()
    if now >= row.scheduled_at or practice.emergency_stopped(settings):
        raise _conflict("approval_unavailable", "选定时刻已过或全局工具急停已开启")
    row.state, row.granted_at = "scheduled", now
    if row.study is not None:
        book = Notebook.model_validate(row.study)
        book.grant, book.due = body.proposal_sha256, row.scheduled_at
        private_study.schedule(session, row, book, now)
    else:
        practice.enqueue(session, row, phase="note", available_at=row.scheduled_at, now=now)
    await session.commit()
    return _view(row)


@router.post("/{task_id}/retry")
async def retry(task_id: UUID4, body: StudyRetry, response: Response, auth: OwnerWrite,
                session: DbSession, settings: SettingsDep) -> PrivatePracticeView:
    _private_response(response)
    row = await _read(session, settings, auth, task_id, lock=True)
    now = utcnow()
    if (
        row.state != "scheduled" or not row.study or now >= row.ends_at or practice.emergency_stopped(settings)
        or row.error_code not in {"model_unavailable", "invalid_model_output"}
        or body.step != row.study["step"]
    ):
        raise _conflict("retry_unavailable", "步骤已变化、窗口已过或全局急停已开启，请刷新后核对")
    book = Notebook.model_validate(row.study)
    book.due = now
    private_study.schedule(session, row, book, now)
    await session.commit()
    return _view(row)


@router.post("/{task_id}/revoke")
async def revoke(task_id: UUID4, response: Response, auth: OwnerWriteAction, session: DbSession,
                 settings: SettingsDep) -> PrivatePracticeView:
    _private_response(response)
    row = await _read(session, settings, auth, task_id, lock=True)
    if row.state in practice.ACTIVE_STATES:
        practice.finish(row, "cancelled", utcnow(), code="owner_revoked")
        await session.commit()
    return _view(row)
