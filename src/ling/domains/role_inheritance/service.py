"""Review state and the explicit, owner-scoped read projection for trial/use."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.role_inheritance.extraction import MAX_MIXED_SOURCE as MAX_MIXED_SOURCE
from ling.domains.role_inheritance.extraction import MAX_PARTS as MAX_PARTS
from ling.domains.role_inheritance.extraction import (
    Claim,
    ClaimKind,
    Draft,
    InheritanceError,
    Person,
    SourceKind,
    _chunks,
    _verify,
    eligible_text,
)
from ling.domains.role_inheritance.extraction import RawEvidence as RawEvidence
from ling.domains.role_inheritance.extraction import Span as Span
from ling.domains.role_inheritance.extraction import StrictModel as StrictModel
from ling.domains.role_inheritance.extraction import Text as Text
from ling.domains.role_inheritance.extraction import parse_source as parse_source
from ling.infra.role_inheritance import RoleInheritanceBatch
from ling.infra.security import new_id

DRAFT_TTL = timedelta(hours=24)

# 文档导入沿用同一套来源分段和逐条证据核对规则，不读取继承批次。
document_chunks = _chunks
verify_evidence = _verify


@dataclass(frozen=True)
class Scope:
    actor_id: str
    user_id: str
    subject_id: str
    forget_generation: int


@dataclass(frozen=True)
class Source:
    kind: SourceKind
    digest: str
    base_persona_id: str
    base_revision: int
    focus: str
    display_name: str


@dataclass(frozen=True)
class PersonEdit:
    id: str
    label: str
    role: Literal["focus", "counterpart", "narrator", "uncertain"]
    merge_into: str | None = None


@dataclass(frozen=True)
class ClaimEdit:
    id: str
    text: str
    accepted: bool
    as_plot: bool = False
    reverse: bool = False
    keys: list[str] | None = None
    private_to_author: bool = False


def source_digest(kind: SourceKind, text: str, *, jsonl: bool) -> str:
    data = json.dumps([kind, text, jsonl], ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def digest_for(row: RoleInheritanceBatch) -> str:
    data = json.dumps(
        [
            row.id, row.actor_id, row.owner_user_id, row.owner_subject_id, row.revision,
            row.digest, row.base_persona_id, row.base_revision, row.forget_generation,
            row.focus, row.display_name, row.draft, row.expires_at.timestamp(),
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(data).hexdigest()


Shelf = Literal["persona", "contacts", "world", "worldbook", "plot"]
SHELVES: dict[ClaimKind, Shelf] = {
    "style": "persona", "value": "persona", "boundary": "persona", "experience": "persona",
    "relationship": "contacts", "contact": "contacts", "world": "world",
    "worldbook": "worldbook", "plot": "plot",
}


def remove_shelf(draft: Draft, shelf: Shelf) -> Draft:
    remaining = [c for c in draft.claims if SHELVES[c.kind] != shelf]
    if len(remaining) == len(draft.claims):
        raise InheritanceError("empty_shelf")
    used = {ref for c in remaining for ref in [*c.people, *c.known_by]}
    return draft.model_copy(update={
        "claims": remaining, "people": [p for p in draft.people if p.id in used],
    })


def lookup_shelf(draft: Draft, shelf: Shelf, query: str) -> list[dict[str, object]]:
    """Read-only owner/editor view. Not a role's memories or live contact bindings."""
    people = {p.id: p.label for p in draft.people}
    query = query.strip().casefold()
    found = []
    for c in draft.claims:
        if not c.accepted or SHELVES[c.kind] != shelf:
            continue
        labels = [people[ref] for ref in c.people if ref in people]
        if query and not any(query in term.casefold() or term.casefold() in query
                             for term in [c.text, *labels, *c.keys]):
            continue
        found.append({"id": c.id, "text": c.text, "people": [
            {"ref": ref, "label": people[ref]} for ref in c.people if ref in people
        ], "kind": c.kind, "keys": c.keys, "strength": c.strength, "awareness": c.awareness,
            "hypothetical": c.kind == "plot", "sources": [e.span_id for e in c.evidence]})
    return found


def apply_review(
    draft: Draft, *, people_edits: list[PersonEdit], claim_edits: list[ClaimEdit],
    additions: list[str],
) -> Draft:
    people = {p.id: p for p in draft.people}
    claims = {c.id: c for c in draft.claims}
    if len(set(item.id for item in people_edits)) != len(people_edits) or len(
        set(item.id for item in claim_edits)
    ) != len(claim_edits):
        raise InheritanceError("invalid_review")
    for change in people_edits:
        if change.id not in people or not eligible_text(change.label):
            raise InheritanceError("invalid_review")
        original = people[change.id]
        people[change.id] = Person.model_validate({
            **original.model_dump(), "label": change.label, "role": change.role,
        })
    merges = {p.id: p.merge_into for p in people_edits if p.merge_into is not None}
    if merges and not draft.parts:
        raise InheritanceError("invalid_review")
    for old_id, new_id_ in merges.items():
        # Only explicitly confirmed, same-role, human-reviewed mappings in THIS draft.
        # No nickname lookup, real accounts, chained merges, or cross-batch identifiers.
        if new_id_ not in people or new_id_ in merges or people[old_id].role != people[new_id_].role:
            raise InheritanceError("invalid_review")
        old, current = people.pop(old_id), people[new_id_]
        aliases = dict.fromkeys([*current.aliases, old.label, *old.aliases])
        people[new_id_] = current.model_copy(update={
            "aliases": [a for a in aliases if a != current.label],
            "evidence": [*current.evidence, *old.evidence],
        })
    if merges:
        for cid, c in claims.items():
            refs = [merges.get(ref, ref) for ref in c.people]
            if c.kind == "relationship" and len(set(refs)) != 2:
                raise InheritanceError("invalid_review")
            claims[cid] = c.model_copy(update={
                "people": list(dict.fromkeys(refs)),
                "known_by": list(dict.fromkeys(merges.get(ref, ref) for ref in c.known_by)),
            })
    for edit in claim_edits:
        if edit.id not in claims or (edit.accepted and not eligible_text(edit.text)):
            raise InheritanceError("invalid_review")
        original_claim = claims[edit.id]
        review = "owner_edited" if original_claim.text != edit.text and original_claim.review != "owner_added" else original_claim.review
        if edit.reverse and original_claim.kind != "relationship":
            raise InheritanceError("invalid_review")
        if edit.keys is not None and (original_claim.kind != "worldbook" or
                                      not edit.keys or not all(eligible_text(k) for k in edit.keys)):
            raise InheritanceError("invalid_review")
        if not draft.parts and (edit.as_plot or edit.reverse or edit.private_to_author or edit.keys):
            raise InheritanceError("invalid_review")
        extra: dict[str, object] = {}
        if edit.reverse:
            extra["people"] = list(reversed(original_claim.people))
        if edit.keys is not None:
            extra["keys"] = edit.keys
        if edit.private_to_author:
            extra.update(known_by=[], awareness="narrator_only")
        if edit.as_plot:
            extra.update(kind="plot", known_by=[], awareness="unknown", keys=[])
        claims[edit.id] = Claim.model_validate({
            **original_claim.model_dump(), "text": edit.text,
            **extra, "accepted": edit.accepted, "review": "owner_edited" if extra else review,
        })
    for note in additions:
        if not eligible_text(note):
            raise InheritanceError("invalid_review")
        identity = new_id("note")
        claims[identity] = Claim(
            id=identity, kind="value", text=note, people=[], awareness="unknown",
            strength="explicit", evidence=[], review="owner_added", accepted=True,
        )
    return draft.model_copy(update={"people": list(people.values()), "claims": list(claims.values())})


def approved(draft: Draft) -> Draft:
    if not draft.parts and not any(p.role == "focus" for p in draft.people):
        raise InheritanceError("focus_missing")
    claims = [item for item in draft.claims if item.accepted]
    if not claims:
        raise InheritanceError("no_approved_candidates")
    people = {person.id: person for person in draft.people}
    for item in claims:
        if not eligible_text(item.text) or not all(eligible_text(k) for k in item.keys):
            raise InheritanceError("invalid_review")
        if item.review == "owner_added":
            continue
        if not item.evidence:
            raise InheritanceError("invalid_model_evidence")
        if (
            not draft.parts and item.kind in {"relationship", "experience"}
            and not any(people[ref].role == "focus" for ref in item.people)
        ):
            raise InheritanceError("focus_mismatch")
    used_ids = {ref for claim in claims for ref in [*claim.people, *claim.known_by]}
    selected_people = [p for p in draft.people if p.id in used_ids or p.role == "focus"]
    if any(not all(eligible_text(label) for label in [p.label, *p.aliases]) for p in selected_people):
        raise InheritanceError("invalid_review")
    return Draft(
        people=selected_people,
        claims=claims, parts=draft.parts, worldline=draft.worldline,
    )


def chat_material(draft: Draft, *, message: str | None = "", perspective: str | None = None) -> list[dict[str, object]]:
    """No quotations, private identifiers, or narrator-only details go to trial/runtime."""
    people = {p.id: p for p in draft.people}
    if draft.parts:
        focus_ids = [p.id for p in draft.people if p.role == "focus"]
        if perspective is None:
            # Same-name / cross-chunk candidates are not silently merged.
            perspective = focus_ids[0] if len(focus_ids) == 1 else None
        if perspective is None:
            return []
        if perspective not in people or people[perspective].role in {"narrator", "uncertain"}:
            raise InheritanceError("invalid_review")
    material: list[dict[str, object]] = []
    for claim in draft.claims:
        if not claim.accepted or claim.awareness == "narrator_only" or not eligible_text(claim.text):
            continue
        if claim.kind in {"relationship", "experience", "world"} and claim.awareness not in (
            "witnessed", "told"
        ):
            continue
        if draft.parts:
            # Mixed archives can contain several viewpoints, private author notes, and
            # alternatives. None become known to the role because of an owner's approval.
            if claim.kind == "plot" or claim.awareness not in {"witnessed", "told"}:
                continue
            if perspective not in claim.known_by:
                continue
            if claim.kind in {"style", "value", "boundary", "experience", "contact"} and (
                not claim.people or claim.people[0] != perspective
            ):
                continue
            if claim.kind == "worldbook" and message is not None and not any(
                key.casefold() in message.casefold() for key in claim.keys
            ):
                continue
        record: dict[str, object] = {
            "claim_id": claim.id, "kind": claim.kind, "text": claim.text,
            "strength": claim.strength,
            "awareness": claim.awareness, "review": claim.review,
            "people": [
                {"role": people[ref].role, "label": people[ref].label}
                for ref in claim.people
                if ref in people and eligible_text(people[ref].label)
            ],
        }
        material.append(record)
    return material


class RoleInheritanceService:
    def __init__(self, session: AsyncSession, scope: Scope) -> None:
        self.session = session
        self.scope = scope

    def _owned(self):
        return (
            RoleInheritanceBatch.actor_id == self.scope.actor_id,
            RoleInheritanceBatch.owner_user_id == self.scope.user_id,
            RoleInheritanceBatch.owner_subject_id == self.scope.subject_id,
            RoleInheritanceBatch.forget_generation == self.scope.forget_generation,
        )

    async def create(self, source: Source, draft: Draft, *, batch_id: str | None = None) -> RoleInheritanceBatch:
        now = datetime.now(UTC)
        await self.session.execute(delete(RoleInheritanceBatch).where(
            *self._owned(), RoleInheritanceBatch.state == "review_ready",
            RoleInheritanceBatch.expires_at <= now,
        ))
        row = RoleInheritanceBatch(
            id=batch_id or new_id("ri"), actor_id=self.scope.actor_id, owner_user_id=self.scope.user_id,
            owner_subject_id=self.scope.subject_id, forget_generation=self.scope.forget_generation,
            revision=1, state="review_ready", source_kind=source.kind, digest=source.digest,
            base_persona_id=source.base_persona_id, base_revision=source.base_revision,
            focus=source.focus, display_name=source.display_name,
            draft=draft.model_dump(mode="json"), created_at=now, expires_at=now + DRAFT_TTL,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def get(self, job_id: str, *, lock: bool = False) -> RoleInheritanceBatch:
        stmt = select(RoleInheritanceBatch).where(RoleInheritanceBatch.id == job_id, *self._owned())
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        row = await self.session.scalar(stmt)
        if row is None:
            raise InheritanceError("inheritance_not_found")
        if row.state == "review_ready" and row.expires_at <= datetime.now(UTC):
            raise InheritanceError("inheritance_expired")
        return row

    async def list(self) -> list[RoleInheritanceBatch]:
        rows = await self.session.scalars(select(RoleInheritanceBatch).where(
            *self._owned(),
            (RoleInheritanceBatch.state == "committed") | (
                (RoleInheritanceBatch.state == "review_ready")
                & (RoleInheritanceBatch.expires_at > datetime.now(UTC))
            ),
        ).order_by(RoleInheritanceBatch.created_at.desc()).limit(20))
        return list(rows)

    @staticmethod
    def set_draft(row: RoleInheritanceBatch, draft: Draft, *, expected_revision: int) -> None:
        if row.state != "review_ready" or row.revision != expected_revision:
            raise InheritanceError("stale_review")
        row.revision += 1
        row.draft = draft.model_dump(mode="json")
        row.confirm_digest = None


async def load_committed_owner_material(
    session: AsyncSession,
    *,
    actor_id: str,
    persona_id: str,
    viewer_subject_id: str,
    forget_generation: int,
    is_group: bool,
    sealed: bool,
    message: str | None = "",
) -> list[dict[str, object]]:
    """Return safe owner material; raw evidence is never returned.

    `message=None` is only for authorizing a source reference, not prompt assembly.
    A prompt call must supply the actual message (or empty text for no worldbook).
    """
    if is_group or sealed:
        return []
    row = await session.scalar(select(RoleInheritanceBatch).where(
        RoleInheritanceBatch.actor_id == actor_id,
        RoleInheritanceBatch.persona_id == persona_id,
        RoleInheritanceBatch.owner_subject_id == viewer_subject_id,
        RoleInheritanceBatch.forget_generation == forget_generation,
        RoleInheritanceBatch.state == "committed",
    ))
    if row is None:
        return []
    return [
        {
            **item, "namespace": row.id, "source_kind": row.source_kind,
            "source_ref": f"role-inheritance:{row.id}:{item['claim_id']}",
            "audience": "owner_private", "revision": row.revision,
        }
        for item in chat_material(Draft.model_validate(row.draft), message=message)
    ]
