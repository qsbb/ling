"""Check whether a retained model input can still use its recorded sources."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import ColumnElement, Integer, String, case, cast, func, or_, select
from sqlalchemy.orm import aliased

from ling.infra.gist_privacy import available_batch
from ling.infra.models import (
    ConfigRevision,
    KnowledgeItem,
    MediaEvidenceRow,
    MemoryGistBatch,
    MemoryPurgeTombstone,
    Message,
    WindowContext,
    utcnow,
)


def media_source_available(*, now: datetime) -> ColumnElement[bool]:
    """Keep chat previews and context aligned with the media grant and retention."""
    from ling.domains.media.service import readable_media_evidence

    return readable_media_evidence(now=now) & or_(
        MediaEvidenceRow.expires_at.is_(None), MediaEvidenceRow.expires_at > now,
    )


def context_sources_available(
    owner: type[Message] | type[WindowContext], *, group_sources: Collection[str] = (),
    delivery_projections: Collection[str] = (),
) -> ColumnElement[bool]:
    from ling.domains.knowledge.service import current_knowledge, knowledge_visible_to

    now = utcnow()
    refs = func.unnest(owner.context_sources).table_valued("ref").render_derived(name="context_source")
    kind = func.split_part(refs.c.ref, ":", 1)
    source_id = func.split_part(refs.c.ref, ":", 2)
    message = aliased(Message)
    forgotten = select(MemoryPurgeTombstone.id).where(
        MemoryPurgeTombstone.subject_id == message.sender_subject_id,
        MemoryPurgeTombstone.requested_at >= message.created_at,
    ).correlate(message).exists()
    message_available = select(message.id).where(
        message.id == source_id, message.memory_hidden_at.is_(None),
        message.retracted_at.is_(None), message.recalled_at.is_(None), ~forgotten,
    ).correlate(refs).exists()
    media_available = select(MediaEvidenceRow.id).where(
        MediaEvidenceRow.id == source_id, media_source_available(now=now),
    ).correlate(refs).exists()
    knowledge_available = select(KnowledgeItem.id).where(
        KnowledgeItem.id == source_id, knowledge_visible_to(KnowledgeItem.owner_subject_id),
        current_knowledge(now),
    ).correlate(refs).exists()
    config = ConfigRevision.payload["memory"]
    enabled = select(
        (config["gist_mode"].as_string() == "active")
        & (func.coalesce(config["max_injected_memories"].as_string(), "enabled") != "0")
    ).where(
        ConfigRevision.state == "published",
    ).order_by(ConfigRevision.revision.desc()).limit(1).scalar_subquery()
    # A borrowed private reply must not become local history. Return to the
    # source through authorized retrieval. Group derivatives need all originals.
    days = config["max_retention_days"].as_string()
    retention = select(case(
        (days.is_(None), 3650),
        (days.op("~")("^[1-9][0-9]{0,3}$"), func.least(cast(days, Integer), 3650)),
        else_=0,
    )).where(
        ConfigRevision.state == "published",
    ).order_by(ConfigRevision.revision.desc()).limit(1).scalar_subquery()
    after = now - func.make_interval(0, 0, 0, func.coalesce(retention, 3650))
    local = available_batch(now=now, after=after)
    if group_sources:
        sharing = select(config["shared_events"].as_string()).where(
            ConfigRevision.state == "published",
        ).order_by(ConfigRevision.revision.desc()).limit(1).scalar_subquery()
        local = local | ((func.coalesce(sharing, "enabled") == "enabled") & available_batch(
            now=now, group_sources=group_sources, after=after,
        ))
    gist_available = select(MemoryGistBatch.id).where(
        enabled,
        MemoryGistBatch.id == source_id, MemoryGistBatch.window_id == owner.window_id,
        cast(MemoryGistBatch.version, String) == func.split_part(refs.c.ref, ":", 3),
        or_(kind == "gist", MemoryGistBatch.recent_until > now),
        local,
    ).correlate(refs, owner).exists()
    valid = case(
        # An exact lookup only answers that question. Don't replay a quote
        # or an obsolete appointment through a later ordinary prompt or summary.
        (kind.in_(("gist_original", "gist_plan")), False),
        (kind.in_(("gist", "gist_recent")), gist_available),
        (kind == "message", message_available),
        (kind == "shared", message_available & source_id.in_(group_sources)),
        (kind == "media", media_available),
        (kind == "knowledge", knowledge_available),
        else_=False,
    )
    # Only a retry of the original delivery has rechecked these exact revisions.
    # Ordinary history, including a new conversation, gets no such exception.
    available: ColumnElement[bool] = func.coalesce(valid, False)
    if delivery_projections:
        available = or_(
            available,
            kind.in_(("gist", "gist_recent", "gist_original", "gist_plan", "handoff"))
            & refs.c.ref.in_(delivery_projections),
        )
    invalid = select(refs.c.ref).where(~available).correlate(owner).exists()
    return owner.context_sources.is_(None) | ~invalid
