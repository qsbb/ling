"""Owner-only, local planning of a cross-audience image forward. Never performs I/O to QQ."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
from ling.domains.media.service import readable_media_evidence
from ling.domains.speech.transcription import quote_was_retracted
from ling.infra.models import (
    ActorAccount,
    ConnectorInstance,
    IdempotencyKey,
    MediaEvidenceRow,
    Message,
    Window,
)

_ACCOUNT = re.compile(r"[1-9][0-9]{0,19}")
_PLATFORM_MESSAGE = re.compile(r"-?[0-9]{1,20}")


class ForwardPreviewRefused(Exception):
    """Returned as one not-found result, without exposing another audience's metadata."""


@dataclass(frozen=True)
class ForwardWindows:
    source: Window
    target: Window
    namespace: str
    owner_account: str
    group: str


async def resolve_forward_windows(
    session: AsyncSession,
    *,
    actor_id: str,
    subject_id: str,
    source_id: str,
    target_id: str,
) -> ForwardWindows:
    windows = (
        await session.scalars(
            select(Window).where(
                Window.id.in_((source_id, target_id)),
                Window.actor_id == actor_id,
                Window.subject_id == subject_id,
                Window.channel == "onebot",
                Window.archived.is_(False),
                Window.contact_unavailable_reason.is_(None),
                Window.origin_status == "known",
                Window.origin_manually_bound.is_(False),
                Window.origin_scope == "onebot",
            )
        )
    ).all()
    by_id = {window.id: window for window in windows}
    source, target = by_id.get(source_id), by_id.get(target_id)
    if (
        not source
        or not target
        or not source.trusted_instance_key
        or (source.trusted_instance_key != target.trusted_instance_key)
    ):
        raise ForwardPreviewRefused
    instance = await session.get(ConnectorInstance, source.trusted_instance_key)
    if not instance or not instance.enabled or instance.deleted_at is not None:
        raise ForwardPreviewRefused
    src = (source.connector_window_ref or "").split(":")
    dst = (target.connector_window_ref or "").split(":")
    if (
        len(src) != 3
        or len(dst) != 3
        or not src[0]
        or src[0] != dst[0]
        or src[1] != "private"
        or dst[1] != "group"
        or source.visibility != "subject_private"
        or target.visibility != "group_scope"
        or not _ACCOUNT.fullmatch(src[2])
        or not _ACCOUNT.fullmatch(dst[2])
    ):
        raise ForwardPreviewRefused
    # A manually duplicated or stale platform mapping must never be disambiguated by a title.
    peers = (
        await session.scalars(
            select(Window.id)
            .where(
                Window.channel == "onebot",
                Window.actor_id == actor_id,
                Window.connector_window_ref.in_(
                    (source.connector_window_ref, target.connector_window_ref)
                ),
            )
            .limit(3)
        )
    ).all()
    if set(peers) != {source.id, target.id}:
        raise ForwardPreviewRefused
    owner_bound = await session.scalar(
        select(ActorAccount.id).where(
            ActorAccount.connector_instance == src[0],
            ActorAccount.external_account_id == src[2],
            ActorAccount.subject_id == subject_id,
            ActorAccount.proof == "proven",
            ActorAccount.revoked_at.is_(None),
        )
    )
    if owner_bound is None:
        raise ForwardPreviewRefused
    return ForwardWindows(source, target, src[0], src[2], dst[2])


async def validate_owner_image(
    session: AsyncSession,
    windows: ForwardWindows,
    *,
    evidence_id: str,
    message_id: str,
    self_id: str,
    recall_scopes: list[str],
) -> None:
    """Require one message, verified owner source, matching exact event and active read grant."""
    owner = windows.source.subject_id
    platform_id = await session.scalar(
        select(IdempotencyKey.result_ref)
        .join(Message, Message.id == IdempotencyKey.key)
        .where(
            Message.id == message_id,
            Message.window_id == windows.source.id,
            Message.role == "user",
            Message.sender_subject_id == owner,
            Message.state == "completed",
            Message.retracted_at.is_(None),
            Message.memory_hidden_at.is_(None),
            IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
        ),
    )
    if (
        not _ACCOUNT.fullmatch(self_id)
        or not platform_id
        or not _PLATFORM_MESSAGE.fullmatch(platform_id)
    ):
        raise ForwardPreviewRefused
    event_id = f"{self_id}:{platform_id}"
    if await quote_was_retracted(
        session,
        {
            "event_id": event_id,
            "platform_id": platform_id,
            "recall_scopes": recall_scopes,
            "recall_key": f"{windows.namespace}:recall:{platform_id}",
        },
        window_id=windows.source.id,
    ):
        raise ForwardPreviewRefused
    now = datetime.now(UTC)
    # Never select media_ref (could be a URL with a private credential).
    eligible = await session.scalar(
        select(MediaEvidenceRow.id).where(
            MediaEvidenceRow.id == evidence_id,
            MediaEvidenceRow.actor_id == windows.source.actor_id,
            MediaEvidenceRow.window_id == windows.source.id,
            MediaEvidenceRow.subject_id == owner,
            MediaEvidenceRow.consent_subject_id == owner,
            MediaEvidenceRow.source_event_id == event_id,
            MediaEvidenceRow.kind == "image",
            MediaEvidenceRow.origin == "user_upload",
            MediaEvidenceRow.visibility == "window_private",
            MediaEvidenceRow.describe_failed_at.is_(None),
            (MediaEvidenceRow.expires_at.is_(None) | (MediaEvidenceRow.expires_at > now)),
            readable_media_evidence(now=now),
        )
    )
    if eligible is None:
        raise ForwardPreviewRefused
