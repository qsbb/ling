"""Recover an exact, previously admitted file, never replay an arbitrary QQ history item."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import InputAttachment, InteractionEnvelope, Origin
from ling.domains.attention.focused import FOCUSED_ACCOUNT_KEY
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.attachments import record_attachments
from ling.domains.conversation.service import ConversationService, MessageView, visible_to_model
from ling.domains.identity.service import IdentityService
from ling.domains.media.service import INBOUND_SCOPE
from ling.inbound_diagnostics import event_diagnostic_id
from ling.infra.db import session_scope
from ling.infra.models import (
    IdempotencyKey,
    InboundDiagnostic,
    Message,
    MessageAttachment,
    OneBotRecoveryInput,
    OneBotRecoveryRoute,
    Window,
)
from ling.infra.platform_messages import (
    PLATFORM_MESSAGE_ID_SCOPE,
    QUOTED_FILE_BACKFILL,
    recall_keys,
)
from ling.infra.security import new_id
from ling.kernel.onebot_group_pilot import Pilot, dispatch, spellings
from ling.kernel.onebot_recovery import _lock_receiver, _observable, _stable_id
from ling.ports.channel import ChannelError


@dataclass(frozen=True)
class _Target:
    pilot: Pilot
    mid: str


def _target(window: Window, connector: Any, envelope: InteractionEnvelope) -> _Target | None:
    pilot = dispatch.get()
    mid = _stable_id(envelope.reply_to, signed=True)
    if not pilot or pilot.connector is not connector or not pilot.current() or not mid:
        return None
    current_receiver, _, current_mid = envelope.external_event_id.partition(":")
    if (
        not _stable_id(current_mid, signed=True)
        or int(current_mid) == int(mid)
        or current_receiver != pilot.account
        or envelope.receiver_account_ref != pilot.account
        or window.channel != "onebot"
        or window.trusted_instance_key != ("onebot", pilot.instance)
        or window.actor_id != pilot.app.state.settings.actor_id
        or window.archived
        or window.contact_unavailable
        or window.visibility != "group_scope"
        or window.platform_reference != pilot.target
        or envelope.window_ref != pilot.target
        or connector.instance_id != envelope.connector_instance
    ):
        return None
    return _Target(pilot, str(int(mid)))


async def _admitted(
    db: AsyncSession,
    target: _Target,
    window: Window,
    *,
    local_id: str | None,
) -> OneBotRecoveryInput | None:
    pilot, mid = target.pilot, target.mid
    if not await pilot.valid():
        return None
    aliases = spellings(mid)
    receipts = (
        await db.execute(
            select(OneBotRecoveryInput, OneBotRecoveryRoute.epoch)
            .join(OneBotRecoveryRoute)
            .where(
                OneBotRecoveryRoute.actor_id == window.actor_id,
                OneBotRecoveryRoute.instance_id == pilot.instance,
                OneBotRecoveryRoute.group_id == pilot.group,
                OneBotRecoveryInput.platform_id.in_(aliases),
            )
            .limit(2)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(receipts) != 1:
        return None
    receipt, epoch = receipts[0]
    if (
        epoch != pilot.epoch
        or receipt.status != "ordinary_claimed"
        or receipt.id == pilot.receipt_id
        or receipt.message_id != local_id
        or receipt.occurred_at is None
    ):
        return None
    ns = pilot.connector.instance_id
    scopes = (f"connector:onebot:{pilot.instance}:recall", f"connector:{ns}:recall")
    if await db.scalar(
        select(IdempotencyKey.id)
        .where(
            IdempotencyKey.scope.in_(scopes),
            IdempotencyKey.key.in_([
                key for alias in aliases for key in recall_keys(
                    f"{ns}:recall:{alias}", pilot.account, window.platform_reference,
                )
            ]),
        )
        .limit(1)
    ):
        return None
    mappings = (
        await db.scalars(
            select(Message.id)
            .join(IdempotencyKey, IdempotencyKey.key == Message.id)
            .join(Window, Window.id == Message.window_id)
            .where(
                Window.actor_id == window.actor_id,
                Window.channel == "onebot",
                Window.origin_instance_id == pilot.instance,
                IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
                IdempotencyKey.result_ref.in_(aliases),
            )
            .limit(2)
        )
    ).all()
    if local_id:
        if mappings != [local_id]:
            return None
        row = await db.scalar(
            select(Message.id).where(
                Message.id == local_id,
                Message.window_id == window.id,
                Message.role == "user",
                visible_to_model(),
                Message.retracted_at.is_(None),
                Message.recalled_at.is_(None),
            )
        )
        return receipt if row else None
    if mappings:
        return None  # Filtered/hidden, ambiguous, or in a different window.
    # A receipt with no message can also represent an interrupted or rejected event.
    # Only a terminal legacy empty-input decision is evidence of this particular defect.
    diagnosis = await db.get(
        InboundDiagnostic,
        event_diagnostic_id(
            f"connector:onebot:{pilot.instance}",
            f"{pilot.account}:{mid}",
        ),
        populate_existing=True,
    )
    if not (
        diagnosis
        and diagnosis.channel == "onebot"
        and diagnosis.is_group is True
        and window.created_at <= diagnosis.updated_at
        and not diagnosis.message_id
        and diagnosis.phases
        and diagnosis.phases[-1].get("status") == "rule_skip"
        and diagnosis.phases[-1].get("reason")
        in {"no_meaningful_text", "media_without_description"}
    ):
        return None
    # A group can have archived/recreated windows. Do not assign an old orphan to
    # the new one, or cross an unresolved legacy window binding.
    siblings = await db.scalar(
        select(Window.id)
        .where(
            Window.actor_id == window.actor_id,
            Window.channel == "onebot",
            Window.id != window.id,
            (Window.origin_instance_id.is_(None) | (Window.origin_instance_id == pilot.instance)),
            (Window.connector_window_ref == pilot.target)
            | (Window.connector_window_ref.is_(None) & (Window.title == pilot.target)),
        )
        .limit(1)
    )
    return receipt if not siblings else None


def _same_file_payload(data: object, target: _Target, *, source_time: int) -> bool:
    if not isinstance(data, dict):
        return False
    pilot = target.pilot
    sender = data.get("sender")
    if (
        data.get("post_type") != "message"
        or data.get("message_type") != "group"
        or _stable_id(data.get("self_id")) != pilot.account
        or _stable_id(data.get("group_id")) != pilot.group
        or _stable_id(data.get("message_id"), signed=True) != target.mid
        or not isinstance(sender, dict)
        or sender.get("role") not in ("owner", "admin", "member")
        or not _stable_id(data.get("user_id"))
        or _stable_id(data.get("user_id")) == pilot.account
        or _stable_id(sender.get("user_id")) != _stable_id(data.get("user_id"))
        or type(data.get("time")) is not int
        or not (0 < source_time < 10_000_000_000)
        or data["time"] != source_time
    ):
        return False
    segments = data.get("message")
    if isinstance(segments, str):
        return bool(re.fullmatch(r"\[CQ:file,[^\[\]]{1,8192}\]", segments))
    return bool(
        isinstance(segments, list)
        and len(segments) == 1
        and isinstance(segments[0], dict)
        and segments[0].get("type") == "file"
        and isinstance(segments[0].get("data"), dict)
    )


async def _fetch(
    db: AsyncSession,
    target: _Target,
    window: Window,
    *,
    local_id: str | None,
) -> tuple[InteractionEnvelope, str] | None:
    receipt = await _admitted(db, target, window, local_id=local_id)
    if not receipt or not receipt.occurred_at:
        return None
    pilot = target.pilot
    try:
        async with asyncio.timeout(4):
            # The normal OneBot action channel is bounded for get_msg and enforces live receiver scope.
            data = await pilot.connector._call("get_msg", {"message_id": target.mid})
        if not _same_file_payload(data, target, source_time=int(receipt.occurred_at.timestamp())):
            return None
        source = pilot.connector.normalize_recovery(data)
    except (ChannelError, TimeoutError, ValueError, OverflowError):
        return None
    if not (
        isinstance(source, InteractionEnvelope)
        and source.receiver_account_ref == pilot.account
        and source.window_ref == pilot.target
        and source.external_event_id == f"{pilot.account}:{target.mid}"
        and source.connector_instance == pilot.connector.instance_id
        and len(source.attachments) == 1
        and source.attachments[0].kind == "file"
        and source.account_ref
    ):
        return None
    if not await _observable(db, pilot.app.state.settings, source.account_ref, pilot.group):
        return None
    # The legacy empty-body path ran normal identity resolution before dropping the message.
    # Do not provision an identity or resurrect a detached account from historical data.
    author = await IdentityService(db).resolve_account(
        source.connector_instance, source.account_ref, require_proven=False
    )
    if not author:
        return None
    consent = ConsentService(db)
    if not (
        await consent.is_active(author, INBOUND_SCOPE)
        or await consent.is_active(window.subject_id, INBOUND_SCOPE)
    ):
        return None
    if local_id:
        original_author = await db.scalar(
            select(Message.sender_subject_id).where(Message.id == local_id)
        )
        if original_author != author:
            return None
    return source, author


async def recover_file_quote(
    session: AsyncSession,
    *,
    window: Window,
    connector: Any,
    envelope: InteractionEnvelope,
) -> MessageView | None:
    """Fix an already-received pure-file gap. No recall scans, outgoing calls, or Turn."""
    target = _target(window, connector, envelope)
    if not target or not (got := await _fetch(session, target, window, local_id=None)):
        return None
    source, author = got
    pilot = target.pilot
    # A short separate write transaction serializes with recalls and account rotation.
    # No external I/O under the lock; never keep it while generating a reply.
    async with session_scope() as db:
        await _lock_receiver(db, window.actor_id, pilot.instance)
        current = await db.get(Window, window.id)
        if not current or not _target(current, connector, envelope):
            return None
        receipt = await _admitted(db, target, current, local_id=None)
        if not receipt or not (
            source.account_ref
            and await _observable(
                db,
                pilot.app.state.settings,
                source.account_ref,
                pilot.group,
            )
        ):
            return None
        author_now = await IdentityService(db).resolve_account(
            source.connector_instance,
            source.account_ref,
            require_proven=False,
        )
        consent = ConsentService(db)
        if author_now != author or not (
            await consent.is_active(author, INBOUND_SCOPE)
            or await consent.is_active(current.subject_id, INBOUND_SCOPE)
        ):
            return None
        svc = ConversationService(db, actor_id=current.actor_id)
        msg = await svc.add_message(
            current.id,
            role="user",
            text="[file]",
            origin=Origin.external_observation,
            attention_state="seen",
            handled_reason=QUOTED_FILE_BACKFILL,
            sender_subject_id=author,
        )
        row = await db.get(Message, msg.message_id)
        assert row and receipt.occurred_at
        row.created_at = receipt.occurred_at
        receipt.message_id = row.id
        db.add_all(
            [
                IdempotencyKey(id=new_id("idem"), scope=scope, key=row.id, result_ref=value)
                for scope, value in [
                    (PLATFORM_MESSAGE_ID_SCOPE, target.mid),
                    (FOCUSED_ACCOUNT_KEY, source.account_ref),
                ]
            ]
        )
        await record_attachments(db, row.id, source, actor_id=current.actor_id)
        await db.flush()
        return await svc.quoted_message(current.id, target.mid)


async def refresh_file_spec(
    session: AsyncSession,
    *,
    window: Window,
    connector: Any,
    envelope: InteractionEnvelope,
    message_id: str,
    ordinal: int,
    previous: InputAttachment,
) -> InputAttachment | None:
    """One exact-message lookup, only after an explicit invalid file-ID error. No internal retry."""
    target = _target(window, connector, envelope)
    if not target or ordinal != 0 or previous.kind != "file":
        return None
    original = await session.scalar(
        select(MessageAttachment).where(
            MessageAttachment.message_id == message_id,
            MessageAttachment.window_id == window.id,
            MessageAttachment.actor_id == window.actor_id,
            MessageAttachment.ordinal == ordinal,
            MessageAttachment.kind == "file",
        )
    )
    if not original or (
        original.platform_ref.get("instance") != envelope.connector_instance
        or original.platform_ref.get("receiver") != target.pilot.account
        or original.platform_ref.get("file_id") != previous.file_id
        or original.display_name != previous.display_name
        or original.size_bytes != previous.size_bytes
    ):
        return None
    if not (got := await _fetch(session, target, window, local_id=message_id)):
        return None
    fresh = got[0].attachments[0]
    if (
        previous.display_name != fresh.display_name
        or previous.size_bytes != fresh.size_bytes
        or not fresh.file_id
        or not await _admitted(session, target, window, local_id=message_id)
    ):
        return None
    return fresh


async def refresh_attachment_row(
    session: AsyncSession,
    row: MessageAttachment,
    *,
    window: Window,
    connector: Any,
    envelope: InteractionEnvelope,
) -> dict | None:
    """A confirmed cache miss may only refresh this ordinal of the original platform message."""
    ref = row.platform_ref
    previous = InputAttachment(
        kind="file",
        segment_type="file",
        display_name=row.display_name,
        size_bytes=row.size_bytes,
        file_id=ref.get("file_id"),
    )
    fresh = await refresh_file_spec(
        session,
        window=window,
        connector=connector,
        envelope=envelope,
        message_id=row.message_id,
        ordinal=row.ordinal,
        previous=previous,
    )
    if fresh is None:
        return None
    row.platform_ref = {**ref, "file_id": fresh.file_id}
    return row.platform_ref
