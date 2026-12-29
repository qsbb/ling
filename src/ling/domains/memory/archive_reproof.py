"""Re-attest a closed list of imports. Never move the original or grant live access."""

from __future__ import annotations

import hmac
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.errors import LingError, not_found
from ling.contracts.v1 import ErrorCode
from ling.domains.memory import archive_gists as archive
from ling.domains.memory.archive_formats import LM_SOURCE
from ling.domains.memory.astrbot_import import SOURCE, TOKEN_TTL
from ling.domains.private_continuity import Scope, digest, load_scope
from ling.infra.gist_privacy import eligible_import
from ling.infra.memory_privacy import active_reviews, has_open_purge, reviewed_fingerprint
from ling.infra.models import (
    ActorAccount,
    ArchiveReview,
    ArchiveReviewItem,
    MemoryGist,
    MemoryGistBatch,
    MemoryGistDecision,
    MemoryImportForgetMarker,
    MemoryRow,
    QQAccountClaim,
    Subject,
    User,
    utcnow,
)
from ling.infra.security import new_id
from ling.ports.config import MemoryPolicy


def changed() -> LingError:
    return LingError(ErrorCode.conflict, "原件、本人证明或接续范围已变动，请重新核对这批档案", status_code=409)


@dataclass(frozen=True)
class Access:
    user: str
    subject: str
    actor: str
    source: ActorAccount
    proofs: dict[str, tuple[ActorAccount, QQAccountClaim]]
    scope: Scope | None
    policy: MemoryPolicy

    @property
    def account(self) -> str:
        return f"{self.source.connector_instance}:{self.source.external_account_id}"

    def sources(self):
        m = MemoryRow
        meta = m.import_source
        now = utcnow()
        tag = f"{self.source.id}@{int(self.source.updated_at.timestamp()) * 1000000 + self.source.updated_at.microsecond}"
        return (
            m.source_account == self.account, m.import_batch.is_not(None),
            m.import_proof.is_not(None), m.import_proof != tag,
            meta["owner_qq"].as_string() == self.source.external_account_id,
            meta["source"].as_string().in_((SOURCE, LM_SOURCE)),
            meta["platform"].as_string().in_(("qq", "onebot", "aiocqhttp")),
            meta["target_actor"].as_string() == self.actor,
            meta["target_persona"].as_string().is_not(None),
            meta["bot_qq"].as_string().op("~")("^[1-9][0-9]{0,31}$"),
            m.created_at > now - timedelta(days=self.policy.max_retention_days),
            eligible_import(now, subject=self.subject, assertions=True),
            m.archive_reason.is_distinct_from("source_restricted"),
            ~select(MemoryImportForgetMarker.source_key).where(
                MemoryImportForgetMarker.source_key == m.import_key,
            ).correlate(m).exists(),
        )


async def access(
    db: AsyncSession, *, user: str, subject: str, actor: str, account: str,
    policy: MemoryPolicy, lock: bool = False,
) -> Access:
    owner = await db.get(Subject, subject, with_for_update=lock, populate_existing=True)
    if not owner or owner.merged_into or await has_open_purge(db, subject_id=subject):
        raise changed()
    scope = await load_scope(db, subject, actor=actor, lock=lock)
    accounts = select(ActorAccount).join(Subject, ActorAccount.subject_id == Subject.id).where(or_(
        Subject.id == subject, (Subject.merged_into == subject) & ~select(User.id).where(
            User.subject_id == Subject.id,
        ).correlate(Subject).exists(),
    )).order_by(ActorAccount.id)
    if lock:
        accounts = accounts.with_for_update(of=ActorAccount)
    owned = {a.id: a for a in await db.scalars(accounts.execution_options(populate_existing=True))}
    old = owned.get(account)
    if old is None or not old.external_account_id.isascii() or not old.external_account_id.isdecimal():
        raise not_found("未找到原接入证明")
    proofs = {}
    for claim in await db.scalars(select(QQAccountClaim).where(
        QQAccountClaim.user_id == user, QQAccountClaim.subject_id == subject, QQAccountClaim.actor_id == actor,
        QQAccountClaim.account == old.external_account_id, QQAccountClaim.status == "confirmed",
        QQAccountClaim.ended_at.is_(None),
    ).order_by(QQAccountClaim.confirmed_at, QQAccountClaim.id).execution_options(populate_existing=True)):
        binding = owned.get(claim.account_id or "")
        if (binding and binding.external_account_id == claim.account and binding.connector_instance == claim.namespace
                and not binding.revoked_at and binding.proof in {"admin", "proven"} and binding.private_route == {
                    "instance": claim.instance_id, "receiver": claim.receiver, "subject": subject,
                }):
            proofs[binding.id] = binding, claim
    return Access(user, subject, actor, old, proofs, scope, policy)


async def overview(db: AsyncSession, a: Access) -> dict:
    m = MemoryRow
    meta = m.import_source
    cohorts = await db.execute(select(
        m.import_batch, meta["target_persona"].as_string().label("persona"),
        meta["bot_qq"].as_string().label("exporter"), func.count(),
        func.count().filter(m.kind == "assertion"), func.min(m.created_at), func.max(m.created_at),
    ).where(*a.sources()).group_by(m.import_batch, "persona", "exporter").order_by(m.import_batch))
    scope = a.scope
    effective = {r.id for r in await db.scalars(active_reviews(a.subject))}
    reviews = await db.scalars(select(ArchiveReview).where(
        ArchiveReview.source_id == a.source.id, ArchiveReview.user_id == a.user,
        ArchiveReview.subject_id == a.subject, ArchiveReview.actor_id == a.actor, ArchiveReview.ended_at.is_(None),
    ))
    return {
        "account": a.source.external_account_id,
        "batches": [{"id": key, "exporter": exporter, "persona": persona, "originals": n, "statements": s,
                     "first_at": start, "last_at": end} for key, persona, exporter, n, s, start, end in cohorts],
        "proofs": [{"id": binding.id, "receiver": claim.receiver, "instance": claim.instance_id}
                   for binding, claim in a.proofs.values()],
        "targets": [{**dest.summary(), "persona": dest.window.persona_id}
                    for dest in scope.endpoints.values()] if scope and scope.active else [],
        "reviews": [{**r.result, "valid": r.id in effective,
                     "sharing": bool(scope and r.id == scope.reviews.get(r.target_window or "", {}).get(r.batch))}
                    for r in reviews],
    }


def _only_evidence(event: MemoryGist, row: MemoryRow) -> bool:
    data = event.evidence or {}
    groups = data.get("gist") or []
    if (not groups or any(part != [row.id] for part in groups)
            or any(src != row.id for field in ("title", "detail") for src in data.get(field, []))
            or data.get("events")):
        return False
    span = data.get("span")
    return span is None or (
        isinstance(span, list) and len(span) == 2 and all(isinstance(i, int) for i in span)
        and 0 <= span[0] < span[1] <= len(row.text)
    )


@dataclass
class Projection:
    original: MemoryRow
    prior: MemoryGistBatch | None
    events: list[MemoryGist]


async def _projections(
    db: AsyncSession, a: Access, rows: list[MemoryRow], lock: bool,
) -> tuple[list[Projection], int, int, str]:
    episodes = {m.id: m for m in rows if m.kind == "episode"}
    if not episodes:
        return [], 0, 0, ""
    batch = MemoryGistBatch
    event = MemoryGist
    decisions = await db.scalars(select(MemoryGistDecision).where(
        MemoryGistDecision.subject_id == a.subject, MemoryGistDecision.sources.overlap(list(episodes)),
        MemoryGistDecision.action != "ungroup",
    ))
    blocked = {mid for decision in decisions for mid in decision.sources}
    versions = select(batch).where(
        batch.subject_id == a.subject, batch.kind == "archive", batch.import_ids.overlap(list(episodes)),
        batch.basis["replaced_by"].astext.is_(None),
    ).order_by(batch.id)
    previous: dict[str, list[MemoryGistBatch]] = defaultdict(list)
    ids = []
    for item in await db.scalars(versions.with_for_update() if lock else versions):
        ids.append(item.id)
        for mid in item.import_ids:
            previous[mid].append(item)
    segments: dict[str, list[MemoryGist]] = defaultdict(list)
    events = select(event).where(event.batch_id.in_(ids)).order_by(event.id)
    for e in await db.scalars(events.with_for_update() if lock else events):
        segments[e.batch_id].append(e)
    ready = []
    pending = protected = 0
    for mid, row in episodes.items():
        parents = previous.get(mid, [])
        if mid in blocked or len(parents) > 1:
            protected += 1
        elif not parents:
            if len(row.text) <= archive.MAX_SUMMARY and a.policy.can_consolidate:
                ready.append(Projection(row, None, []))
            else:
                pending += 1
        else:
            parent = parents[0]
            parts = segments[parent.id]
            if (parent.import_ids != [mid] or parent.message_ids
                    or parent.actor_id != a.actor or parent.persona_id != (row.import_source or {}).get("target_persona")
                    or parent.visibility != "subject_private" or parent.fingerprints.get(mid) != archive.source_revision(row)
                    or parent.valid_until <= utcnow() or any(not _only_evidence(e, row) for e in parts)):
                protected += 1
            elif not parent.sealed or parent.version != parent.processed or not parts or not a.policy.can_consolidate:
                pending += 1
            else:
                ready.append(Projection(row, parent, parts))
    stamp = digest(
        [(p.original.id, p.prior.id if p.prior else None, p.prior.version if p.prior else None,
          [(e.id, e.updated_at, e.edited, e.muted, e.evidence) for e in p.events]) for p in ready],
        sorted(blocked), pending, protected,
    )
    return ready, pending, protected, stamp


async def _rebuild(
    db: AsyncSession, review: ArchiveReview, a: Access, dest: archive.Destination,
    plans: list[Projection], access_revision: int,
) -> None:
    added = []
    for plan in plans:
        batch = archive._batch(plan.original, dest, access_revision, a.policy)
        batch.basis = {**(batch.basis or {}), "archive_reproof": review.id}
        if plan.prior is not None:
            batch.valid_until = min(batch.valid_until, plan.prior.valid_until)
            batch.basis.update({"rebuilt_from": plan.prior.id})
            # Retain the previous version for audit and any later forget action.
            plan.prior.basis = {**(plan.prior.basis or {}), "replaced_by": batch.id}
            for e in plan.events:
                added.append(MemoryGist(
                    id=new_id("gist"), batch_id=batch.id, title=e.title, gist=e.gist, detail=e.detail,
                    edited=e.edited, muted=e.muted, mentioned_at=e.mentioned_at, cues=e.cues, evidence=e.evidence,
                ))
        else:
            added.append(archive._event(plan.original, batch))
        db.add(batch)
    await db.flush()
    db.add_all(added)


async def review(
    db: AsyncSession, a: Access, *, batch: str, proof: str, target: str | None, secret: bytes,
    preview: str | None = None,
) -> dict:
    from ling.domains.memory.recall import platform_proof

    save = preview is not None
    existing = await db.scalar(select(ArchiveReview).where(
        ArchiveReview.subject_id == a.subject, ArchiveReview.batch == batch, ArchiveReview.ended_at.is_(None),
    ).execution_options(populate_existing=True))
    request = digest(a.user, a.actor, a.source.id, batch, proof, target, preview)
    if save and existing and existing.request == request:
        if not await db.scalar(active_reviews(a.subject).where(ArchiveReview.id == existing.id)):
            raise changed()
        return existing.result
    if proof not in a.proofs or not a.scope:
        raise changed()
    binding, claim = a.proofs[proof]
    stmt = select(MemoryRow, reviewed_fingerprint()).where(
        MemoryRow.import_batch == batch, *a.sources(),
    ).order_by(MemoryRow.id).execution_options(populate_existing=True)
    records = list(await db.execute(stmt.with_for_update() if save else stmt))
    if not records:
        raise changed()
    rows = [row for row, _ in records]
    sources = {((row.import_source or {}).get("target_persona"), (row.import_source or {}).get("bot_qq"))
               for row in rows}
    if len(sources) != 1:
        raise changed()
    persona, exporter = sources.pop()
    ledger = a.scope.ledger
    dest, stamp, revision = None, None, 0
    plans: list[Projection] = []
    missing = protected = 0
    segments = ""
    if target:
        endpoint = a.scope.endpoints.get(target)
        if not a.scope.active or not endpoint or endpoint.window.persona_id != persona:
            raise changed()
        route = await platform_proof(db, endpoint.window, a.subject)
        if route is None:
            raise changed()
        dest = archive.Destination(endpoint.window, route)
        stamp = digest(endpoint.proof)
        revision = endpoint.proof["policy"]
        plans, missing, protected, segments = await _projections(db, a, rows, save)

    result = {
        "batch": batch, "proof": proof, "receiver": claim.receiver, "exporter": exporter, "target": target,
        "originals": len(rows), "statements": sum(r.kind == "assertion" for r in rows),
        "segments": sum(max(len(p.events), 1) for p in plans),
        "pending": missing, "protected": protected,
    }
    now = utcnow()
    issued = preview.partition(".")[0] if preview is not None else str(int(now.timestamp()))
    if (not issued.isascii() or not issued.isdigit() or
            not 0 <= now.timestamp() - int(issued) < TOKEN_TTL.total_seconds()):
        raise changed()
    seed = digest(
        "ling:archive-review:v1", issued, a.user, a.subject, a.actor, persona, a.source.id, a.source.subject_id,
        a.source.updated_at, binding.id, binding.updated_at, claim.id, existing.id if existing else None,
        ledger.revision, stamp, a.scope.valid_until, dest.stamp if dest else None,
        a.policy, result, [(m.id, fp) for m, fp in records], segments,
    )
    ticket = issued + "." + hmac.digest(secret, seed.encode(), "sha256").hex()
    if preview is None:
        return {**result, "preview": ticket}
    if not preview.isascii() or not hmac.compare_digest(preview, ticket):
        raise changed()
    if existing:
        existing.ended_at = now
        await db.flush()
    review_id = new_id("rev")
    receipt = {**result, "id": review_id}
    approval = ArchiveReview(
        id=review_id, batch=batch, user_id=a.user, subject_id=a.subject, actor_id=a.actor,
        persona_id=persona, owner=claim.account, source_id=a.source.id, source_holder=a.source.subject_id,
        source_account=a.account, claim_id=claim.id, proof_id=proof, proof_version=binding.updated_at,
        target_window=target, target_stamp=stamp, request=request, result=receipt,
    )
    db.add(approval)
    ledger.revision += 1
    await db.flush()
    db.add_all(ArchiveReviewItem(review_id=approval.id, memory_id=m.id, fingerprint=fp) for m, fp in records)
    if dest:
        await _rebuild(db, approval, a, dest, plans, revision)
    await db.flush()
    return receipt


async def withdraw(db: AsyncSession, *, user: str, subject: str, actor: str, account: str, review_id: str) -> None:
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    row = await db.scalar(select(ArchiveReview).where(
        ArchiveReview.subject_id == subject, ArchiveReview.user_id == user, ArchiveReview.id == review_id,
        ArchiveReview.actor_id == actor, ArchiveReview.source_id == account,
    ).with_for_update().execution_options(populate_existing=True))
    if not row:
        raise not_found("这份复核记录不存在")
    if not row.ended_at:
        row.ended_at = utcnow()
        scope = await load_scope(db, subject, lock=True)
        if scope:
            scope.ledger.revision += 1
        await db.flush()
