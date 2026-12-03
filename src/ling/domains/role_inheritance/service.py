"""Review state and the explicit, owner-scoped read projection for trial/use."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.role_inheritance.extraction import (
    Claim,
    Draft,
    InheritanceError,
    Person,
    SourceKind,
    eligible_text,
)
from ling.infra.role_inheritance import RoleInheritanceBatch
from ling.infra.security import new_id

DRAFT_TTL = timedelta(hours=24)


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


@dataclass(frozen=True)
class ClaimEdit:
    id: str
    text: str
    accepted: bool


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
    for edit in claim_edits:
        if edit.id not in claims or (edit.accepted and not eligible_text(edit.text)):
            raise InheritanceError("invalid_review")
        original_claim = claims[edit.id]
        review = "owner_edited" if original_claim.text != edit.text and original_claim.review != "owner_added" else original_claim.review
        claims[edit.id] = Claim.model_validate({
            **original_claim.model_dump(), "text": edit.text,
            "accepted": edit.accepted, "review": review,
        })
    for note in additions:
        if not eligible_text(note):
            raise InheritanceError("invalid_review")
        identity = new_id("note")
        claims[identity] = Claim(
            id=identity, kind="value", text=note, people=[], awareness="unknown",
            strength="explicit", evidence=[], review="owner_added", accepted=True,
        )
    return Draft(people=list(people.values()), claims=list(claims.values()))


def approved(draft: Draft) -> Draft:
    if not any(p.role == "focus" for p in draft.people):
        raise InheritanceError("focus_missing")
    claims = [item for item in draft.claims if item.accepted]
    if not claims:
        raise InheritanceError("no_approved_candidates")
    people = {person.id: person for person in draft.people}
    for item in claims:
        if not eligible_text(item.text):
            raise InheritanceError("invalid_review")
        if item.review == "owner_added":
            continue
        if not item.evidence:
            raise InheritanceError("invalid_model_evidence")
        if (
            item.kind in {"relationship", "experience"}
            and not any(people[ref].role == "focus" for ref in item.people)
        ):
            raise InheritanceError("focus_mismatch")
    used_ids = {ref for claim in claims for ref in claim.people}
    return Draft(
        people=[p for p in draft.people if p.id in used_ids or p.role == "focus"],
        claims=claims,
    )


def chat_material(draft: Draft) -> list[dict[str, object]]:
    """No quotations, private identifiers, or narrator-only details go to trial/runtime."""
    people = {p.id: p for p in draft.people}
    material: list[dict[str, object]] = []
    for claim in draft.claims:
        if not claim.accepted or claim.awareness == "narrator_only" or not eligible_text(claim.text):
            continue
        if claim.kind in {"relationship", "experience", "world"} and claim.awareness not in (
            "witnessed", "told"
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

    async def create(self, source: Source, draft: Draft) -> RoleInheritanceBatch:
        now = datetime.now(UTC)
        await self.session.execute(delete(RoleInheritanceBatch).where(
            *self._owned(), RoleInheritanceBatch.state == "review_ready",
            RoleInheritanceBatch.expires_at <= now,
        ))
        row = RoleInheritanceBatch(
            id=new_id("ri"), actor_id=self.scope.actor_id, owner_user_id=self.scope.user_id,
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
) -> list[dict[str, object]]:
    """P2 contract. Call only with trusted window identity; no raw evidence is returned."""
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
        for item in chat_material(Draft.model_validate(row.draft))
    ]
