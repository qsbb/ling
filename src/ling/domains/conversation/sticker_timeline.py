"""Projection of one confirmed platform sticker, not a second platform send."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import DeliveryState, Origin
from ling.domains.conversation.service import ConversationService
from ling.domains.media.stickers import StickerStore
from ling.infra.models import DeliveryReceiptRow, IdempotencyKey, Message
from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE
from ling.infra.security import new_id


async def record_confirmed_sticker(
    db: AsyncSession, *, receipt: DeliveryReceiptRow | None, data_dir: Path,
    actor_id: str, window_id: str, turn_id: str, sticker_id: str,
) -> str | None:
    if (not receipt or not receipt.platform_message_id
            or receipt.state not in {DeliveryState.sent, DeliveryState.delivered}):
        return None
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": f"ling-sticker-timeline:{window_id}:{receipt.platform_message_id}",
    })
    existing = await db.scalar(select(Message.id).join(
        IdempotencyKey, IdempotencyKey.key == Message.id,
    ).where(
        Message.window_id == window_id, Message.role == "actor",
        IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
        IdempotencyKey.result_ref == receipt.platform_message_id,
    ).limit(1))
    if existing:
        return existing
    sticker = next((item for item in StickerStore(data_dir / "stickers.json").list_records()
                    if item.sticker_id == sticker_id), None)
    attachment = {"kind": "sticker", "sticker_id": sticker_id, "label": "表情包"}
    if sticker is not None:
        attachment.update(label=sticker.label, preview_url=sticker.image_url, mime=sticker.mime_type)
    saved = await ConversationService(db, actor_id=actor_id).add_message(
        window_id, role="actor", text="", turn_id=turn_id, origin=Origin.tool_receipt,
        attachments_json=[attachment],
    )
    await db.execute(insert(IdempotencyKey).values(
        id=new_id("idem"), scope=PLATFORM_MESSAGE_ID_SCOPE, key=saved.message_id,
        result_ref=receipt.platform_message_id,
    ).on_conflict_do_nothing(index_elements=[IdempotencyKey.scope, IdempotencyKey.key]))
    return saved.message_id
