"""Re-readable private imports. A destination is a permission to use a summary,
never evidence that a conversation or delivery took place in that window.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import String, and_, any_, bindparam, delete, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.gist_store import MAX_SOURCE_LENGTH, TOPIC, enqueue, withdraw_shares
from ling.domains.memory.purge import current_generation, has_open_purge
from ling.infra.gist_privacy import archive_fingerprint, usable_import
from ling.infra.models import (
    ArchiveReviewItem,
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
        meta.get("bot_qq") or meta.get("selected_bot_qq", ""), meta.get("session_id"),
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
    from ling.domains.audience import AudienceSnapshot

    audience = await AudienceSnapshot.freeze(
        db, subject_id=subject, window_id=window, window_visibility=target.visibility,
    )
    rows = await db.scalars(select(MemoryRow).where(
        audience.memory_row_predicate(),
        MemoryRow.id.in_([ref.split(":")[1] for ref in refs]),
        usable_import(now, subject=subject, assertions=True),
        MemoryRow.created_at > now - timedelta(days=policy.max_retention_days),
    ).execution_options(populate_existing=True))
    return refs == {source_reference(r) for r in rows if r.kind != "episode" or not policy.records_on_request}


@dataclass(frozen=True)
class Destination:
    window: Window
    proof: dict
    recovered: dict[str, str] = field(default_factory=dict)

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
    from ling.domains.private_continuity import load_scope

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
    scope = await load_scope(db, subject, actor=actor)
    for w in await db.scalars(query.order_by(Window.created_at.desc(), Window.id)):
        if scope and w.id not in scope.endpoints:
            continue
        proof = await platform_proof(db, w, subject)
        if proof is not None:
            result.append(Destination(w, proof, scope.reviews.get(w.id, {}) if scope else {}))
    return result


def choose(options: list[Destination], window_id: str | None) -> Destination | None:
    if window_id is None:
        return options[0] if len(options) == 1 else None
    return next((d for d in options if d.window.id == window_id), None)


def _matches(dest: Destination):
    data = MemoryRow.import_source
    target = data["target_window"].as_string()
    allowed = or_(target.is_(None), target == dest.window.id)
    if dest.recovered:
        allowed = allowed | MemoryRow.id.in_(select(ArchiveReviewItem.memory_id).where(
            ArchiveReviewItem.review_id.in_(dest.recovered.values()),
        ))
    return (
        or_(data["target_actor"].as_string().is_(None), data["target_actor"].as_string() == dest.window.actor_id),
        or_(data["target_persona"].as_string().is_(None), data["target_persona"].as_string() == dest.window.persona_id),
        allowed,
    )


def _unfinished(subject: str):
    return (
        Batch.subject_id == subject, Batch.kind == "archive", Batch.processed < Batch.version,
        Batch.sealed.is_(False),
    )


def is_covered(subject: str, dest: Destination | None = None, model_ref: str | None = None):
    # A changed model cannot consume a grant issued to the old destination.
    # An explicit new scan can restart that work from the source, without mixing drafts.
    current = [Batch.basis["replaced_by"].astext.is_(None)]
    if dest and dest.recovered:
        # A deferred long record may be explicitly scheduled after review.
        # Never let an unfinished projection for the old window claim it.
        current.append(~and_(
            Batch.window_id != dest.window.id, *_unfinished(subject),
            Batch.import_ids.overlap(select(func.array_agg(ArchiveReviewItem.memory_id)).where(
                ArchiveReviewItem.review_id.in_(dest.recovered.values()),
            ).scalar_subquery()),
        ))
    if model_ref and dest:
        current.append(~and_(
            *_unfinished(subject), Batch.window_id == dest.window.id,
            Batch.basis["model_ref"].as_string().is_distinct_from(model_ref),
        ))
    # Resolve the subject's sources once. A correlated array containment
    # re-scans whole batches once per imported record on a freshly loaded DB.
    covered = select(func.unnest(Batch.import_ids)).where(
        Batch.subject_id == subject, Batch.kind == "archive", *current,
    ).correlate(None).union_all(select(func.unnest(MemoryGistDecision.sources)).where(
        MemoryGistDecision.subject_id == subject, MemoryGistDecision.action != "ungroup",
    ).correlate(None))
    return MemoryRow.id.in_(covered).is_(True)


def candidates(subject: str, policy: MemoryPolicy, at: datetime, dest: Destination | None = None):
    now = utcnow()
    query = select(MemoryRow).where(
        usable_import(now, subject=subject), MemoryRow.created_at <= at,
        MemoryRow.created_at > now - timedelta(days=policy.max_retention_days),
    )
    return query.where(*_matches(dest)) if dest else query


async def model_scope(
    db: AsyncSession, subject: str, policy: MemoryPolicy, dest: Destination, model_ref: str,
) -> tuple[str, list[str], int]:
    # The import timestamp is historical. A new upload can predate the sweep,
    # so a date cursor alone cannot restrict a grant to the previewed rows.
    rows = await db.execute(candidates(subject, policy, utcnow(), dest).where(
        ~is_covered(subject, dest, model_ref), func.length(MemoryRow.text) > MAX_SUMMARY,
    ).with_only_columns(archive_fingerprint(), func.length(MemoryRow.text)).order_by(MemoryRow.id))
    versions: list[str] = []
    chars = 0
    for fingerprint, length in rows:
        versions.append(fingerprint)
        chars += length
    digest = hashlib.sha256(json.dumps([subject, dest.stamp, model_ref, versions]).encode()).hexdigest()
    return digest, versions, chars


async def preview(
    db: AsyncSession, subject: str, policy: MemoryPolicy, window_id: str | None = None,
    *, model_ref: str | None = None,
) -> dict:
    options = await destinations(db, subject)
    dest = choose(options, window_id)
    rows = await db.execute(candidates(subject, policy, utcnow(), dest).with_only_columns(
        is_covered(subject, dest, model_ref).label("done"), (func.length(MemoryRow.text) > MAX_SUMMARY).label("long"),
        func.count(), func.sum(func.length(MemoryRow.text)), maintain_column_froms=True,
    ).group_by("done", "long"))
    ready = waiting = covered = chars = 0
    for done, long, count, size in rows:
        if done:
            covered += count
        elif long:
            waiting += count
            chars += size
        else:
            ready += count
    scope_ref = None
    if waiting and dest and model_ref:
        scope_ref, versions, chars = await model_scope(db, subject, policy, dest, model_ref)
        waiting = len(versions)
    return {
        "eligible": ready if dest else 0, "needs_window": 0 if dest else ready,
        "covered": covered, "needs_model": waiting, "windows": [d.public() for d in options],
        "model_characters": chars, "section_length": MAX_SOURCE_LENGTH, "scope_ref": scope_ref,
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
               "archive_scope": _archive_scope(row),
               **({"archive_reproof": dest.recovered[row.import_batch]} if row.import_batch in dest.recovered else {})},
    )


def topic_labels(row: MemoryRow) -> list[str]:
    if row.supersedes:
        return []
    return [row.text[i:i + 2] for i in (row.import_source or {}).get("topic_offsets", [])]


def heading(text: str) -> str:
    first = re.split(r"[。！？\n]", text, maxsplit=1)[0].strip() or text
    return first if len(first) <= 48 else first[:47] + "…"


def _event(row: MemoryRow, batch: Batch) -> MemoryGist:
    from ling.domains.memory.gist_links import cues

    text = row.text.strip()
    title = heading(text)
    return MemoryGist(
        id=new_id("gist"), batch_id=batch.id, title=title, gist=text,
        cues=cues(title, text, labels=topic_labels(row)), mentioned_at=row.created_at,
        evidence={"title": [row.id], "gist": [[row.id]], "detail": []},
    )


async def project(
    db: AsyncSession, subject: str, dest: Destination, policy: MemoryPolicy, *,
    through: datetime, ids: list[str] | None = None, limit: int = 32, model_ref: str | None = None,
    approved: list[str] | None = None,
) -> tuple[int, int, bool]:
    """The caller holds the owner lock. Existing projections and decisions are coverage."""
    if not policy.can_consolidate:
        return 0, 0, False
    stmt = candidates(subject, policy, through, dest).where(
        ~is_covered(subject, dest, model_ref),
    )
    included = [func.length(MemoryRow.text) <= MAX_SUMMARY]
    if model_ref and approved:
        included.append(archive_fingerprint() == any_(bindparam("approved", approved, type_=ARRAY(String))))
    stmt = stmt.where(or_(*included))
    if ids is not None:
        stmt = stmt.where(MemoryRow.id.in_(ids))
    rows = list(await db.scalars(stmt.order_by(MemoryRow.created_at, MemoryRow.id).limit(limit + 1).with_for_update()))
    access = await db.get(SessionPolicyRow, subject)
    pairs = [(row, _batch(row, dest, access.revision if access else 0, policy)) for row in rows[:limit]]
    pending = [r.id for r, _ in pairs if len(r.text) > MAX_SUMMARY]
    if pending:
        await db.execute(delete(Batch).where(
            *_unfinished(subject), Batch.window_id == dest.window.id, Batch.import_ids.overlap(pending),
        ).execution_options(synchronize_session=False))
        for row, batch in pairs:
            if len(row.text) > MAX_SUMMARY:
                batch.processed, batch.sealed = 0, False
                batch.basis = {**(batch.basis or {}), "model_ref": model_ref}
                await enqueue(db, batch)
    db.add_all(b for _, b in pairs)
    await db.flush()
    db.add_all(_event(r, b) for r, b in pairs if b.sealed)
    await db.flush()
    return len(pairs) - len(pending), len(pending), len(rows) > limit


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
    added, _, _ = await project(db, subject, dest, policy, through=utcnow(), ids=ids, limit=len(ids))
    return added


async def invalidate(db: AsyncSession, ids: list[str]) -> None:
    if ids:
        affected = Batch.import_ids.overlap(ids)
        await withdraw_shares(db, affected, erase=True)
        await db.execute(delete(Batch).where(affected).execution_options(synchronize_session=False))
