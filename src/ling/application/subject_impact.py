"""Read-only impact of a person merge or split, checked again under the same locks as the write."""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.identity.service import IdentityService
from ling.domains.memory.service import account_memory_filter
from ling.infra.models import ActorAccount, MemoryRow, PrivateContinuity, Subject, User, Window


async def impact(
    session: AsyncSession, source_id: str, target_id: str | None = None, *, lock: bool = False,
) -> dict:
    """A missing destination denotes a split from the current direct parent."""
    split = target_id is None
    if split:
        target_id = await session.scalar(select(Subject.merged_into).where(Subject.id == source_id))
    if not target_id or target_id == source_id:
        raise ValueError("合并关系已变化，请刷新联系人")
    tree = select(Subject.id).where(Subject.id == source_id).cte(recursive=True)
    tree = tree.union(select(Subject.id).where(Subject.merged_into == tree.c.id))
    people = select(Subject).where(
        Subject.id.in_(select(tree.c.id)) | (Subject.id == target_id),
    ).order_by(Subject.id).execution_options(populate_existing=True)
    if lock:
        people = people.with_for_update()
    rows = {item.id: item for item in await session.scalars(people)}
    source, target = rows.get(source_id), rows.get(target_id)
    if not source or not target or not split and target.merged_into:
        raise ValueError("联系人或保留的一方已变化，请重新选择")
    if source.merged_into != (target_id if split else None):
        raise ValueError("此人的归属已变化，请重新选择")
    if not split and await IdentityService(session).canonical_subject(target_id) == source_id:
        raise ValueError("两条记录已属于同一个人")
    affected = set(rows) - {target_id}
    bindings = select(ActorAccount).where(ActorAccount.subject_id.in_(rows.keys())).order_by(
        ActorAccount.id,
    ).execution_options(populate_existing=True)
    accounts = list(await session.scalars(bindings.with_for_update() if lock else bindings))
    direct = [item for item in accounts if item.subject_id == source_id]
    live = [item for item in accounts if item.subject_id in affected and not item.revoked_at]
    revoked = [item for item in direct if split and not item.revoked_at
               and (item.private_route or {}).get("subject") == target_id]
    refs = {f"{a.connector_instance}:private:{a.external_account_id}" for a in live}
    windows = set(await session.scalars(select(Window.id).where(
        Window.subject_id.in_(rows.keys()), Window.visibility == "subject_private",
        Window.connector_window_ref.in_(refs),
    ))) if refs else set()
    ledgers = list(await session.scalars(select(PrivateContinuity).where(
        PrivateContinuity.subject_id.in_(rows.keys()),
    ).order_by(PrivateContinuity.subject_id)))
    links = sum(
        1 for ledger in ledgers for edge in (ledger.choices or {}).values()
        if edge.get("enabled") and {edge.get("target"), edge.get("source")} & windows
    )
    restore_count = 0
    if split:
        plan = await IdentityService(session).split_sources(target_id, direct)
        if plan.source_accounts or plan.claimed:
            restore_count = await session.scalar(select(func.count()).select_from(MemoryRow).where(
                account_memory_filter(source_id, list(plan.source_accounts), plan.previous, plan.claimed),
            )) or 0
    logins = sorted(set(await session.scalars(select(User.subject_id).where(User.subject_id.in_(rows.keys())))))
    def account_versions(person: str) -> list[list]:
        return [
            [a.id, a.proof, a.revoked_at is not None] for a in accounts if a.subject_id == person
        ]

    result = {
        "source_accounts": account_versions(source_id), "target_accounts": account_versions(target_id),
        "action": "split" if split else "merge", "source_id": source_id, "target_id": target_id,
        "source_name": source.display_name, "target_name": target.display_name,
        "people": len(affected), "accounts": len(live),
        "pending": sum(a.proof not in IdentityService.PROVEN_LEVELS for a in live),
        "windows": len(windows), "directions": links, "logins": len(logins),
        "revoked_paths": len(revoked), "restored_memories": int(restore_count),
    }
    facts = [
        result, logins, sorted(windows),
        [(r.id, r.merged_into, r.display_name, r.updated_at) for r in rows.values()],
        [(a.id, a.subject_id, a.connector_instance, a.external_account_id, a.proof,
          a.revoked_at, a.private_route, a.updated_at) for a in accounts],
        [(p.subject_id, p.revision) for p in ledgers],
    ]
    revision = hashlib.sha256(json.dumps(facts, default=str, sort_keys=True).encode()).hexdigest()
    return {**result, "revision": revision}
