"""Open a private conversation from an intention, without manufacturing an inbound event."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ling.domains.conversation.service import ReplyReceiptTarget
from ling.infra.db import session_scope
from ling.infra.models import ProactiveDraftBinding, ProactiveOpportunity, Turn, Window, utcnow
from ling.kernel.platform_turn import platform_events
from ling.kernel.turn_settlement import StagedReply

if TYPE_CHECKING:
    from ling.contracts.v1 import CapabilityDescriptor
    from ling.kernel.scheduled_contact import Recipient
    from ling.kernel.turn import Initiative, TurnCoordinator
    from ling.settings.window_policy import RuntimeWindowSnapshot


async def run_initiative(
    coordinator: TurnCoordinator, *, window: Window, snapshot: RuntimeWindowSnapshot,
    turn_id: str, initiative: Initiative, channel_capabilities: CapabilityDescriptor | None = None,
    query: str = "",
) -> tuple[str, StagedReply | None]:
    """Both scheduled and manually triggered contact use the ordinary private turn."""
    from ling.kernel.bridge import TURN_WAIT_TIMEOUT_SECONDS, turn_wait_seconds

    subject = window.subject_id
    if not subject or window.visibility != "subject_private" or window.archived or not initiative.wish:
        return "turn.stopped", None
    async with session_scope() as db:
        db.add(Turn(
            id=turn_id, window_id=window.id, client_turn_id=turn_id.removeprefix("turn_"),
            config_revision=snapshot.config.revision,
        ))
    speech = snapshot.config.for_window(window)
    queue = await coordinator.run_turn(
        window_id=window.id, subject_id=subject, turn_id=turn_id, user_text=query,
        config=speech, persona_id=snapshot.persona, channel_capabilities=channel_capabilities,
    )
    async for event in platform_events(
        queue, target=ReplyReceiptTarget(window.id, turn_id, 1, None),
        actor_id=window.actor_id, subject_id=subject, timeout=turn_wait_seconds(speech),
    ):
        if event.event in {"turn.timeout", "turn.checking", "turn.failed", "turn.stopped"}:
            return event.event, None
        if event.event == "turn.completed":
            staged = event.data.get("staged_reply")
            if not isinstance(staged, StagedReply):
                return event.event, None
            # The terminal event precedes lease release. Wait for the private
            # producer's close sentinel before checking whether the window is busy.
            try:
                async with asyncio.timeout(TURN_WAIT_TIMEOUT_SECONDS):
                    while await queue.get() is not None:
                        pass
            except TimeoutError:
                return "turn.checking", None
            return event.event, staged
    return "turn.checking", None


def reply_binding(
    window: Window, turn_id: str, watermark: int | None, reply: StagedReply,
) -> dict[str, Any]:
    from ling.domains.delivery_keys import digest

    return {
        "turn_id": turn_id, "turn_attempt": reply.attempt, "message_id": reply.message_id,
        "last_sequence": watermark, "turn_sources": list(reply.context_sources),
        "account_digest": digest(window.platform_account_ref), "model_label": reply.model_label,
    }


async def bind_immediate_contact(
    *, opportunity_id: str, reason_code: str, window: Window, recipient: Recipient,
    snapshot: RuntimeWindowSnapshot, watermark: int | None, turn_id: str,
    initiative: Initiative, reply: StagedReply,
) -> None:
    """Bind a one-off wish directly to the selected conversation, with no fallback route."""
    from ling.domains.proactive.binding import snapshot_metadata, target_fingerprint

    if (window.id != recipient.window or window.subject_id != recipient.subject
            or window.visibility != "subject_private" or not reply.text.strip()):
        raise ValueError("invalid contact window or empty reply")
    async with session_scope() as db:
        db.add(ProactiveOpportunity(
            id=opportunity_id, actor_id=window.actor_id, subject_id=recipient.subject,
            kind="check_in", reason=initiative.wish, reason_code=reason_code, state="bound_candidate",
            expires_at=utcnow() + timedelta(minutes=5), draft_text=reply.text,
            output_modality="voice" if reply.chose_voice else "text", target_window_id=window.id,
            source_consent_revision=recipient.revision, source_target_fingerprint=recipient.fingerprint,
            source_event_id=turn_id, dedupe_key=opportunity_id,
        ))
        await db.flush()
        db.add(ProactiveDraftBinding(
            opportunity_id=opportunity_id, claim_token=uuid4().hex, state="ready",
            target_window_id=window.id,
            snapshot={
                **snapshot_metadata(snapshot), "target_fingerprint": target_fingerprint(window),
                **reply_binding(window, turn_id, watermark, reply),
            },
        ))
