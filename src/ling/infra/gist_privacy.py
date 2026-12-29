"""Live checks shared by indexing, reading and reusing derived conversation context."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import (
    ColumnElement,
    DateTime,
    and_,
    any_,
    case,
    cast,
    func,
    literal,
    or_,
    select,
    true,
)

from ling.infra.memory_privacy import active_message, open_purge_exists, verified_archive
from ling.infra.models import (
    ActorAccount,
    ArchiveReview,
    MemoryEpisode,
    MemoryRow,
    Message,
    SessionPolicyRow,
    Subject,
    Turn,
    Window,
    utcnow,
)
from ling.infra.models import MemoryGistBatch as Batch

PRIVATE = ("subject_private", "window_private")


def _private_summary() -> ColumnElement[bool]:
    # The original private-only importer stored the entire QQ session id
    # before it started recording scope. Check the peer, not just the channel.
    meta = MemoryRow.import_source
    session = meta["session_id"].as_string()
    return or_(
        meta["scope"].as_string() == "private",
        and_(
            meta["scope"].as_string().is_(None), meta["source"].as_string() == "astrbot_memory_companion",
            meta["platform"].as_string().in_(("qq", "onebot", "aiocqhttp")),
            func.coalesce(meta["group_id"].as_string(), "") == "",
            session.op("~*")("^[^:]+:(friendmessage|privatemessage|friend|private):[1-9][0-9]{4,19}$"),
            func.split_part(session, ":", 3) == meta["owner_qq"].as_string(),
        ),
    )


def eligible_import(
    now: datetime, *, subject: str | None = None, assertions: bool = False,
) -> ColumnElement[bool]:
    """Imported episodes are summaries, never a local utterance or a group grant."""
    row = MemoryRow
    return and_(
        row.import_key.is_not(None), row.subject_id == (subject if subject else Batch.subject_id),
        row.kind.in_(("episode", "assertion")) if assertions else row.kind == "episode",
        row.visibility == "subject_private",
        row.source_visibility == "subject_private", row.source_window_id.is_(None),
        _private_summary(),
        row.source_message_id.is_(None), row.archived_at.is_(None), row.retracted.is_(False),
        row.superseded_by.is_(None), row.text != "", row.created_at <= now,
        row.created_at + func.make_interval(0, 0, 0, row.retention_days) > now,
        or_(row.valid_from.is_(None), row.valid_from <= now),
        or_(row.valid_until.is_(None), row.valid_until > now),
    )


def usable_import(
    now: datetime, *, subject: str | None = None, assertions: bool = False,
) -> ColumnElement[bool]:
    return eligible_import(now, subject=subject, assertions=assertions) & verified_archive(subject)


def archive_fingerprint():
    # Do not include volatile fields like access count, or an individual read
    # would invalidate every dependent experience.
    material = func.concat_ws("|", MemoryRow.import_key, MemoryRow.source_account, MemoryRow.text)
    return func.encode(func.sha256(func.convert_to(material, "UTF8")), "hex")


def _archive_check(now: datetime, cutoffs: list[datetime | ColumnElement[datetime]]) -> ColumnElement[bool]:
    count = select(func.count()).select_from(MemoryRow).where(
        MemoryRow.id == any_(Batch.import_ids), usable_import(now),
        *(MemoryRow.created_at > cutoff for cutoff in cutoffs),
        archive_fingerprint() == Batch.fingerprints[MemoryRow.id].astext,
    ).correlate(Batch).scalar_subquery()
    size = func.cardinality(Batch.import_ids)
    approved = Batch.basis["archive_reproof"].astext
    current = or_(approved.is_(None), approved.in_(
        select(ArchiveReview.id).where(ArchiveReview.ended_at.is_(None)).correlate(None)
    ))
    return case(
        (size == 0, Batch.kind != "archive"),
        else_=and_(
            Batch.visibility == "subject_private", Batch.kind.in_(("archive", "period")),
            count == size, current,
        ),
    )


def _current_route(group: bool) -> ColumnElement[bool]:
    proof = Batch.basis["binding"]
    holder = select(Subject.id).where(
        Subject.id == ActorAccount.subject_id,
        or_(Subject.id == Batch.subject_id, Subject.merged_into == Batch.subject_id),
    ).correlate(ActorAccount, Batch).exists()
    login = select(ActorAccount.id).where(
        ActorAccount.id == proof["login"].astext,
        ActorAccount.subject_id == proof["holder"].astext, holder,
        ActorAccount.revoked_at.is_(None), ActorAccount.proof == proof["proof"].astext,
        ActorAccount.updated_at == cast(proof["bound"].astext, DateTime(timezone=True)),
        Window.connector_window_ref == ActorAccount.connector_instance + ":private:" + ActorAccount.external_account_id,
    ).correlate(Window, Batch).exists()
    return or_(
        Window.channel == "web",
        and_(
            Window.origin_status == proof["origin"].astext,
            Window.origin_instance_id.is_not_distinct_from(proof["instance"].astext),
            func.encode(func.sha256(func.convert_to(Window.connector_window_ref, "UTF8")), "hex")
            == proof["route"].astext,
            true() if group else login,
        ),
    )


def available_batch(
    *, group_sources: Collection[str] | None = None, ready: bool = True,
    now: datetime | None = None, retention_days: int | None = None,
    after: ColumnElement[datetime] | None = None,
) -> ColumnElement[bool]:
    """A missing dependency rejects the entire proposal, even if no phrase cited it."""
    now = now or utcnow()
    group = group_sources is not None
    cutoffs: list[datetime | ColumnElement[datetime]] = []
    if after is not None:
        cutoffs.append(after)
    if retention_days is not None:
        cutoffs.append(now - timedelta(days=retention_days))
    origin = (
        and_(Batch.visibility == "group_scope", Batch.message_ids.contained_by(list(group_sources or ())))
        if group else Batch.visibility.in_(PRIVATE)
    )
    scope = select(Window.id).where(
        _current_route(group),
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
        *(Message.created_at > cutoff for cutoff in cutoffs),
        func.coalesce(func.cardinality(Message.context_sources), 0) == 0,
        func.encode(func.sha256(func.convert_to(Message.text, "UTF8")), "hex")
        == Batch.fingerprints[Message.id].astext,
        or_(
            and_(Message.role == "user", Message.origin == "user_statement", episode, or_(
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
        origin, Batch.valid_until > now, scope, Batch.basis["replaced_by"].astext.is_(None),
        # A confirmed memory has no original left to age out of the count below.
        *(Batch.last_at > cutoff for cutoff in cutoffs),
        select(Subject.id).where(Subject.id == Batch.subject_id, Subject.merged_into.is_(None)).correlate(Batch).exists(),
        func.coalesce(access, "per_window") != "sealed", ~open_purge_exists(Batch.subject_id),
        func.cardinality(Batch.import_ids) == 0 if group else _archive_check(now, cutoffs),
        or_(
            and_(Batch.kind.in_(("live", "history", "period")), func.cardinality(Batch.message_ids) > 0),
            and_(literal(not group), Batch.kind.in_(("archive", "period")), func.cardinality(Batch.import_ids) > 0),
            and_(literal(not group), Batch.kind == "confirmed", Batch.sealed.is_(True), func.cardinality(Batch.message_ids) == 0),
        ),
        count == func.cardinality(Batch.message_ids),
    )


def not_folded(subject_id: str | None, retention_days: int) -> ColumnElement[bool]:
    """Honor the owner's decisions even when the temporary merge is no longer readable."""
    from ling.infra.models import MemoryGist, MemoryGistDecision

    replacements = select(func.jsonb_array_elements_text(Batch.basis["folded"])).where(
        Batch.subject_id == subject_id if subject_id else true(), Batch.kind == "period",
        available_batch(retention_days=retention_days),
    ).correlate(None)
    retired = select(MemoryGistDecision.event_id).where(
        MemoryGistDecision.subject_id == subject_id if subject_id else true(),
        MemoryGistDecision.action == "retire",
    ).correlate(None)
    return and_(MemoryGist.id.not_in(replacements), MemoryGist.id.not_in(retired))
