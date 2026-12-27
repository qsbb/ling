"""Shared topics and explicit objects link experiences without merging their evidence.

Links are derived from current authorized endpoints. No secondary copy of a
title, a correction or an account grant can outlive the source.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import String, bindparam, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory import gist_library as library
from ling.domains.memory.gist_decisions import available_for_grouping
from ling.infra.gist_privacy import available_batch, not_folded
from ling.infra.models import EntityRow, MemoryEntityRow, MemoryEpisode
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch

Pair = tuple[Gist, Batch]

# Consecutive word fragments are navigation hints, never evidence that two
# people are the same, an appointment happened or a preference changed.
_WORDS = re.compile(r"[\u4e00-\u9fff]+|[a-zA-Z][a-zA-Z0-9_-]{2,}")
_BREAKS = re.compile(
    r"对方|用户|这次|这件事|说过|提到|表示|聊天|可能|之前|后来|原来|记得|因为|"
    r"喜欢|一起|今天|昨天|明天|时候|一个|还是|自己|我们|这个|那个|[我你他她它的了是和与在也有]"
)


def cues(title: str, gist: str) -> list[str]:
    """Two adjacent Chinese bigrams, a named work, or a whole Latin word."""
    terms = []
    text = f"{title} {gist}"
    terms.extend(re.findall(r"《([^《》\n]{2,64})》", text))
    for word in _WORDS.findall(_BREAKS.sub(" ", text)):
        if word.isascii():
            terms.append(word.casefold())
        else:
            terms.extend(word[i:i + 3] for i in range(len(word) - 2))
    return list(dict.fromkeys(terms))


@dataclass(frozen=True)
class Link:
    reason: str
    label: str
    members: list[Pair]

    def key(self) -> str:
        ids = "|".join(f"{e.id}:{b.version}" for e, b in self.members)
        return "link_" + hashlib.sha256(f"{self.reason}|{self.label}|{ids}".encode()).hexdigest()[:32]


async def _objects(db: AsyncSession, subject: str) -> dict[str, dict[str, str]]:
    """Project an explicit label via the exact citation, not every event in its batch."""
    rows = select(MemoryEntityRow.memory_id, EntityRow.id, EntityRow.name).join(
        EntityRow, EntityRow.id == MemoryEntityRow.entity_id,
    ).where(EntityRow.subject_id == subject, MemoryEntityRow.role == "mentioned", EntityRow.name != "")
    local = select(MemoryEpisode.source_message_id, EntityRow.id, EntityRow.name).join_from(
        MemoryEpisode, MemoryEntityRow, MemoryEntityRow.memory_id == MemoryEpisode.id,
    ).join(EntityRow, EntityRow.id == MemoryEntityRow.entity_id).where(
        MemoryEpisode.subject_id == subject, MemoryEpisode.archived_at.is_(None),
        MemoryEntityRow.record_type == "experience", MemoryEntityRow.role == "mentioned",
        EntityRow.subject_id == subject, EntityRow.name != "",
    )
    result: dict[str, dict[str, str]] = defaultdict(dict)
    for ref, key, name in await db.execute(rows.where(MemoryEntityRow.record_type == "memory").union_all(local)):
        if ref:
            result[ref][key] = name
    return result


def _group(items: list[Pair], labels: dict[str, dict[str, str]], focus: Gist | None) -> list[Link]:
    # Index the events once. A popular topic is one group, not a complete graph.
    buckets: dict[tuple[str, str, str], list[Pair]] = defaultdict(list)
    names: dict[str, str] = {}
    for event, batch in items:
        terms = event.cues if event.cues is not None else cues(event.title, event.gist)
        for term in terms:
            buckets[batch.window_id, "topic", term].append((event, batch))
        linked = {k: n for ref in library.references(event) for k, n in labels.get(ref, {}).items()}
        for key, name in linked.items():
            if name in event.title or name in event.gist:
                names[key] = name
                buckets[batch.window_id, "object", key].append((event, batch))
    result: dict[frozenset[str], Link] = {}
    for (_, reason, key), group in buckets.items():
        if len(group) < 2 or not any(b.kind == "archive" for _, b in group):
            continue
        # An owner may connect several old personas to one current chat.
        # Their local documents must not become each other's evidence.
        scopes: dict[str, list[Pair]] = defaultdict(list)
        local = []
        for event, batch in group:
            if batch.kind == "archive":
                scopes[(batch.basis or {}).get("archive_scope", batch.id)].append((event, batch))
            else:
                local.append((event, batch))
        for subset in scopes.values():
            pairs = subset + local
            ids = frozenset(e.id for e, _ in pairs)
            if (focus and focus.id not in ids) or len({b.id for _, b in pairs}) < 2:
                continue
            if ids in result and reason != "object":
                continue
            members = sorted(pairs, key=lambda pair: (pair[0].mentioned_at, pair[0].id))
            result[ids] = Link(reason, names[key] if reason == "object" else key, members)
    return sorted(result.values(), key=lambda link: (link.reason != "object", len(link.members)))


async def groups(
    db: AsyncSession, subject: str, days: int, *, focus: Pair | None = None,
    start: datetime | None = None, end: datetime | None = None, through: library.ListingCutoff | None = None,
) -> list[Link]:
    windows = select(Batch.window_id).where(Batch.subject_id == subject, Batch.kind == "archive")
    if focus:
        windows = windows.where(Batch.window_id == focus[1].window_id)
    if not await db.scalar(windows.limit(1)):
        return []
    labels = await _objects(db, subject)
    stmt = select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        Batch.subject_id == subject, Batch.window_id.in_(windows.correlate(None)),
        Batch.kind.in_(("archive", "live", "history")), Batch.visibility == "subject_private",
        Gist.muted.is_(False), available_batch(retention_days=days), not_folded(subject, days),
        available_for_grouping(),
    )
    if through:
        stmt = stmt.where(through.includes())
    if start:
        stmt = stmt.where(Gist.mentioned_at >= start)
    if end:
        stmt = stmt.where(Gist.mentioned_at < end)
    if focus:
        event, parent = focus
        # Older gists predate the cue index. They are still considered.
        terms = event.cues if event.cues is not None else cues(event.title, event.gist)
        matches = [Gist.cues.is_(None), Gist.cues.overlap(terms), Gist.id == event.id]
        keys = {k for ref in library.references(event) for k in labels.get(ref, {})}
        if keys:
            refs = [ref for ref, entities in labels.items() if keys.intersection(entities)]
            values = bindparam("linked_refs", refs, type_=ARRAY(String(64)))
            matches.extend([Batch.import_ids.overlap(values), Batch.message_ids.overlap(values)])
        stmt = stmt.where(Batch.window_id == parent.window_id, or_(*matches))
        if parent.kind != "archive":
            stmt = stmt.where(or_(Batch.kind == "archive", Gist.id == event.id))
    items = list((await db.execute(stmt.order_by(Gist.mentioned_at, Gist.id))).tuples())
    return _group(items, labels, focus[0] if focus else None)


async def related(db: AsyncSession, subject: str, days: int, focus: Pair) -> list[tuple[Gist, Batch, str, str]]:
    result: dict[str, tuple[Gist, Batch, str, str]] = {}
    for link in await groups(db, subject, days, focus=focus):
        for event, batch in reversed(link.members):
            if event.id != focus[0].id and batch.id != focus[1].id:
                result.setdefault(event.id, (event, batch, link.reason, link.label))
    return list(result.values())
