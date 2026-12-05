"""An opt-in exception at the existing recovery/ordinary fork, not a second reply engine."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, or_, select

from ling.capabilities.channels import connector_for_instance
from ling.infra.db import session_scope
from ling.infra.models import OneBotRecoveryInput, OneBotRecoveryReceiver

# Non-protocol target: the existing background workers cannot turn it back into a QQ group.
PREFIX = "lqp_"


def window_target(instance: str, account: str, group: str) -> str:
    return PREFIX + hashlib.sha256(f"onebot/{instance}/{account}/{group}".encode()).hexdigest()[:24]


def configured(settings: Any, instance: str, account: str, group: str | None = None) -> int | None:
    """One reversible setting: management instance / expected self / group / UTC Unix cutover second."""
    parts = getattr(settings, "onebot_group_pilot", "").split("/")
    if (len(parts) != 4 or parts[:2] != [instance, account] or not instance
            or instance not in settings.onebot_recovery_instances
            or any(not p.isascii() or not p.isdecimal() or not 0 < len(p) <= 32
                   or p.startswith("0") for p in parts[1:])
            or (group is not None and group != parts[2])):
        return None
    return int(parts[3])


def eligible(payload: dict, *, cutover: int) -> bool:
    at = payload.get("time")
    # OneBot timestamps have seconds precision. The cutover second is ambiguous.
    now = int(time.time())
    return type(at) is int and cutover < at <= now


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
    cutover: int
    socket_active: Callable[[], bool]
    receipt_id: str = ""
    open: bool = True

    @property
    def target(self) -> str:
        return window_target(self.instance, self.account, self.group)

    def current(self) -> bool:
        matches = getattr(self.connector, "recovery_header_matches", None)
        return (self.open and self.socket_active()
                and configured(self.app.state.settings, self.instance, self.account, self.group) == self.cutover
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
            matches = (bound is not None and bound.epoch == self.epoch
                       and bound.account_digest == _account_digest(self.account))
        return status == "ordinary_claimed" and matches and self.current()


# Only the immediate inbound task holds this authority. Inherited tasks see open=False after return.
dispatch: ContextVar[Pilot | None] = ContextVar("onebot_group_pilot_dispatch", default=None)


async def reserve(db: Any, route: Any, envelope: Any, pilot: Pilot, mid: str) -> dict[str, Any]:
    """Called only under the existing receiver lock after archive arbitration."""
    from ling.contracts.v1 import new_id
    from ling.domains.conversation.service import ConversationService
    from ling.infra.models import IdempotencyKey, Message, Window, utcnow
    from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE

    canonical = str(int(mid))
    scope = f"connector:onebot:{pilot.instance}"
    aliases = spellings(mid)
    namespace = pilot.connector.instance_id
    scopes = (scope, f"connector:{namespace}")
    already = await db.scalar(select(IdempotencyKey.id).where(or_(
        and_(IdempotencyKey.scope.in_(scopes),
             IdempotencyKey.key.in_([f"{pilot.account}:{alias}" for alias in aliases])),
        and_(IdempotencyKey.scope.in_([f"{s}:recall" for s in scopes]),
             IdempotencyKey.key.in_([f"{namespace}:recall:{alias}" for alias in aliases])),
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
