"""Intersect a restored snapshot with later restrictions. Never carry a new grant into the backup."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.restore_privacy import RestoredGroup, RouteRestrictions
from ling.infra.group_identity import routes
from ling.infra.group_routing import assignment
from ling.infra.models import (
    ActorAccount,
    ArchiveReview,
    ConsentRule,
    GroupArrival,
    GroupIdentity,
    GroupSource,
    IdempotencyKey,
    Message,
    PrivateContinuity,
    QQAccountClaim,
    SessionPolicyRow,
    utcnow,
)
from ling.infra.security import new_id
from ling.kernel.group_forget import erase, scope_for


async def _restrict_private(db: AsyncSession, state: RouteRestrictions) -> None:
    now = utcnow()
    for row in await db.scalars(select(ActorAccount).where(ActorAccount.revoked_at.is_(None))):
        if row.id in state.revoked or (
            row.private_route and row.proof in ("admin", "proven")
            and state.accounts.get(row.id) != (row.subject_id, row.updated_at)
        ):
            row.revoked_at = now
    for claim in await db.scalars(select(QQAccountClaim).where(QQAccountClaim.ended_at.is_(None))):
        if claim.status in ("waiting", "received"):
            claim.status, claim.digest, claim.ended_at = "cancelled", None, now
        elif claim.status == "confirmed" and claim.id not in state.claims:
            claim.ended_at = now
    for review in await db.scalars(select(ArchiveReview).where(ArchiveReview.ended_at.is_(None))):
        if review.id not in state.reviews:
            review.ended_at = now
    for rule in await db.scalars(select(ConsentRule).where(
        ConsentRule.scope == "memory.cross_device", ConsentRule.granted.is_(True),
    )):
        if state.grants.get(rule.id) != (rule.subject_id, rule.revision, rule.valid_until):
            rule.granted = False
            rule.revision += 1
    # A mode changed while the snapshot was offline invalidates the old stamps.
    # Restore the more restrictive mode, never a newer, broader setting.
    rank = {"sealed": 0, "per_window": 1, "continuous": 2}
    policies = {item.subject_id: item for item in await db.scalars(select(SessionPolicyRow))}
    for subject in policies.keys() | state.modes.keys():
        mode, version = state.modes.get(subject, ("per_window", 0))
        if mode not in rank:
            raise ValueError("unknown_restored_session_policy")
        policy = policies.get(subject)
        if policy is None:
            if mode == "sealed":
                db.add(SessionPolicyRow(subject_id=subject, mode=mode, revision=version))
        elif (mode, version) != (policy.mode, policy.revision) and (
            rank[mode] < rank[policy.mode] or version > policy.revision
        ):
            policy.mode = min(mode, policy.mode, key=rank.__getitem__)
            policy.revision = max(version, policy.revision + 1)
    for ledger in await db.scalars(select(PrivateContinuity)):
        latest = state.edges.get(ledger.subject_id)
        directions = latest.directions if latest else {}
        choices = dict(ledger.choices)
        # A new denial must also shadow any implicit all-to-all legacy edge.
        for key in choices.keys() | directions.keys():
            existing = choices.get(key)
            if existing is not None and (not existing["enabled"] or
                                         (existing.get("request") and directions.get(key) == existing["request"])):
                continue
            choices[key] = {"enabled": False, "request": ""}
        if not latest and ledger.original:
            ledger.original = {}
            ledger.revision += 1
        if choices != ledger.choices:
            ledger.choices = choices
            ledger.revision = max(ledger.revision + 1, latest.revision if latest else 0)
    await db.flush()


async def _restrict_group(db: AsyncSession, group: GroupIdentity, restriction: RestoredGroup) -> None:
    if (group.actor_id, group.namespace, group.external_id) != (
        restriction.actor, restriction.namespace, restriction.external_id,
    ):
        raise ValueError("restored_group_identity_mismatch")
    for owner, cutoff in restriction.forgotten.items():
        existing = (group.settings or {}).get("forgotten", {}).get(owner, {})
        if existing.get("generation", 0) >= cutoff.generation:
            continue
        entries = await routes(db, group.id, visible_to=owner, history=True)
        active = [entry for entry in entries if entry.source.id in cutoff.sections]
        if any(cutoff.sections[r.source.id] != r.window.id or r.source.excluded for r in active):
            raise ValueError("restored_group_forget_interval_mismatch")
        # New sources not yet present in the snapshot have nothing to erase.
        # An older partition of the same window needs an explicit reconciliation.
        restored = {entry.window.id for entry in entries}
        covered = {entry.source.id for entry in active}
        if any(key not in covered and wid in restored for key, wid in cutoff.sections.items()):
            raise ValueError("restored_group_forget_interval_mismatch")
        scope = scope_for(active, owner)
        await erase(db, group, scope, at=cutoff.before, restored_generation=cutoff.generation)
        await db.flush()
    # Never reactivate an old responsible account after a cutover. A changed
    # interval stays separate until the operator can inspect the original.
    settings = group.settings or {}
    held = set(settings.get("held_instances", ()))
    request = settings.get("handover", {}).get("request")
    paused = group.paused or restriction.paused or (
        restriction.primary != group.primary_window or request != restriction.request
    )
    changed = False
    for source in await db.scalars(select(GroupSource).where(
        GroupSource.group_id == group.id, GroupSource.excluded.is_(False),
    )):
        if source.id not in restriction.included:
            source.excluded = changed = True
    if changed or paused != group.paused or not restriction.held.issubset(held):
        group.paused = paused
        group.settings = {**settings, "held_instances": sorted(held | restriction.held)}
        group.revision += 1
        await db.flush()
        await assignment(db, group, await routes(db, group.id), change=True)


async def _withdraw(db: AsyncSession, state: RouteRestrictions) -> None:
    keys = list(state.withdrawals)
    for start in range(0, len(keys), 1000):
        ids = keys[start:start + 1000]
        for msg in await db.scalars(select(Message).where(Message.id.in_(ids))):
            window, retracted, recalled = state.withdrawals[msg.id]
            if msg.window_id != window or (not retracted and not recalled):
                raise ValueError("restored_message_identity_mismatch")
            msg.recalled_at = msg.recalled_at or recalled
            msg.retracted_at = msg.retracted_at or retracted
        for arrival in await db.scalars(select(GroupArrival).where(GroupArrival.message_id.in_(ids))):
            if arrival.message_id:
                _, retracted, recalled = state.withdrawals[arrival.message_id]
                arrival.recalled_at = arrival.recalled_at or retracted or recalled
    if state.withdrawn_events:
        keys_to_mark = []
        for scope, key in state.withdrawn_events:
            if not scope.startswith("connector:onebot:") or not scope.endswith(":recall"):
                raise ValueError("unexpected_recall_scope")
            keys_to_mark.append({"scope": scope, "key": key, "id": new_id("idem")})
        await db.execute(insert(IdempotencyKey).on_conflict_do_nothing(), keys_to_mark)


async def restore_routes(db: AsyncSession, state: RouteRestrictions) -> None:
    await _restrict_private(db, state)
    await _withdraw(db, state)
    groups = {row.id: row for row in await db.scalars(select(GroupIdentity))}
    for gid, latest in state.groups.items():
        row = groups.get(gid)
        if row is None:
            if not latest.forgotten:
                continue
            row = GroupIdentity(id=gid, actor_id=latest.actor, namespace=latest.namespace,
                                external_id=latest.external_id)
            db.add(row)
            await db.flush()
        await _restrict_group(db, row, latest)
    for gid in groups.keys() - state.groups.keys():
        if not groups[gid].ended_at:
            raise ValueError("restored_group_missing_from_current_database")
    await db.flush()
