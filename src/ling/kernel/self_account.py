"""Read what the role actually said, without turning it into a persona or an action receipt."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from hashlib import blake2s
from itertools import batched
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.audience import AudienceSnapshot
from ling.domains.persona.current import effective_config, effective_persona_id
from ling.domains.persona.self_canon import (
    SELF_CANON_CONTEXT_LIMIT,
    SELF_CANON_FILENAME,
    SelfCanonEntry,
    SelfCanonStore,
)
from ling.infra.models import Window, utcnow
from ling.kernel.living_effects import SpokenText, visible_statements
from ling.ports.config import MemoryPolicy

SPEECH_PREFIX = "past_speech:"

# Preserve modifiers around a matched fragment. A comma or semicolon alone is
# not a safe stopping point ("我喜欢下雨，但只在不用出门的时候").
_END = re.compile(r"(?<=[。！？!?\n])")


def _excerpt(original: str, fragment: str) -> str:
    sentences = _END.split(original)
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
class Saying:
    entry: SelfCanonEntry = field(repr=False)
    at: datetime
    quote: str | None = field(default=None, repr=False)
    persona_revision: int | None = None
    original: SpokenText | None = field(default=None, repr=False)

    def sources(self, audience: AudienceSnapshot) -> tuple[str, ...]:
        if not self.original or not self.entry.source_message_id:
            return ()
        return _evidence(audience, self.entry.source_message_id, self.original)

    def as_record(self) -> dict[str, object]:
        return {
            **self.entry.to_dict(), "basis": "said" if self.quote else "note",
            "created_at": self.at, "quote": self.quote, "persona_revision": self.persona_revision,
        }

    def describe(self, zone: tzinfo = UTC) -> str:
        stamp = self.at.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
        if self.quote:
            label = "当时的打算" if self.entry.category == "plan" else "当时说过"
            version = f" · 人设版本 {self.persona_revision}" if self.persona_revision is not None else ""
            return f"{stamp}{version} · {label}「{self.quote}」"
        return f"{stamp} · 未核对原话的记录「{self.entry.statement}」"


async def sayings(
    session: AsyncSession,
    *,
    data_dir: Path,
    actor_id: str,
    subject_id: str,
    is_group: bool,
    now: datetime,
    persona_id: str | None = None,
    policy: MemoryPolicy | None = None,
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
    result: list[Saying] = []
    shown: set[tuple[bool, str]] = set()
    for page in batched(candidates, SELF_CANON_CONTEXT_LIMIT):
        refs = {entry.source_message_id for entry in page if entry.source_message_id}
        texts = {}
        if refs and not is_group:
            async with session.begin_nested():
                persona_id = persona_id or await effective_persona_id(session)
                texts = await visible_statements(
                    session, actor_id=actor_id, subject_id=subject_id, message_ids=refs, persona_id=persona_id,
                )
        for entry in page:
            if key := entry.source_message_id:
                original = texts.get(key)
                if not original or not (quote := _excerpt(original.text, entry.statement)):
                    continue
                word = Saying(entry, original.at, quote, original.persona_revision, original)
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


def _evidence(audience: AudienceSnapshot, key: str, original: SpokenText) -> tuple[str, ...]:
    # Ordinary history keeps the originals. An in-flight answer must also
    # match the exact text, delivery and audience that went to this model.
    current = f"{audience.window_id}:{audience.revision}:{original.revision}"
    return (
        f"{SPEECH_PREFIX}{key}:{blake2s(current.encode(), digest_size=16).hexdigest()}",
        f"message:{key}", *(f"message:{ref}" for ref in original.source_ids),
    )


async def speech_current(
    db: AsyncSession, *, sources: Collection[str], subject_id: str, window_id: str,
) -> bool:
    selected = {ref for ref in sources if ref.startswith(SPEECH_PREFIX)}
    window = await db.get(Window, window_id, populate_existing=True)
    if (not window or window.archived or window.contact_unavailable or window.subject_id != subject_id
            or window.visibility != "subject_private"):
        return False
    snapshot = await AudienceSnapshot.freeze(
        db, window_id=window.id, subject_id=subject_id, window_visibility=window.visibility,
    )
    config = await effective_config(db)
    policy = config.memory
    if not snapshot.allows_long_term_memory() or policy.records_on_request or not policy.max_injected_memories:
        return False
    ids = {ref.removeprefix(SPEECH_PREFIX).partition(":")[0] for ref in selected}
    originals = await visible_statements(
        db, actor_id=window.actor_id, subject_id=subject_id, message_ids=ids, persona_id=config.persona_id,
    )
    if not ids or len(originals) != len(selected):
        return False
    now = utcnow()
    return all(
        now - timedelta(days=policy.max_retention_days) <= word.at <= now
        and set(_evidence(snapshot, key, word)).issubset(sources)
        for key, word in originals.items()
    )
