"""Owner operations and bounded, content-free OneBot intake diagnostics."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select

from ling.api.deps import DbSession
from ling.api.errors import LingError
from ling.api.guards import OwnerWrite
from ling.contracts.v1 import ErrorCode
from ling.infra.models import ConnectorInstance, OneBotRecoveryInput, OneBotRecoveryRoute
from ling.infra.models import OneBotRecoveryReceiver as Receiver
from ling.kernel.onebot_intake import (
    admits,
    agreement,
    enabled_instances,
    peers,
    socket_server,
)
from ling.kernel.onebot_recovery import _active_owner, _lock_receiver
from ling.settings.service import published_group_reply_delivery_enabled

router = APIRouter()


def reverse_status(app: Any, instance: str, row: Receiver | None) -> dict | None:
    from connectors.onebot.ws_server import OneBotWsServer

    server = socket_server(app, instance)
    if not isinstance(server, OneBotWsServer):
        return None
    return server.recovery_status(
        scope=(app.state.settings.actor_id, instance), epoch=row.epoch if row else None,
        account_digest=row.account_digest if row else None,
    )


def _resume_live(row: Receiver, ws: dict | None) -> bool:
    """Explicit archive-only survives reconnects. A live preference still requires verification."""
    return row.intake_live if row.intake_live is not None else ws is not None


async def intake_status(app: Any, db: DbSession, row: Receiver, ws: dict | None) -> dict:
    settings = app.state.settings
    sync = agreement(await peers(db, row.actor_id), settings, row)
    managed = row.intake_enabled is not None
    requested = row.intake_enabled if managed else row.instance_id in settings.onebot_recovery_instances
    enabled = admits(app, row) and (not managed or sync.ready) and sync.issue != "locked"
    live = row.intake_live if managed else True
    verified = bool(ws and ws["normal_group_verified"])
    query = (
        select(OneBotRecoveryInput.received_at, OneBotRecoveryInput.status, OneBotRecoveryInput.message_id)
        .join(OneBotRecoveryRoute)
        .where(OneBotRecoveryRoute.actor_id == row.actor_id,
               OneBotRecoveryRoute.instance_id == row.instance_id,
               OneBotRecoveryRoute.epoch == row.epoch,
               or_(OneBotRecoveryInput.status.in_(["saved", "projected"]),
                   and_(OneBotRecoveryInput.status == "ordinary_claimed",
                        OneBotRecoveryInput.message_id.is_not(None))))
        .order_by(OneBotRecoveryInput.received_at.desc()).limit(1)
    )
    if row.intake_since:
        query = query.where(OneBotRecoveryInput.received_at >= row.intake_since)
    if ws and ws.get("connected_at"):
        query = query.where(OneBotRecoveryInput.received_at >= datetime.fromisoformat(ws["connected_at"]))
    event = (await db.execute(query)).first() if enabled else None
    if sync.issue == "locked":
        state = "locked"
    elif not requested:
        state = "paused"
    elif managed and not enabled:
        state = "syncing"
    elif ws is not None and not ws["current_binding"]["clients"]:
        state = "reconnect"
    elif ws is not None and live and not verified:
        state = "unverified"
    elif event is None:
        state = "waiting"
    else:
        state = "received" if event.status == "ordinary_claimed" else "archived"
    return {
        "requested": requested, "managed": managed, "revision": row.intake_revision, "enabled": enabled,
        "state": state, "api_applied": sync.api, "worker_applied": sync.worker,
        "issue": sync.issue, "can_change": sync.ready,
        "wants_live": live if requested else _resume_live(row, ws),
        "live": live and (managed or verified),
        "received_message_id": event.message_id if event and event.status == "ordinary_claimed" else None, "verified": verified,
        "group_reply_enabled": await published_group_reply_delivery_enabled(db),
        "received_at": event.received_at.isoformat() if event and state in {"received", "archived"} else None,
        "paused_count": row.paused_count,
        "paused_at": row.paused_at.isoformat() if row.paused_at else None,
    }


class IntakeChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_epoch: int = Field(ge=1)
    expected_revision: int = Field(ge=0)
    action: Literal["pause", "resume", "participate", "archive"]


@router.put("/instances/{instance_id}/recovery/intake")
async def change_intake(instance_id: str, body: IntakeChange, request: Request,
                        auth: OwnerWrite, session: DbSession) -> dict:
    app = request.app
    settings = app.state.settings
    actor = settings.actor_id
    await _lock_receiver(session, actor, instance_id)
    row = await session.get(Receiver, (actor, instance_id), populate_existing=True, with_for_update=True)
    instance = await session.get(ConnectorInstance, ("onebot", instance_id))
    if (row is None or row.owner_subject_id != auth.user.subject_id
            or not await _active_owner(session, row.owner_subject_id)
            or (instance is None and instance_id != "default")
            or (instance is not None and (not instance.enabled or instance.deleted_at is not None))):
        raise LingError(ErrorCode.not_found, "接收账号不可用，请重新检查连接", status_code=404)
    if row.epoch != body.expected_epoch or row.intake_revision != body.expected_revision:
        raise LingError(ErrorCode.conflict, "账号或设置已经变化，请重新检查", status_code=409)
    sync = agreement(await peers(session, actor), settings, row)
    if not sync.ready:
        raise LingError(ErrorCode.conflict, "接收服务与后台尚未确认相同的设置", status_code=409)
    ws = reverse_status(app, instance_id, row)
    verified = bool(ws and ws["normal_group_verified"])
    active = row.intake_enabled if row.intake_enabled is not None else instance_id in enabled_instances(app)
    if (body.action == "resume") == active:
        raise LingError(ErrorCode.conflict, "当前接收状态已变化，请重新检查", status_code=409)
    live = _resume_live(row, ws)
    if body.action == "participate":
        if not verified or not admits(app, row):
            raise LingError(ErrorCode.conflict, "请先核对反向连接与接收账号", status_code=409)
        live = True
    elif body.action == "archive":
        live = False
    row.intake_enabled = body.action != "pause"
    row.intake_live = live
    row.intake_revision += 1
    row.intake_since = None
    await session.flush()
    return {"revision": row.intake_revision, "epoch": row.epoch, "requested": row.intake_enabled}


async def participation_status(app: Any, db: DbSession, instance: str, intake: dict | None,
                               *, needs_binding: bool, ws: dict | None) -> dict:
    """Current authorization and the last observed outcome have independent lifetimes."""
    from ling.capabilities.channels import connector_for_instance
    from ling.inbound_diagnostics import recent_inbound
    from ling.infra.models import Message, Window
    from ling.settings.connector_overrides import current_access_snapshot

    settings = app.state.settings
    connector = connector_for_instance(app, "onebot", instance)
    account = getattr(connector, "configured_account_id", None)
    caps = connector.capabilities() if connector else None
    access = await current_access_snapshot(db, settings=settings)
    delivery = intake["group_reply_enabled"] if intake else await published_group_reply_delivery_enabled(db)
    state = (intake or {}).get("state")
    if instance in settings.onebot_intake_locked or state == "locked":
        mode = "locked"
    elif state in ("paused", "syncing"):
        mode = state
    elif not caps or not caps.enabled:
        mode = "offline"
    elif needs_binding:
        mode = "unbound"
    elif intake and not intake["wants_live"]:
        mode = "archive"
    elif state in ("unverified", "reconnect"):
        mode = state
    elif intake and not intake["verified"]:
        mode = "archive_transport"
    elif not caps.supports_group:
        mode = "unsupported"
    elif not delivery:
        mode = "muted"
    elif access.mode == "whitelist" and not (access.allow_groups or access.allow_list):
        mode = "no_scope"
    elif not intake and ws and not ws["clients"] and not getattr(connector, "recovery_http_signed", False):
        mode = "reconnect"
    else:
        mode = "choice"

    # Do not borrow evidence from a previous account, epoch, or unrelated private chat.
    last = None
    source = (intake or {}).get("received_message_id")
    if not intake and not needs_binding and account:
        source = await db.scalar(select(Message.id).join(Window).where(
            Window.actor_id == settings.actor_id, Window.origin_scope == "onebot",
            Window.origin_instance_id == instance, Window.platform_account_ref == account,
            Window.visibility == "group_scope", Window.archived.is_(False),
            Message.role == "user", Message.retracted_at.is_(None), Message.recovery_record_only.is_(False),
        ).order_by(Message.created_at.desc()).limit(1))
    if source:
        items = (await recent_inbound(db, 1, message_id=source))["items"]
        if items:
            current = items[0]["current"]
            last = {"status": current["status"], "reason": current["reason_label"]}
        else:
            last = {"status": "unknown", "reason": "已接收，暂无可核对的处理记录"}
    return {"mode": mode, "last": last}
