"""Describe only the current owner's account paths. Read operations never open a conversation."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from sqlalchemy import any_, func, select

from ling.api.deps import DbSession
from ling.api.errors import not_found
from ling.api.guards import OwnerAuth
from ling.capabilities.channels import connector_for_instance
from ling.domains.identity import qq_claim
from ling.domains.identity.service import IdentityService
from ling.domains.private_continuity import digest
from ling.infra.models import (
    ActorAccount,
    ConnectorInstance,
    MemoryGist,
    MemoryGistBatch,
    MemoryRow,
    PrivateContinuity,
    QQAccountClaim,
    Window,
    utcnow,
)
from ling.kernel.qq_verification import receiver_for

router = APIRouter()


def binding_revision(subject: str, account: ActorAccount) -> str:
    """Allow revoking this binding without depending on a successful archive inventory."""
    return "binding-" + digest(
        subject, account.id, account.subject_id, account.connector_instance, account.external_account_id,
        account.proof, account.private_route, account.revoked_at, account.updated_at,
    )


@router.get("/private-identity")
async def current_identity(
    request: Request, response: Response, auth: OwnerAuth, session: DbSession,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    actor = request.app.state.settings.actor_id
    user = auth.user
    records = await IdentityService(session).list_accounts(user.subject_id)
    instances = {item.instance_id: item for item in await session.scalars(select(ConnectorInstance).where(
        ConnectorInstance.scope == "onebot", ConnectorInstance.deleted_at.is_(None),
    ))}
    pending = {r.instance_id: r for r in await session.scalars(select(QQAccountClaim).where(
        QQAccountClaim.user_id == user.id, QQAccountClaim.subject_id == user.subject_id,
        QQAccountClaim.status.in_(("waiting", "received")), QQAccountClaim.expires_at > utcnow(),
        QQAccountClaim.actor_id == actor,
    ).order_by(QQAccountClaim.created_at))}
    windows = {(ref, inst, bot): wid for ref, inst, bot, wid in await session.execute(select(
        Window.connector_window_ref, Window.origin_instance_id, Window.platform_account_ref, Window.id,
    ).where(
        Window.actor_id == actor, Window.subject_id == user.subject_id, Window.visibility == "subject_private",
        Window.channel == "onebot", Window.origin_status == "known", Window.archived.is_(False),
    ))}
    endpoints = []
    for key in sorted({"default", *instances}):
        connector = connector_for_instance(request.app, "onebot", key)
        route = receiver_for(request.app, connector, key)
        instance = instances.get(key)
        if not route or (instance and not instance.enabled):
            continue
        active = pending.get(key)
        endpoints.append({
            "id": key, "name": instance.display_name if instance else "默认接入",
            "receiver": route.account, "namespace": route.namespace,
            "pending": qq_claim.view(active) if active and route.matches(active) else None,
        })
    namespaces = {ep["namespace"] for ep in endpoints}
    known = {ref for ref, _, _ in windows}
    imported = set(await session.scalars(select(MemoryRow.source_account).where(
        MemoryRow.subject_id == user.subject_id, MemoryRow.visibility == "subject_private",
        MemoryRow.import_batch.is_not(None), MemoryRow.import_key.is_not(None),
    ).distinct()))
    accounts = []
    for row in records:
        proof = row.private_route or {}
        account = row.external_account_id
        if not account.isascii() or not account.isdecimal():
            continue
        path = proof.get("instance"), proof.get("receiver")
        ref = f"{row.connector_instance}:private:{account}"
        archive = f"{row.connector_instance}:{account}" in imported
        if not archive and not path[0] and row.connector_instance not in namespaces and ref not in known:
            continue
        accounts.append({
            "id": row.id, "account": account, "namespace": row.connector_instance,
            "instance": path[0], "receiver": path[1], "proof": row.proof,
            "binding_revision": binding_revision(user.subject_id, row),
            "revoked": row.revoked_at is not None, "window": windows.get((ref, *path)), "archive": archive,
        })
    return {"subject": user.display_name, "subject_id": user.subject_id, "endpoints": endpoints, "accounts": accounts}


@router.get("/private-identity/{account_id}/impact")
async def impact(account_id: str, auth: OwnerAuth, response: Response, session: DbSession) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return await removal_impact(session, auth.user.subject_id, account_id)


async def removal_impact(session: DbSession, subject: str, account_id: str) -> dict:
    account = next((a for a in await IdentityService(session).list_accounts(subject) if a.id == account_id), None)
    if not account:
        raise not_found("未找到此绑定")
    match = (
        MemoryRow.subject_id == subject,
        MemoryRow.source_account == f"{account.connector_instance}:{account.external_account_id}",
        MemoryRow.import_key.is_not(None), MemoryRow.archived_at.is_(None), MemoryRow.retracted.is_(False),
    )
    groups, personal, facts = (await session.execute(select(
        func.count().filter(MemoryRow.visibility == "group_scope"),
        func.count().filter(MemoryRow.visibility == "subject_private"),
        func.count().filter(MemoryRow.visibility == "subject_private", MemoryRow.kind == "assertion"),
    ).where(*match))).one()
    batch = MemoryGistBatch
    segments = await session.scalar(select(func.count()).select_from(MemoryGist).join(
        batch, batch.id == MemoryGist.batch_id,
    ).where(
        batch.subject_id == subject, batch.basis["replaced_by"].astext.is_(None),
        select(MemoryRow.id).where(*match, MemoryRow.id == any_(batch.import_ids)).correlate(batch).exists(),
    ))
    ledger = await session.get(PrivateContinuity, subject)
    impacted = await session.scalars(select(Window.id).where(
        Window.subject_id == subject, Window.visibility == "subject_private",
        Window.connector_window_ref == f"{account.connector_instance}:private:{account.external_account_id}",
    ))
    windows = set(impacted)
    links = sum(
        1 for edge in ledger.choices.values() if edge["enabled"] and {edge["target"], edge["source"]} & windows
    ) if ledger else 0
    result = {"personal": personal, "groups": groups, "statements": facts, "segments": segments,
              "windows": len(windows), "directions": links}
    return {**result, "revision": digest(
        binding_revision(subject, account), sorted(windows), ledger.revision if ledger else None, result,
    )}
