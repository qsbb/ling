"""Current group audience and effective persona. A stored proof alone grants no access."""

from __future__ import annotations

import hashlib
import json
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import get_settings
from ling.contracts.v1 import Visibility
from ling.infra.memory_privacy import open_purge_exists
from ling.infra.models import (
    ConfigRevision,
    ConnectorConfigHead,
    ConnectorInstance,
    IdempotencyKey,
    InstanceDialogueOverride,
    Message,
    OneBotRecoveryReceiver,
    Window,
    WindowDialogueOverride,
)
from ling.infra.onebot_identity import account_digest
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE
from ling.ports.config import EffectiveConfig
from ling.settings.conversation_inheritance import resolve_conversation_settings

GROUP_CHANNELS = frozenset({"onebot", "qqbot"})
# NULL is reserved for pre-binding history. An unverified send must never match a later account.
UNVERIFIED_GROUP_BINDING = "unverified"


def group_address(window: Window) -> tuple[str, str, str, str] | None:
    if (window.archived or window.visibility != "group_scope" or window.channel not in GROUP_CHANNELS
            or window.origin_status != "known" or window.origin_scope != window.channel
            or not window.origin_instance_id or not window.connector_window_ref):
        return None
    return window.actor_id, window.channel, window.origin_instance_id, window.connector_window_ref


async def _view_account(session: AsyncSession, window: Window) -> str | None:
    # Older view windows carry account provenance on each original, not the window.
    return await session.scalar(select(func.split_part(IdempotencyKey.result_ref, ":", 1))
        .join(Message, Message.id == IdempotencyKey.key).where(
            Message.window_id == window.id, IdempotencyKey.scope == ONEBOT_VIEW_SOURCE_SCOPE,
        ).order_by(Message.sequence.desc()).limit(1))


async def group_receiver_version(session: AsyncSession, window: Window, *, lock: bool = False) -> str | None:
    """Stable across edits to names, persona and intake options, never across receiver epochs."""
    address = group_address(window)
    if not address:
        return None
    account = window.platform_account_ref
    epoch = None
    if window.channel == "onebot":
        query = select(OneBotRecoveryReceiver.account_digest, OneBotRecoveryReceiver.epoch).where(
            OneBotRecoveryReceiver.actor_id == window.actor_id,
            OneBotRecoveryReceiver.instance_id == window.origin_instance_id,
        )
        bound = (await session.execute(query.with_for_update(read=True) if lock else query)).one_or_none()
        if bound:
            if account and account_digest(account) != bound.account_digest:
                return None
            account, epoch = bound
        elif not account:
            account = await _view_account(session, window)
    if not account:
        return None
    return hashlib.sha256(json.dumps([address, account, epoch]).encode()).hexdigest()


class GroupBinding(NamedTuple):
    proof: str
    persona_id: str


async def group_binding(
    session: AsyncSession, window: Window, persona_id: str | None, *, historical: bool = False,
) -> GroupBinding | None:
    """Recheck the persisted audience and effective persona, including per-window overrides."""
    key = window.trusted_instance_key
    if (not key or window.channel not in GROUP_CHANNELS or key[0] != window.channel
            or window.archived or (window.contact_unavailable and not historical)
            or window.visibility != Visibility.group_scope.value):
        return None
    # The window's creation-time persona is not the effective persona. Read only IDs,
    # never secrets, notes from other windows or a global config-generation surrogate.
    global_persona = select(ConfigRevision.payload["persona_id"].as_string()).where(
        ConfigRevision.state == "published",
    ).order_by(ConfigRevision.revision.desc()).limit(1).scalar_subquery()
    access_epoch = select(ConnectorConfigHead.generation).where(
        ConnectorConfigHead.scope == "access", ConnectorConfigHead.instance_id == "default",
    ).correlate(None).scalar_subquery()
    row = (await session.execute(select(
        Window.actor_id, Window.persona_id, Window.subject_id, Window.platform_identity,
        Window.platform_account_ref, Window.connector_window_ref, Window.title,
        global_persona, InstanceDialogueOverride.overrides, WindowDialogueOverride.overrides,
        ConnectorConfigHead.generation, OneBotRecoveryReceiver.epoch, OneBotRecoveryReceiver.intake_revision,
        access_epoch, OneBotRecoveryReceiver.account_digest,
    ).select_from(Window).join(
        ConnectorInstance, (ConnectorInstance.scope == Window.origin_scope)
        & (ConnectorInstance.instance_id == Window.origin_instance_id),
    ).outerjoin(
        InstanceDialogueOverride, (InstanceDialogueOverride.scope == Window.origin_scope)
        & (InstanceDialogueOverride.instance_id == Window.origin_instance_id),
    ).outerjoin(WindowDialogueOverride, WindowDialogueOverride.window_id == Window.id).outerjoin(
        ConnectorConfigHead, (ConnectorConfigHead.scope == Window.origin_scope)
        & (ConnectorConfigHead.instance_id == Window.origin_instance_id),
    ).outerjoin(
        OneBotRecoveryReceiver, (Window.channel == "onebot")
        & (OneBotRecoveryReceiver.actor_id == Window.actor_id)
        & (OneBotRecoveryReceiver.instance_id == Window.origin_instance_id),
    ).where(
        Window.id == window.id, Window.visibility == Visibility.group_scope.value,
        Window.archived.is_(False),
        Window.origin_scope == key[0], Window.origin_instance_id == key[1],
        Window.origin_status == "known",
        *([] if historical else [ConnectorInstance.enabled.is_(True), Window.contact_unavailable_reason.is_(None)]),
        ConnectorInstance.deleted_at.is_(None), ~open_purge_exists(Window.subject_id),
    ))).one_or_none()
    if not row:
        return None
    identity = (window.actor_id, window.persona_id, window.subject_id, window.platform_identity,
                window.platform_account_ref, window.platform_reference)
    if (*row[:5], row[5] or row[6]) != identity:
        return None
    resolved = resolve_conversation_settings(
        EffectiveConfig(revision=0, persona_id=row[7] or get_settings().persona_id),
        instance_overrides=row[8], session_overrides=row[9],
    )
    persona = resolved.persona_id.value or ""
    if persona_id is not None and persona != persona_id:
        return None
    receiver = window.platform_account_ref or row[-1]
    if not receiver and window.channel == "onebot":
        receiver = await _view_account(session, window)
    if not receiver:
        return None
    # Earlier speech and intention records use this exact field order and JSON encoding.
    evidence = (window.id, key, identity, persona, receiver, *row[10:])
    proof = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    return GroupBinding(proof, persona)


async def speech_binding(session: AsyncSession, window: Window) -> str | None:
    """Read the current binding each time a reply is recorded or reused."""
    binding = await group_binding(session, window, None)
    return binding.proof if binding else None
