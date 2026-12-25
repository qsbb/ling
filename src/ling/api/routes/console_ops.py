"""Operator console. The browser never chooses a SQL expression or executable."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from datetime import timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import Field
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.api.deps import CurrentAuth, DbSession, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWriteAction
from ling.api.routes.logs import LOG_VIEWER_ROLES, LogKind, LogLevel
from ling.api.routes.ops import collect_status
from ling.contracts.v1 import ErrorCode, StrictModel
from ling.domains.conversation.service import visible_to_model
from ling.infra.db import database_timing
from ling.infra.models import (
    AttentionCursorRow,
    ConnectorInstance,
    ConsoleEvent,
    ConsoleMaintenance,
    Message,
    OneBotRecoveryReceiver,
    Window,
    utcnow,
)
from ling.kernel.visibility import GROUP_VISIBILITY
from ling.logging_setup import LEVEL_ORDER
from ling.ops import diagnostics as diag
from ling.ops.turn_telemetry import TURN_TELEMETRY_FILENAME, TurnTelemetryStore

router = APIRouter(tags=["console"])
Filter = Annotated[str | None, Query(min_length=1, max_length=128)]


def _viewer(auth: CurrentAuth) -> None:
    if auth.user.role not in LOG_VIEWER_ROLES:
        raise LingError(ErrorCode.forbidden, "只有所有者或管理员可以排查消息", status_code=403)


@router.get("/logs/events")
async def events(
    session: DbSession,
    auth: CurrentAuth,
    after: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    kind: LogKind | None = None,
    level: LogLevel | None = None,
    logger: Filter = None,
    q: Filter = None,
    trace_id: Filter = None,
    turn_id: Filter = None,
    session_id: Filter = None,
) -> dict[str, Any]:
    _viewer(auth)
    visible = () if auth.user.role == "owner" else (ConsoleEvent.owner_only.is_(False),)
    oldest, latest = (
        await session.execute(select(func.min(ConsoleEvent.cursor), func.max(ConsoleEvent.cursor)).where(*visible))
    ).one()
    latest = latest or 0
    gap = after is not None and (after > latest or bool(oldest and after < oldest - 1))
    if after is not None and after > latest:
        after = None
    query = select(ConsoleEvent).where(*visible, ConsoleEvent.cursor <= latest)
    if after is not None:
        query = query.where(ConsoleEvent.cursor > after)
    value = ConsoleEvent.payload
    for key, exact in (
        ("trace_id", trace_id),
        ("turn_id", turn_id),
        ("session_id", session_id),
        ("kind", kind),
    ):
        if exact:
            query = query.where(value[key].as_string() == exact)
    if level:
        query = query.where(ConsoleEvent.levelno >= LEVEL_ORDER[level])
    if logger:
        query = query.where(value["logger"].as_string().startswith(logger, autoescape=True))
    if q:
        query = query.where(
            value["message"].as_string().icontains(q, autoescape=True)
            | value["event_name"].as_string().icontains(q, autoescape=True)
        )
    order = ConsoleEvent.cursor.asc() if after is not None else ConsoleEvent.cursor.desc()
    rows = list(await session.scalars(query.order_by(order).limit(limit + 1)))
    more = after is not None and len(rows) > limit
    rows = rows[:limit]
    if after is None:
        rows.reverse()
    cursor = rows[-1].cursor if more else latest
    gap = gap or any(r.payload.get("event_name") == "archive_gap" for r in rows)
    # A lost batch has no trace or logger to match a filter. Signal the gap
    # when the client's cursor crosses it, even on an empty filtered page.
    if (
        not gap
        and after is not None
        and cursor > after
        and any((trace_id, turn_id, session_id, logger, kind, level, q))
    ):
        gap = bool(
            await session.scalar(
                select(ConsoleEvent.cursor)
                .where(
                    *visible, ConsoleEvent.cursor > after,
                    ConsoleEvent.cursor <= cursor,
                    value["event_name"].as_string() == "archive_gap",
                )
                .limit(1)
            )
        )
    return dict(
        items=[dict(r.payload, cursor=r.cursor) for r in rows],
        cursor=cursor,
        has_more=more,
        gap=gap,
    )


_PHASES = (
    "turn_id",
    "created_at",
    "channel",
    "model_id",
    "recall_ms",
    "compile_ms",
    "llm_ms",
    "delivery_ms",
    "total_ms",
    "ttft_ms",
    "first_delivery_ms",
    "reply_wait_ms",
    "floor_wait_ms",
    "first_delta_ms",
    "last_delivery_ms",
    "parts_sent",
    "parts_total",
    "attempt",
    "recall_status",
    "delivery_status",
)


@router.get("/logs/performance")
async def performance(
    auth: CurrentAuth,
    settings: SettingsDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    turn_id: Filter = None,
) -> dict[str, Any]:
    _viewer(auth)
    store = TurnTelemetryStore(settings.data_dir / TURN_TELEMETRY_FILENAME)
    records = await asyncio.to_thread(store.list_recent, store.max_entries)
    return {
        "items": [
            {key: row.get(key) for key in _PHASES}
            for row in records
            if not turn_id or row.get("turn_id") == turn_id
        ][:limit]
    }


_ACTION = "ensure_cursor"
_TITLE = "补建群聊查看计划"
_TTL = timedelta(minutes=5)
_TITLES = {
    "outbox_pending": "后台处理积压",
    "outbox_dead": "连续失败的后台事件",
    "stuck_turns": "长时间未结束的对话",
    "backup_age_hours": "备份新鲜度",
    "disk_free_gb": "磁盘可用空间",
}


def _eligible(actor: str) -> Any:
    return select(Window.id).where(
        Window.actor_id == actor,
        Window.visibility == GROUP_VISIBILITY,
        Window.contact_unavailable_reason.is_(None),
        Window.archived.is_(False),
        ~select(AttentionCursorRow.window_id)
        .where(AttentionCursorRow.window_id == Window.id)
        .exists(),
        select(Message.id).where(Message.window_id == Window.id, *_unread()).exists(),
    )


def _unread() -> tuple[Any, ...]:
    # Rebuild time-sensitive source permissions on every check, including confirmation.
    return (
        Message.role == "user",
        Message.attention_state == "unseen",
        Message.handled_reason.is_distinct_from("media_only_no_turn"),
        Message.retracted_at.is_(None),
        visible_to_model(),
    )


@router.get("/maintenance/overview")
async def overview(request: Request, session: DbSession, auth: OwnerAuth, settings: SettingsDep) -> dict[str, Any]:
    status = await collect_status(session, data_dir=settings.data_dir)
    checks: list[dict[str, Any]] = []
    for item in status["items"]:
        name = item["name"]
        value = item["value"]
        unit = {"backup_age_hours": " 小时", "disk_free_gb": " GB"}.get(name, " 条")
        state = {"ok": "ok", "warn": "warning", "critical": "critical"}.get(
            item["severity"], "unknown"
        )
        checks.append(
            dict(
                id=name,
                title=_TITLES.get(name, name),
                status="unknown" if value is None else state,
                detail="没有可用记录" if value is None else f"{value}{unit}",
                advice=item["action"] or "无需处理",
                action=None,
                target=None,
                href="/settings/backup-restore"
                if name == "backup_age_hours"
                else "/logs?view=events",
            )
        )
    # A paused receiver leaves no unread messages and consequently cannot be
    # detected by a cursor check. Never suggest enabling an unbound account.
    from ling.api.routes.onebot_intake import intake_status, reverse_status

    receivers = await session.scalars(
        select(OneBotRecoveryReceiver)
        # A legacy default receiver can predate the connector instance row.
        .outerjoin(
            ConnectorInstance,
            (ConnectorInstance.scope == "onebot")
            & (ConnectorInstance.instance_id == OneBotRecoveryReceiver.instance_id),
        )
        .where(
            OneBotRecoveryReceiver.actor_id == settings.actor_id,
            OneBotRecoveryReceiver.owner_subject_id == auth.user.subject_id,
            ConnectorInstance.enabled.is_not(False),
            ConnectorInstance.deleted_at.is_(None),
        )
        .order_by(OneBotRecoveryReceiver.instance_id)
    )
    for row in receivers:
        instance = row.instance_id
        intake = await intake_status(request.app, session, row, reverse_status(request.app, instance, row))
        stage = intake["state"]
        if stage not in {"paused", "syncing", "reconnect", "unverified", "locked"}:
            continue
        titles = {
            "paused": "OneBot 群消息接收已暂停", "syncing": "群消息接收等待服务同步",
            "reconnect": "群消息等待反向连接", "unverified": "群接收账号待核对",
            "locked": "群消息接收已由部署方停用",
        }
        legacy = stage == "paused" and not intake["managed"] and intake["issue"] == "service_unavailable"
        checks.append(
            dict(
                id=f"onebot_{stage}_{instance}",
                title=titles[stage],
                status="warning",
                detail=f"实例 {instance} 的群消息需要检查。私聊不受影响。",
                advice=("请核对 API 与 Worker 的 LING_ONEBOT_RECOVERY_INSTANCES 和服务状态。"
                        if legacy else "在渠道与设备中检查当前连接和接收状态。"),
                action=None,
                target=None,
                href="/extensions" if legacy else f"/settings/connectors?intake={instance}",
            )
        )
    targets = list(
        await session.scalars(_eligible(settings.actor_id).order_by(Window.id).limit(20))
    )
    for target in targets:
        checks.append(
            dict(
                id="cursor_" + target,
                title="群聊有未读消息，缺少查看计划",
                status="warning",
                detail=f"窗口 {target} 尚未进入调度",
                advice="可等待后台自动调度，或预检后立即补建。",
                action=_ACTION,
                target=target,
                href=None,
            )
        )
    if not targets:
        checks.append(
            dict(
                id="cursor",
                title="群聊查看计划",
                status="ok",
                detail="未发现缺少计划的活跃未读群聊",
                advice="无需处理",
                action=None,
                target=None,
                href=None,
            )
        )
    return dict(
        checks=checks, checked_at=status["checked_at"], diagnostics=True,
        database_timing=database_timing().summary(),
    )


class Plan(StrictModel):
    action: Literal["ensure_cursor"]
    target: str = Field(min_length=1, max_length=64)


class Confirmation(StrictModel):
    token: str = Field(pattern=r"^[a-f0-9]{48}$")


def _stale() -> LingError:
    return LingError(
        ErrorCode.conflict,
        "预检已过期或该群的查看计划、未读消息已改变，请重新检查。",
        status_code=409,
    )


async def _snapshot(
    session: AsyncSession, actor: str, target: str, *, lock: bool
) -> tuple[str, int]:
    query = _eligible(actor).where(Window.id == target)
    if not await session.scalar(query.with_for_update() if lock else query):
        raise _stale()
    unread = select(Message.id).where(Message.window_id == target, *_unread()).order_by(Message.id)
    ids = list(await session.scalars(unread.with_for_update() if lock else unread))
    if not ids:
        raise _stale()
    return hashlib.sha256(repr(ids).encode()).hexdigest(), len(ids)


@router.post("/maintenance/preview")
async def preview(
    plan: Plan, session: DbSession, auth: OwnerWriteAction, settings: SettingsDep
) -> dict[str, Any]:
    snapshot, count = await _snapshot(session, settings.actor_id, plan.target, lock=False)
    now = utcnow()
    await session.execute(
        delete(ConsoleMaintenance).where(
            ConsoleMaintenance.status == "preview", ConsoleMaintenance.created_at < now - _TTL
        )
    )
    token = secrets.token_hex(24)
    session.add(
        ConsoleMaintenance(
            id=token,
            owner=auth.user.id,
            target=plan.target,
            snapshot=snapshot,
            created_at=now,
            status="preview",
            detail="",
        )
    )
    return dict(
        token=token,
        title=_TITLE,
        expires_at=(now + _TTL).isoformat(),
        impact=f"仅为窗口 {plan.target} 新建一条查看计划，保留 {count} 条未读。"
        "后台可以立即开始判断，可能产生回复。",
    )


def _task(row: ConsoleMaintenance) -> dict[str, Any]:
    return dict(
        id=row.id,
        operator=row.owner,
        title=_TITLE,
        action=_ACTION,
        target=row.target,
        status=row.status,
        created_at=row.created_at.isoformat(),
        detail=row.detail,
    )


async def _verify(session: AsyncSession, row: ConsoleMaintenance) -> dict[str, Any]:
    cursor = await session.get(AttentionCursorRow, row.target, populate_existing=True)
    if cursor is None:
        row.status, row.detail = "failed", "未找到查看计划，请重新检查。"
    else:
        row.status, row.detail = "verified", "已核实查看计划存在。是否查看或回复由角色决定。"
    diag.record(
        "maintenance", "ensure_cursor", "succeeded" if cursor is not None else "failed",
        stage="verify", code="cursor_present" if cursor is not None else "cursor_missing",
        run_id=diag.digest_ref("ensure_cursor:" + row.id), owner_only=True,
    )
    return _task(row)


@router.post("/maintenance/tasks")
async def execute(
    body: Confirmation, session: DbSession, auth: OwnerWriteAction, settings: SettingsDep
) -> dict[str, Any]:
    row = await session.get(ConsoleMaintenance, body.token, with_for_update=True)
    if row is None or row.owner != auth.user.id:
        raise _stale()
    if row.status != "preview":
        return _task(row)
    if row.created_at + _TTL <= utcnow():
        raise _stale()
    snapshot, _ = await _snapshot(session, settings.actor_id, row.target, lock=True)
    if row.snapshot != snapshot:
        raise _stale()
    inserted = await session.scalar(
        insert(AttentionCursorRow)
        .values(window_id=row.target, next_due_at=utcnow(), last_sequence=0)
        .on_conflict_do_nothing()
        .returning(AttentionCursorRow.window_id)
    )
    if not inserted:
        raise _stale()
    row.created_at = utcnow()
    return await _verify(session, row)


@router.get("/maintenance/tasks")
async def history(session: DbSession, auth: OwnerAuth) -> dict[str, Any]:
    rows = await session.scalars(
        select(ConsoleMaintenance)
        .where(ConsoleMaintenance.status != "preview")
        .order_by(ConsoleMaintenance.created_at.desc())
        .limit(100)
    )
    return {"items": [_task(row) for row in rows]}


@router.post("/maintenance/tasks/{task_id}/verify")
async def verify(task_id: str, session: DbSession, auth: OwnerWriteAction) -> dict[str, Any]:
    row = await session.get(ConsoleMaintenance, task_id, with_for_update=True)
    if not row or row.status == "preview":
        raise LingError(ErrorCode.not_found, "未找到维护任务", status_code=404)
    return await _verify(session, row)


@router.get("/logs/model-calls")
async def model_calls(
    auth: CurrentAuth,
    session: DbSession,
    entry_id: Filter = None,
    reference: Filter = None,
    message_id: Filter = None,
    attempt: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    """Read recorded facts only. Missing evidence must not be rebuilt from today's settings."""
    from ling.inbound_diagnostics import recent_inbound
    from ling.infra.models import InboundDiagnostic, ModelCallEvidence, ProactiveOpportunity

    _viewer(auth)
    call = ModelCallEvidence
    query = select(call).where(call.created_at >= utcnow() - timedelta(days=14))
    direct_links: set[str] | None = None
    if entry_id:
        entry = await session.get(InboundDiagnostic, entry_id)
        if not entry:
            return {"items": []}
        trace = await recent_inbound(session, 1, entry_id=entry_id)
        links = {phase["turn_id"] for phase in entry.phases if phase.get("turn_id")}
        links.update(
            item["current"]["turn_id"] for item in trace["items"] if item["current"].get("turn_id")
        )
        if entry.message_id:
            links.add(entry.message_id)
        query = query.where(call.reference.in_(links) | call.sources.overlap(list(links)))
        direct_links = links
    if message_id:
        message = await session.get(Message, message_id)
        if message is None or message.retracted_at or message.recovery_record_only:
            return {"items": []}
        keys = [message.id, *([message.turn_id] if message.turn_id else [])]
        query = query.where(call.reference.in_(keys) | call.sources.overlap([message.id]))
        direct_links = set(keys) if direct_links is None else direct_links.intersection(keys)
        if message.role == "actor" and message.turn_id:
            query = query.where(call.attempt == message.attempt)
    if reference:
        query = query.where(call.reference == reference)
    if attempt:
        query = query.where(call.attempt == attempt)
    rows = list(await session.scalars(query.order_by(call.created_at.desc(), call.id.desc()).limit(limit)))
    if not rows:
        return {"items": []}
    refs = {row.reference for row in rows}
    opportunities = dict((await session.execute(select(
        ProactiveOpportunity.id, ProactiveOpportunity.delivery_state,
    ).where(ProactiveOpportunity.id.in_(refs)))).tuples().all())
    messages = (await session.execute(select(
        Message.turn_id, Message.attempt, Message.delivery_confirmed_at, Window.channel,
    ).join(Window, Message.window_id == Window.id).where(
        Message.turn_id.in_(refs), Message.role == "actor", Message.state == "completed",
        Message.retracted_at.is_(None), Message.recalled_at.is_(None),
    ))).all()
    receipts = {
        (turn, number): "web_visible" if channel == "web" else "confirmed"
        for turn, number, confirmed, channel in messages if channel == "web" or confirmed
    }
    items = []
    for row in rows:
        delivery = row.delivery
        if row.kind in {"proactive", "contact_choice"}:
            delivery = opportunities.get(row.reference)
        elif row.kind in {"decision", "reply", "combined", "group_reply", "group_choice"}:
            delivery = delivery or receipts.get((row.reference, row.attempt))
        # A shared selection call concerns every candidate, but the resulting
        # reply belongs only to its selected message and turn.
        if direct_links is not None and row.kind == "group_choice" and row.reference not in direct_links:
            delivery = None
        items.append({
            "id": row.id, "created_at": row.created_at, "reference": row.reference,
            "purpose": row.kind, "attempt": row.attempt, "delivery": delivery, **row.data,
        })
    return {"items": items}
