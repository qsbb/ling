"""Own the motive's content and lifecycle, never decide what the person wants."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.motives import LifeMotive

VISIBLE = ("active", "shelved")
NOTE_CHARS = 320
TENSION_CHARS = 180
ACTIONS = frozenset({"remember_motive", "revise_motive", "shelve_motive", "drop_motive", "satisfy_motive"})


@dataclass(frozen=True)
class MotiveChange:
    decision: str
    target: str | None
    text: str | None = None
    tension: str | None = None
    tension_supplied: bool = False


def statement(value: object, *, limit: int = NOTE_CHARS) -> str | None:
    if not isinstance(value, str) or not value.isprintable():
        return None
    value = value.strip()
    return value if 0 < len(value) <= limit else None


def parse(
    answer: dict, *, allowed: set[str], candidates: set[str], facts: set[str],
) -> MotiveChange | None:
    action = answer.get("decision")
    if not isinstance(action, str) or action not in allowed & ACTIONS:
        return None
    fields = {"decision", "basis"}
    has_target = action != "remember_motive"
    writes = action in {"remember_motive", "revise_motive"}
    if has_target:
        fields.add("ref")
    if writes:
        fields.add("note")
        if "tension" in answer:
            fields.add("tension")
    basis = answer.get("basis")
    if (
        set(answer) != fields or not isinstance(basis, list) or len(basis) > 48
        or any(not isinstance(ref, str) or ref not in facts for ref in basis)
        or len(set(basis)) != len(basis)
    ):
        return None
    target = answer.get("ref")
    if has_target and (not isinstance(target, str) or target not in candidates):
        return None
    text = statement(answer.get("note")) if writes else None
    if writes and text is None:
        return None
    tension = answer.get("tension")
    if tension is not None and (tension := statement(tension, limit=TENSION_CHARS)) is None:
        return None
    return MotiveChange(action, target, text, tension, "tension" in answer)


async def live_rows(db: AsyncSession, *, actor: str, persona: str, since: datetime) -> list[LifeMotive]:
    return list(await db.scalars(
        select(LifeMotive).where(
            LifeMotive.actor_id == actor, LifeMotive.persona_id == persona,
            LifeMotive.state.in_(VISIBLE), LifeMotive.created_at >= since,
        ).order_by(LifeMotive.updated_at.desc(), LifeMotive.id)
        .execution_options(populate_existing=True)
    ))


async def exact(
    db: AsyncSession, *, actor: str, persona: str, ident: str, lock: bool = False,
) -> LifeMotive | None:
    q = select(LifeMotive).where(
        LifeMotive.actor_id == actor, LifeMotive.persona_id == persona, LifeMotive.id == ident,
    ).execution_options(populate_existing=True)
    return await db.scalar(q.with_for_update() if lock else q)


def remember(
    db: AsyncSession, *, actor: str, persona: str, opportunity: str, now: datetime,
    change: MotiveChange, sources: dict[str, str],
) -> LifeMotive:
    ident = "motive_" + sha256(f"{actor}\0{persona}\0{opportunity}".encode()).hexdigest()[:48]
    row = LifeMotive(
        id=ident, actor_id=actor, persona_id=persona, state="active",
        text=change.text, tension=change.tension, revision=1, privacy_revision=1,
        sources=sources, created_at=now, updated_at=now,
    )
    db.add(row)
    return row


def source_version(sources: dict[str, str]) -> str:
    return sha256(json.dumps(sources, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def set_state(
    row: LifeMotive, *, change: MotiveChange, now: datetime, sources: dict[str, str],
) -> bool:
    if row.state not in VISIBLE:
        return False
    original = row.sources
    if change.decision == "revise_motive":
        tension = change.tension if change.tension_supplied else row.tension
        if (row.text, row.tension, row.state) == (change.text, tension, "active"):
            return False
        row.state, row.text, row.tension, row.sources = "active", change.text, tension, sources
    elif change.decision == "shelve_motive":
        row.state = "shelved"
    elif change.decision in {"drop_motive", "satisfy_motive"}:
        # Subjective closure does not mutate a plan, a duty, stock, or a receipt.
        row.state = "satisfied" if change.decision == "satisfy_motive" else "closed"
        row.text, row.tension, row.sources = None, None, {}
    else:
        return False
    if original and original != row.sources:
        # A private plan derived from a previous wish must still check the exact
        # originals it saw. Later wishes may depend on different material.
        row.prior_sources = {**(row.prior_sources or {}), source_version(original): original}
    row.revision += 1
    row.updated_at = now
    return True


def erase(row: LifeMotive, *, now: datetime) -> None:
    row.state, row.text, row.tension, row.sources = "erased", None, None, {}
    row.prior_sources = None
    row.revision += 1
    row.privacy_revision += 1
    row.updated_at = now


async def expire(db: AsyncSession, *, actor: str, before: datetime, now: datetime) -> None:
    await db.execute(update(LifeMotive).where(
        LifeMotive.actor_id == actor, LifeMotive.created_at < before, LifeMotive.state != "erased",
    ).values(
        state="erased", text=None, tension=None, sources={}, prior_sources=None, updated_at=now,
        revision=LifeMotive.revision + 1, privacy_revision=LifeMotive.privacy_revision + 1,
    ))
