"""Re-readable private imports. A destination is a permission to use a summary,
never evidence that a conversation or delivery took place in that window.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import any_, func, or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.gist_store import TOPIC, withdraw_shares
from ling.domains.memory.purge import current_generation, has_open_purge
from ling.infra.gist_privacy import usable_import
from ling.infra.models import (
    MemoryGist,
    MemoryGistDecision,
    MemoryRow,
    OutboxEvent,
    SessionPolicyRow,
    Subject,
    Window,
    utcnow,
)
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.security import new_id
from ling.ports.config import MemoryPolicy

# The editor and the event contract both support 240 characters per clause.
MAX_SUMMARY = 240


def source_revision(row: MemoryRow) -> str:
    material = f"{row.import_key}|{row.source_account}|{row.text}"
    return hashlib.sha256(material.encode()).hexdigest()


def _archive_scope(row: MemoryRow) -> str:
    meta = row.import_source or {}
    parts = [
        row.source_account, meta.get("library", ""), meta.get("persona_id", ""),
        meta.get("bot_qq"), meta.get("session_id"),
    ]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def source_reference(row: MemoryRow) -> str:
    # A context reference is limited to 128 chars, including the 64-char row id.
    digest = base64.urlsafe_b64encode(bytes.fromhex(source_revision(row))).decode().rstrip("=")
    return f"archive:{row.id}:{digest}"


async def current_sources(
    db: AsyncSession, subject: str, window: str, refs: set[str], policy: MemoryPolicy,
) -> bool:
    """A direct read of an assertion or a legacy summary also needs a delivery check."""
    if policy.max_injected_memories <= 0:
        return False
    target = await db.get(Window, window, populate_existing=True)
    access = await db.get(SessionPolicyRow, subject, populate_existing=True)
    if (
        not target or target.subject_id != subject or target.visibility != "subject_private"
        or target.archived or target.recovery_owner_subject_id or (access and access.mode == "sealed")
        or await has_open_purge(db, subject_id=subject)
    ):
        return False
    now = utcnow()
    rows = await db.scalars(select(MemoryRow).where(
        MemoryRow.id.in_([ref.split(":")[1] for ref in refs]),
        usable_import(now, subject=subject, assertions=True),
        MemoryRow.created_at > now - timedelta(days=policy.max_retention_days),
    ).execution_options(populate_existing=True))
    return refs == {source_reference(r) for r in rows if r.kind != "episode" or not policy.records_on_request}


@dataclass(frozen=True)
class Destination:
    window: Window
    proof: dict

    @property
    def stamp(self) -> str:
        w = self.window
        data = [w.id, w.subject_id, w.actor_id, w.persona_id, w.channel, w.visibility,
                w.platform_account_ref, w.platform_identity, self.proof]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def public(self) -> dict[str, str]:
        return {"id": self.window.id, "title": self.window.title, "channel": self.window.channel}


async def destinations(
    db: AsyncSession, subject: str, *, actor: str | None = None, persona: str | None = None,
) -> list[Destination]:
    from ling.domains.memory.recall import platform_proof

    access = await db.get(SessionPolicyRow, subject, populate_existing=True)
    if (access and access.mode == "sealed") or await has_open_purge(db, subject_id=subject):
        return []
    query = select(Window).join(Subject, Subject.id == Window.subject_id).where(
        Window.subject_id == subject, Window.visibility == "subject_private",
        Window.archived.is_(False), Window.recovery_owner_subject_id.is_(None),
        Subject.merged_into.is_(None),
    )
    if actor:
        query = query.where(Window.actor_id == actor)
    if persona:
        query = query.where(Window.persona_id == persona)
    result = []
    for w in await db.scalars(query.order_by(Window.created_at.desc(), Window.id)):
        proof = await platform_proof(db, w, subject)
        if proof is not None:
            result.append(Destination(w, proof))
    return result


def choose(options: list[Destination], window_id: str | None) -> Destination | None:
    if window_id is None:
        return options[0] if len(options) == 1 else None
    return next((d for d in options if d.window.id == window_id), None)


def _matches(dest: Destination):
    data = MemoryRow.import_source
    return (
        or_(data["target_actor"].as_string().is_(None), data["target_actor"].as_string() == dest.window.actor_id),
        or_(data["target_persona"].as_string().is_(None), data["target_persona"].as_string() == dest.window.persona_id),
    )


def _covered(subject: str):
    return select(Batch.id).where(
        Batch.subject_id == subject, Batch.kind == "archive", Batch.import_ids.contains(array([MemoryRow.id])),
    ).correlate(MemoryRow).exists() | select(MemoryGistDecision.event_id).where(
        MemoryGistDecision.subject_id == subject, MemoryGistDecision.action != "ungroup",
        MemoryRow.id == any_(MemoryGistDecision.sources),
    ).correlate(MemoryRow).exists()


def candidates(subject: str, policy: MemoryPolicy, at: datetime, dest: Destination | None = None):
    now = utcnow()
    query = select(MemoryRow).where(
        usable_import(now, subject=subject), MemoryRow.created_at <= at,
        MemoryRow.created_at > now - timedelta(days=policy.max_retention_days),
    )
    return query.where(*_matches(dest)) if dest else query


async def preview(
    db: AsyncSession, subject: str, policy: MemoryPolicy, window_id: str | None = None,
) -> dict:
    options = await destinations(db, subject)
    dest = choose(options, window_id)
    rows = await db.execute(candidates(subject, policy, utcnow(), dest).with_only_columns(
        _covered(subject).label("done"), (func.length(MemoryRow.text) > MAX_SUMMARY).label("long"),
        func.count(), maintain_column_froms=True,
    ).group_by("done", "long"))
    ready = waiting = covered = 0
    for done, long, count in rows:
        if done:
            covered += count
        elif long:
            waiting += count
        else:
            ready += count
    return {
        "eligible": ready if dest else 0, "needs_window": 0 if dest else ready,
        "covered": covered, "needs_model": waiting, "windows": [d.public() for d in options],
        "window_id": dest.window.id if dest else None,
    }


def _batch(row: MemoryRow, dest: Destination, revision: int, policy: MemoryPolicy) -> Batch:
    w = dest.window
    expires = row.created_at + timedelta(days=min(row.retention_days, policy.max_retention_days))
    if row.valid_until:
        expires = min(expires, row.valid_until)
    return Batch(
        id=new_id("gb"), kind="archive", subject_id=row.subject_id, window_id=w.id,
        actor_id=w.actor_id, persona_id=w.persona_id, visibility=w.visibility, channel=w.channel,
        account_ref=w.platform_account_ref, identity_ref=w.platform_identity,
        access_revision=revision, version=1, processed=1, sealed=True,
        message_ids=[], import_ids=[row.id], last_at=row.created_at, last_sequence=0, valid_until=expires,
        fingerprints={row.id: source_revision(row)},
        basis={"binding": dest.proof, "indirect": (row.import_source or {}).get("sayability") != "direct",
               "archive_scope": _archive_scope(row)},
    )


def _event(row: MemoryRow, batch: Batch) -> MemoryGist:
    from ling.domains.memory.gist_links import cues

    text = row.text.strip()
    heading = re.split(r"[。！？\n]", text, maxsplit=1)[0].strip() or text
    title = heading if len(heading) <= 48 else heading[:47] + "…"
    return MemoryGist(
        id=new_id("gist"), batch_id=batch.id, title=title, gist=text, cues=cues(title, text), mentioned_at=row.created_at,
        evidence={"title": [row.id], "gist": [[row.id]], "detail": []},
    )


async def project(
    db: AsyncSession, subject: str, dest: Destination, policy: MemoryPolicy, *,
    through: datetime, ids: list[str] | None = None, limit: int = 32,
) -> tuple[int, bool]:
    """The caller holds the owner lock. Existing projections and decisions are coverage."""
    if not policy.can_consolidate:
        return 0, False
    stmt = candidates(subject, policy, through, dest).where(
        ~_covered(subject), func.length(MemoryRow.text) <= MAX_SUMMARY,
    )
    if ids is not None:
        stmt = stmt.where(MemoryRow.id.in_(ids))
    rows = list(await db.scalars(stmt.order_by(MemoryRow.created_at, MemoryRow.id).limit(limit + 1).with_for_update()))
    access = await db.get(SessionPolicyRow, subject)
    pairs = [(row, _batch(row, dest, access.revision if access else 0, policy)) for row in rows[:limit]]
    db.add_all(b for _, b in pairs)
    await db.flush()
    db.add_all(_event(r, b) for r, b in pairs)
    await db.flush()
    return len(pairs), len(rows) > limit


async def queue_import(
    db: AsyncSession, subject: str, window: str, stamp: str, ids: list[str],
) -> None:
    if ids:
        db.add(OutboxEvent(
            id=new_id("obx"), topic=TOPIC, subject_id=subject,
            forget_generation=await current_generation(db, subject),
            payload={"imports": ids, "window": window, "stamp": stamp, "subject": subject},
        ))


async def process_import(db: AsyncSession, payload: dict, policy: MemoryPolicy) -> int:
    subject = payload["subject"]
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    dest = choose(await destinations(db, subject), payload["window"])
    if not dest or dest.stamp != payload["stamp"]:
        return 0
    ids = payload["imports"]
    added, _ = await project(db, subject, dest, policy, through=utcnow(), ids=ids, limit=len(ids))
    return added


async def invalidate(db: AsyncSession, ids: list[str]) -> None:
    if ids:
        from sqlalchemy import delete

        affected = Batch.import_ids.overlap(ids)
        await withdraw_shares(db, affected, erase=True)
        await db.execute(delete(Batch).where(affected).execution_options(synchronize_session=False))
