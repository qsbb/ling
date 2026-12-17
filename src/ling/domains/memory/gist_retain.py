"""Replace the memory use of explicitly reviewed turns with an owner-authored summary."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.forget_source import apply_source_forget
from ling.domains.memory.gist_library import references
from ling.domains.memory.gist_proposal import validate_proposal
from ling.infra.gist_privacy import available_batch
from ling.infra.models import MemoryGist, Message, utcnow
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.security import new_id


async def retain(
    db: AsyncSession, event: MemoryGist, batch: Batch, title: str, gist: str, ticket: str | None,
    retention_days: int,
) -> dict | None:
    """The token binds the review to the material and choices. Authorization is checked independently."""
    if batch.kind not in {"live", "history"}:
        return None
    linked = references(event)
    inputs = list(await db.scalars(select(Message).where(
        Message.id.in_(batch.message_ids), Message.window_id == batch.window_id,
    ).order_by(Message.id).with_for_update()))
    turns = {m.turn_id for m in inputs if m.id in linked}
    originals = [m for m in inputs if m.role == "user" and m.turn_id in turns]
    if (
        not turns or None in turns or len(originals) != len(turns)
        or any(m.sender_subject_id not in (None, batch.subject_id) for m in originals)
        or not await db.scalar(select(Batch.id).where(
            Batch.id == batch.id, available_batch(retention_days=retention_days),
        ))
    ):
        return None
    material = {m.id: m.text for m in inputs}
    try:
        validate_proposal({"events": [{
            "previous": None, "title": {"text": title, "refs": list(material)},
            "gist": [{"text": gist, "refs": list(material)}], "detail": None,
        }]}, material, set())
    except ValueError:
        return None
    token = hashlib.sha256(json.dumps([
        batch.subject_id, batch.window_id, batch.id, batch.version, event.id,
        title, gist, linked, [m.id for m in originals],
    ]).encode()).hexdigest()
    if ticket is None:
        return {"ticket": token, "turns": len(originals), "sources": len(linked)}
    if not hmac.compare_digest(ticket, token):
        return None

    now = utcnow()
    replacement = Batch(
        id=new_id("gb"), subject_id=batch.subject_id, actor_id=batch.actor_id, window_id=batch.window_id,
        visibility=batch.visibility, persona_id=batch.persona_id, channel=batch.channel,
        account_ref=batch.account_ref, identity_ref=batch.identity_ref, access_revision=batch.access_revision,
        basis={"binding": (batch.basis or {}).get("binding", {})},
        message_ids=[], fingerprints={}, kind="confirmed", version=1, processed=1, sealed=True,
        last_sequence=batch.last_sequence, last_at=now, valid_until=now + timedelta(days=retention_days),
    )
    muted = event.muted
    for source in originals:
        await apply_source_forget(
            db, subject_id=replacement.subject_id, message_id=source.id, window_id=replacement.window_id,
            turn_id=source.turn_id or source.id, forgotten_at=now,
        )
    db.add(replacement)
    await db.flush()
    saved = MemoryGist(
        id=new_id("gist"), batch_id=replacement.id, title=title, gist=gist, edited=True, muted=muted,
        mentioned_at=now, evidence={"title": [], "gist": [[]], "detail": []},
    )
    db.add(saved)
    return {"id": saved.id, "revision": 1}
