"""Live receiver authority and durable arbitration at the ordinary group ingress."""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.channels import connector_for_instance
from ling.config import Settings
from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    OneBotRecoveryRoute,
    Window,
)
from ling.kernel.onebot_intake import admits, agreement, enabled_instances, peers, worker_cutover

# Non-protocol target: the existing background workers cannot turn it back into a QQ group.
PREFIX = "lqp_"



def spellings(mid: str) -> tuple[str, ...]:
    """v11 accepts signed decimal IDs. Look up legacy padded forms using existing indexes."""
    value = int(mid)
    digits = str(abs(value))
    signs = ("-", "") if value == 0 else ("-",) if value < 0 else ("",)
    return tuple(s + digits.zfill(n) for s in signs for n in range(len(digits), 33 - len(s)))


@dataclass
class Pilot:
    app: Any
    connector: Any
    instance: str
    account: str
    group: str
    epoch: int
    socket_active: Callable[[], bool]
    receipt_id: str = ""
    open: bool = True

    @property
    def target(self) -> str:
        return f"{self.connector.instance_id}:group:{self.group}"

    def current(self) -> bool:
        matches = getattr(self.connector, "recovery_header_matches", None)
        return (self.open and self.socket_active()
                and self.instance in enabled_instances(self.app)
                and connector_for_instance(self.app, "onebot", self.instance) is self.connector
                and getattr(self.connector, "_ling_runtime_active", True) is not False
                and callable(matches) and matches(self.account))

    async def valid(self) -> bool:
        from ling.kernel.onebot_recovery import _account_digest

        if not self.current():
            return False
        async with session_scope() as db:
            status = await db.scalar(select(OneBotRecoveryInput.status).where(
                OneBotRecoveryInput.id == self.receipt_id,
            ))
            bound = await db.get(OneBotRecoveryReceiver, (self.app.state.settings.actor_id, self.instance))
            if (bound is not None and bound.intake_enabled is not None
                    and not agreement(await peers(db, bound.actor_id), self.app.state.settings, bound).ready):
                return False
            matches = (bound is not None and bound.epoch == self.epoch
                       and bound.account_digest == _account_digest(self.account))
        return (status == "ordinary_claimed" and matches and bound is not None
                and admits(self.app, bound, live=True) and self.current())


# Only the immediate inbound task holds this authority. Inherited tasks see open=False after return.
dispatch: ContextVar[Pilot | None] = ContextVar("onebot_group_pilot_dispatch", default=None)


async def retire_previous_connection(
    db: AsyncSession, window: Window, settings: Settings,
) -> None:
    """Only a verified replacement connection can retire pending ordinary inputs.

    A temporary loss of quorum, an offline connector or missing evidence must not
    consume unread messages. Never change direct turns or focused follow-ups.
    """
    from ling.infra.group_claims import eligible_for_group_poll
    from ling.kernel.visibility import GROUP_VISIBILITY, group_id_from_window_ref

    instance = window.origin_instance_id
    if window.channel != "onebot" or window.visibility != GROUP_VISIBILITY or not instance:
        return
    if window.trusted_instance_key != ("onebot", instance):
        return
    group = group_id_from_window_ref(window.platform_reference)
    if not group or instance in settings.onebot_intake_locked:
        return
    receiver = await db.get(OneBotRecoveryReceiver, (window.actor_id, instance), populate_existing=True)
    if receiver is None or (receiver.intake_enabled is not None and not (
        receiver.intake_enabled and receiver.intake_live and receiver.intake_since
    )):
        return
    since = await worker_cutover(db, receiver, settings)
    if since is None:
        return
    previous = select(OneBotRecoveryInput.id).join(OneBotRecoveryRoute).where(
        OneBotRecoveryRoute.actor_id == window.actor_id,
        OneBotRecoveryRoute.instance_id == instance,
        OneBotRecoveryRoute.group_id == group,
        OneBotRecoveryRoute.epoch <= receiver.epoch,
        OneBotRecoveryInput.message_id == Message.id,
        OneBotRecoveryInput.status == "ordinary_claimed",
        OneBotRecoveryInput.received_at < since,
    ).exists()
    await db.execute(update(Message).where(
        Message.window_id == window.id, Message.role == "user",
        Message.attention_state == "unseen", Message.handled_as.is_(None),
        Message.handled_reason.is_(None), eligible_for_group_poll(),
        Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
        previous,
    ).values(
        # A prior viewport can already have shown a pending item as history.
        attention_state=case((Message.seen_at.is_(None), "missed"), else_="seen"),
        handled_as="missed", handled_reason="接收连接已更换，停止等待回复",
    ))


async def current_worker_source(db: Any, window: Window, message_id: str | None) -> bool:
    """Use the recorded origin after the live inbound task has handed off to attention."""
    from ling.kernel.visibility import group_id_from_window_ref

    instance = window.origin_instance_id
    if window.channel not in {"onebot", "qqbot"}:
        return True
    from ling.config import get_settings
    from ling.domains.attention.focused import FOCUSED_ACCOUNT_KEY
    from ling.infra.models import IdempotencyKey
    from ling.kernel.access import check_access
    from ling.settings.connector_overrides import current_access_snapshot

    settings = get_settings()
    if window.channel == "onebot" and settings.onebot_intake_locked and (
        instance is None or instance in settings.onebot_intake_locked
    ):
        return False
    bound = (await db.get(OneBotRecoveryReceiver, (window.actor_id, instance), populate_existing=True)
             if window.channel == "onebot" and instance else None)
    if bound is None:
        access = await current_access_snapshot(db, settings=settings)
        if access.mode == "off":
            return True
        sender = await db.scalar(select(IdempotencyKey.result_ref).join(
            Message, Message.id == IdempotencyKey.key,
        ).where(Message.id == message_id, Message.window_id == window.id,
                Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
                IdempotencyKey.scope == FOCUSED_ACCOUNT_KEY))
        group = group_id_from_window_ref(window.platform_reference)
        return bool(sender and group and check_access(
            sender, mode=access.mode, allow_list=access.allow_list,
            group_id=group, allow_groups=access.allow_groups,
        ).allowed)
    if bound.intake_enabled is not None and (
        not bound.intake_enabled or not bound.intake_live or not bound.intake_since
    ):
        return False
    if not message_id or window.archived:
        return False
    since = await worker_cutover(db, bound, settings)
    if since is None:
        return False
    group = group_id_from_window_ref(window.platform_reference)
    sender = await db.scalar(select(IdempotencyKey.result_ref).join(
        OneBotRecoveryInput, OneBotRecoveryInput.message_id == IdempotencyKey.key,
    ).join(OneBotRecoveryRoute).join(Message, Message.id == OneBotRecoveryInput.message_id)
        .where(OneBotRecoveryRoute.actor_id == window.actor_id,
               OneBotRecoveryRoute.instance_id == instance, OneBotRecoveryRoute.epoch == bound.epoch,
               OneBotRecoveryRoute.group_id == group, OneBotRecoveryInput.status == "ordinary_claimed",
               OneBotRecoveryInput.received_at >= since,
               Message.id == message_id, Message.window_id == window.id, Message.retracted_at.is_(None),
               Message.memory_hidden_at.is_(None), IdempotencyKey.scope == FOCUSED_ACCOUNT_KEY).limit(1))
    if not sender or not group:
        return False
    access = await current_access_snapshot(db, settings=settings)
    return check_access(sender, mode=access.mode, allow_list=access.allow_list,
                        group_id=group, allow_groups=access.allow_groups).allowed


async def reserve(db: Any, route: Any, envelope: Any, pilot: Pilot, mid: str) -> dict[str, Any]:
    """Called only under the existing receiver lock after archive arbitration."""
    from ling.contracts.v1 import new_id
    from ling.domains.conversation.service import ConversationService
    from ling.infra.models import IdempotencyKey, utcnow
    from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE, recall_keys

    canonical = str(int(mid))
    scope = f"connector:onebot:{pilot.instance}"
    aliases = spellings(mid)
    namespace = pilot.connector.instance_id
    scopes = (scope, f"connector:{namespace}")
    already = await db.scalar(select(IdempotencyKey.id).where(or_(
        and_(IdempotencyKey.scope.in_(scopes),
             IdempotencyKey.key.in_([f"{pilot.account}:{alias}" for alias in aliases])),
        and_(IdempotencyKey.scope.in_([f"{s}:recall" for s in scopes]),
             IdempotencyKey.key.in_([
                 key for alias in aliases for key in recall_keys(
                     f"{namespace}:recall:{alias}", pilot.account, str(envelope.window_ref or ""),
                 )
             ])),
    )).limit(1))
    # A failed ordinary send may have released its event key, but the actual
    # message/withdrawal mapping still proves this is not a new notification.
    if not already:
        already = await db.scalar(select(IdempotencyKey.id)
            .join(Message, Message.id == IdempotencyKey.key).join(Window, Window.id == Message.window_id)
            .where(IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE, IdempotencyKey.result_ref.in_(aliases),
                   Window.actor_id == route.actor_id, Window.channel == "onebot",
                   or_(Window.connector_window_ref.in_((pilot.target, envelope.window_ref)),
                       and_(Window.connector_window_ref.is_(None), Window.title == envelope.window_ref))).limit(1))
    if already or await ConversationService(db).claim_event(scope=scope, key=f"{pilot.account}:{canonical}"):
        return {"accepted": True, "duplicate": True, "recovery": "receive_only",
                "status": "legacy_unconfirmed", "reply_attempted": False}
    record = OneBotRecoveryInput(
        id=new_id("qrecv"), route_id=route.id, platform_id=canonical,
        occurred_at=envelope.occurred_at, received_at=utcnow(), mentions_actor=envelope.mentions_actor,
        status="ordinary_claimed",
    )
    db.add(record)
    await db.flush()
    return {"accepted": True, "pilot_claim": record.id}
