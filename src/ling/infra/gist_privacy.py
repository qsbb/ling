"""Live checks shared by indexing, reading and reusing derived conversation context."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, any_, func, literal, or_, select, true

from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    MemoryEpisode,
    Message,
    SessionPolicyRow,
    Turn,
    Window,
    utcnow,
)
from ling.infra.models import MemoryGistBatch as Batch

PRIVATE = ("subject_private", "window_private")


def available_batch(
    *, group_sources: Collection[str] | None = None, ready: bool = True, now: datetime | None = None, retention_days: int | None = None,
) -> ColumnElement[bool]:
    """A missing dependency rejects the entire proposal, even if no phrase cited it."""
    now = now or utcnow()
    group = group_sources is not None
    origin = (
        and_(Batch.visibility == "group_scope", Batch.message_ids.contained_by(list(group_sources or ())))
        if group else Batch.visibility.in_(PRIVATE)
    )
    scope = select(Window.id).where(
        Window.id == Batch.window_id, true() if group else Window.subject_id == Batch.subject_id,
        Window.actor_id == Batch.actor_id, Window.persona_id == Batch.persona_id,
        Window.channel == Batch.channel, Window.visibility == Batch.visibility,
        Window.platform_account_ref.is_not_distinct_from(Batch.account_ref),
        Window.platform_identity.is_not_distinct_from(Batch.identity_ref),
        Window.archived.is_(False), Window.recovery_owner_subject_id.is_(None),
    ).correlate(Batch).exists()
    access = select(SessionPolicyRow.mode).where(
        SessionPolicyRow.subject_id == Batch.subject_id,
    ).correlate(Batch).scalar_subquery()
    episode = select(MemoryEpisode.id).where(
        MemoryEpisode.source_message_id == Message.id,
        MemoryEpisode.turn_id == Message.turn_id,
        MemoryEpisode.window_id == Batch.window_id, MemoryEpisode.subject_id == Batch.subject_id,
        MemoryEpisode.source_visibility == Batch.visibility,
        MemoryEpisode.archived_at.is_(None),
    ).correlate(Message, Batch).exists()
    attempt = select(Turn.id).where(
        Turn.id == Message.turn_id, Turn.window_id == Message.window_id,
        Turn.state == "completed", Turn.attempt == Message.attempt,
    ).correlate(Message).exists()
    count = select(func.count()).select_from(Message).where(
        Message.id == any_(Batch.message_ids), Message.window_id == Batch.window_id,
        active_message(), Message.recovery_record_only.is_(False),
        Message.created_at > now - timedelta(days=retention_days) if retention_days is not None else true(),
        func.coalesce(func.cardinality(Message.context_sources), 0) == 0,
        func.encode(func.sha256(func.convert_to(Message.text, "UTF8")), "hex")
        == Batch.fingerprints[Message.id].astext,
        or_(
            and_(Message.role == "user", episode, or_(
                Message.sender_subject_id == Batch.subject_id, and_(literal(not group), Message.sender_subject_id.is_(None)),
            )),
            and_(literal(not group), Message.role == "actor", attempt, or_(
                and_(Batch.channel == "web", Message.output_modality == "text"),
                Message.delivery_confirmed_at.is_not(None),
            )),
        ),
    ).correlate(Batch).scalar_subquery()
    return and_(
        Batch.processed == Batch.version if ready else Batch.version > 0,
        origin, Batch.valid_until > now, scope,
        func.coalesce(access, "per_window") != "sealed", ~open_purge_exists(Batch.subject_id),
        or_(
            and_(Batch.kind != "confirmed", func.cardinality(Batch.message_ids) > 0),
            and_(literal(not group), Batch.kind == "confirmed", Batch.sealed.is_(True), func.cardinality(Batch.message_ids) == 0),
        ),
        count == func.cardinality(Batch.message_ids),
    )


def not_folded(subject_id: str | None, retention_days: int) -> ColumnElement[bool]:
    """Collapse only those events named by a currently readable revision or merge."""
    from ling.infra.models import MemoryGist

    replacements = select(func.jsonb_array_elements_text(Batch.basis["folded"])).where(
        Batch.subject_id == subject_id if subject_id else true(), Batch.kind == "period",
        available_batch(retention_days=retention_days),
    ).correlate(None)
    return MemoryGist.id.not_in(replacements)
