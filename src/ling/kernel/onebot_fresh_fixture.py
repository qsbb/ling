"""Test-only proof of a fresh, receiver-bound OneBot group round trip.

There is intentionally no settings/env toggle, UI/HTTP setup, production model
resolver or NapCat egress implementation for this fixture.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ling.contracts.v1 import InteractionEnvelope, new_id
from ling.infra.db import session_scope
from ling.infra.models import (
    DEFAULT_INSTANCE_ID,
    IdempotencyKey,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    OneBotRecoveryRoute,
    utcnow,
)
from ling.kernel.access import check_access
from ling.kernel.onebot_recovery import _account_digest, _active_owner, _lock_receiver
from ling.settings.connector_fields import SCOPE_ACCESS
from ling.settings.connector_overrides import AccessSnapshot, current_access_snapshot
from ling.settings.connector_service import lock_instance_resources

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

FENCE_SCOPE = "onebot:fresh:fixture:send:v1"
_MAX_AGE = timedelta(seconds=20)
_SYNTH_DRAFT_SECONDS = 3
_SYNTH_SEND_SECONDS = 1
# Recovery archive accepts up to 32 characters; do not alter that stored
# contract for the fixture. Only one canonical decimal spelling may reply.
_MAX_PLATFORM_ID = 32
_CANONICAL_ID = re.compile(r"(?:0|-?[1-9][0-9]{0,31})")
_PUNCT = frozenset(" ，。！？、；！?，!,；")


@dataclass(frozen=True)
class Receiver:
    actor_id: str
    instance_id: str
    epoch: int
    account_digest: str
    group_id: str


class Draft(Protocol):
    async def __call__(self, message: str, /) -> str | None:
        """Decide whether to send one plain reply; None means voluntary silence."""


class SyntheticEgress(Protocol):
    async def accept_once(self, receiver: Receiver, nonce: str, body: str, /) -> bool:
        """Compare immutable receiver, consume nonce and accept as a single operation.

        True means accepted by that receiver's synthetic transport, not rendered or
        read by a QQ recipient. False means definitely not accepted. Exceptions or
        cancellations are ambiguous and must never retry the consumed nonce.
        """


@dataclass(frozen=True)
class FreshGroupFixture:
    receiver: Receiver
    cutover: datetime
    draft: Draft
    egress: SyntheticEgress


def _fixture(app: Any) -> FreshGroupFixture | None:
    settings = app.state.settings
    obj = getattr(app.state, "_onebot_fresh_group_fixture", None)
    if settings.env == "test" and settings.test_mode and isinstance(obj, FreshGroupFixture):
        return obj
    return None


def _plain(value: str, *, limit: int) -> str | None:
    value = value.strip()
    if not value or len(value) > limit or not all(ch.isalnum() or ch in _PUNCT for ch in value):
        return None
    # In this fixture no attachments, CQ/control syntax, domains, URLs or external
    # context can enter the model. This is not a general-purpose QQ text filter.
    return value


def _direct_text(payload: dict, account: str) -> str | None:
    parts = payload.get("message")
    if not isinstance(parts, list) or not 2 <= len(parts) <= 12:
        return None
    text = []
    mentions = 0
    for part in parts:
        if not isinstance(part, dict) or not isinstance(data := part.get("data"), dict):
            return None
        if part.get("type") == "at" and str(data.get("qq")) == account:
            mentions += 1
        elif part.get("type") == "text" and isinstance(chunk := data.get("text"), str) and len(chunk) <= 512:
            text.append(chunk)
        else:
            return None
    return _plain(" ".join(text), limit=512) if mentions == 1 else None


def _id_spellings(platform_id: str) -> tuple[str, ...]:
    """Exact, bounded candidates without coercing arbitrary strings from PostgreSQL."""
    digits = platform_id.removeprefix("-")
    signs = ("", "-") if platform_id == "0" else ("-",) if platform_id.startswith("-") else ("",)
    return tuple(
        f"{sign}{'0' * pad}{digits}"
        for sign in signs
        for pad in range(1 + _MAX_PLATFORM_ID - len(digits) - len(sign))
    )


def _fresh(cutover: datetime, occurred: datetime | None, received: datetime) -> bool:
    now = utcnow()
    return (occurred is not None and cutover < occurred <= received <= now and now - occurred <= _MAX_AGE)


async def _authorize(
    db: AsyncSession, app: Any, connector: Any, fixture: FreshGroupFixture,
    event_id: str, sender: str, verified_account: str, /,
) -> tuple[AccessSnapshot, str] | None:
    actor, instance, epoch, account, group = (
        fixture.receiver.actor_id, fixture.receiver.instance_id, fixture.receiver.epoch,
        fixture.receiver.account_digest, fixture.receiver.group_id,
    )
    settings = app.state.settings
    if (_fixture(app) is not fixture or actor != settings.actor_id
            or instance not in settings.onebot_recovery_instances
            or not getattr(connector, "_ling_runtime_active", True)):
        return None
    bound = await db.get(OneBotRecoveryReceiver, (actor, instance))
    if (bound is None or bound.epoch != epoch or bound.account_digest != account
            or not await _active_owner(db, bound.owner_subject_id)):
        return None
    row = (await db.execute(
        select(OneBotRecoveryInput, OneBotRecoveryRoute)
        .join(OneBotRecoveryRoute, OneBotRecoveryRoute.id == OneBotRecoveryInput.route_id)
        .where(OneBotRecoveryInput.id == event_id, OneBotRecoveryRoute.actor_id == actor,
               OneBotRecoveryRoute.instance_id == instance, OneBotRecoveryRoute.epoch == epoch,
               OneBotRecoveryRoute.group_id == group)
    )).first()
    if row is None:
        return None
    event, _ = row
    platform_id = event.platform_id
    if (event.status not in {"saved", "projected"} or not event.mentions_actor or platform_id is None
            or len(platform_id) > _MAX_PLATFORM_ID or not _CANONICAL_ID.fullmatch(platform_id)
            or not _fresh(max(fixture.cutover, bound.updated_at), event.occurred_at, event.received_at)):
        return None
    # Announce no freshness if a recognized old spelling was already archived,
    # withdrawn or claimed by the legacy parser, including across epochs/groups.
    # Allowing only canonical input is not sufficient for the padded-first case.
    aliases = _id_spellings(platform_id)
    if await db.scalar(
        select(OneBotRecoveryInput.id)
        .join(OneBotRecoveryRoute, OneBotRecoveryRoute.id == OneBotRecoveryInput.route_id)
        .where(OneBotRecoveryRoute.actor_id == actor, OneBotRecoveryRoute.instance_id == instance,
               OneBotRecoveryInput.id != event.id, OneBotRecoveryInput.platform_id.in_(aliases))
        .limit(1)
    ):
        return None
    if await db.scalar(select(IdempotencyKey.id).where(
        IdempotencyKey.scope == f"connector:onebot:{instance}",
        IdempotencyKey.key.in_([f"{verified_account}:{value}" for value in aliases]),
    ).limit(1)):
        return None
    snapshot = await current_access_snapshot(db, settings=settings)
    access = check_access(sender, mode=snapshot.mode, allow_list=snapshot.allow_list,
                          group_id=group, allow_groups=snapshot.allow_groups)
    return (snapshot, platform_id) if access.allowed or access.reply_when_addressed else None


async def after_fresh_receipt(
    app: Any, connector: Any, instance_id: str, payload: dict, envelope: InteractionEnvelope,
    *, account: str, group: str, connection_epoch: int | None, result: dict,
) -> None:
    """Only the one winning **realtime** response can reach the model, never replay/drain."""
    fixture = _fixture(app)
    if (fixture is None or connection_epoch is None or result.get("status") != "saved"
            or result.get("duplicate") or not result.get("stable_id") or not envelope.mentions_actor):
        return
    receiver = Receiver(app.state.settings.actor_id, instance_id, connection_epoch, _account_digest(account), group)
    if receiver != fixture.receiver or (message := _direct_text(payload, account)) is None:
        return
    sender = envelope.account_ref
    event_id = result.get("event_id")
    if not sender or not isinstance(event_id, str):
        return
    # Never return draft text, sender IDs or provider receipts to the platform ACK.
    try:
        async with session_scope() as db:
            admitted = await _authorize(db, app, connector, fixture, event_id, sender, account)
        if admitted is None:
            return
        async with asyncio.timeout(_SYNTH_DRAFT_SECONDS):
            draft = await fixture.draft(message)
        reply = _plain(draft, limit=256) if isinstance(draft, str) else None
        if reply is None:
            return
        nonce = hashlib.sha256(json.dumps(
            [receiver.actor_id, receiver.instance_id, receiver.epoch, receiver.account_digest,
             receiver.group_id, admitted[1]], separators=(",", ":")).encode()).hexdigest()
        claim_id = new_id("qsend")
        async with session_scope() as db:
            if await _authorize(db, app, connector, fixture, event_id, sender, account) != admitted:
                return
            won = await db.scalar(insert(IdempotencyKey).values(
                id=claim_id, scope=FENCE_SCOPE, key=nonce, result_ref="reserved",
            ).on_conflict_do_nothing(constraint="uq_idempotency_scope_key").returning(IdempotencyKey.id))
        if won != claim_id:
            return
        # This is a *committed* at-most-once reservation before any effect. A
        # separate transaction holds the same bind/recall and access-write locks
        # through a strictly bounded, **synthetic-only** acceptance. No work
        # resumes at this point following a crash; loss is safer than duplicates.
        async with session_scope() as db:
            await lock_instance_resources(db, SCOPE_ACCESS, DEFAULT_INSTANCE_ID)
            await _lock_receiver(db, receiver.actor_id, receiver.instance_id)
            claim = await db.get(IdempotencyKey, claim_id)
            if claim is None or claim.result_ref != "reserved":
                return
            if await _authorize(db, app, connector, fixture, event_id, sender, account) != admitted:
                claim.result_ref = "blocked_after_reserve"
                return
            try:
                async with asyncio.timeout(_SYNTH_SEND_SECONDS):
                    accepted = await fixture.egress.accept_once(receiver, nonce, reply)
            except Exception as exc:
                claim.result_ref = "delivery_unknown"
                logger.info("Synthetic group receipt inconclusive type=%s", type(exc).__name__)
                return
            claim.result_ref = "accepted" if accepted is True else "refused"
    except Exception as exc:
        # Never log input, receiver identity, reply or raw exception.
        logger.warning("Synthetic fresh group fixture stopped type=%s", type(exc).__name__)
