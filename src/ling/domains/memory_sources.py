"""Read-only evidence and retention checks shared by recall and self-motivated intents."""

from __future__ import annotations

from sqlalchemy import ColumnElement, and_, func, literal, or_, select, tuple_

from ling.domains.conversation.service import (
    completed_actor_message,
    context_sources_available,
    delivered_reply,
)
from ling.domains.knowledge.service import PROCEDURE_SOURCE_SLOT, procedure_source_available
from ling.domains.media.service import INBOUND_SCOPE, SEDIMENT_SLOT, readable_media_evidence
from ling.infra.models import (
    ActorAccount,
    ConsentRule,
    KnowledgeItem,
    MediaEvidenceRow,
    MemoryEpisode,
    MemoryImportForgetMarker,
    MemoryRow,
    Message,
    MessageAttachment,
    Subject,
    User,
    Window,
    utcnow,
)

ACTOR_IMPRESSION_SLOT = "actor_impression"


def effective_retention_days(row: object, *, max_retention_days: int) -> int:
    """A shorter row lifetime survives a policy change. Legacy rows use the current limit."""
    limit = max(1, int(max_retention_days))
    raw = getattr(row, "retention_days", None)
    return limit if raw is None else max(1, min(int(raw), limit))


def active_source(
    model: type[MemoryRow] | type[MemoryEpisode], *, scoped_subject_id: str | None = None,
) -> ColumnElement[bool]:
    """A linked source must still belong to its original window and be available."""
    window_id = model.source_window_id if issubclass(model, MemoryRow) else model.window_id
    speaker = Message.role == "user"
    if model is MemoryRow:
        speaker = or_(
            speaker,
            and_(MemoryRow.slot == "pinned_message", delivered_reply(), context_sources_available(Message)),
        )
    active = select(Message.id).where(
        Message.id == model.source_message_id,
        Message.window_id == window_id,
        speaker,
        Message.memory_hidden_at.is_(None),
        Message.retracted_at.is_(None),
        Message.recalled_at.is_(None),
    ).exists()
    eligible = or_(model.source_message_id.is_(None), active)
    if model is MemoryRow:
        original_reply = select(Message.id).where(
            Message.id == MemoryRow.value,
            Message.window_id == MemoryRow.source_window_id,
            Message.turn_id == MemoryRow.turn_id,
            completed_actor_message(),
        ).correlate(MemoryRow).exists()
        eligible = eligible & or_(
            MemoryRow.slot.is_distinct_from(ACTOR_IMPRESSION_SLOT),
            and_(MemoryRow.source_message_id.is_not(None), original_reply),
        )
        current_document = select(KnowledgeItem.id).where(
            KnowledgeItem.id == MemoryRow.value,
            KnowledgeItem.claim == MemoryRow.text,
            procedure_source_available(MemoryRow.subject_id, utcnow()),
        ).correlate(MemoryRow).exists()
        eligible = eligible & or_(MemoryRow.slot.is_distinct_from(PROCEDURE_SOURCE_SLOT), current_document)
        current_material = select(MediaEvidenceRow.id).where(
            MediaEvidenceRow.id == MemoryRow.value,
            MediaEvidenceRow.window_id == MemoryRow.source_window_id,
            MediaEvidenceRow.subject_id == MemoryRow.subject_id,
            readable_media_evidence(now=utcnow()), MediaEvidenceRow.describe_failed_at.is_(None),
        ).correlate(MemoryRow).exists()
        eligible = eligible & or_(MemoryRow.slot.is_distinct_from(SEDIMENT_SLOT), current_material)
        # A selected read pin uses its typed attachment ID as its value. An
        # ordinary text pin has no value. Keep the former tied to that exact QQ
        # route and to the original subject's currently permitted evidence.
        grant = select(ConsentRule.id).where(
            ConsentRule.subject_id == MemoryRow.subject_id,
            ConsentRule.scope == INBOUND_SCOPE,
            ConsentRule.granted.is_(True),
            or_(ConsentRule.valid_until.is_(None), ConsentRule.valid_until > utcnow()),
        ).correlate(MemoryRow).exists()
        source_read = select(MessageAttachment.id).join(Window, Window.id == MessageAttachment.window_id).where(
            MessageAttachment.id == MemoryRow.value,
            MessageAttachment.message_id == MemoryRow.source_message_id,
            Window.id == MemoryRow.source_window_id,
            Window.subject_id == MemoryRow.subject_id,
            Window.channel == "onebot", Window.visibility.in_(("window_private", "subject_private")),
            Window.archived.is_(False), Window.contact_unavailable_reason.is_(None),
            MessageAttachment.actor_id == Window.actor_id,
            Window.platform_account_ref == MemoryRow.source_account,
            MessageAttachment.platform_ref["receiver"].as_string() == Window.platform_account_ref,
            MessageAttachment.platform_ref["instance"].as_string() == func.split_part(
                func.coalesce(Window.connector_window_ref, Window.title), ":private:", 1,
            ),
            or_(
                MessageAttachment.kind.in_(("file", "forward", "link")),
                select(MediaEvidenceRow.id).where(
                    MediaEvidenceRow.id == MessageAttachment.evidence_id,
                    readable_media_evidence(now=utcnow()),
                ).correlate(MessageAttachment).exists(),
            ),
        ).correlate(MemoryRow).exists()
        eligible = eligible & or_(
            MemoryRow.slot.is_distinct_from("pinned_message"), MemoryRow.value.is_(None), grant & source_read,
        )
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
        verified_import: ColumnElement[bool]
        if scoped_subject_id is None:
            verified_import = bindings.where(
                ActorAccount.external_account_id == owner_qq, account_key == MemoryRow.source_account,
            ).correlate(MemoryRow).exists()
        else:
            # One subject's current account pairs can be hashed once in this
            # statement, not searched once per imported assertion. Never cache
            # authorization between queries. Enforce the asserted scope here.
            eligible = eligible & (MemoryRow.subject_id == scoped_subject_id)
            verified_import = tuple_(owner_qq, MemoryRow.source_account).in_(bindings)
        eligible = eligible & or_(MemoryRow.import_key.is_(None), ~forgotten_import & verified_import)
    return eligible
