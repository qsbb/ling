"""A revisable private view, visible only while its originals remain available."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.infra.security import new_id
from ling.infra.solitude import SolitudeReflection
from ling.ports.config import EffectiveConfig


@dataclass(frozen=True)
class Thought:
    activity_id: str
    kind: str
    text: str
    sources: dict[str, str]
    updated_at: datetime

    def render(self) -> dict:
        return {"未决问题" if self.kind == "question" else "以前的体会": self.text}


def _latest(actor: str, persona_id: str):
    return select(SolitudeReflection).where(
        SolitudeReflection.actor_id == actor, SolitudeReflection.persona_id == persona_id,
    ).order_by(SolitudeReflection.created_at.desc(), SolitudeReflection.activity_id.desc()).limit(1)


async def head_id(db: AsyncSession, actor: str, persona_id: str) -> str | None:
    return await db.scalar(_latest(actor, persona_id).with_only_columns(SolitudeReflection.activity_id))


async def clear(
    db: AsyncSession, *, actor: str, persona_id: str, expected_activity_id: str,
) -> bool:
    """Caller holds the same short publication lock used by the reflection writer."""
    latest = await db.scalar(_latest(actor, persona_id).with_for_update().execution_options(populate_existing=True))
    if not latest or not latest.text or latest.activity_id != expected_activity_id:
        return False
    await db.execute(update(SolitudeReflection).where(
        SolitudeReflection.actor_id == actor, SolitudeReflection.persona_id == persona_id,
    ).values(text=None, sources={}))
    return True


async def current(
    db: AsyncSession, settings: Settings, cfg: EffectiveConfig, now: datetime,
    *, validate: Callable[[dict[str, str]], Awaitable[bool | None]], prune: bool = True,
    include_shelved: bool = False,
    shelved_due: Callable[[datetime], Awaitable[bool]] | None = None,
) -> Thought | None:
    if cfg.memory.max_injected_memories <= 0:
        return None
    latest = await db.scalar(_latest(settings.actor_id, cfg.persona_id))
    if not latest or not latest.text or latest.created_at > now:
        return None
    if latest.kind == "shelved" and not (
        include_shelved or (shelved_due is not None and await shelved_due(latest.created_at))
    ):
        return None
    expired = latest.created_at < now - timedelta(days=cfg.memory.max_retention_days)
    allowed = await validate(latest.sources) if latest.sources and not expired else False
    if not allowed:
        # Missing and temporarily unreadable are different. Never let a failed
        # read erase a note, or fall back to an obsolete version.
        if allowed is False and prune:
            latest.text = None
            latest.sources = {}
        return None
    return Thought(latest.activity_id, latest.kind, latest.text, latest.sources, latest.created_at)


def _text(value: object) -> bool:
    return isinstance(value, str) and value.isprintable() and bool(value.strip()) and len(value) <= 320


def conclusion(
    answer: dict, *, prior: Thought | None, originals: set[str],
) -> tuple[str, str] | None:
    """A full self revision has one target. Model-supplied refs never narrow its provenance."""
    if set(answer) == {"outcome", "changes"} and answer["outcome"] == "revise":
        changes = answer["changes"]
        if not isinstance(changes, list) or len(changes) != 1:
            return None
        change = changes[0]
        if (not isinstance(change, dict) or set(change) != {"target", "replace", "with", "based_on"}
                or change["target"] != "self" or change["replace"] != (["n1"] if prior else [])):
            return None
        refs, parts = change["based_on"], change["with"]
        if (not isinstance(refs, list) or not refs
                or any(not isinstance(ref, str) or ref not in originals for ref in refs)
                or not isinstance(parts, list) or not parts
                or any(not isinstance(part, dict) or set(part) != {"text"} or not _text(part["text"])
                       for part in parts)):
            return None
        revised = "\n".join(part["text"].strip() for part in parts)
        return ("reflection", revised) if len(revised) <= 320 else None
    if answer == {"outcome": "keep"} or answer == {"outcome": "pass"}:
        return answer["outcome"], ""
    if set(answer) == {"reflection"}:
        kind, text = "reflection", answer["reflection"]
    elif set(answer) == {"outcome", "text"} and answer["outcome"] == "question":
        kind, text = "question", answer["text"]
    else:
        return None
    if not _text(text):
        return None
    return kind, text.strip()


def remember(
    db: AsyncSession, *, settings: Settings, cfg: EffectiveConfig, now: datetime,
    source_activity_id: str, prior: Thought | None, sources: dict[str, str], kind: str, text: str | None,
) -> None:
    db.add(SolitudeReflection(
        actor_id=settings.actor_id, persona_id=cfg.persona_id, activity_id=source_activity_id,
        parent_id=prior.activity_id if prior else None, created_at=now,
        sources=sources, text=text, kind=kind,
    ))

def gap_decision(
    answer: dict, *, allowed: set[str], basis: set[str], readable: set[str],
    options: set[str], previous: str | None,
) -> tuple[str, str | None] | None:
    """Validate the exact per-round union, never interpret a note as an instruction."""
    decision = answer.get("decision")
    if not isinstance(decision, str) or decision not in allowed:
        return None
    fields = {"decision", "basis"}
    if decision in {"keep", "revise"}:
        fields.add("note")
    if decision in {"read", "revise", "shelve", "drop", "choose"}:
        fields.add("ref")
    if set(answer) != fields:
        return None
    refs = answer["basis"]
    if (not isinstance(refs, list) or any(not isinstance(ref, str) or ref not in basis for ref in refs)
            or len(refs) != len(set(refs))):
        return None
    ref = answer.get("ref")
    if "ref" in fields and not isinstance(ref, str):
        return None
    if decision == "read":
        return (decision, ref) if ref in readable else None
    if decision == "choose":
        return (decision, ref) if ref in options else None
    if decision in {"revise", "shelve", "drop"} and ref != previous:
        return None
    if "note" in fields:
        note = answer["note"]
        return (decision, note.strip()) if _text(note) else None
    return decision, None


async def correct(
    db: AsyncSession, *, settings: Settings, cfg: EffectiveConfig, now: datetime,
    expected_activity_id: str, text: str, validate: Callable[[dict[str, str]], Awaitable[bool | None]],
) -> Thought | None:
    """Under the publication lock, replace the visible head without changing persona or sources."""
    if not _text(text):
        return None
    prior = await current(db, settings, cfg, now, validate=validate, prune=False, include_shelved=True)
    if not prior or prior.activity_id != expected_activity_id:
        return None
    ident = new_id("note")
    stamp = max(now, prior.updated_at + timedelta(microseconds=1))
    remember(db, settings=settings, cfg=cfg, now=stamp, source_activity_id=ident,
             prior=prior, sources=prior.sources, kind="reflection", text=text.strip())
    if settings.life_motives_enabled:
        # An explicit owner correction revokes derivative reads of the old words.
        await db.execute(update(SolitudeReflection).where(
            SolitudeReflection.activity_id == prior.activity_id,
            SolitudeReflection.actor_id == settings.actor_id,
            SolitudeReflection.persona_id == cfg.persona_id,
        ).values(text=None, sources={}))
    return Thought(ident, "reflection", text.strip(), prior.sources, stamp)
