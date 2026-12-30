"""Find and erase memory material for a verified source, including restored copies."""

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Select, and_, case, cast, delete, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB, array, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.compaction import dissolve_compactions
from ling.domains.memory.gist_store import withdraw_shares
from ling.domains.memory.graph import clear_memory_graph
from ling.domains.memory.purge import PURGEABLE_TOPICS
from ling.infra.models import (
    EntityRow,
    MemoryEmbeddingRow,
    MemoryEntityRow,
    MemoryEpisode,
    MemoryGistBatch,
    MemoryImportForgetMarker,
    MemoryRetrievalLog,
    MemoryRow,
    MemorySourceForgetMarker,
    Message,
    OutboxEvent,
    SharedArrangement,
    SharedArrangementEvidence,
)

_FORGET_COMMAND = re.compile(r"(?:请)?(?:帮我)?忘(?:掉|记)(?P<target>[^\r\n]{1,240})")
_QUOTED_SOURCE = re.compile(
    r"(?:我(?:在这段对话里|在这里|刚才)?说过的)?"
    r"(?:『([^』]+)』|「([^」]+)」|“([^”]+)”)"
    r"(?:这(?:句|条)(?:话|记忆)?)?"
)
# A discarded draft followed by a new writing direction is an edit. Leave
# ambiguous withdrawals, including material inside a quotation, on the
# clarification path. These exceptions never select anything for erasure.
_DRAFT_EDIT = re.compile(
    r"(?:(?:[上前这那]一?[版稿]|旧版)(?:的?(?:剧本|台词|对白|分镜|文案|草稿|设定))?"
    r"|(?:刚才|之前|前面|原来|旧)的?(?:剧本|台词|对白|分镜|文案|草稿|设定))"
    r"[，,。.!！；;\s]+(?:请)?(?:帮我|给我|我们|咱们)?(?:再|重新)?(?:写|改|换|按|用|把|重来|重写|重画)"
)
# A completed lapse (“忘记了”，“忘记跟你说了”) ends at a clause
# boundary. A request with a target after “了” still needs clarification.
_EVERYDAY_LAPSE = re.compile(
    r"忘记(?:(?:带|拿|(?:[跟和对]你)?说|问|告诉|关|开|回)[^，,。.!！；;\n]*)?了(?:[，,。.!！；;\s]|$)"
)
_FACT_TARGETS = {
    "住址": "lives_in", "地址": "lives_in", "我住哪": "lives_in", "住在哪里": "lives_in",
    "工作地点": "works_at", "工作单位": "works_at",
}
FORGET_CLARIFICATION = "请引用要忘掉的那句原话，或在记忆库里选中一条记忆。"


@dataclass(frozen=True)
class ForgetRequest:
    quote: str | None = None
    slot: str | None = None


def parse_forget_request(text: str) -> ForgetRequest | None:
    """Recognize a standalone command. Only a quoted source or a named fact can delete."""
    match = _FORGET_COMMAND.fullmatch(text.strip().rstrip("。！!"))
    if match is None or "\x00" in text:
        return None
    target = match["target"].strip()
    if target.endswith(("?", "？", "吗", "么")):
        return None
    if quoted := _QUOTED_SOURCE.fullmatch(target):
        phrase = next(part.strip() for part in quoted.groups() if part is not None)
        if len(phrase) >= 2:
            return ForgetRequest(quote=phrase)
    if _DRAFT_EDIT.match(target) or _EVERYDAY_LAPSE.match(match[0]):
        return None
    return ForgetRequest(slot=_FACT_TARGETS.get(target.removeprefix("我的")))


async def match_source(
    session: AsyncSession, *, request: ForgetRequest, subject_id: str, window_id: str,
    before_sequence: int,
) -> tuple[str, str] | None:
    facts = select(MemoryRow.id).where(
        MemoryRow.source_message_id == Message.id, MemoryRow.subject_id == subject_id,
        MemoryRow.source_window_id == window_id,
        MemoryRow.retracted.is_(False), MemoryRow.archived_at.is_(None),
    )
    sources = select(Message).where(
        Message.window_id == window_id, Message.role == "user",
        Message.sender_subject_id == subject_id, Message.turn_id.is_not(None),
        Message.sequence < before_sequence, Message.retracted_at.is_(None),
        Message.memory_hidden_at.is_(None),
    )
    if request.quote is not None:
        episode = select(MemoryEpisode.id).where(
            MemoryEpisode.source_message_id == Message.id,
            MemoryEpisode.subject_id == subject_id, MemoryEpisode.window_id == window_id,
            MemoryEpisode.archived_at.is_(None),
        )
        sources = sources.where(
            Message.text.contains(request.quote, autoescape=True), or_(facts.exists(), episode.exists()),
        )
    else:
        sources = sources.where(facts.where(MemoryRow.slot == request.slot).exists())
    matches = (await session.scalars(sources.limit(2).with_for_update(of=Message))).all()
    if len(matches) != 1:
        return None
    source = matches[0]
    source_turn = source.turn_id
    if source_turn is None:
        return None
    return source.id, source_turn


async def erase_import(
    session: AsyncSession, *, source_key: str, subject_id: str, forgotten_at: datetime,
) -> set[str]:
    """The archive key follows its corrections across account splits."""
    from ling.domains.memory.archive_gists import invalidate
    from ling.domains.memory.archive_lineage import family
    from ling.infra.models import MemoryImportAlias

    keys = await family(session, source_key)
    await session.execute(insert(MemoryImportForgetMarker).on_conflict_do_nothing(), [
        {"source_key": key, "subject_id": subject_id, "forgotten_at": forgotten_at} for key in keys
    ])
    rows = (await session.execute(delete(MemoryRow).where(
        MemoryRow.import_key.in_(keys),
    ).returning(MemoryRow.id, MemoryRow.subject_id))).all()
    await session.execute(delete(MemoryImportAlias).where(MemoryImportAlias.source_key.in_(keys)))
    await invalidate(session, [row.id for row in rows])
    await _delete_memory_derivatives(session, [row.id for row in rows], [])
    return {row.subject_id for row in rows}


async def mark_source(
    session: AsyncSession, *, subject_id: str, message_id: str, window_id: str, turn_id: str,
    forgotten_at: datetime,
) -> None:
    await session.execute(
        insert(MemorySourceForgetMarker).values(
            message_id=message_id, subject_id=subject_id, window_id=window_id,
            turn_id=turn_id, forgotten_at=forgotten_at,
        ).on_conflict_do_nothing(index_elements=[MemorySourceForgetMarker.message_id])
    )


@dataclass(frozen=True)
class SourceRecords:
    assertions: list[str]
    episodes: list[str]


async def collect_records(
    session: AsyncSession, *, subject_id: str, message_id: str, turn_id: str, refs: tuple[str, ...],
) -> SourceRecords:
    assertion_ids = list(await session.scalars(select(MemoryRow.id).where(
        MemoryRow.subject_id == subject_id,
        or_(
            MemoryRow.turn_id == turn_id,
            MemoryRow.source_message_id == message_id,
            cast(MemoryRow.source_event_ids, JSONB).has_any(array(refs)),
        ),
    ).with_for_update()))
    episode_ids = list(await session.scalars(select(MemoryEpisode.id).where(
        MemoryEpisode.subject_id == subject_id,
        or_(MemoryEpisode.turn_id == turn_id, MemoryEpisode.source_message_id == message_id),
    )))
    return SourceRecords(assertion_ids, episode_ids)


async def erase_records(
    session: AsyncSession, *, subject_id: str, message_id: str, turn_id: str, records: SourceRecords,
) -> None:
    from ling.domains.memory.group_jargon import erase_learned_words

    await erase_learned_words(session, message_id=message_id)
    assertion_ids, episode_ids = records.assertions, records.episodes
    affected = (
        MemoryGistBatch.subject_id == subject_id,
        MemoryGistBatch.message_ids.contains([message_id]),
    )
    await withdraw_shares(session, *affected, erase=True)
    await session.execute(delete(MemoryGistBatch).where(*affected))
    await session.execute(delete(SharedArrangement).where(
        SharedArrangement.id.in_(select(SharedArrangementEvidence.arrangement_id).where(
            SharedArrangementEvidence.message_id == message_id,
        )),
    ))
    event_condition = or_(
        OutboxEvent.payload["turn_id"].as_string() == turn_id,
        OutboxEvent.payload["message_id"].as_string() == message_id,
    )
    await session.execute(update(OutboxEvent).where(
        event_condition, OutboxEvent.topic.in_(PURGEABLE_TOPICS),
    ).values(
        state=case(
            (OutboxEvent.state.in_(("pending", "in_flight")), "cancelled"),
            else_=OutboxEvent.state,
        ),
        payload={"purged": True}, last_error="memory_source_forgotten",
    ))

    # A legacy summary may have inherited event references without the
    # original turn id. Its archived inputs still carry an explicit link.
    summaries = await dissolve_compactions(session, subject_id=subject_id, changed=assertion_ids)
    assertion_ids.extend(set(summaries).difference(assertion_ids))
    if assertion_ids:
        # A legacy summary can be corrected repeatedly without passing the
        # forgotten turn to its edits. Follow only revisions made by supersede:
        # later statements can point at the same predecessor but have their own
        # turn and start with revision zero, even for a spoken correction.
        revisions = select(MemoryRow.id, MemoryRow.consent_revision).where(
            MemoryRow.subject_id == subject_id,
        )
        edits = revisions.where(MemoryRow.id.in_(assertion_ids)).cte(recursive=True)
        edits = edits.union(revisions.join(edits, MemoryRow.supersedes == edits.c.id).where(
            MemoryRow.turn_id.is_(None), MemoryRow.source_message_id.is_(None),
            MemoryRow.consent_revision == edits.c.consent_revision + 1,
        ))
        assertion_ids.extend(await session.scalars(select(MemoryRow.id).where(
            MemoryRow.subject_id == subject_id, MemoryRow.id.in_(select(edits.c.id)),
            MemoryRow.id.not_in(assertion_ids),
        ).with_for_update()))
    await _delete_memory_derivatives(session, assertion_ids, episode_ids)
    await session.execute(delete(MemoryRow).where(MemoryRow.id.in_(assertion_ids)))
    await session.execute(delete(MemoryEpisode).where(MemoryEpisode.id.in_(episode_ids)))
    await clear_memory_graph(session, subject_id=subject_id)


def dependent_records(*, subject_id: str, previous_message_id: str) -> Select[tuple[str]]:
    """A surviving experience may have depended on the previous message for context."""
    return select(MemoryRow.id).join(
        MemoryEpisode, MemoryEpisode.source_message_id == MemoryRow.source_message_id,
    ).where(
        MemoryRow.subject_id == subject_id, MemoryEpisode.previous_message_id == previous_message_id,
    )


async def clear_retrieval_logs(session: AsyncSession, windows: Select[tuple[str]]) -> None:
    await session.execute(delete(MemoryRetrievalLog).where(MemoryRetrievalLog.window_id.in_(windows)))


async def _delete_memory_derivatives(
    session: AsyncSession, memory_ids: list[str], episode_ids: list[str],
) -> None:
    if not memory_ids and not episode_ids:
        return
    links = or_(
        and_(MemoryEntityRow.record_type == "memory", MemoryEntityRow.memory_id.in_(memory_ids)),
        and_(MemoryEntityRow.record_type == "experience", MemoryEntityRow.memory_id.in_(episode_ids)),
    )
    entity_ids = list(await session.scalars(
        delete(MemoryEntityRow).where(links).returning(MemoryEntityRow.entity_id)
    ))
    if entity_ids:
        await session.execute(delete(EntityRow).where(
            EntityRow.id.in_(entity_ids),
            ~select(MemoryEntityRow.entity_id).where(MemoryEntityRow.entity_id == EntityRow.id).exists(),
        ))
    await session.execute(delete(MemoryEmbeddingRow).where(
        MemoryEmbeddingRow.memory_id.in_([*memory_ids, *episode_ids]),
    ))
