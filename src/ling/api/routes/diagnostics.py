"""Authorized keyset history over the same projection as the live console."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Response
from pydantic import AwareDatetime, BaseModel, Field, model_validator
from sqlalchemy import ColumnElement, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import aggregate_order_by, array_agg
from sqlalchemy.ext.asyncio import AsyncSession

from ling.api.deps import CurrentAuth, DbSession
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth
from ling.api.routes.logs import LOG_VIEWER_ROLES
from ling.contracts.v1 import ErrorCode
from ling.infra.models import ConsoleEvent as Event
from ling.logging_setup import LEVEL_ORDER
from ling.ops.diagnostics import CALL_ACTIONS, new_ref

router = APIRouter(tags=["console"])
Term = Annotated[str, Field(min_length=1, max_length=128)]
_EXACT = (
    "domain",
    "action",
    "code",
    "stage",
    "outcome",
    "task",
    "trace_id",
    "turn_id",
    "entry_id",
    "media_id",
    "run_id",
    "call_id",
    "provider_id",
    "model_id",
    "instance_id",
    "service_instance_id",
    "request_id",
    "attempt_id",
    "event_id",
    "connection_id",
    "profile",
)
_LINKS = (
    "event_id",
    "operation_id",
    "trace_id",
    "turn_id",
    "entry_id",
    "media_id",
    "run_id",
    "attempt_id",
    "call_id",
    "request_id",
    "connection_id",
    "service_instance_id",
    "provider_id",
    "model_id",
    "instance_id",
    "group",
)
_EXPORT = frozenset(
    (
        *_LINKS,
        "timestamp",
        "process",
        "domain",
        "action",
        "level",
        "message",
        "outcome",
        "stage",
        "code",
        "http_status",
        "duration_ms",
        "timeout_ms",
        "output_chars",
        "attempt",
        "retryable",
        "fallback",
        "called",
        "executed",
        "revision",
        "count",
        "parts_total",
        "parts_sent",
        "first_at",
        "occurrences",
        "affected",
        "next_retry_at",
        "download_recovered_at",
        "advice",
    )
)


class Filters(BaseModel):
    view: Literal["events", "calls", "tasks", "incidents"] = "events"
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    before: int | None = Field(default=None, gt=0, le=2**63 - 1)
    limit: int = Field(default=100, ge=1, le=500)
    service: Literal["api", "worker", "unknown"] | None = None
    level: Literal["info", "warning", "error"] | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)
    q: Term | None = None
    group: Term | None = None
    operation_id: Term | None = None
    domain: Term | None = None
    action: Term | None = None
    stage: Term | None = None
    outcome: Term | None = None
    code: Term | None = None
    task: Term | None = None
    profile: Term | None = None
    service_instance_id: Term | None = None
    instance_id: Term | None = None
    provider_id: Term | None = None
    model_id: Term | None = None
    trace_id: Term | None = None
    turn_id: Term | None = None
    entry_id: Term | None = None
    media_id: Term | None = None
    call_id: Term | None = None
    request_id: Term | None = None
    attempt_id: Term | None = None
    run_id: Term | None = None
    event_id: Term | None = None
    connection_id: Term | None = None

    @model_validator(mode="after")
    def ordered(self) -> Filters:
        if self.since and self.until and self.since >= self.until:
            raise ValueError("结束时间必须晚于开始时间")
        return self


def _anonymize(items: list[dict]) -> list[dict]:
    aliases: dict[str, str] = {}
    cleaned = []
    for item in items:
        row = {k: v for k, v in item.items() if k in _EXPORT}
        for key in _LINKS:
            if key in row:
                row[key] = aliases.setdefault(row[key], new_ref())
        cleaned.append(row)
    return cleaned


async def _page(db: AsyncSession, f: Filters, *, owner: bool) -> dict[str, Any]:
    p = Event.payload
    visible: list[ColumnElement[bool]] = [Event.diag_time.is_not(None)]
    if not owner:
        visible.append(Event.owner_only.is_(False))
    oldest, latest = (
        await db.execute(
            select(func.min(Event.diag_time), func.max(Event.diag_time)).where(*visible)
        )
    ).one()
    if f.since:
        visible.append(Event.diag_time >= f.since)
    if f.until:
        visible.append(Event.diag_time < f.until)
    # A lost batch cannot identify which operations it affected. Keep the warning
    # visible even after narrowing the search down to one otherwise empty result.
    missing = await db.scalar(
        select(Event.cursor)
        .where(
            *visible,
            p["event_name"].as_string() == "archive_gap",
        )
        .limit(1)
    )
    conditions = [*visible, p["domain"].as_string().is_not(None)]
    if f.view == "calls":
        conditions.append(p["action"].as_string().in_(CALL_ACTIONS))
    elif f.view == "tasks":
        conditions.append(p["action"].as_string() != "runtime")
        conditions.append(
            or_(
                p["run_id"].as_string().is_not(None),
                p["domain"].as_string().in_(("task", "service", "maintenance", "activity")),
            )
        )
    if f.group:
        conditions.append(Event.diag_group == f.group)
    if f.operation_id:
        conditions.append(Event.diag_operation == f.operation_id)
    if f.level:
        conditions.append(Event.levelno >= LEVEL_ORDER[f.level])
    if f.service:
        conditions.append(p["process"].as_string() == f.service)
    if f.http_status is not None:
        conditions.append(p["http_status"].as_string() == str(f.http_status))
    for key in _EXACT:
        if value := getattr(f, key):
            conditions.append(p[key].as_string() == value)
    if f.q:
        conditions.append(
            or_(
                *(
                    p[key].as_string().icontains(f.q, autoescape=True)
                    for key in (*_EXACT, "message", "operation_id", "http_status")
                )
            )
        )
    if f.view == "incidents":
        # Page groups, not the underlying occurrences. Never mix audience scopes.
        groups = (
            select(
                Event.diag_group,
                array_agg(
                    aggregate_order_by(Event.cursor, Event.diag_time.desc(), Event.cursor.desc())
                )[1].label("last"),
                func.min(Event.diag_time).label("first"),
                func.count().label("occurrences"),
                func.count(func.distinct(Event.diag_operation)).label("affected"),
            )
            .where(
                *conditions,
                Event.diag_group.is_not(None),
            )
            .group_by(Event.diag_group)
            .subquery()
        )
        query = select(Event, groups.c.first, groups.c.occurrences, groups.c.affected).join(
            groups,
            groups.c.last == Event.cursor,
        )
    else:
        query = select(Event).where(*conditions)
    if f.before is not None:
        # API and Worker flush independently. An earlier event can have a later
        # cursor, which is only a tie breaker for the history (live uses cursor).
        anchor = await db.scalar(select(Event.diag_time).where(*visible, Event.cursor == f.before))
        if anchor is None:
            return dict(items=[], before=None, gap=True, oldest=oldest, latest=latest)
        query = query.where(tuple_(Event.diag_time, Event.cursor) < (anchor, f.before))
    rows = (
        await db.execute(
            query.order_by(Event.diag_time.desc(), Event.cursor.desc()).limit(f.limit + 1)
        )
    ).all()
    # Only a later success for this exact item can resolve the representative
    # download. The group may include failures for other items or earlier runs.
    recovered = {}
    if f.view == "incidents" and owner and not missing:
        media_ids = {
            event.payload["media_id"] for event, *_ in rows[:f.limit]
            if event.owner_only and event.payload.get("action") == "download"
            and event.payload.get("media_id")
        }
        if media_ids:
            media_id = p["media_id"].as_string()
            success = p["outcome"].as_string() == "succeeded"
            last_ok = func.max(Event.diag_time).filter(success)
            last_failure = func.max(Event.diag_time).filter(~success)
            recovered = dict((await db.execute(
                select(media_id, last_ok).where(
                    *visible, Event.owner_only.is_(True), p["domain"].as_string() == "media",
                    p["action"].as_string() == "download", media_id.in_(media_ids),
                ).group_by(media_id).having(last_ok > last_failure)
            )).tuples().all())
    items = []
    for row in rows[: f.limit]:
        event = row[0]
        item = {
            k: v
            for k, v in event.payload.items()
            if k not in {"owner_only", "session_id", "attributes"}
        }
        item["cursor"] = event.cursor
        if f.view == "incidents":
            if event.owner_only and item.get("action") == "download" and item.get("media_id") in recovered:
                item.pop("next_retry_at", None)
                item.pop("retryable", None)
                item["download_recovered_at"] = recovered[item["media_id"]].isoformat()
                item["advice"] = "最近一项已重新下载，描述结果可在同一媒体的记录中核对。"
            item.update(
                group=event.diag_group,
                first_at=row.first,
                occurrences=row.occurrences,
                affected=row.affected,
            )
        items.append(item)
    return dict(
        items=items,
        before=items[-1]["cursor"] if len(rows) > f.limit else None,
        gap=bool(missing),
        oldest=oldest,
        latest=latest,
    )


@router.get("/logs/diagnostics")
async def history(
    filters: Annotated[Filters, Query()], session: DbSession, auth: CurrentAuth, response: Response
) -> dict:
    if auth.user.role not in LOG_VIEWER_ROLES:
        raise LingError(ErrorCode.forbidden, "没有诊断记录读取权限", status_code=403)
    response.headers["Cache-Control"] = "no-store"
    return await _page(session, filters, owner=auth.user.role == "owner")


@router.get("/logs/diagnostics/export")
async def export(
    filters: Annotated[Filters, Query()], session: DbSession, auth: OwnerAuth, response: Response
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    page = await _page(session, filters, owner=True)
    page["items"] = _anonymize(page["items"])
    return page
