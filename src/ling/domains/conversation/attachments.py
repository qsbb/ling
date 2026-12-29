"""Store connector metadata alongside the actual received message, never as a Turn."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import InteractionEnvelope
from ling.domains.conversation.service import QuoteAttachment
from ling.infra.models import MediaEvidenceRow, Message, MessageAttachment
from ling.infra.security import new_id


async def record_attachments(
    session: AsyncSession,
    message_id: str,
    envelope: InteractionEnvelope,
    *,
    actor_id: str,
    evidence_ids: list[str] | None = None,
) -> None:
    if not envelope.attachments:
        return
    msg = await session.get(Message, message_id)
    if msg is None or msg.recovery_record_only:
        return
    if envelope.display_text and msg.attachment_display is None:
        msg.attachment_display = envelope.display_text
    by_ref = {}
    if evidence_ids:
        rows = await session.scalars(
            select(MediaEvidenceRow).where(
                MediaEvidenceRow.id.in_(evidence_ids),
                MediaEvidenceRow.actor_id == actor_id,
                MediaEvidenceRow.window_id == msg.window_id,
            )
        )
        by_ref = {(row.media_ref, row.kind): row.id for row in rows}
    values = []
    for i, spec in enumerate(envelope.attachments):
        ref = spec.model_dump(exclude_none=True, exclude={"kind", "display_name", "size_bytes"})
        ref.update(instance=envelope.connector_instance, receiver=envelope.receiver_account_ref)
        bound = by_ref.get((spec.media_ref, spec.kind)) if spec.media_ref else None
        if bound:
            ref["evidence_bound"] = True
        values.append(
            dict(
                id=new_id("att"),
                message_id=message_id,
                actor_id=actor_id,
                window_id=msg.window_id,
                ordinal=i,
                kind=spec.kind,
                display_name=spec.display_name,
                size_bytes=spec.size_bytes,
                platform_ref=ref,
                evidence_id=bound,
            )
        )
    await session.execute(
        insert(MessageAttachment)
        .values(values)
        .on_conflict_do_nothing(
            constraint="uq_attachment_message_ordinal",
        )
    )


async def quoted_attachments(
    session: AsyncSession,
    *,
    actor_id: str,
    window_id: str,
    message_id: str,
    envelope: InteractionEnvelope,
) -> tuple[QuoteAttachment, ...] | None:
    rows = await session.scalars(
        select(MessageAttachment)
        .where(
            MessageAttachment.message_id == message_id,
            MessageAttachment.actor_id == actor_id,
            MessageAttachment.window_id == window_id,
        )
        .order_by(MessageAttachment.ordinal)
    )
    records = list(rows)
    if any(
        r.platform_ref.get("instance") != envelope.connector_instance
        or r.platform_ref.get("receiver") != envelope.receiver_account_ref
        for r in records
    ):
        return None  # Never let a reused QQ ID expose another account's history label.
    return tuple(QuoteAttachment(r.id, r.kind, r.display_name, r.size_bytes) for r in records)
