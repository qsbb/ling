"""Replace the memory use of explicitly reviewed turns with an owner-authored summary."""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.gist_library import references
from ling.domains.memory.gist_proposal import validate_proposal
from ling.infra.gist_privacy import available_batch
from ling.infra.models import MemoryGist, Message, SessionPolicyRow, utcnow
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import ProactiveOpportunity as Share
from ling.infra.security import new_id

REVIEW_TTL = timedelta(minutes=15)


@dataclass(frozen=True)
class Impact:
    originals: tuple[Message, ...]
    review: dict


async def impact(
    db: AsyncSession, event: MemoryGist, batch: Batch, *, action: str,
    user_id: str, signing_key: bytes, retention_days: int, ticket: str | None = None,
    position: int | None = None, title: str | None = None, gist: str | None = None,
) -> Impact | None:
    """Preview and commit compute the same effect under the subject lock. No saved bearer tokens."""
    linked = references(event)
    if action == "forget":
        if position is None or not 0 <= position < len(linked):
            return None
        linked = [linked[position]]
    elif action == "retain":
        if batch.kind not in {"live", "history"} or not title or not gist:
            return None
    elif action != "remove" or position is not None:
        return None
    inputs = list(await db.scalars(select(Message).where(
        Message.id.in_(batch.message_ids), Message.window_id == batch.window_id,
    ).order_by(Message.id).with_for_update()))
    if not await db.scalar(select(Batch.id).where(
        Batch.id == batch.id, available_batch(retention_days=retention_days),
    )):
        return None
    turns = {m.turn_id for m in inputs if m.id in linked} if action != "remove" else set()
    originals = tuple(m for m in inputs if m.role == "user" and m.turn_id in turns)
    archive = action == "forget" and linked[0] in batch.import_ids
    if action != "remove" and not archive and (
        not turns or None in turns or len(originals) != len(turns)
        or any(m.sender_subject_id not in (None, batch.subject_id) for m in originals)
        or (action == "forget" and originals[0].id != linked[0])
    ):
        return None
    if action == "retain":
        material = {m.id: m.text for m in inputs if m.turn_id in turns}
        try:
            validate_proposal({"events": [{
                "previous": None, "title": {"text": title, "refs": list(material)},
                "gist": [{"text": gist, "refs": list(material)}], "detail": None,
            }]}, material, set())
        except ValueError:
            return None

    affected = or_(
        MemoryGist.id == event.id,
        and_(Batch.kind == "period", Batch.basis["parents"].has_key(batch.id)),
    ) if action == "remove" else Batch.message_ids.overlap([m.id for m in originals])
    if archive:
        affected = Batch.import_ids.overlap(linked)
    changed = list(await db.execute(select(MemoryGist.id, Batch.version).join(Batch).where(
        Batch.subject_id == batch.subject_id, Batch.window_id == batch.window_id,
        available_batch(retention_days=retention_days), affected,
    ).order_by(MemoryGist.id)))
    # Any revision invalidates a prepared share even if it belonged to a sibling.
    shares = list(await db.scalars(select(Share.id).where(
        Share.subject_id == batch.subject_id, Share.target_window_id == batch.window_id,
        Share.state.in_(("candidate", "drafting", "bound_candidate")),
        Share.related_memory_id.in_(select(MemoryGist.id).where(or_(
            MemoryGist.id.in_([key for key, _ in changed]), MemoryGist.batch_id == batch.id,
        ))),
    ).order_by(Share.id)))
    rules = await db.get(SessionPolicyRow, batch.subject_id, populate_existing=True)
    now = int(utcnow().timestamp())
    issued = now
    if ticket is not None:
        stamp, _, _ = ticket.partition(".")
        if not stamp.isdecimal() or len(stamp) > 12:
            return None
        issued = int(stamp)
    expires = issued + int(REVIEW_TTL.total_seconds())
    if issued > now or now >= expires:
        return None
    key = hmac.digest(signing_key, b"ling:memory:gist-review:v1", "sha256")
    digest = hmac.digest(key, json.dumps([
        issued, user_id, action, batch.subject_id, batch.window_id, batch.id, batch.version, event.id,
        retention_days, rules.revision if rules else 0, position, title, gist, linked,
        [m.id for m in originals], [tuple(row) for row in changed], shares, batch.fingerprints,
    ], sort_keys=True).encode(), "sha256").hex()
    token = f"{issued}.{digest}"
    if ticket is not None and not hmac.compare_digest(ticket, token):
        return None
    return Impact(originals, {
        "ticket": token, "expires_at": datetime.fromtimestamp(expires, UTC).isoformat(),
        "turns": len(originals), "sources": len(linked), "events": len(changed), "shares": len(shares),
        "chat_retained": True, "stops_memory_use": action != "remove",
    })


class SourceWithdrawal(Protocol):
    async def __call__(
        self, session: AsyncSession, /, *, subject_id: str, message_id: str, window_id: str,
        turn_id: str, forgotten_at: datetime,
    ) -> None: ...


async def retain(
    db: AsyncSession, event: MemoryGist, batch: Batch, title: str, gist: str, ticket: str | None,
    retention_days: int, *, user_id: str, signing_key: bytes,
    withdraw: SourceWithdrawal,
) -> dict | None:
    plan = await impact(
        db, event, batch, action="retain", title=title, gist=gist, ticket=ticket,
        retention_days=retention_days, user_id=user_id, signing_key=signing_key,
    )
    if not plan:
        return None
    if ticket is None:
        return plan.review
    originals = plan.originals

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
        await withdraw(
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
