"""Previously confirmed OneBot group speech, not pending drafts or send instructions."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.chunking import plan_parts
from ling.config import get_settings
from ling.domains.attention.participation import group_binding
from ling.domains.conversation.service import (
    ConversationService,
    MessageView,
    delivered_reply,
    visible_to_model,
)
from ling.infra.models import (
    DeliveryReceiptRow,
    MemorySourceForgetMarker,
    Message,
    OneBotRecoveryReceiver,
    Operation,
    Window,
)
from ling.infra.onebot_identity import account_digest
from ling.kernel.onebot_group_pilot import current_worker_source, spellings
from ling.ports.channel import delivery_text_digest
from ling.settings.connector_overrides import ConnectorConfigError, resolve_field_values

_NATIVE_ID = re.compile(r"-?[0-9]{1,32}\Z")


@dataclass(frozen=True)
class GroupSpeech:
    message: MessageView
    platform_ids: tuple[str, ...]
    confirmed_at: datetime


def _native_id(value: object) -> str | None:
    return str(int(value)) if isinstance(value, str) and _NATIVE_ID.fullmatch(value) else None


async def _current_account(db: AsyncSession, window: Window) -> str | None:
    instance = window.trusted_instance_key
    if not instance or instance[0] != "onebot" or window.visibility != "group_scope":
        return None
    if not window.platform_account_ref and not window.origin_instance_id:
        return None
    receiver = await db.get(OneBotRecoveryReceiver, (window.actor_id, instance[1]), populate_existing=True)
    window_digest = account_digest(window.platform_account_ref) if window.platform_account_ref else None
    if receiver is not None and (receiver.intake_enabled is False or (
        window_digest is not None and receiver.account_digest != window_digest
    )):
        return None
    scope = receiver.account_digest if receiver else window_digest
    if not scope:
        return None
    try:
        active = await resolve_field_values(db, scope="onebot", instance_id=instance[1], settings=get_settings())
    except (ConnectorConfigError, ValueError):
        return None
    if (configured := active.text("LING_ONEBOT_SELF_ID")) and account_digest(configured) != scope:
        return None
    if active.active_revision_id and not configured:
        return None
    return scope


def _operations(window: Window, account: str):
    payload = Operation.payload
    return (
        Operation.kind == "delivery",
        Operation.state == "succeeded",
        Operation.actor_id == window.actor_id,
        payload["channel"].as_string() == "onebot",
        payload["target_instance_id"].as_string() == window.origin_instance_id,
        payload["onebot_account"].as_string() == account,
        payload["window_ref"].as_string() == window.platform_reference,
        payload["is_group"].as_string() == "true",
    )


def _receipts():
    return (
        DeliveryReceiptRow.operation_id == Operation.id,
        DeliveryReceiptRow.channel == "onebot",
        DeliveryReceiptRow.state.in_(("sent", "delivered")),
    )


async def _parts(
    db: AsyncSession, window: Window, row: Message, account: str, anchor_at: datetime, *, quote: str | None,
) -> tuple[str, tuple[str, ...], datetime] | None:
    rows = (await db.execute(select(Operation, DeliveryReceiptRow).where(
        *_operations(window, account), *_receipts(),
        Operation.payload["reply_message_id"].as_string() == row.id,
        Operation.payload["reply_attempt"].as_string() == str(row.attempt),
        (Operation.payload["reply_plan"].as_string() == f"plan_{row.turn_id}")
        | (Operation.payload["group_turn_id"].as_string() == row.turn_id),
    ).order_by(DeliveryReceiptRow.observed_at, DeliveryReceiptRow.id).limit(64))).all()
    by_ordinal: dict[int, tuple[Operation, DeliveryReceiptRow]] = {}
    identifiers: dict[str, set[str]] = {}
    for operation, receipt in rows:
        ordinal = operation.payload.get("part_ordinal")
        if (
            type(ordinal) is not int or not 1 <= ordinal <= 16
            or type(operation.payload.get("reply_attempt")) is not int
            or operation.payload.get("is_group") is not True
        ):
            return None
        if receipt.observed_at < anchor_at and (platform_id := _native_id(receipt.platform_message_id)):
            identifiers.setdefault(operation.id, set()).add(platform_id)
        previous = by_ordinal.get(ordinal)
        if previous is not None:
            if previous[0].id != operation.id:
                return None
            continue
        by_ordinal[ordinal] = (operation, receipt)
    if not by_ordinal or set(by_ordinal) != set(range(1, len(by_ordinal) + 1)):
        return None
    first = by_ordinal[1][0].payload
    budget, size = first.get("group_max_parts"), first.get("group_part_max_chars")
    alternatives = [[row.text], row.text.splitlines()]
    if type(budget) is int and budget >= 1 and (size is None or type(size) is int and size > 0):
        alternatives.insert(0, plan_parts(row.text, is_group=True, max_part_chars=size, max_group_parts=budget))
    verified = next((parts for parts in alternatives if len(parts) == len(by_ordinal) and all(
        by_ordinal[idx][0].payload.get("text_digest") == delivery_text_digest(part)
        for idx, part in enumerate(parts, 1)
    )), None)
    if verified is None:
        return None
    before = []
    platform_ids = []
    matching = []
    for ordinal, part in enumerate(verified, 1):
        operation, receipt = by_ordinal[ordinal]
        # The retained message timestamp can be backdated on late reconciliation.
        # Each actual receipt must separately precede the caller's platform anchor.
        if receipt.observed_at >= anchor_at:
            break
        before.append((part, receipt.observed_at))
        ids = identifiers.get(operation.id, set())
        if len(ids) == 1:
            platform_id = next(iter(ids))
            platform_ids.append(platform_id)
            if platform_id == quote:
                matching.append((part.strip(), receipt.observed_at))
    if not before or row.delivery_confirmed_at is None:
        return None
    if quote is not None:
        if len(matching) != 1:
            return None
        text, observed_at = matching[0]
        return text, (quote,), max(row.delivery_confirmed_at, observed_at)
    if len(before) == len(verified):
        text = row.text
    else:
        text = "\n".join(part.strip() for part, _ in before)
    return text, tuple(dict.fromkeys(platform_ids)), max(row.delivery_confirmed_at, *(stamp for _, stamp in before))


async def _unique_platform_id(db: AsyncSession, window: Window, account: str, platform_id: str) -> bool:
    # The same decimal can reappear through padding, in receipts of multiple
    # attempts, or in unrelated groups. Only this current scope is relevant.
    operations = await db.scalars(select(Operation.id).where(
        *_operations(window, account), *_receipts(),
        DeliveryReceiptRow.platform_message_id.in_(spellings(platform_id)),
    ).distinct().limit(2))
    return len(tuple(operations)) == 1


async def _read_group_speech(
    db: AsyncSession, window: Window, *, anchor_sequence: int, anchor_at: datetime,
    group_sources: Collection[str], limit: int, period: timedelta | None, quote: str | None = None,
) -> tuple[GroupSpeech, ...]:
    if (anchor_sequence <= 0 or anchor_at.tzinfo is None or limit <= 0
            or (period is not None and period <= timedelta(0))):
        return ()
    proof = await group_binding(db, window, None)
    if not proof or not (account := await _current_account(db, window)):
        return ()
    if quote is not None and not await _unique_platform_id(db, window, account, quote):
        return ()
    query = select(Message).where(
        Message.window_id == window.id, Message.sequence < anchor_sequence, Message.turn_id.is_not(None),
        Message.group_feedback_binding == proof.proof, Message.output_modality == "text",
        Message.delivery_confirmed_at < anchor_at,
        Message.text != "", delivered_reply(), visible_to_model(group_sources=group_sources),
        ~select(MemorySourceForgetMarker.message_id).where(
            MemorySourceForgetMarker.message_id == Message.id,
        ).exists(),
    )
    if period is not None:
        query = query.where(Message.delivery_confirmed_at >= anchor_at - period)
    if quote is not None:
        query = query.where(select(Operation.id).where(
            *_operations(window, account), *_receipts(),
            Operation.payload["reply_message_id"].as_string() == Message.id,
            DeliveryReceiptRow.platform_message_id.in_(spellings(quote)),
        ).correlate(Message).exists())
    rows = await db.scalars(query.order_by(
        Message.delivery_confirmed_at.desc(), Message.sequence.desc(),
    ).limit(20).execution_options(populate_existing=True))
    found = []
    for row in rows:
        sources = tuple((await db.execute(select(
            Message.id, Message.retracted_at, Message.recalled_at, Message.memory_hidden_at,
            Message.recovery_record_only,
            select(MemorySourceForgetMarker.message_id).where(
                MemorySourceForgetMarker.message_id == Message.id,
            ).exists(),
        ).where(
            Message.window_id == window.id, Message.turn_id == row.turn_id, Message.role == "user",
        ))).all())
        if not sources:
            continue
        accessible = True
        for mid, withdrawn, recalled, forgotten, recovery, marker in sources:
            if (
                withdrawn or recalled or forgotten or recovery or marker
                or not await current_worker_source(db, window, mid)
            ):
                accessible = False
                break
        if not accessible:
            continue
        payload = await _parts(db, window, row, account, anchor_at, quote=quote)
        if payload is None:
            continue
        text, raw_ids, confirmed_at = payload
        platform_ids = tuple([
            mid for mid in raw_ids if await _unique_platform_id(db, window, account, mid)
        ])
        if quote is not None and quote not in platform_ids:
            continue
        view = replace(ConversationService._to_view(row), text=text)
        found.append(GroupSpeech(view, platform_ids, confirmed_at))
    found.sort(key=lambda item: (item.confirmed_at, item.message.sequence), reverse=True)
    return tuple(found[:min(limit, 4)])


async def recent_group_speech(
    db: AsyncSession, window: Window, *, anchor_sequence: int, anchor_at: datetime,
    group_sources: Collection[str] = (), limit: int = 1, period: timedelta = timedelta(hours=2),
) -> tuple[GroupSpeech, ...]:
    return await _read_group_speech(
        db, window, anchor_sequence=anchor_sequence, anchor_at=anchor_at,
        group_sources=group_sources, limit=limit, period=period,
    )


async def quoted_group_speech(
    db: AsyncSession, window: Window, *, platform_id: str, anchor_sequence: int, anchor_at: datetime,
    group_sources: Collection[str] = (),
) -> GroupSpeech | None:
    quote = _native_id(platform_id)
    if quote is None:
        return None
    rows = await _read_group_speech(
        db, window, anchor_sequence=anchor_sequence, anchor_at=anchor_at,
        group_sources=group_sources, limit=1, period=None, quote=quote,
    )
    return rows[0] if rows else None
