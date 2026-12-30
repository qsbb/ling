"""Read what the role actually said, without turning it into a persona or an action receipt."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from hashlib import blake2s
from itertools import batched
from pathlib import Path

from sqlalchemy import String, any_, false, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains import activity_promises
from ling.domains.audience import AudienceSnapshot
from ling.domains.delivery_keys import target_fingerprint
from ling.domains.memory.purge import has_open_purge
from ling.domains.persona.current import dialogue_persona, effective_persona_id
from ling.domains.persona.self_canon import (
    SELF_CANON_CONTEXT_LIMIT,
    SELF_CANON_FILENAME,
    SelfCanonEntry,
    SelfCanonStore,
    extract_self_statements,
)
from ling.infra.models import ActivityCompletionNotice, Message, Window, utcnow
from ling.kernel.calendar_lineage import CalendarLineage
from ling.kernel.living_effects import (
    AWARENESS_PREFIX,
    ORIGIN_PREFIX,
    SHARE_PREFIX,
    SpokenText,
    origin_ids,
    shared_scope,
    visible_statements,
)
from ling.kernel.materials import ChatScope, ExperienceReading, MaterialReader
from ling.kernel.relationship_setting import PREFIX, background
from ling.ports.config import MemoryPolicy

SPEECH_PREFIX = "past_speech:"
ACTION_PREFIX = "past_action:"


def action_sources(scope: ChatScope, item: ExperienceReading) -> tuple[str, ...]:
    """Only the witness is carried forward. The preview stamp is for this reply."""
    fields: tuple[object, ...] = (
        scope.actor_id, scope.window_id, scope.subject_id, item.key, item.revision,
        item.origin, item.visibility.value, item.occurred_at.isoformat(), item.summary, item.message_ids,
    )
    # Only extend stamps of receipts that actually include the original goal.
    if item.workshop_goal:
        fields = (*fields, item.workshop_goal)
    stamp = blake2s(repr(fields).encode(), digest_size=16).hexdigest()
    return (
        f"{ACTION_PREFIX}{item.key}:{stamp}", f"experience:{item.key}",
        *(f"message:{mid}" for mid in item.message_ids),
    )


async def actions_current(
    db: AsyncSession, *, sources: Collection[str], subject_id: str, window_id: str,
) -> bool:
    selected = {ref for ref in sources if ref.startswith(ACTION_PREFIX)}
    keys = frozenset(ref.removeprefix(ACTION_PREFIX).partition(":")[0] for ref in selected)
    window = await db.get(Window, window_id, populate_existing=True)
    if (not keys or not window or window.subject_id != subject_id or window.archived or window.contact_unavailable
            or await has_open_purge(db, subject_id=subject_id)):
        return False
    audience = await AudienceSnapshot.freeze(
        db, window_id=window_id, subject_id=subject_id, window_visibility=window.visibility,
    )
    if audience.is_group or not audience.allows_long_term_memory():
        return False
    scope = ChatScope(window.actor_id, utcnow(), subject_id, window_id, False, False,
                      window_visibility=window.visibility)
    timeline = await MaterialReader(db, scope).timeline(keys)
    return len(timeline.experiences) == len(selected) and all(
        set(action_sources(scope, item)).issubset(sources) for item in timeline.experiences
    )

# Preserve modifiers around a matched fragment. A comma or semicolon alone is
# not a safe stopping point ("我喜欢下雨，但只在不用出门的时候").
# A single line break can be mid-sentence. At a blank line only keep
# joining if the speaker explicitly left their previous clause open.
_END = re.compile(r"(?<=[。！？!?])|(?<=\n)(?=[^\S\n]*\n)")


def _excerpt(original: str, fragment: str) -> str:
    sentences: list[str] = []
    for part in _END.split(original):
        if sentences and sentences[-1].rstrip().endswith(("，", ",", "、", "；", ";", "：", ":", "—")):
            sentences[-1] += part
        else:
            sentences.append(part)
    spans: list[str] = []
    adjacent = False
    for sentence in sentences:
        if fragment not in sentence:
            adjacent = False
            continue
        if adjacent:
            spans[-1] += sentence
        else:
            spans.append(sentence)
        adjacent = True
    return "\n[…]\n".join(s.strip() for s in spans)


@dataclass(frozen=True, slots=True)
class Progress:
    label: str
    binding: str = field(repr=False)
    started: bool

    def explain(self) -> str:
        return {
            "进行中": "关联活动进行中，已经动手，尚未完成。",
            "执行失败": "关联活动执行失败。你动手试过，没能完成，这次尝试已经结束。" if self.started else "关联活动执行失败，未记录开始。",
            "有完成回执": "关联活动有完成回执，已确认的内容以实际回执为准。",
        }.get(self.label, f"关联活动{self.label}。")


async def _progress(
    db: AsyncSession, window_id: str, subject_id: str, actor_id: str, ids: set[str],
) -> dict[str, Progress]:
    """Only the original recipient can see an explicitly linked activity, never its private checkpoint."""
    if not ids:
        return {}
    window = await db.get(Window, window_id, populate_existing=True)
    if (not window or window.actor_id != actor_id or window.subject_id != subject_id
            or window.visibility != "subject_private" or window.archived or window.contact_unavailable):
        return {}
    linked: dict[str, list[ActivityCompletionNotice]] = {}
    for notice in await db.scalars(select(ActivityCompletionNotice).where(
        ActivityCompletionNotice.message_id.in_(ids), ActivityCompletionNotice.window_id == window.id,
        ActivityCompletionNotice.subject_id == subject_id,
    ).execution_options(populate_existing=True)):
        linked.setdefault(notice.message_id, []).append(notice)
    if not linked:
        return {}
    candidates = await activity_promises.candidates_for(
        db, actor_id, window, [n.activity_id for group in linked.values() for n in group],
    )
    result = {}
    calendar = CalendarLineage(db, actor_id)
    for key, group in linked.items():
        if len(group) != 1:
            continue
        notice = group[0]
        if (notice.cancelled_at or notice.target_fingerprint != target_fingerprint(window)
                or notice.activity_id not in candidates):
            continue
        source = await activity_promises.delivered_source(db, message_id=key, actor=actor_id)
        row, _ = candidates[notice.activity_id]
        if not source or source[1].id != window_id or await calendar.activity(row):
            continue
        label = {
            "proposed": "尚未开始", "running": "进行中", "paused": "已暂停",
            "failed": "执行失败", "cancelled": "已取消",
        }.get(row.state)
        if row.state == "completed" and await activity_promises.available(
            db, notice=notice, actor=actor_id, window_id=window.id, subject_id=subject_id,
        ):
            label = "有完成回执"
        if label:
            started = row.started_at is not None
            binding = f"{notice.id}:{row.id}:{row.state}:{row.updated_at.isoformat()}:{started}"
            result[key] = Progress(label, binding, started)
    return result


@dataclass(frozen=True, slots=True)
class Saying:
    entry: SelfCanonEntry = field(repr=False)
    at: datetime
    quote: str | None = field(default=None, repr=False)
    persona_revision: int | None = None
    original: SpokenText | None = field(default=None, repr=False)
    progress: Progress | None = None

    def sources(self, audience: AudienceSnapshot) -> tuple[str, ...]:
        if not self.original or not self.entry.source_message_id:
            return ()
        return _evidence(audience, self.entry.source_message_id, self.original, self.progress)

    def as_record(self) -> dict[str, object]:
        return {
            **self.entry.to_dict(), "basis": "said" if self.quote else "note",
            "created_at": self.at, "quote": self.quote, "persona_revision": self.persona_revision,
            "progress": self.progress.label if self.progress else None,
        }

    def describe(self, zone: tzinfo = UTC) -> str:
        stamp = self.at.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
        if self.quote:
            label = "当时的打算" if self.entry.category == "plan" else "当时说过"
            version = f" · 人设版本 {self.persona_revision}" if self.persona_revision is not None else ""
            return f"{stamp}{version} · {label}「{self.quote}」"
        return f"{stamp} · 未核对原话的记录「{self.entry.statement}」"


def _resolve(entry: SelfCanonEntry, original: SpokenText) -> SelfCanonEntry | None:
    scope = original.setting_source or shared_scope(original.parents)
    if not entry.reference_digest:
        return entry if not scope else None
    if not scope:
        return None
    for part in extract_self_statements(
        original.text, actor_id=entry.actor_id, subject_id=entry.subject_id, is_group=False,
    ):
        restored = replace(part, source_message_id=entry.source_message_id)
        if restored.as_reference(scope).reference_digest == entry.reference_digest:
            return replace(entry, statement=part.statement, reference_digest=None)
    return None


async def sayings(
    session: AsyncSession,
    *,
    data_dir: Path,
    actor_id: str,
    subject_id: str,
    is_group: bool,
    now: datetime,
    window_id: str | None = None,
    persona_id: str | None = None,
    policy: MemoryPolicy | None = None,
    audience: AudienceSnapshot | None = None,
    limit: int = SELF_CANON_CONTEXT_LIMIT,
) -> list[Saying]:
    """An explicit personal history read has no automatic recall budget."""
    if policy is not None:
        if policy.records_on_request:
            return []
        limit = min(limit, policy.max_injected_memories)
    if limit <= 0:
        return []
    candidates = SelfCanonStore(data_dir / SELF_CANON_FILENAME).list_active(
        actor_id, subject_id=subject_id, is_group=is_group, now=now, limit=None,
    )
    if window_id and not is_group and not audience and any(row.source_message_id for row in candidates):
        audience = await AudienceSnapshot.freeze(
            session, subject_id=subject_id, window_id=window_id, window_visibility="subject_private",
        )
    # An edit can retire a large part of the history at once. Resolve access
    # once per read, then skip unrelated pages without ever reading their text.
    scoped = {entry.source_message_id for entry in candidates if entry.reference_digest and entry.source_message_id}
    setting = None
    if scoped:
        if window_id and not is_group:
            setting = await background(
                session, actor_id=actor_id, window_id=window_id, subject_id=subject_id, group=False, snapshot=audience,
            )
        can_share = audience is not None and audience.cross_device_granted and audience.allows_awareness()
        if not setting and not can_share:
            candidates = [entry for entry in candidates if not entry.reference_digest]
        elif len(candidates) > SELF_CANON_CONTEXT_LIMIT:
            # A matching ID alone never authorizes a quote. Recheck original
            # inputs, attempt, delivery and scope in visible_statements below.
            matching = set(await session.scalars(select(Message.id).where(
                or_(
                    (Message.window_id == setting.window_id) & Message.context_sources.overlap([setting.source])
                    if setting else false(),
                    func.array_to_string(Message.context_sources, ",").op("~")("(^|,)(speech_share|awareness):")
                    if can_share else false(),
                ),
                Message.id == any_(literal(list(scoped), type_=ARRAY(String))),
            )))
            candidates = [entry for entry in candidates
                          if not entry.reference_digest or entry.source_message_id in matching]
    result: list[Saying] = []
    shown: set[tuple[bool, str]] = set()
    texts: dict[str, SpokenText | None] = {}
    for page in batched(candidates, SELF_CANON_CONTEXT_LIMIT):
        refs = {entry.source_message_id for entry in page if entry.source_message_id}
        unseen = refs - texts.keys()
        progress = {}
        if unseen and not is_group:
            async with session.begin_nested():
                if persona_id is None:
                    if window_id:
                        persona_id, _ = await dialogue_persona(session, window_id)
                    else:
                        persona_id = await effective_persona_id(session)
                await visible_statements(
                    session, actor_id=actor_id, subject_id=subject_id, message_ids=unseen, persona_id=persona_id,
                    setting=setting, audience=audience, examined=texts,
                )
        if window_id and not is_group:
            plans = {ref for item in page if item.category == "plan"
                     and (ref := item.source_message_id) and texts.get(ref)}
            progress = await _progress(session, window_id, subject_id, actor_id, plans)
        for entry in page:
            if key := entry.source_message_id:
                original = texts.get(key)
                resolved = _resolve(entry, original) if original else None
                if not original or not resolved or not (quote := _excerpt(original.text, resolved.statement)):
                    continue
                # Never pin one activity's result on a second intention in the same reply.
                match = progress.get(key) if entry.category == "plan" and quote == original.text.strip() else None
                word = Saying(resolved, original.at, quote, original.persona_revision, original, match)
            else:
                # Preserve legacy notes in their original scope. They have no
                # verified wording or action receipt and cannot expand to one.
                word = Saying(entry, entry.created_at)
            if word.at > now or (policy and now - word.at > timedelta(days=policy.max_retention_days)):
                continue
            identity = (word.quote is not None, word.quote or word.entry.statement)
            if identity in shown:
                continue
            shown.add(identity)
            result.append(word)
            if len(result) == limit:
                return result
    return result


def _evidence(
    audience: AudienceSnapshot, key: str, original: SpokenText, progress: Progress | None,
) -> tuple[str, ...]:
    # Ordinary history keeps the originals. An in-flight answer must also
    # match the exact text, delivery and audience that went to this model.
    current = f"{audience.window_id}:{audience.revision}:{original.revision}"
    if original.setting_source:
        current += f":{original.setting_source}"
    if original.share:
        current += f":{original.share}"
    if progress:
        current += f":{progress.binding}"
    stamp = blake2s(current.encode(), digest_size=16).hexdigest()
    return (
        f"{SPEECH_PREFIX}{key}:{'p' if progress else ''}{stamp}",
        *original.origins(key),
        *(ref for ref in original.parents if ref.startswith(AWARENESS_PREFIX)),
        f"message:{key}", *(f"message:{ref}" for ref in original.source_ids),
        *((original.setting_source,) if original.setting_source else ()),
    )


async def speech_current(
    db: AsyncSession, *, sources: Collection[str], subject_id: str, window_id: str,
) -> bool:
    selected = {ref for ref in sources if ref.startswith(SPEECH_PREFIX)}
    origins = {ref for ref in sources if ref.startswith((ORIGIN_PREFIX, SHARE_PREFIX))}
    window = await db.get(Window, window_id, populate_existing=True)
    if (not window or window.archived or window.contact_unavailable or window.subject_id != subject_id
            or window.visibility != "subject_private"):
        return False
    snapshot = await AudienceSnapshot.freeze(
        db, window_id=window.id, subject_id=subject_id, window_visibility=window.visibility,
    )
    persona_id, policy = await dialogue_persona(db, window_id)
    if not snapshot.allows_long_term_memory() or (
        selected and (policy.records_on_request or not policy.max_injected_memories)
    ):
        return False
    ids = {ref.removeprefix(SPEECH_PREFIX).partition(":")[0] for ref in selected}
    setting = None
    if any(ref.startswith(PREFIX) for ref in sources):
        setting = await background(
            db, actor_id=window.actor_id, window_id=window_id, subject_id=subject_id, group=False,
        )
    all_ids = ids | origin_ids(origins)
    verified = await visible_statements(
        db, actor_id=window.actor_id, subject_id=subject_id, message_ids=all_ids, persona_id=persona_id,
        setting=setting, audience=snapshot,
    )
    if (not all_ids or len(ids) != len(selected) or set(verified) != all_ids
            or origins != {ref for key, word in verified.items() for ref in word.origins(key)}):
        return False
    originals = {key: verified[key] for key in ids}
    linked = {ref.removeprefix(SPEECH_PREFIX).partition(":")[0] for ref in selected
              if ref.rpartition(":")[2].startswith("p")}
    progress = await _progress(db, window_id, subject_id, window.actor_id, linked)
    now = utcnow()
    return all(
        now - timedelta(days=policy.max_retention_days) <= word.at <= now
        and set(_evidence(snapshot, key, word, progress.get(key))).issubset(sources)
        for key, word in originals.items()
    )
