"""Source-grounded event and period nodes for the memory star map.

The graph is a navigation projection over ``memories`` and ``memory_episodes``.
It never treats vector similarity, a nearby timestamp, or a topic label as proof
that two records describe one event. Records join an event only when they share
an explicit source event/message key inside the same audience boundary. Period
themes are a second, weaker layer built from at least two already independent
events. Their summaries are marked as compilations so callers can keep them
separate from user statements and model inferences.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple

from sqlalchemy import and_, delete, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.service import _topic_tokens, active_source
from ling.infra.models import (
    MemoryEpisode,
    MemoryGraphEventRow,
    MemoryGraphEventSourceRow,
    MemoryGraphThemeMemberRow,
    MemoryGraphThemeRow,
    MemoryRow,
    Message,
    Subject,
    utcnow,
)

GraphPart = Literal["events", "themes"]
GRAPH_VERSION = "memory-graph-v1"
MAX_BUILD_SOURCES = 10_000
MAX_TOPIC_EVENTS = 500
MAX_TOPIC_TERMS = 5
_GENERIC_TERMS = {
    "今天", "昨天", "明天", "我们", "用户", "事情", "问题", "记录", "然后", "一起",
    "聊天", "一个", "后来", "关于", "进行", "现在", "可能", "这次", "那个",
}


@dataclass(frozen=True)
class _Source:
    kind: str
    id: str
    subject_id: str
    text: str
    visibility: str
    source_visibility: str
    source_window_id: str | None
    occurred_at: datetime
    source_event_ids: tuple[str, ...]
    source_message_id: str | None
    previous_message_id: str | None
    confidence: float | None
    origin: str

    @property
    def boundary(self) -> str:
        return f"{self.visibility}:{self.source_visibility}:{self.source_window_id or ''}"


@dataclass(frozen=True)
class GraphBuildResult:
    events: int
    themes: int
    sources: int
    skipped_sources: int
    built_at: datetime


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _source_time(row: MemoryRow | MemoryEpisode) -> datetime:
    if isinstance(row, MemoryEpisode):
        return _aware(row.occurred_at or row.created_at)
    return _aware(row.valid_from or row.created_at)


def _active_graph_source(
    model: type[MemoryRow] | type[MemoryEpisode], *, scoped_subject_id: str | None = None,
) -> Any:
    """Apply the memory source gate and require linked messages to be complete."""
    source_message_id = model.source_message_id
    complete_message = select(Message.id).where(
        Message.id == source_message_id,
        Message.state == "completed",
        Message.text != "",
    ).exists()
    return and_(
        active_source(model, scoped_subject_id=scoped_subject_id),
        or_(source_message_id.is_(None), complete_message),
    )


def _event_id(dedupe_key: str) -> str:
    return f"mge_{_key_digest(dedupe_key)[:32]}"


def _theme_id(dedupe_key: str) -> str:
    return f"mgt_{_key_digest(dedupe_key)[:32]}"


def _key_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _union_find(size: int) -> tuple[list[int], Any, Any]:
    parent = list(range(size))
    rank = [0] * size

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root == right_root:
            return
        if rank[left_root] < rank[right_root]:
            left_root, right_root = right_root, left_root
        parent[right_root] = left_root
        if rank[left_root] == rank[right_root]:
            rank[left_root] += 1

    return parent, find, union


def _load_source(row: MemoryRow | MemoryEpisode) -> _Source:
    if isinstance(row, MemoryEpisode):
        return _Source(
            kind="episode",
            id=row.id,
            subject_id=row.subject_id,
            text=row.summary.strip(),
            visibility=row.visibility,
            source_visibility=row.source_visibility,
            source_window_id=row.window_id,
            occurred_at=_source_time(row),
            source_event_ids=tuple(str(value) for value in (row.source_event_ids or [])),
            source_message_id=row.source_message_id,
            previous_message_id=row.previous_message_id,
            confidence=None,
            origin=row.origin,
        )
    return _Source(
        kind="memory",
        id=row.id,
        subject_id=row.subject_id,
        text=row.text.strip(),
        visibility=row.visibility,
        source_visibility=row.source_visibility,
        source_window_id=row.source_window_id,
        occurred_at=_source_time(row),
        source_event_ids=tuple(str(value) for value in (row.source_event_ids or [])),
        source_message_id=row.source_message_id,
        previous_message_id=None,
        confidence=float(row.confidence) if row.confidence is not None else None,
        origin=row.origin,
    )


def _source_keys(source: _Source) -> tuple[str, ...]:
    """Return only explicit keys that can prove a shared event."""
    boundary = source.boundary
    keys = [f"{boundary}:event:{event_id}" for event_id in source.source_event_ids if event_id]
    if source.source_message_id:
        keys.append(f"{boundary}:message:{source.source_message_id}")
    if source.previous_message_id:
        keys.append(f"{boundary}:message:{source.previous_message_id}")
    if keys:
        return tuple(dict.fromkeys(keys))
    # A source without evidence is still browseable, but can never merge with
    # another source. Its own id makes the singleton event stable across rebuilds.
    return (f"{boundary}:record:{source.kind}:{source.id}",)


class _SummaryPart(NamedTuple):
    kind: str
    id: str
    text: str
    occurred_at: datetime


def _event_summary(sources: Sequence[_Source | _SummaryPart]) -> str:
    """Compile source text without inventing a result or a participant."""
    ordered = sorted(sources, key=lambda item: (item.occurred_at, item.id))
    episodes = [item for item in ordered if item.kind == "episode" and item.text]
    if episodes:
        return episodes[0].text[:600]
    unique: list[str] = []
    for source in ordered:
        text = source.text.strip()
        if text and text not in unique:
            unique.append(text)
    return "；".join(unique[:2])[:600] or "有来源的往事"


_CLOCK = re.compile(
    r"(?:星期|周)[一二三四五六日天]|凌晨|早上|上午|中午|下午|傍晚|晚上|"
    r"[零一二两三四五六七八九十百〇\d]+(?:年|月|日|号|点半?|时|分|秒)|\d{1,2}:\d{2}"
)


def _theme_tokens(text: str) -> set[str]:
    return _topic_tokens(_CLOCK.sub(" ", text)) - _GENERIC_TERMS


def _has_topic(terms: set[str]) -> bool:
    # Sliding bigrams of a single three-character fragment (e.g. 散步时)
    # are one clue. Require a whole word or two independent clues.
    if any(len(term) >= 4 for term in terms):
        return True
    return any(
        a != b and (a.isascii() or b.isascii() or (a[-1] != b[0] and b[-1] != a[0]))
        for a in terms for b in terms
    )


def _topic_terms(texts: list[str]) -> list[str]:
    counts: dict[str, int] = defaultdict(int)
    for text in texts:
        for term in _theme_tokens(text):
            counts[term] += 1
    # Recheck even older materialized groups against the current live text.
    # Secondary keywords can be displayed, but cannot bridge separate groups.
    if not _has_topic({term for term, count in counts.items() if count == len(texts)}):
        return []
    return [
        term for term, count in sorted(counts.items(), key=lambda item: (-item[1], -len(item[0]), item[0]))
        if count >= 2
    ][:MAX_TOPIC_TERMS]


def _theme_summary(terms: list[str]) -> str:
    return f"这段时间有几件事都提到：{'、'.join(terms)}"


def _period_start(value: datetime) -> datetime:
    value = _aware(value)
    return datetime(value.year, value.month, 1, tzinfo=value.tzinfo or UTC)


def _period_end(start: datetime) -> datetime:
    if start.month == 12:
        return datetime(start.year + 1, 1, 1, tzinfo=start.tzinfo or UTC)
    return datetime(start.year, start.month + 1, 1, tzinfo=start.tzinfo or UTC)


async def _source_rows(
    session: AsyncSession,
    *,
    subject_id: str,
    now: datetime,
    max_sources: int = MAX_BUILD_SOURCES,
) -> list[_Source]:
    """Read active source records with the same gates as normal memory recall."""
    episode_rows: list[MemoryEpisode] = list(await session.scalars(
        select(MemoryEpisode)
        .where(
            MemoryEpisode.subject_id == subject_id,
            MemoryEpisode.archived_at.is_(None),
            MemoryEpisode.summary != "",
            _active_graph_source(MemoryEpisode),
        )
        .order_by(MemoryEpisode.occurred_at.desc(), MemoryEpisode.id.desc())
        .limit(max_sources)
    ))
    memory_rows: list[MemoryRow] = list(await session.scalars(
        select(MemoryRow)
        .where(
            MemoryRow.subject_id == subject_id,
            MemoryRow.retracted.is_(False),
            MemoryRow.archived_at.is_(None),
            MemoryRow.text != "",
            or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now),
            _active_graph_source(MemoryRow),
        )
        .order_by(func.coalesce(MemoryRow.valid_from, MemoryRow.created_at).desc(), MemoryRow.id.desc())
        .limit(max_sources)
    ))
    source_rows: list[MemoryEpisode | MemoryRow] = [*episode_rows, *memory_rows]
    rows = [_load_source(row) for row in source_rows]
    rows.sort(key=lambda item: (item.occurred_at, item.kind, item.id), reverse=True)
    return rows[:max_sources]


def _event_groups(sources: list[_Source]) -> list[list[_Source]]:
    parent, find, union = _union_find(len(sources))
    owners: dict[str, int] = {}
    for index, source in enumerate(sources):
        for key in _source_keys(source):
            previous = owners.get(key)
            if previous is None:
                owners[key] = index
            else:
                union(index, previous)
    groups: dict[int, list[_Source]] = defaultdict(list)
    for index, source in enumerate(sources):
        groups[find(index)].append(source)
    return sorted(groups.values(), key=lambda group: min(item.occurred_at for item in group))


def _shared_topics(bucket: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group directly supported sets. A shared member never joins two topics."""
    postings: dict[str, set[int]] = defaultdict(set)
    for i, event in enumerate(bucket):
        for token in _theme_tokens(event["summary"]):
            postings[token].add(i)

    # Coalesce terms with identical support before intersecting short clues.
    # The common case of thousands of repeats needs just one membership set.
    support: dict[frozenset[int], set[str]] = defaultdict(set)
    for token, matches in postings.items():
        if len(matches) >= 2:
            support[frozenset(matches)].add(token)
    candidates = {ids for ids, terms in support.items() if _has_topic(terms)}
    singles: dict[int, list[frozenset[int]]] = defaultdict(list)
    for ids, words in support.items():
        if ids in candidates:
            continue
        compared: set[frozenset[int]] = set()
        for i in ids:
            for other in singles[i]:
                if other in compared:
                    continue
                compared.add(other)
                common = ids & other
                if len(common) >= 2 and _has_topic(words | support[other]):
                    candidates.add(common)
            singles[i].append(ids)

    # Keep maximal memberships. Distinct overlapping sets remain navigable.
    kept: dict[int, list[frozenset[int]]] = defaultdict(list)
    result = []
    for ids in sorted(candidates, key=lambda group: (-len(group), sorted(group))):
        if any(ids <= larger for larger in kept[min(ids)]):
            continue
        result.append([bucket[i] for i in sorted(ids)])
        for i in ids:
            kept[i].append(ids)
    return result


def _theme_groups(
    events: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]], list[str]]]:
    """Build weak period themes from already independent events."""
    buckets: dict[tuple[datetime, str, str, str | None], list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        visibility = event["visibility"]
        source_visibility = event["source_visibility"]
        source_window_id = (
            event["source_window_id"]
            if source_visibility in {"window_private", "group_scope"}
            else None
        )
        buckets[(
            _period_start(event["occurred_start"]), visibility, source_visibility, source_window_id,
        )].append(event)

    themes: list[tuple[str, list[dict[str, Any]], list[str]]] = []
    for (period_start, visibility, source_visibility, source_window_id), bucket in buckets.items():
        if len(bucket) < 2:
            continue
        for component in _shared_topics(bucket):
            terms = _topic_terms([event["summary"] for event in component])
            if not terms:
                continue
            key = (
                f"{period_start.isoformat()}:{visibility}:{source_visibility}:{source_window_id or ''}:"
                f"{','.join(sorted(event['id'] for event in component))}"
            )
            themes.append((key, component, terms))
    return themes


async def build_memory_graph(
    session: AsyncSession,
    *,
    subject_id: str,
    now: datetime | None = None,
    max_sources: int = MAX_BUILD_SOURCES,
) -> GraphBuildResult:
    """Rebuild the subject's derived graph in one transaction.

    The caller owns the transaction. Derived rows are replaced after all source
    records have passed the current retention and visibility gates, so a retry is
    idempotent and a revoked source cannot leave a stale node behind.
    """
    moment = _aware(now or utcnow())
    await session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
    if await has_open_purge(session, subject_id=subject_id):
        return GraphBuildResult(events=0, themes=0, sources=0, skipped_sources=0, built_at=moment)

    sources = await _source_rows(session, subject_id=subject_id, now=moment, max_sources=max_sources)
    groups = _event_groups(sources)
    event_specs: list[dict[str, Any]] = []
    for group in groups:
        source_keys = sorted(key for source in group for key in _source_keys(source))
        dedupe_key = source_keys[0]
        event_specs.append({
            "id": _event_id(dedupe_key),
            "dedupe_key": _key_digest(dedupe_key),
            "subject_id": subject_id,
            "summary": _event_summary(group),
            "visibility": group[0].visibility,
            "source_visibility": group[0].source_visibility,
            "source_window_id": group[0].source_window_id,
            "occurred_start": min(source.occurred_at for source in group),
            "occurred_end": max(source.occurred_at for source in group),
            "source_event_ids": list(dict.fromkeys(event_id for source in group for event_id in source.source_event_ids)),
            "confidence": min(
                (source.confidence for source in group if source.confidence is not None),
                default=None,
            ),
            "sources": group,
        })

    # Derived graph rows are disposable. Delete in dependency order, then insert
    # the complete new projection before the transaction commits.
    event_ids = select(MemoryGraphEventRow.id).where(MemoryGraphEventRow.subject_id == subject_id)
    theme_ids = select(MemoryGraphThemeRow.id).where(MemoryGraphThemeRow.subject_id == subject_id)
    await session.execute(delete(MemoryGraphThemeMemberRow).where(MemoryGraphThemeMemberRow.theme_id.in_(theme_ids)))
    await session.execute(delete(MemoryGraphThemeRow).where(MemoryGraphThemeRow.subject_id == subject_id))
    await session.execute(delete(MemoryGraphEventSourceRow).where(MemoryGraphEventSourceRow.event_id.in_(event_ids)))
    await session.execute(delete(MemoryGraphEventRow).where(MemoryGraphEventRow.subject_id == subject_id))

    for spec in event_specs:
        session.add(MemoryGraphEventRow(
            id=spec["id"], subject_id=subject_id, summary=spec["summary"],
            summary_origin="source_compilation", visibility=spec["visibility"],
            source_visibility=spec["source_visibility"], source_window_id=spec["source_window_id"],
            occurred_start=spec["occurred_start"], occurred_end=spec["occurred_end"],
            source_event_ids=spec["source_event_ids"], confidence=spec["confidence"],
            dedupe_key=spec["dedupe_key"], state="active", invalidated_at=None,
        ))
        for position, source in enumerate(sorted(spec["sources"], key=lambda item: (item.occurred_at, item.id))):
            session.add(MemoryGraphEventSourceRow(
                event_id=spec["id"], source_kind=source.kind, source_id=source.id, position=position,
            ))
    await session.flush()

    theme_specs = _theme_groups(event_specs)
    theme_members: list[MemoryGraphThemeMemberRow] = []
    for theme_key, component, terms in theme_specs:
        period_start = _period_start(min(event["occurred_start"] for event in component))
        source_visibility = component[0]["source_visibility"]
        theme_id = _theme_id(theme_key)
        session.add(MemoryGraphThemeRow(
            id=theme_id,
            subject_id=subject_id,
            summary=f"这段时间有几件事都提到：{'、'.join(terms)}",
            summary_origin="topic_compilation",
            visibility=component[0]["visibility"],
            source_visibility=source_visibility,
            source_window_id=(
                component[0]["source_window_id"]
                if source_visibility in {"window_private", "group_scope"}
                else None
            ),
            period_start=period_start,
            period_end=_period_end(period_start),
            topic_terms=terms,
            confidence=0.3,
            dedupe_key=_key_digest(theme_key),
            state="active",
            invalidated_at=None,
        ))
        for position, event in enumerate(sorted(component, key=lambda item: (item["occurred_start"], item["id"]))):
            theme_members.append(MemoryGraphThemeMemberRow(
                theme_id=theme_id, event_id=event["id"], position=position,
            ))

    await session.flush()
    session.add_all(theme_members)
    await session.flush()
    return GraphBuildResult(
        events=len(event_specs),
        themes=len(theme_specs),
        sources=len(sources),
        skipped_sources=max(0, len(sources) - sum(len(group) for group in groups)),
        built_at=moment,
    )


async def clear_memory_graph(session: AsyncSession, *, subject_id: str) -> None:
    """Delete the disposable projection when a subject forgets its sources."""
    event_ids = select(MemoryGraphEventRow.id).where(
        MemoryGraphEventRow.subject_id == subject_id
    )
    theme_ids = select(MemoryGraphThemeRow.id).where(
        MemoryGraphThemeRow.subject_id == subject_id
    )
    await session.execute(delete(MemoryGraphThemeMemberRow).where(
        MemoryGraphThemeMemberRow.theme_id.in_(theme_ids)
    ))
    await session.execute(delete(MemoryGraphThemeRow).where(
        MemoryGraphThemeRow.subject_id == subject_id
    ))
    await session.execute(delete(MemoryGraphEventSourceRow).where(
        MemoryGraphEventSourceRow.event_id.in_(event_ids)
    ))
    await session.execute(delete(MemoryGraphEventRow).where(
        MemoryGraphEventRow.subject_id == subject_id
    ))


def _live_memory(subject_id: str, moment: datetime) -> Any:
    return and_(
        MemoryRow.subject_id == subject_id,
        MemoryRow.retracted.is_(False), MemoryRow.archived_at.is_(None), MemoryRow.text != "",
        or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > moment),
        _active_graph_source(MemoryRow, scoped_subject_id=subject_id),
    )


def _live_episode(subject_id: str) -> Any:
    return and_(
        MemoryEpisode.subject_id == subject_id,
        MemoryEpisode.archived_at.is_(None), MemoryEpisode.summary != "",
        _active_graph_source(MemoryEpisode),
    )


async def _active_source_map(
    session: AsyncSession,
    *,
    subject_id: str,
    links: list[MemoryGraphEventSourceRow],
    now: datetime,
    existing: dict[tuple[str, str], MemoryRow | MemoryEpisode] | None = None,
) -> dict[tuple[str, str], MemoryRow | MemoryEpisode]:
    records: dict[tuple[str, str], MemoryRow | MemoryEpisode] = (
        dict(existing) if existing else {}
    )
    memory_ids = list(dict.fromkeys(
        link.source_id
        for link in links
        if link.source_kind == "memory" and ("memory", link.source_id) not in records
    ))
    episode_ids = list(dict.fromkeys(
        link.source_id
        for link in links
        if link.source_kind == "episode" and ("episode", link.source_id) not in records
    ))
    if memory_ids:
        memory_query = (
            select(MemoryRow)
            .options(
                load_only(
                    MemoryRow.id,
                    MemoryRow.subject_id,
                    MemoryRow.text,
                    MemoryRow.visibility,
                    MemoryRow.source_visibility,
                    MemoryRow.source_window_id,
                    MemoryRow.valid_from,
                    MemoryRow.created_at,
                    MemoryRow.source_event_ids,
                    MemoryRow.source_message_id,
                    MemoryRow.confidence,
                    MemoryRow.origin,
                )
            )
            .where(
                MemoryRow.id.in_(memory_ids),
                _live_memory(subject_id, now),
            )
        )
        for row in await session.scalars(memory_query):
            records[("memory", row.id)] = row
    if episode_ids:
        episode_query = (
            select(MemoryEpisode)
            .options(
                load_only(
                    MemoryEpisode.id,
                    MemoryEpisode.subject_id,
                    MemoryEpisode.summary,
                    MemoryEpisode.visibility,
                    MemoryEpisode.source_visibility,
                    MemoryEpisode.window_id,
                    MemoryEpisode.occurred_at,
                    MemoryEpisode.created_at,
                    MemoryEpisode.source_event_ids,
                    MemoryEpisode.source_message_id,
                    MemoryEpisode.previous_message_id,
                    MemoryEpisode.origin,
                )
            )
            .where(
                MemoryEpisode.id.in_(episode_ids),
                _live_episode(subject_id),
            )
        )
        for episode_row in await session.scalars(episode_query):
            records[("episode", episode_row.id)] = episode_row
    return records


def _source_payload(row: MemoryRow | MemoryEpisode) -> dict[str, Any]:
    if isinstance(row, MemoryEpisode):
        return {
            "source_id": row.id, "source_kind": "episode", "text": row.summary,
            "occurred_at": _source_time(row).isoformat(), "origin": row.origin,
            "visibility": row.visibility, "source_visibility": row.source_visibility,
            "source_window_id": row.window_id, "source_message_id": row.source_message_id,
            "source_event_ids": list(row.source_event_ids or []),
            "can_open_original": row.source_message_id is not None,
        }
    return {
        "source_id": row.id, "source_kind": "memory", "text": row.text,
        "occurred_at": _source_time(row).isoformat(), "origin": row.origin,
        "visibility": row.visibility, "source_visibility": row.source_visibility,
        "source_window_id": row.source_window_id, "source_message_id": row.source_message_id,
        "source_event_ids": list(row.source_event_ids or []),
        "can_open_original": row.source_message_id is not None,
    }


async def read_event(
    session: AsyncSession,
    *,
    subject_id: str,
    event_id: str,
) -> dict[str, Any] | None:
    if await has_open_purge(session, subject_id=subject_id):
        return None
    events, _ = await _load_events(
        session, subject_id=subject_id, event_ids=[event_id], moment=utcnow(), with_sources=True,
    )
    return events[0] if events else None


def _event_payload(
    event: MemoryGraphEventRow,
    *,
    source_records: list[MemoryRow | MemoryEpisode],
) -> dict[str, Any]:
    sources = [_load_source(row) for row in source_records]
    confidence_values = [source.confidence for source in sources if source.confidence is not None]
    return {
        "id": event.id,
        "node_type": "event",
        "summary": _event_summary(sources),
        "summary_origin": event.summary_origin,
        "visibility": event.visibility,
        "source_visibility": event.source_visibility,
        "source_window_id": event.source_window_id,
        "occurred_start": min(source.occurred_at for source in sources).isoformat(),
        "occurred_end": max(source.occurred_at for source in sources).isoformat(),
        "source_event_ids": list(dict.fromkeys(
            event_id for source in sources for event_id in source.source_event_ids
        )),
        "confidence": min(confidence_values, default=None),
        "source_count": len(source_records),
        "source_ids": [source.id for source in sources],
    }


def _event_scope(
    subject_id: str, from_at: datetime | None, to_at: datetime | None,
) -> list[Any]:
    event = MemoryGraphEventRow
    scope = [event.subject_id == subject_id, event.state == "active"]
    if from_at is not None:
        scope.append(event.occurred_end >= _aware(from_at))
    if to_at is not None:
        scope.append(event.occurred_start < _aware(to_at))
    return scope


def _theme_scope(
    subject_id: str, from_at: datetime | None, to_at: datetime | None,
) -> list[Any]:
    theme = MemoryGraphThemeRow
    scope = [theme.subject_id == subject_id, theme.state == "active"]
    if from_at is not None:
        scope.append(theme.period_end >= _aware(from_at))
    if to_at is not None:
        scope.append(theme.period_start < _aware(to_at))
    return scope


async def _load_events(
    session: AsyncSession, *, subject_id: str, event_ids: Sequence[str],
    moment: datetime, with_sources: bool = False,
    from_at: datetime | None = None, to_at: datetime | None = None,
) -> tuple[list[dict[str, Any]], datetime | None]:
    """Batch live sources, preserving page or theme member order. Caller checks purge."""
    if not event_ids:
        return [], None
    rows = await session.scalars(select(MemoryGraphEventRow).where(
        MemoryGraphEventRow.id.in_(event_ids),
        *_event_scope(subject_id, from_at, to_at),
    ))
    by_id = {row.id: row for row in rows}
    if not by_id:
        return [], None
    link = MemoryGraphEventSourceRow
    links = list(await session.scalars(select(link).where(
        link.event_id.in_(by_id.keys()),
    ).order_by(link.position, link.source_id)))
    records = await _active_source_map(session, subject_id=subject_id, links=links, now=moment)
    by_event: dict[str, list[MemoryRow | MemoryEpisode]] = defaultdict(list)
    for source in links:
        record = records.get((source.source_kind, source.source_id))
        if record is not None:
            by_event[source.event_id].append(record)

    events = []
    for event_id in event_ids:
        sources = by_event.get(event_id)
        if sources:
            payload = _event_payload(by_id[event_id], source_records=sources)
            if with_sources:
                payload["sources"] = [_source_payload(row) for row in sources]
            events.append(payload)
    return events, max(row.updated_at for row in by_id.values())


async def project_correction(
    session: AsyncSession, *, subject_id: str, old_id: str, new_id: str,
) -> None:
    """Refresh only the linked event, under the subject lock held by supersede.

    The nightly job still discovers new topic groups. Reading a theme already
    compiles its text from live sources; drop obsolete membership immediately.
    """
    now = utcnow()
    replacement = await session.scalar(select(MemoryRow).where(
        MemoryRow.id == new_id, MemoryRow.supersedes == old_id, _live_memory(subject_id, now),
    ))
    if replacement is None:
        return
    source = _load_source(replacement)
    edge = MemoryGraphEventSourceRow
    event = await session.scalar(select(MemoryGraphEventRow).join(
        edge, edge.event_id == MemoryGraphEventRow.id,
    ).where(
        MemoryGraphEventRow.subject_id == subject_id, edge.source_kind == "memory", edge.source_id == old_id,
    ))
    if event is None:
        # A new library item may not have been seen by any rebuild yet.
        key = min(_source_keys(source))
        event = await session.get(MemoryGraphEventRow, _event_id(key))
        if event is None:
            event = MemoryGraphEventRow(
                id=_event_id(key), dedupe_key=_key_digest(key), subject_id=subject_id,
                summary=source.text[:600], visibility=source.visibility, source_visibility=source.source_visibility,
                source_window_id=source.source_window_id, source_event_ids=list(source.source_event_ids),
                occurred_start=source.occurred_at, occurred_end=source.occurred_at, confidence=source.confidence,
            )
            session.add(event)
            await session.flush()
    if (
        event.subject_id != subject_id or event.state != "active" or event.visibility != source.visibility
        or event.source_visibility != source.source_visibility
    ):
        return

    links = list(await session.scalars(select(edge).where(edge.event_id == event.id)))
    old = next((link for link in links if link.source_kind == "memory" and link.source_id == old_id), None)
    if event.source_window_id != source.source_window_id:
        # An explicit correction can supply the first original for a legacy singleton.
        # A mixed event must be repartitioned by the next build, never moved wholesale.
        if (not old or len(links) != 1 or event.source_window_id is not None
                or not source.source_window_id or not source.source_message_id
                or source.visibility != "subject_private" or source.source_visibility != "subject_private"):
            return
        event.source_window_id = source.source_window_id
    if old:
        old.source_id = new_id
    else:
        link = edge(event_id=event.id, source_kind="memory", source_id=new_id, position=len(links))
        session.add(link)
        links.append(link)
    records = await _active_source_map(
        session, subject_id=subject_id, links=links, now=now, existing={("memory", new_id): replacement},
    )
    sources = sorted((_load_source(row) for row in records.values()), key=lambda item: (item.occurred_at, item.id))
    event.summary = _event_summary(sources)
    event.occurred_start, event.occurred_end = sources[0].occurred_at, sources[-1].occurred_at
    event.source_event_ids = list(dict.fromkeys(key for item in sources for key in item.source_event_ids))
    event.confidence = min((item.confidence for item in sources if item.confidence is not None), default=None)
    event.updated_at = now
    member = MemoryGraphThemeMemberRow
    theme = MemoryGraphThemeRow
    terms = set(_topic_tokens(event.summary))
    for membership, period, topics in await session.execute(
        select(member, theme.period_start, theme.topic_terms).join(theme, theme.id == member.theme_id)
        .where(member.event_id == event.id, theme.subject_id == subject_id)
    ):
        if _period_start(event.occurred_start) != period or not terms.intersection(topics):
            await session.delete(membership)
    await session.flush()


async def _read_graph_page(
    session: AsyncSession, *, subject_id: str, moment: datetime,
    event_scope: list[Any], limit: int, offset: int,
) -> tuple[int, list[str]]:
    link = MemoryGraphEventSourceRow
    event = MemoryGraphEventRow
    # Restrict the links first. Joining the union of all eligible sources back
    # to events can make PostgreSQL rescan that union for every event.
    scoped = select(event.id, event.occurred_start, link.source_id, link.source_kind).join_from(
        event, link, link.event_id == event.id,
    ).where(*event_scope).cte("scoped_event_links")
    cols = (scoped.c.id, scoped.c.occurred_start)
    memory_events = select(*cols).join_from(scoped, MemoryRow, scoped.c.source_id == MemoryRow.id).where(
        scoped.c.source_kind == "memory", _live_memory(subject_id, moment),
    )
    episode_events = select(*cols).join_from(scoped, MemoryEpisode, scoped.c.source_id == MemoryEpisode.id).where(
        scoped.c.source_kind == "episode", _live_episode(subject_id),
    )
    # UNION deduplicates both within and across source types before counting
    # and paging. Both branches project the event's own timestamp.
    visible = memory_events.union(episode_events).cte("visible_events")
    count = select(func.count().label("total")).select_from(visible).subquery()
    page = select(visible).order_by(
        visible.c.occurred_start.desc(), visible.c.id.desc(),
    ).limit(max(0, limit)).offset(max(0, offset)).subquery()
    stmt = select(count.c.total, page.c.id).select_from(count.outerjoin(page, true())).order_by(
        page.c.occurred_start.desc(), page.c.id.desc(),
    )
    rows = (await session.execute(stmt)).all()
    return rows[0].total, [row.id for row in rows if row.id is not None]


def _live_summary_parts(scoped, cols, subject_id: str, moment: datetime):
    memory_parts = select(*cols, MemoryRow.text, func.coalesce(MemoryRow.valid_from, MemoryRow.created_at)).join_from(
        scoped, MemoryRow, MemoryRow.id == scoped.c.source_id,
    ).where(scoped.c.source_kind == "memory", _live_memory(subject_id, moment))
    episode_parts = select(*cols, MemoryEpisode.summary, MemoryEpisode.occurred_at).join_from(
        scoped, MemoryEpisode, MemoryEpisode.id == scoped.c.source_id,
    ).where(scoped.c.source_kind == "episode", _live_episode(subject_id))
    return memory_parts.union_all(episode_parts)


async def _graph_points(
    session: AsyncSession, *, subject_id: str, moment: datetime, event_scope: list[Any],
) -> list[tuple[str, str, str]]:
    event = MemoryGraphEventRow
    link = MemoryGraphEventSourceRow
    scoped = select(link.event_id, link.source_kind, link.source_id).join_from(
        event, link, link.event_id == event.id,
    ).where(*event_scope).cte("atlas_events")
    cols = (scoped.c.event_id, scoped.c.source_kind, scoped.c.source_id)
    parts = _live_summary_parts(scoped, cols, subject_id, moment)
    entries: dict[str, list[_SummaryPart]] = defaultdict(list)
    for eid, kind, sid, body, at in await session.execute(parts):
        entries[eid].append(_SummaryPart(kind, sid, body.strip(), _aware(at)))
    points = [
        (eid, min(item.occurred_at for item in group).isoformat(), _event_summary(group))
        for eid, group in entries.items()
    ]
    return sorted(points, key=lambda p: (p[1], p[0]), reverse=True)


async def _graph_themes(
    session: AsyncSession, *, subject_id: str, moment: datetime,
    event_scope: list[Any], theme_scope: list[Any],
) -> list[dict[str, Any]]:
    theme_row = MemoryGraphThemeRow
    themes = list(await session.scalars(select(theme_row).where(*theme_scope).order_by(
        theme_row.period_start.desc(), theme_row.id.desc(),
    )))
    if not themes:
        return []

    # Themes cover the entire date range (even on an empty page), not just
    # this page's events. Only the minimal live summary inputs need to cross
    # the DB boundary; never trust cached event/period summaries after revoke.
    member = MemoryGraphThemeMemberRow
    link = MemoryGraphEventSourceRow
    event = MemoryGraphEventRow
    scoped = select(member.theme_id, member.event_id, member.position, link.source_kind, link.source_id).join_from(
        member, event, member.event_id == event.id,
    ).join(theme_row, member.theme_id == theme_row.id).join(
        link, link.event_id == member.event_id,
    ).where(*event_scope, *theme_scope).cte("theme_members")
    cols = (scoped.c.theme_id, scoped.c.event_id, scoped.c.position, scoped.c.source_kind, scoped.c.source_id)
    parts = _live_summary_parts(scoped, cols, subject_id, moment)

    # Do not hydrate whole source/event ORM objects for a member outside the
    # current page. _event_summary is shared, including episode preference,
    # chronology, distinct memory text and length bounds.
    groups: dict[str, dict[tuple[int, str], list[_SummaryPart]]] = defaultdict(lambda: defaultdict(list))
    for tid, eid, position, kind, sid, body, at in await session.execute(parts):
        groups[tid][(position, eid)].append(_SummaryPart(kind, sid, body.strip(), _aware(at)))
    result = []
    for theme in themes:
        members = groups.get(theme.id, {})
        if len(members) < 2:
            continue
        ordered = sorted(members)
        terms = _topic_terms([_event_summary(members[key]) for key in ordered])
        if terms:
            result.append({
                "id": theme.id, "node_type": "theme", "summary": _theme_summary(terms),
                "summary_origin": theme.summary_origin, "visibility": theme.visibility,
                "source_visibility": theme.source_visibility, "source_window_id": theme.source_window_id,
                "period_start": _aware(theme.period_start).isoformat(),
                "period_end": _aware(theme.period_end).isoformat(), "topic_terms": terms,
                "confidence": theme.confidence, "event_ids": [eid for _, eid in ordered],
            })
    return result


async def read_graph(
    session: AsyncSession,
    *,
    subject_id: str,
    from_at: datetime | None = None,
    to_at: datetime | None = None,
    limit: int = 100,
    offset: int = 0,
    part: GraphPart | None = None,
    atlas: bool = False,
) -> dict[str, Any]:
    purging = await has_open_purge(session, subject_id=subject_id)
    state = "purging" if purging else "ready"
    moment = utcnow()
    event_scope = _event_scope(subject_id, from_at, to_at)
    theme_scope = _theme_scope(subject_id, from_at, to_at)

    total = 0
    events: list[dict[str, Any]] = []
    generated = None
    if not purging and part != "themes":
        total, page_ids = await _read_graph_page(
            session, subject_id=subject_id, moment=moment, event_scope=event_scope, limit=limit, offset=offset,
        )
        events, generated = await _load_events(
            session, subject_id=subject_id, event_ids=page_ids, moment=moment,
            from_at=from_at, to_at=to_at,
        )

    # A theme-only request has no page. Its members must be re-authorized for
    # this request, even if a previous event page is already on screen.
    themes: list[dict[str, Any]] = []
    if not purging and (part == "themes" or (part is None and total > 0)):
        themes = await _graph_themes(
            session, subject_id=subject_id, moment=moment, event_scope=event_scope, theme_scope=theme_scope,
        )
    if part == "themes":
        view = {"part": part, "state": state, "themes": themes, "total_themes": len(themes)}
        if atlas and not purging:
            view["points"] = await _graph_points(
                session, subject_id=subject_id, moment=moment, event_scope=event_scope,
            )
        return view

    page: dict[str, Any] = {
        "graph_version": GRAPH_VERSION,
        "generated_at": _aware(generated).isoformat() if generated else None,
        "events": events,
        "total_events": total,
        "limit": limit,
        "offset": offset,
        "has_more": total > offset + limit,
        "state": state,
    }
    if part == "events":
        # Unknown clustering is distinct from a page with no theme members.
        return {"part": part, **page}

    themed_ids = {event_id for theme in themes for event_id in theme["event_ids"]}
    return {
        **page,
        "themes": themes,
        "total_themes": len(themes),
        "unclustered_event_ids": [event["id"] for event in events if event["id"] not in themed_ids],
    }


async def read_theme(
    session: AsyncSession,
    *,
    subject_id: str,
    theme_id: str,
    include_sources: bool = True,
    from_at: datetime | None = None,
    to_at: datetime | None = None,
) -> dict[str, Any] | None:
    if await has_open_purge(session, subject_id=subject_id):
        return None
    theme = await session.scalar(select(MemoryGraphThemeRow).where(
        MemoryGraphThemeRow.id == theme_id,
        *_theme_scope(subject_id, from_at, to_at),
    ))
    if theme is None:
        return None
    member_ids = list(await session.scalars(select(MemoryGraphThemeMemberRow.event_id).where(
        MemoryGraphThemeMemberRow.theme_id == theme.id,
    ).order_by(MemoryGraphThemeMemberRow.position, MemoryGraphThemeMemberRow.event_id)))
    events, _ = await _load_events(
        session, subject_id=subject_id, event_ids=member_ids, moment=utcnow(), with_sources=include_sources,
        from_at=from_at, to_at=to_at,
    )
    if not include_sources:
        for event in events:
            event["sources"] = []
    if len(events) < 2:
        return None
    terms = _topic_terms([event["summary"] for event in events])
    if not terms:
        return None
    return {
        "id": theme.id, "node_type": "theme", "summary": _theme_summary(terms),
        "summary_origin": theme.summary_origin, "visibility": theme.visibility,
        "source_visibility": theme.source_visibility,
        "source_window_id": theme.source_window_id,
        "period_start": _aware(theme.period_start).isoformat(),
        "period_end": _aware(theme.period_end).isoformat(),
        "topic_terms": terms, "confidence": theme.confidence,
        "event_ids": [event["id"] for event in events], "events": events,
    }
