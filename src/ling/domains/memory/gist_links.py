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

from sqlalchemy import String, bindparam, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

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
_SHORT = re.compile(r"[\u4e00-\u9fff]{2}")
_BIGRAMS = re.compile(r"(?=([\u4e00-\u9fff]{2}))")
_BREAKS = re.compile(
    r"对方|用户|这次|这件事|说过|提到|表示|聊天|可能|之前|后来|原来|记得|因为|"
    r"喜欢|一起|今天|昨天|明天|时候|一个|还是|自己|我们|这个|那个|[我你他她它的了是和与在也有]"
)


def cues(title: str, gist: str, *, labels: list[str] | None = None) -> list[str]:
    """Two adjacent Chinese bigrams, a supported short label, a named work or a Latin word."""
    text = f"{title} {gist}"
    terms = [s for s in labels or () if _SHORT.fullmatch(s) and s in text and not _BREAKS.search(s)]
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
    identity: str = ""

    def key(self) -> str:
        ids = "|".join(f"{e.id}:{b.version}" for e, b in self.members)
        basis = f"{self.identity}|{ids}" if self.identity else ids
        return "link_" + hashlib.sha256(f"{self.reason}|{self.label}|{basis}".encode()).hexdigest()[:32]


async def _objects(db: AsyncSession, subject: str, focus: Gist | None) -> dict[str, dict[str, str]]:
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
    rows = rows.where(MemoryEntityRow.record_type == "memory")
    if focus:
        refs = library.references(focus)
        # The detail and recall paths need only the objects of one experience.
        keys = rows.where(MemoryEntityRow.memory_id.in_(refs)).with_only_columns(EntityRow.id).union(
            local.where(MemoryEpisode.source_message_id.in_(refs)).with_only_columns(EntityRow.id),
        )
        rows = rows.where(EntityRow.id.in_(keys))
        local = local.where(EntityRow.id.in_(keys))
    result: dict[str, dict[str, str]] = defaultdict(dict)
    for ref, key, name in await db.execute(rows.union_all(local)):
        if ref:
            result[ref][key] = name
    return result


# Only project independently delimited terms. Search still uses the sliding
# trigrams in cues(). Locative phrases can delimit a name in running text.
_LOCATION = re.compile(
    r"(?:^|[^\u4e00-\u9fff]|在|到|去|从|经过)(?:在|到|去|从|经过)?([\u4e00-\u9fff]{2,16}?)"
    r"(?=外的|里的|旁的|门前|门口|附近|那边)"
)
# A classifier and a sentence boundary can delimit a short noun in one
# record. A later mention need not repeat the classifier.
_COUNTED = re.compile(r"(?:一|这|那)[只辆本把棵台家座支枚艘]([\u4e00-\u9fff]{2,16})(?![\u4e00-\u9fff])")
_TRIGRAMS = re.compile(r"(?=([\u4e00-\u9fff]{3}))")
_WORK = re.compile(r"《([^《》\n]{2,64})》")


def _graph_topics(event: Gist) -> set[str]:
    text = f"{event.title} {event.gist}"
    terms = {s for s in event.cues or () if _SHORT.fullmatch(s) and s in text}
    terms.update(_WORK.findall(text))
    terms.update(word.casefold() for word in _WORDS.findall(text) if word.isascii())
    terms.update(_LOCATION.findall(text))
    terms.update(_COUNTED.findall(text))
    return terms


def _group(
    items: list[Pair], labels: dict[str, dict[str, str]], focus: Gist | None, *, for_recall: bool = False,
) -> list[Link]:
    from ling.domains.memory.graph import MAX_TOPIC_EVENTS

    # Index the events once. A popular topic is one group, not a complete graph.
    buckets: dict[tuple[str, str, str], list[Pair]] = defaultdict(list)
    names: dict[str, str] = {}
    short: set[str] = set()
    anchors: dict[str, set[str]] = defaultdict(set)
    for event, batch in items:
        if for_recall:
            terms = event.cues if event.cues is not None else cues(event.title, event.gist)
        else:
            terms = sorted(_graph_topics(event))
        for term in terms:
            buckets[batch.window_id, "topic", term].append((event, batch))
            if _SHORT.fullmatch(term) or (not for_recall and len(term) == 3 and _TRIGRAMS.match(term)):
                short.add(term)
                anchors[term].add(event.id)
        linked = {k: n for ref in library.references(event) for k, n in labels.get(ref, {}).items()}
        for key, name in linked.items():
            if name in event.title or name in event.gist:
                names[key] = name
                buckets[batch.window_id, "object", key].append((event, batch))
    # Literal matches extend only an already grounded name. Verify its
    # anchor again inside each archive scope below.
    if short:
        for event, batch in items:
            text = f"{event.title} {event.gist}"
            matches = short.intersection(_BIGRAMS.findall(text))
            if not for_recall:
                matches.update(short.intersection(_TRIGRAMS.findall(text)))
            for term in sorted(matches):
                if event.id not in anchors[term]:
                    buckets[batch.window_id, "topic", term].append((event, batch))
    result: dict[tuple[frozenset[str], str, str], Link] = {}
    confirmed: set[tuple[frozenset[str], str]] = set()
    for (_, reason, key), group in buckets.items():
        if len(group) < 2:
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
        # Explicit objects and named works can also be found before any
        # archives are attached. Keep the same window and batch boundaries.
        if not scopes and not focus:
            if reason == "topic":
                local = [(e, b) for e, b in local if key in _WORK.findall(f"{e.title} {e.gist}")]
            scopes[""] = []
        for subset in scopes.values():
            pairs = subset + local
            # A common phrase in thousands of boilerplate summaries cannot
            # distinguish the stories. Reuse the graph's topical cluster size.
            if focus and reason == "topic" and len(pairs) > MAX_TOPIC_EVENTS:
                continue
            ids = frozenset(e.id for e, _ in pairs)
            if reason == "topic" and key in short and anchors[key].isdisjoint(ids):
                continue
            if (focus and focus.id not in ids) or len({b.id for _, b in pairs}) < 2:
                continue
            label = names[key] if reason == "object" else key
            # Keep recall's one best neighbor. The graph retains different
            # objects with identical members and suppresses a duplicate clue.
            identity = key if not focus and reason == "object" else ""
            slot = (ids, "" if focus else label, identity)
            if reason == "object":
                confirmed.add((ids, slot[1]))
                result.pop((ids, slot[1], ""), None)
            elif slot in result or (ids, slot[1]) in confirmed:
                continue
            members = sorted(pairs, key=lambda pair: (pair[0].mentioned_at, pair[0].id))
            result[slot] = Link(reason, label, members, identity)
    return sorted(result.values(), key=lambda link: (link.reason != "object", len(link.members)))


async def groups(
    db: AsyncSession, subject: str, days: int, *, focus: Pair | None = None, for_recall: bool = False,
    start: datetime | None = None, end: datetime | None = None, through: library.ListingCutoff | None = None,
) -> list[Link]:
    labels = await _objects(db, subject, focus[0] if focus else None)
    windows = select(Batch.window_id).where(Batch.subject_id == subject, Batch.kind == "archive")
    stmt = select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        Batch.subject_id == subject,
        Batch.kind.in_(("archive", "live", "history")), Batch.visibility == "subject_private",
        Gist.muted.is_(False), available_batch(retention_days=days), not_folded(subject, days),
        available_for_grouping(),
    )
    if focus:
        stmt = stmt.where(Batch.window_id == focus[1].window_id)
    else:
        # Restrict large narrative and evidence columns to candidate batches.
        # Focused recall uses its own cue index below.
        stmt = stmt.options(
            load_only(Gist.id, Gist.title, Gist.gist, Gist.cues, Gist.mentioned_at, Gist.evidence, Gist.muted, Gist.edited),
            load_only(Batch.id, Batch.kind, Batch.window_id, Batch.basis, Batch.version, Batch.visibility),
        )
        candidates = [
            Batch.window_id.in_(windows.correlate(None)), Gist.title.contains("《"), Gist.gist.contains("《"),
        ]
        if labels:
            object_refs = bindparam("object_refs", list(labels), type_=ARRAY(String(64)))
            candidates.extend([Batch.import_ids.overlap(object_refs), Batch.message_ids.overlap(object_refs)])
        stmt = stmt.where(or_(*candidates))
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
        text = f"{event.title} {event.gist}"
        lookup = list(set(terms).union(_BIGRAMS.findall(text)))
        matches = [Gist.cues.is_(None), Gist.cues.overlap(lookup), Gist.id == event.id]
        short = [s for s in terms if _SHORT.fullmatch(s)]
        if short:
            matches.append(func.concat_ws(" ", Gist.title, Gist.gist).op("~")("|".join(short)))
        keys = {k for ref in library.references(event) for k in labels.get(ref, {})}
        if keys:
            refs = [ref for ref, entities in labels.items() if keys.intersection(entities)]
            values = bindparam("linked_refs", refs, type_=ARRAY(String(64)))
            matches.extend([Batch.import_ids.overlap(values), Batch.message_ids.overlap(values)])
        stmt = stmt.where(or_(*matches))
        if parent.kind != "archive":
            stmt = stmt.where(or_(Batch.kind == "archive", Gist.id == event.id))
    items = list((await db.execute(stmt.order_by(Gist.mentioned_at, Gist.id))).tuples())
    return _group(items, labels, focus[0] if focus else None, for_recall=for_recall)


@dataclass(frozen=True)
class Neighbor:
    event: Gist
    batch: Batch
    via: str
    label: str
    review: Batch | None = None


async def _reviewed(db: AsyncSession, subject: str, days: int, focus: Pair) -> dict[str, Neighbor]:
    # A verified continuation may use entirely different vocabulary. Preserve
    # both endpoints, and check both versions even when the topic index has no hit.
    reviews = await db.execute(select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        Batch.subject_id == subject, Batch.window_id == focus[1].window_id,
        Batch.kind == "period", Batch.basis.has_key("archive_review"), Gist.muted.is_(False),
        library.theme_projection(), Gist.evidence["events"].contains([focus[0].id]),
        available_batch(retention_days=days),
    ).order_by(Gist.mentioned_at.desc(), Gist.id))
    connected: dict[str, Pair] = {}
    for entry, period in reviews:
        parents = (period.basis or {}).get("parents", {})
        if parents.get(focus[1].id) == focus[1].version:
            for sibling in entry.evidence["events"]:
                if sibling != focus[0].id:
                    connected.setdefault(sibling, (entry, period))
    result: dict[str, Neighbor] = {}
    if connected:
        for event, batch in await db.execute(select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
            Batch.subject_id == subject, Batch.window_id == focus[1].window_id, Gist.id.in_(connected),
            Gist.muted.is_(False), not_folded(subject, days), available_batch(retention_days=days),
        ).order_by(Gist.mentioned_at.desc(), Gist.id)):
            link, period = connected[event.id]
            if (period.basis or {}).get("parents", {}).get(batch.id) == batch.version:
                result[event.id] = Neighbor(event, batch, link.evidence["relationship"], link.title, period)
    return result


async def related(
    db: AsyncSession, subject: str, days: int, focus: Pair, *, for_recall: bool = False,
) -> list[Neighbor]:
    # For local-only windows avoid compiling and running two more visibility queries.
    base = select(Batch.id).where(Batch.subject_id == subject, Batch.window_id == focus[1].window_id)
    archived, reviewed = (await db.execute(select(
        base.where(Batch.kind == "archive").exists(),
        base.where(Batch.kind == "period", Batch.basis.has_key("archive_review"),
                   Batch.basis["members"].contains([focus[0].id])).exists(),
    ))).one()
    if not archived:
        return []
    result = await _reviewed(db, subject, days, focus) if reviewed else {}
    for link in await groups(db, subject, days, focus=focus, for_recall=for_recall):
        for event, batch in reversed(link.members):
            if event.id != focus[0].id and batch.id != focus[1].id:
                result.setdefault(event.id, Neighbor(event, batch, link.reason, link.label))
    return list(result.values())
