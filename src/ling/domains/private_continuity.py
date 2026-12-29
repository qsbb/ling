"""A login may carry selected private sources to a specific conversation.

A person binding, the right to send to a receiver, and permission to recall
an old private source have separate lifetimes. Only this last choice lives here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import and_, any_, false, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ling.infra.models import (
    ActorAccount,
    ArchiveReview,
    ArchiveReviewItem,
    ConsentRule,
    MemoryGistBatch,
    MemoryRow,
    PrivateContinuity,
    SessionPolicyRow,
    Subject,
    User,
    Window,
    utcnow,
)


def digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class Endpoint:
    window: Window
    proof: dict[str, Any]
    account: str | None

    @property
    def id(self) -> str:
        return self.window.id

    def summary(self) -> dict:
        w = self.window
        return {
            "id": w.id, "channel": w.channel, "title": w.display_name_override or w.title,
            "instance": w.origin_instance_id, "receiver": w.platform_account_ref,
        }


@dataclass(frozen=True)
class Bounds:
    """An immutable input to both candidate SQL and the subsequent Python check."""

    window_id: str
    actor: str
    persona: str
    account: str | None
    original_account: bool
    grants: dict[str, str]
    batches: frozenset[tuple[str, str]]
    unassigned: frozenset[tuple[str, str]]
    original_accounts: frozenset[str]
    reviews: dict[str, str] = field(default_factory=dict)
    endpoint_stamp: str = ""

    @property
    def receipt(self) -> str:
        return "private_scope:" + digest(
            self.window_id, self.actor, self.persona, self.endpoint_stamp, self.account, self.original_account,
            self.grants, sorted(self.batches), sorted(self.unassigned), sorted(self.original_accounts), self.reviews,
        )

    def _imported(self) -> ColumnElement[bool]:
        meta = MemoryRow.import_source
        target = meta["target_window"].as_string()
        # Older uploads could span more than one target. Carry the original
        # window or (for unassigned statements) exact owner account with the id.
        allowed = [
            target == self.window_id,
            tuple_(MemoryRow.import_batch, target).in_(self.batches),
            target.is_(None) & tuple_(MemoryRow.import_batch, MemoryRow.source_account).in_(self.unassigned),
        ]
        if self.reviews:
            allowed.append(MemoryRow.id.in_(select(ArchiveReviewItem.memory_id).where(
                ArchiveReviewItem.review_id.in_(self.reviews.values()),
            )))
        if self.original_account and self.account:
            allowed.append(target.is_(None) & (MemoryRow.source_account == self.account))
        if self.original_accounts:
            allowed.append(
                MemoryRow.source_account.in_(self.original_accounts)
                & or_(target.is_(None), target.in_(self.grants.keys()))
                & (meta["batch_version"].as_string().is_(None))
            )
        return and_(
            meta["target_actor"].as_string() == self.actor,
            meta["target_persona"].as_string() == self.persona,
            or_(*allowed),
        )

    def predicate(self) -> ColumnElement[bool]:
        return or_(
            (MemoryRow.visibility == "public") & (MemoryRow.source_visibility == "public"),
            MemoryRow.import_key.is_not(None) & self._imported(),
            MemoryRow.import_key.is_(None) & or_(
                MemoryRow.source_window_id == self.window_id,
                MemoryRow.source_window_id.in_(self.grants.keys()),
            ),
        )

    def visible(self, row: MemoryRow) -> bool:
        if row.visibility == row.source_visibility == "public":
            return True
        if row.import_key is None:
            return row.source_window_id == self.window_id or row.source_window_id in self.grants
        meta = row.import_source or {}
        if meta.get("target_actor") != self.actor or meta.get("target_persona") != self.persona:
            return False
        target = meta.get("target_window")
        # verified_archive additionally checks exact manifest membership and the
        # fingerprint. Never trust a matching batch id as proof of ownership.
        if target == self.window_id or (row.import_batch, target) in self.batches or row.import_batch in self.reviews:
            return True
        if target is None and (row.import_batch, row.source_account) in self.unassigned:
            return True
        if not target and self.account and self.original_account and row.source_account == self.account:
            return True
        return bool(
            row.source_account in self.original_accounts and (not target or target in self.grants)
            and not meta.get("batch_version")
        )

    def gist_predicate(self) -> ColumnElement[bool]:
        # Period summaries may carry imports from several sources. A partial
        # match is insufficient. available_batch separately requires all originals.
        batch = MemoryGistBatch
        return ~select(MemoryRow.id).where(
            MemoryRow.id == any_(batch.import_ids), ~func.coalesce(self._imported(), false()),
        ).correlate(batch).exists()


@dataclass(frozen=True)
class Scope:
    ledger: PrivateContinuity
    endpoints: dict[str, Endpoint]
    active: bool
    valid_until: datetime | None
    mode: str
    grant: bool
    reviews: dict[str, dict[str, str]] = field(default_factory=dict)

    def eligible(self, target: Endpoint) -> list[Endpoint]:
        return [s for s in self.endpoints.values() if (
            s.id != target.id and s.window.actor_id == target.window.actor_id
            and s.window.persona_id == target.window.persona_id
        )]

    def edge(self, source: Endpoint, target: Endpoint) -> tuple[str, dict | None, bool]:
        key = digest(source.id, target.id)
        choice = self.ledger.choices.get(key)
        if not self.active:
            return key, None, False
        if choice:
            if choice["enabled"] and choice["proof"] == digest(source.proof, target.proof) and (
                not choice.get("until") or datetime.fromisoformat(choice["until"]) > utcnow()
            ):
                return key, choice, False
            return key, None, False
        original = self.ledger.original
        legacy = original.get(source.id) == source.proof and original.get(target.id) == target.proof
        return key, None, legacy

    def bounds(self, target: Endpoint) -> Bounds:
        grants: dict[str, str] = {}
        batches: set[tuple[str, str]] = set()
        unassigned: set[tuple[str, str]] = set()
        accounts: set[str] = set()
        for source in self.eligible(target):
            key, choice, legacy = self.edge(source, target)
            if choice or legacy:
                grants[source.id] = digest(key, source.proof, target.proof, choice)
                if choice:
                    batches.update((bid, source.id) for bid in choice["batches"])
                    if source.account:
                        unassigned.update((bid, source.account) for bid in choice["batches"])
                elif source.account:
                    accounts.add(source.account)
        original = self.ledger.original.get(target.id)
        physical = {k: v for k, v in target.proof.items() if k not in {"policy", "consent", "grant"}}
        own = bool(original and all(original.get(k) == v for k, v in physical.items()))
        return Bounds(
            target.id, target.window.actor_id, target.window.persona_id, target.account, own,
            grants, frozenset(batches), frozenset(unassigned), frozenset(accounts), self.reviews.get(target.id, {}),
            digest(physical, target.proof["policy"]),
        )


def _proof(w: Window, a: ActorAccount | None, policy: SessionPolicyRow | None, consent: ConsentRule | None) -> Endpoint:
    details = {
        "actor": w.actor_id, "persona": w.persona_id, "channel": w.channel,
        "identity": w.platform_identity, "instance": w.origin_instance_id,
        "receiver": w.platform_account_ref, "reference": w.connector_window_ref,
        "binding": a.id if a else None, "holder": a.subject_id if a else None,
        "version": (int(a.updated_at.timestamp()) * 1_000_000 + a.updated_at.microsecond) if a else None,
        "policy": policy.revision if policy else 0, "grant": consent.id if consent else None,
        "consent": consent.revision if consent else 0,
    }
    return Endpoint(w, details, f"{a.connector_instance}:{a.external_account_id}" if a else None)


async def load_scope(
    db: AsyncSession, subject: str, *, actor: str | None = None, lock: bool = False,
) -> Scope | None:
    ledger = await db.get(PrivateContinuity, subject, with_for_update=lock, populate_existing=True)
    if ledger is None:
        return None
    policy = await db.get(SessionPolicyRow, subject, with_for_update=lock, populate_existing=True)
    query = select(ConsentRule).where(ConsentRule.subject_id == subject, ConsentRule.scope == "memory.cross_device")
    consent = await db.scalar((query.with_for_update() if lock else query).execution_options(populate_existing=True))
    valid_until = consent.valid_until if consent else None
    granted = bool(consent and consent.granted and (not valid_until or valid_until > utcnow()))
    mode = policy.mode if policy else "per_window"
    people = select(Subject.id).where(or_(
        Subject.id == subject,
        (Subject.merged_into == subject) & ~select(User.id).where(User.subject_id == Subject.id).exists(),
    ))
    accounts = select(ActorAccount).where(
        ActorAccount.subject_id.in_(people), ActorAccount.revoked_at.is_(None),
        ActorAccount.proof.in_(("proven", "admin")),
    ).order_by(ActorAccount.id)
    bindings = {f"{a.connector_instance}:private:{a.external_account_id}": a for a in await db.scalars(
        (accounts.with_for_update() if lock else accounts).execution_options(populate_existing=True)
    )}
    endpoints = {}
    windows = select(Window).join(Subject, Subject.id == Window.subject_id).where(
        Window.subject_id == subject, Subject.merged_into.is_(None), Window.visibility == "subject_private",
        Window.recovery_owner_subject_id.is_(None), Window.archived.is_(False),
    ).order_by(Window.id)
    if actor:
        windows = windows.where(Window.actor_id == actor)
    rows = await db.scalars(
        (windows.with_for_update(of=Window) if lock else windows).execution_options(populate_existing=True)
    )
    for w in rows:
        login = None
        if w.channel != "web":
            login = bindings.get(w.connector_window_ref or "")
            if not login or not w.trusted_instance_key:
                continue
            route = login.private_route
            if w.channel == "onebot" and route and (
                route.get("subject") != subject or route.get("instance") != w.origin_instance_id
                or route.get("receiver") != w.platform_account_ref
            ):
                continue
        endpoints[w.id] = _proof(w, login, policy, consent)
    active = granted and mode == "continuous"
    adopted: dict[str, dict[str, str]] = {}
    if ledger.revision and active:
        from ling.infra.memory_privacy import active_reviews

        query_reviews = active_reviews(subject).where(ArchiveReview.target_window.in_(endpoints.keys()))
        for review in await db.scalars(query_reviews.execution_options(populate_existing=True)):
            dest = endpoints.get(review.target_window or "")
            if dest and review.target_stamp == digest(dest.proof):
                adopted.setdefault(dest.id, {})[review.batch] = review.id
    return Scope(ledger, endpoints, active, valid_until, mode, granted, adopted)


async def limits(db: AsyncSession, subject: str, window_id: str) -> Bounds | None:
    scope = await load_scope(db, subject)
    if not scope:
        return None
    if target := scope.endpoints.get(window_id):
        return scope.bounds(target)
    # Unverified endpoints cannot borrow material, even through a stale window id.
    return Bounds(window_id, "", "", None, False, {}, frozenset(), frozenset(), frozenset())
