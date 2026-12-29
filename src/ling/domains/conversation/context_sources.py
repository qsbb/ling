"""Check whether a retained model input can still use its recorded sources."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import (
    ColumnElement,
    Integer,
    String,
    and_,
    any_,
    case,
    cast,
    false,
    func,
    literal,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import aliased

from ling.contracts.v1 import TurnState
from ling.infra.gist_privacy import available_batch
from ling.infra.models import (
    ConfigRevision,
    ConversationAttemptSnapshot,
    GroupArrival,
    GroupSource,
    KnowledgeItem,
    MediaEvidenceRow,
    MemoryGistBatch,
    MemoryPurgeTombstone,
    Message,
    SelfExperienceRow,
    Turn,
    Window,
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
    delivery_projections: Collection[str] = (), setting_source: str | None = None,
    speech_origins: Collection[str] = (),
    checked_awareness: tuple[str, Collection[str]] | None = None,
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
    experience_available = select(SelfExperienceRow.id).where(
        SelfExperienceRow.id == source_id, SelfExperienceRow.archived_at.is_(None),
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
        (kind.in_(("gist_original", "gist_plan", "current_fact")), False),
        (kind.in_(("gist", "gist_recent")), gist_available),
        # A past utterance has explicit references to both the speaker's
        # message and its inputs. Exact wording is rechecked at delivery.
        (kind.in_(("message", "past_speech", "lookup")), message_available),
        (kind.in_(("experience", "past_action")), experience_available),
        (kind == "shared", message_available & source_id.in_(group_sources)),
        (kind == "media", media_available),
        (kind == "knowledge", knowledge_available),
        else_=False,
    )
    # Only a retry of the original delivery has rechecked these exact revisions.
    # Ordinary history, including a new conversation, gets no such exception.
    available: ColumnElement[bool] = func.coalesce(valid, False)
    # Only the same identified audience can see a reply influenced by the
    # current setting. Summaries, review and cross-window recall get no grant.
    if setting_source:
        available = or_(available, (kind == "relationship_setting") & (refs.c.ref == setting_source))
    if speech_origins:
        available = or_(
            available,
            kind.in_(("speech_origin", "speech_share"))
            & (refs.c.ref == any_(literal(list(speech_origins), type_=ARRAY(String)))),
        )
    # Sharing a fact with a window never lets another window borrow this reply.
    # Only freshly revalidated receipts may admit the original local history.
    if checked_awareness and checked_awareness[1]:
        target, verified = checked_awareness
        available = or_(
            available,
            (owner.window_id == target) & (kind == "awareness")
            & (refs.c.ref == any_(literal(list(verified), type_=ARRAY(String)))),
        )
    if delivery_projections:
        available = or_(
            available,
            kind.in_(("gist", "gist_recent", "gist_original", "gist_plan", "archive", "private_scope", "private_core", "private_rule", "private_view", "awareness",
                      "handoff", "current_fact",
                      "relationship_setting", "group_advice", "group_word", "group_view", "group_rule", "video_review"))
            & refs.c.ref.in_(delivery_projections),
        )
    invalid = select(refs.c.ref).where(~available).correlate(owner).exists()
    return owner.context_sources.is_(None) | ~invalid


def other_persona_reply(persona_id: str | None) -> ColumnElement[bool]:
    """Another persona's reply is not our first-person dialogue.

    Compare the actual attempt, not the window's initial persona or the
    revision of a persona. Legacy messages without a snapshot stay readable.
    """
    if persona_id is None:
        return false()
    attempt = ConversationAttemptSnapshot
    return (Message.role == "actor") & select(attempt.turn_id).where(
        attempt.turn_id == Message.turn_id, attempt.attempt == Message.attempt,
        func.coalesce(attempt.persona_id, "") != persona_id,
    ).correlate(Message).exists()


def visible_to_model(
    *, group_sources: Collection[str] = (), setting_source: str | None = None, speech_origins: Collection[str] = (),
    checked_awareness: tuple[str, Collection[str]] | None = None,
) -> ColumnElement[bool]:
    """**能进模型上下文的消息**的 SQL 条件（唯一判据，三处共用）。

    两种撤回的落点全在这里：

    - 没被撤回 → 可见；
    - 撤回但**她当时已看过**（`retracted_after_seen = true`）→ 仍可见
      （渲染层加「（这条消息后来被撤回了）」）；
    - 撤回且她没看过（`false`，以及迁移 0056 之前的 NULL 旧数据）→ 不可见。

    为什么收成一个函数：这条判据同时被"历史取数""未读队列""摘要素材"用到，
    三处各写一遍必然漂——而漂的后果是某一条路径把撤回的消息又捞回去，
    而且**只在特定入口**出现，最难查。
    """
    from ling.infra.group_identity import interval

    excluded = select(GroupSource.id).where(interval(), GroupSource.excluded.is_(True)).correlate(Message).exists()
    withdrawn = select(GroupArrival.id).where(
        GroupArrival.message_id == Message.id, GroupArrival.event_key.is_not(None),
        GroupArrival.recalled_at.is_not(None),
    ).correlate(Message).exists()
    return ~excluded & ~withdrawn & Message.recovery_record_only.is_(False) & Message.memory_hidden_at.is_(None) & context_sources_available(
        Message, group_sources=group_sources, setting_source=setting_source, speech_origins=speech_origins,
        checked_awareness=checked_awareness,
    ) & or_(
        Message.retracted_at.is_(None),
        Message.retracted_after_seen.is_(True),
    )


def _current_attempt() -> ColumnElement[bool]:
    return select(Turn.id).where(
        Turn.id == Message.turn_id,
        Turn.window_id == Message.window_id,
        Turn.attempt == Message.attempt,
        Turn.state == TurnState.completed.value,
    ).correlate(Message).exists()


def delivered_reply() -> ColumnElement[bool]:
    """Receipt for the retained message, never proof of any action described in its text.

    A proactive message without a dialogue turn can still have its own receipt.
    The existing visibility and source checks remain the caller's responsibility.
    """
    from ling.infra.memory_privacy import confirmed_stop

    web = select(Window.id).where(
        Window.id == Message.window_id, Window.channel == "web",
    ).correlate(Message).exists()
    stopped = and_(confirmed_stop(), ~web, select(Turn.id).where(
        Turn.id == Message.turn_id, Turn.window_id == Message.window_id,
        Turn.attempt == Message.attempt, Turn.state.in_((TurnState.stopped.value, TurnState.completed.value)),
    ).correlate(Message).exists())
    return and_(
        Message.role == "actor", Message.recalled_at.is_(None), Message.retracted_at.is_(None),
        or_(stopped, and_(Message.state == TurnState.completed.value,
                          or_(Message.turn_id.is_(None), _current_attempt()))),
        or_(
            and_(web, Message.output_modality == "text"),
            and_(Message.output_modality == "voice", Message.speech_delivery_state == "delivered"),
            Message.delivery_confirmed_at.is_not(None),
        ),
    )


def completed_actor_message(
    *, group_sources: Collection[str] = (), setting_source: str | None = None,
    speech_origins: Collection[str] = (),
    checked_awareness: tuple[str, Collection[str]] | None = None,
) -> ColumnElement[bool]:
    # Use the retained final reply from the completed attempt.
    return and_(
        Message.role == "actor",
        Message.state == TurnState.completed.value,
        Message.memory_hidden_at.is_(None),
        Message.retracted_at.is_(None),
        Message.recalled_at.is_(None),
        context_sources_available(
            Message, group_sources=group_sources, setting_source=setting_source, speech_origins=speech_origins,
            checked_awareness=checked_awareness,
        ),
        _current_attempt(),
    )
