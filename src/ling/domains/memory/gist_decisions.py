"""Keep a restored or re-indexed older event behind the owner's latest decision."""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import any_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import MemoryGist, MemoryGistBatch, MemoryGistDecision, Message, utcnow


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    event_id: str = Field(min_length=1, max_length=64)
    batch_id: str = Field(min_length=1, max_length=64)
    subject_id: str = Field(min_length=1, max_length=64)
    window_id: str = Field(min_length=1, max_length=64)
    through: int = Field(ge=1)
    # Visibility can change several times after the content was corrected.
    # No snapshot up to this version may supply the old wording again.
    superseded_through: int = Field(default=0, ge=0)
    action: Literal["remove", "mute", "resume", "correct", "split", "retire", "ungroup", "unmerge"]
    sources: list[str] = Field(max_length=256)
    changed_at: AwareDatetime


def blocked_for_rebuild(subject: str):
    return select(MemoryGistDecision.event_id).where(
        MemoryGistDecision.subject_id == subject, MemoryGistDecision.window_id == Message.window_id,
        MemoryGistDecision.action != "ungroup",
        or_(MemoryGistDecision.action != "resume", MemoryGistDecision.superseded_through > 0),
        Message.id == any_(MemoryGistDecision.sources),
    ).correlate(Message).exists()


def available_for_grouping():
    """Do not offer rejected combinations again, including re-indexed originals."""
    from sqlalchemy import Text, and_, cast, func
    from sqlalchemy.dialects.postgresql import ARRAY, JSONPATH

    # The same words on a new occasion do not count as the same source. In the
    # original batch a decision affects only the named event, not its siblings.
    prior = MemoryGistDecision
    support = func.jsonb_path_query_array(MemoryGist.evidence, cast("$.gist[*][*]", JSONPATH))
    return ~select(prior.event_id).where(
        prior.subject_id == MemoryGistBatch.subject_id, prior.window_id == MemoryGistBatch.window_id,
        or_(
            and_(prior.action == "retire", prior.event_id == MemoryGist.id),
            and_(prior.action == "ungroup", or_(
                prior.event_id == "group:" + MemoryGist.id,
                and_(prior.batch_id != MemoryGistBatch.id, support.bool_op("?|")(cast(prior.sources, ARRAY(Text)))),
            )),
        ),
    ).correlate(MemoryGist, MemoryGistBatch).exists()


async def _remember_members(db: AsyncSession, event: MemoryGist, batch: MemoryGistBatch) -> None:
    """Save the owner's choice independently of the temporary aggregate."""
    from ling.domains.memory.gist_library import references

    replacement = event.evidence.get("relationship") in {"merge", "update"}
    basis = batch.basis or {}
    ids = event.evidence.get("events") or basis.get("folded" if replacement else "members", [])
    parents = basis.get("parents", {})
    rows = await db.execute(select(MemoryGist, MemoryGistBatch).join(MemoryGistBatch).where(
        MemoryGist.id.in_(ids), MemoryGistBatch.id.in_(parents), MemoryGistBatch.kind.in_(("history", "live", "archive")),
        MemoryGistBatch.subject_id == batch.subject_id, MemoryGistBatch.window_id == batch.window_id,
    ))
    members = list(rows)
    if not ids or len(members) != len(set(ids)) or any(parents.get(b.id) != b.version for _, b in members):
        raise ValueError("invalid_period_members")
    for member, parent in members:
        # Publishing a replacement already incremented the parent revision.
        # Replaying a pre-merge backup must retire that older revision. A
        # rejected impression only prevents regrouping, leaving events usable.
        await _store(db, Decision(
            event_id=member.id if replacement else "group:" + member.id, batch_id=parent.id,
            subject_id=parent.subject_id, window_id=parent.window_id,
            through=max(1, parent.version - 1) if replacement else parent.version,
            action="retire" if replacement else "ungroup", sources=references(member), changed_at=utcnow(),
        ))


def _unmerge(batch: MemoryGistBatch) -> None:
    basis = batch.basis or {}
    if batch.kind != "period" or not basis.get("archive_review"):
        raise ValueError("invalid_archive_pair")
    batch.basis = {**basis, "folded": []}


async def remember_decision(
    db: AsyncSession, event: MemoryGist, batch: MemoryGistBatch, action: str, refs: list[str],
) -> None:
    if action not in {"mute", "resume", "remove", "correct", "split", "unmerge"}:
        return
    if action == "unmerge":
        # Unlike removal, a mistaken pairing says nothing about either original.
        _unmerge(batch)
    elif batch.kind == "period" and action != "resume":
        await _remember_members(db, event, batch)
    await _store(db, Decision.model_validate({
        "event_id": event.id, "batch_id": batch.id, "subject_id": batch.subject_id, "window_id": batch.window_id,
        "through": batch.version, "action": action, "changed_at": utcnow(),
        "sources": refs if batch.kind in {"live", "history", "archive"} else [],
    }))


async def _store(db: AsyncSession, marker: Decision) -> int:
    if marker.superseded_through > marker.through:
        raise ValueError("invalid_gist_revision")
    # Writers serialize on the parent batch. The marker can outlive that batch,
    # so a later mute must preserve the older correction and its original refs.
    prior = await db.get(MemoryGistDecision, marker.event_id, populate_existing=True, with_for_update=True)
    obsolete = marker.through if marker.action in {
        "remove", "correct", "split", "retire", "unmerge",
    } else marker.superseded_through
    row = marker.model_dump()
    if prior:
        if (prior.subject_id, prior.window_id, prior.batch_id) != (
            marker.subject_id, marker.window_id, marker.batch_id,
        ):
            raise ValueError("gist_decision_scope_changed")
        obsolete = max(obsolete, prior.superseded_through)
        row["sources"] = list(dict.fromkeys([*prior.sources, *marker.sources]))
    row["superseded_through"] = obsolete
    await db.execute(insert(MemoryGistDecision).values(**row).on_conflict_do_update(
        index_elements=[MemoryGistDecision.event_id], set_=row, where=MemoryGistDecision.through < marker.through,
    ))
    return obsolete


async def restore_decision(db: AsyncSession, marker: Decision, *, versions: dict[str, int]) -> None:
    """Never reconstruct post-backup text. Invalidate older versions, leaving siblings alone."""
    from ling.domains.memory.gist_store import invalidate_periods, withdraw_shares

    batch = await db.get(MemoryGistBatch, marker.batch_id, with_for_update=True)
    if batch and (batch.subject_id != marker.subject_id or batch.window_id != marker.window_id):
        raise ValueError("restored_gist_identity_mismatch")
    event = await db.get(MemoryGist, marker.event_id)
    if event and event.batch_id != marker.batch_id:
        raise ValueError("restored_gist_batch_mismatch")
    prior = await db.get(MemoryGistDecision, marker.event_id)
    if prior and prior.through > marker.through:
        return
    obsolete = await _store(db, marker)
    if marker.action == "ungroup" or batch is None:
        return
    # A sibling decision may already have advanced the batch in this replay.
    # Decisions refer to the revision present in the original backup.
    original = versions.setdefault(batch.id, batch.version)
    if original > marker.through:
        return
    if marker.action == "unmerge":
        _unmerge(batch)
    await invalidate_periods(db, batch)
    if event:
        await withdraw_shares(db, MemoryGist.id == marker.event_id, erase=True)
        if marker.action in {"mute", "resume"} and original > obsolete:
            event.muted = marker.action == "mute"
        else:
            await db.delete(event)
    batch.sealed = True
    batch.version = batch.processed = max(batch.version, marker.through + 1)
    batch.recent = batch.recent_until = None
    await db.flush()
