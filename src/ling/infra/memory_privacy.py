"""Read-only predicates for the shared memory cleanup ledger."""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    SQLColumnExpression,
    Text,
    and_,
    cast,
    func,
    literal,
    or_,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.infra.models import (
    ActorAccount,
    ArchiveReview,
    ArchiveReviewItem,
    MediaEvidenceRow,
    MemoryImportForgetMarker,
    MemoryPurgeTombstone,
    MemoryRow,
    Message,
    MessageAttachment,
    QQAccountClaim,
    Subject,
    Turn,
    User,
)

OPEN_PURGE_STATES = ("pending", "running", "failed")


def open_purge_exists(subject_id: str | SQLColumnExpression[str | None]) -> ColumnElement[bool]:
    return select(MemoryPurgeTombstone.id).where(
        MemoryPurgeTombstone.subject_id == subject_id,
        MemoryPurgeTombstone.state.in_(OPEN_PURGE_STATES),
    ).correlate_except(MemoryPurgeTombstone).exists()


def attached_media_source() -> ColumnElement[bool]:
    """平台纯媒体可以没有 Turn。附件行才是原消息与证据之间的连接。"""
    return select(MessageAttachment.id).where(
        MessageAttachment.evidence_id == MediaEvidenceRow.id,
        MessageAttachment.message_id == Message.id,
        MessageAttachment.window_id == MediaEvidenceRow.window_id,
        MessageAttachment.actor_id == MediaEvidenceRow.actor_id,
    ).correlate(Message, MediaEvidenceRow).exists()


def hidden_media_source() -> ColumnElement[bool]:
    source = MediaEvidenceRow.source_event_id
    hidden_message = select(Message.id).outerjoin(Turn, Turn.id == Message.turn_id).where(
        Message.window_id == MediaEvidenceRow.window_id, Message.role == "user",
        Message.sender_subject_id == MediaEvidenceRow.subject_id,
        or_(func.concat("message:", Message.id) == source, Turn.client_turn_id == source, attached_media_source()),
        or_(Message.memory_hidden_at.is_not(None), Message.retracted_at.is_not(None),
            Message.recalled_at.is_not(None), Message.recovery_record_only.is_(True)),
    ).correlate(MediaEvidenceRow).exists()
    return hidden_message | open_purge_exists(MediaEvidenceRow.subject_id)


async def has_open_purge(session: AsyncSession, *, subject_id: str) -> bool:
    """只在调用方的事务中查墓碑，未能确认时不能使用来源。"""
    pending = await session.scalar(select(open_purge_exists(subject_id)))
    if pending is None:
        raise RuntimeError("无法确认记忆清除状态")
    return pending


def active_message(*, include_confirmed_stops: bool = False) -> ColumnElement[bool]:
    state = Message.state == "completed"
    if include_confirmed_stops:
        state = state | confirmed_stop()
    return and_(
        Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
        Message.recalled_at.is_(None), state, Message.text != "",
    )


def confirmed_stop() -> ColumnElement[bool]:
    """A timed-out generation can still have an independently acknowledged text prefix."""
    return and_(
        Message.role == "actor", Message.state == "stopped", Message.output_modality == "text",
        Message.turn_id.is_not(None), Message.delivery_confirmed_at.is_not(None),
    )


def active_reviews(subject: str | None = None):
    """The login, both original and new ownership, and the exact live proof must still agree."""
    r = ArchiveReview
    claim = QQAccountClaim
    old, new = aliased(ActorAccount), aliased(ActorAccount)
    former, holder, owner = aliased(Subject), aliased(Subject), aliased(Subject)

    def belongs(person):
        other_login = select(User.id).where(User.subject_id == person.id).correlate(person).exists()
        return or_(person.id == r.subject_id, and_(person.merged_into == r.subject_id, ~other_login))

    query = (select(r).join(claim, claim.id == r.claim_id)
             .join(old, old.id == r.source_id).join(former, former.id == old.subject_id)
             .join(new, new.id == r.proof_id).join(holder, holder.id == new.subject_id)
             .join(owner, owner.id == r.subject_id).join(User, User.id == r.user_id).where(
                 r.ended_at.is_(None), owner.merged_into.is_(None),
                 User.subject_id == r.subject_id, User.disabled.is_(False),
                 old.subject_id == r.source_holder, belongs(former), belongs(holder),
                 old.external_account_id == r.owner, r.source_account == old.connector_instance + ":" + r.owner,
                 new.external_account_id == r.owner, new.updated_at == r.proof_version,
                 new.proof.in_(("admin", "proven")), new.revoked_at.is_(None),
                 claim.user_id == r.user_id, claim.subject_id == r.subject_id, claim.actor_id == r.actor_id,
                 claim.account_id == new.id, claim.namespace == new.connector_instance, claim.account == r.owner,
                 claim.status == "confirmed", claim.ended_at.is_(None),
                 claim.instance_id == new.private_route["instance"].as_string(),
                 claim.receiver == new.private_route["receiver"].as_string(),
                 new.private_route["subject"].as_string() == r.subject_id,
             ))
    return query.where(r.subject_id == subject) if subject is not None else query


def reviewed_fingerprint(row=MemoryRow):
    # Only immutable provenance and the approved version of the material.
    material = func.jsonb_build_array(
        row.id, row.import_batch, row.import_key, row.subject_id, row.source_account, row.import_proof,
        row.import_source, row.visibility, row.source_visibility, row.kind, row.text,
    )
    return func.encode(func.sha256(func.convert_to(cast(material, Text), "UTF8")), "hex")


def reviewed_items(subject: str | None = None):
    # Evaluate a small manifest as a set. A 30k-row archive must never multiply
    # the number of login or claim lookups by the size of the inventory.
    item = ArchiveReviewItem
    review = ArchiveReview
    original = aliased(MemoryRow)
    meta = original.import_source
    return (active_reviews(subject)
            .join(item, item.review_id == review.id).join(original, original.id == item.memory_id)
            .where(original.subject_id == review.subject_id, original.import_batch == review.batch,
                   original.source_account == review.source_account, original.visibility == "subject_private",
                   original.source_visibility == "subject_private", original.source_window_id.is_(None),
                   meta["owner_qq"].as_string() == review.owner,
                   meta["target_actor"].as_string() == review.actor_id,
                   meta["target_persona"].as_string() == review.persona_id,
                   item.fingerprint == reviewed_fingerprint(original))
            .with_only_columns(item.memory_id).correlate(None))


def verified_archive(scoped_subject_id: str | None = None) -> ColumnElement[bool]:
    """Use the same current login proof for the record and all of its projections."""
    forgotten_import = select(MemoryImportForgetMarker.source_key).where(
        MemoryImportForgetMarker.source_key == MemoryRow.import_key,
    ).exists()
    owner_has_login = select(User.id).where(User.subject_id == Subject.id).correlate(Subject).exists()
    account_key = func.concat(ActorAccount.connector_instance, ":", ActorAccount.external_account_id)
    owner_qq = MemoryRow.import_source["owner_qq"].as_string()
    target = MemoryRow.subject_id if scoped_subject_id is None else literal(scoped_subject_id)
    bindings = select(ActorAccount.external_account_id, account_key).join(
        Subject, Subject.id == ActorAccount.subject_id,
    ).where(
        ActorAccount.revoked_at.is_(None),
        ActorAccount.proof.in_(("proven", "admin")),
        or_(Subject.id == target, (Subject.merged_into == target) & ~owner_has_login),
    )
    proof = func.concat(ActorAccount.id, "@", cast(func.extract("epoch", ActorAccount.updated_at) * 1000000, BigInteger))
    # A matching QQ and a current proof must come from the same binding, even
    # when this login has verified the same number on several connectors.
    unversioned = MemoryRow.import_proof.is_(None) & or_(
        MemoryRow.visibility == "group_scope", MemoryRow.import_source["batch_version"].as_string().is_(None),
    )
    verified_import: ColumnElement[bool]
    if scoped_subject_id is None:
        verified_import = bindings.where(
            ActorAccount.external_account_id == owner_qq, account_key == MemoryRow.source_account,
            or_(unversioned, proof == MemoryRow.import_proof),
        ).correlate(MemoryRow).exists()
    else:
        # The inventory can hash the small set of current accounts once per
        # statement. No authorization is cached across queries.
        versions = bindings.add_columns(proof)
        verified_import = (MemoryRow.subject_id == scoped_subject_id) & or_(
            unversioned & tuple_(owner_qq, MemoryRow.source_account).in_(bindings),
            tuple_(owner_qq, MemoryRow.source_account, MemoryRow.import_proof).in_(versions),
        )
    return and_(
        ~forgotten_import, MemoryRow.archive_reason.is_distinct_from("source_restricted"),
        or_(verified_import, MemoryRow.id.in_(reviewed_items(scoped_subject_id))),
    )
