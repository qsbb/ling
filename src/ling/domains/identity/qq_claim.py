"""Bind one native private sender after both the event and the web login have been checked."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.errors import LingError, not_found
from ling.contracts.v1 import ErrorCode
from ling.domains.identity.service import IdentityService, UserView, lock_account
from ling.infra.models import (
    ActorAccount,
    ConnectorConfigHead,
    ConnectorInstance,
    ConsentRule,
    QQAccountClaim,
    Subject,
    User,
    Window,
    utcnow,
)
from ling.infra.platform_messages import has_recall_marker, recall_keys
from ling.infra.platform_window import contact_window_identity
from ling.infra.security import hash_token, new_id

# Same review period as a private import confirmation. Never persist the instruction itself.
CLAIM_TTL = timedelta(minutes=15)
PREFIX = "Ling验证-"
COMMAND = re.compile(r"Ling验证-[A-Za-z0-9_-]{24}")


@dataclass(frozen=True)
class Receiver:
    actor: str
    instance: str
    namespace: str
    account: str
    generation: int

    def matches(self, row: QQAccountClaim) -> bool:
        return self == Receiver(row.actor_id, row.instance_id, row.namespace, row.receiver, row.generation)


def conflict(message: str = "接入或账号归属发生变化，请重新验证") -> LingError:
    return LingError(ErrorCode.conflict, message, status_code=409)


async def current(db: AsyncSession, receiver: Receiver, *, lock: bool = False) -> bool:
    key = ("onebot", receiver.instance)
    instance = await db.get(ConnectorInstance, key, with_for_update=lock, populate_existing=True)
    if instance is None and receiver.instance != "default":
        return False
    if instance and (instance.deleted_at or not instance.enabled):
        return False
    head = await db.get(ConnectorConfigHead, key, with_for_update=lock, populate_existing=True)
    return head is None or head.generation == receiver.generation


def status(row: QQAccountClaim) -> str:
    if row.status in {"waiting", "received"} and row.expires_at <= utcnow():
        return "expired"
    return row.status


def view(row: QQAccountClaim) -> dict:
    return {
        "id": row.id, "subject_id": row.subject_id, "instance_id": row.instance_id,
        "account": row.account, "receiver": row.receiver, "expires_at": row.expires_at,
        "status": status(row), "account_id": row.account_id, "existing": bool(row.candidate_id),
    }


async def _candidate(db: AsyncSession, namespace: str, account: str, *, lock: bool) -> ActorAccount | None:
    query = select(ActorAccount).where(
        ActorAccount.connector_instance == namespace, ActorAccount.external_account_id == account,
    ).execution_options(populate_existing=True)
    return await db.scalar(query.with_for_update() if lock else query)


async def _check_holder(
    db: AsyncSession, candidate: ActorAccount, subject: str, receiver: Receiver,
) -> Subject | None:
    """Only an unambiguous channel alias may be acquired. Never take another login."""
    if candidate.subject_id == subject:
        return None
    holder = await db.get(Subject, candidate.subject_id, populate_existing=True)
    if (
        not holder or holder.merged_into not in {None, subject}
        or await db.scalar(select(User.id).where(User.subject_id == holder.id).limit(1))
        or (candidate.proof != "pending" and not (
            (holder.merged_into == subject or candidate.revoked_at)
            and (candidate.private_route or {}).get("subject") == subject
        ))
    ):
        raise conflict("此账号已有其他归属，请先在人物名册核对")
    # 只有同一发信人、接收机器人和实例的普通私聊不构成归属冲突。
    # 验证后使用独立的本人窗口，之前的对话不转移、不重放。
    reference = f"{receiver.namespace}:private:{candidate.external_account_id}"
    contact_id = contact_window_identity(
        receiver.actor, "onebot", reference, receiver.account, receiver.instance, holder.id,
    )
    if (
        await db.scalar(select(Subject.id).where(Subject.merged_into == holder.id).limit(1))
        or await db.scalar(select(ActorAccount.id).where(
            ActorAccount.subject_id == holder.id, ActorAccount.id != candidate.id,
        ).limit(1))
        or await db.scalar(select(Window.id).where(
            Window.subject_id == holder.id, Window.visibility == "subject_private",
            Window.platform_identity.is_distinct_from(contact_id)
            | Window.origin_instance_id.is_distinct_from(receiver.instance)
            | Window.platform_account_ref.is_distinct_from(receiver.account)
            | Window.connector_window_ref.is_distinct_from(reference)
            | (Window.channel != "onebot") | (Window.actor_id != receiver.actor),
        ).limit(1))
    ):
        raise conflict("该档案还有独立账号、私聊或其他关联，请先在人物名册分清来源")
    return holder


async def issue(db: AsyncSession, user: UserView, receiver: Receiver, account: str) -> dict:
    if account == receiver.account:
        raise conflict("本人 QQ 与接收机器人需分别填写")
    if not await current(db, receiver):
        raise conflict()
    login = await db.get(User, user.id, with_for_update=True, populate_existing=True)
    if not login or login.subject_id != user.subject_id or login.disabled or login.role != "owner":
        raise conflict()
    candidate = await _candidate(db, receiver.namespace, account, lock=False)
    if candidate:
        await _check_holder(db, candidate, user.subject_id, receiver)
    await db.execute(update(QQAccountClaim).where(
        QQAccountClaim.user_id == user.id, QQAccountClaim.instance_id == receiver.instance,
        QQAccountClaim.actor_id == receiver.actor, QQAccountClaim.status.in_(("waiting", "received")),
    ).values(status="cancelled", digest=None))
    instruction = PREFIX + secrets.token_urlsafe(18)
    row = QQAccountClaim(
        id=new_id("claim"), actor_id=receiver.actor, user_id=user.id, subject_id=user.subject_id,
        instance_id=receiver.instance, namespace=receiver.namespace, receiver=receiver.account,
        account=account, generation=receiver.generation, status="waiting", digest=hash_token(instruction),
        candidate_id=candidate.id if candidate else None,
        candidate_version=candidate.updated_at if candidate else None, expires_at=utcnow() + CLAIM_TTL,
    )
    db.add(row)
    await db.flush()
    return {**view(row), "command": instruction}


async def receive(
    db: AsyncSession, receiver: Receiver, *, sender: str, command: str, platform_id: str, event_time: int,
) -> bool:
    row = await db.scalar(select(QQAccountClaim).where(
        QQAccountClaim.digest == hash_token(command), QQAccountClaim.account == sender,
        QQAccountClaim.status == "waiting",
    ).with_for_update())
    if (not row or not receiver.matches(row) or status(row) != "waiting"
            or not int(row.created_at.timestamp()) <= event_time < row.expires_at.timestamp()
            or not await current(db, receiver)):
        return False
    row.platform_message_id = platform_id
    row.status = "received"
    row.digest = None
    await db.flush()
    return True


async def find(
    db: AsyncSession, user: UserView, actor: str, instance: str, claim_id: str, *, lock: bool = False,
) -> QQAccountClaim:
    query = select(QQAccountClaim).where(
        QQAccountClaim.id == claim_id, QQAccountClaim.actor_id == actor, QQAccountClaim.user_id == user.id,
        QQAccountClaim.subject_id == user.subject_id, QQAccountClaim.instance_id == instance,
    ).execution_options(populate_existing=True)
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise not_found("验证请求不存在")
    return row


async def confirm(db: AsyncSession, row: QQAccountClaim, receiver: Receiver) -> dict:
    if row.status == "confirmed":
        return view(row)
    if (status(row) != "received" or not row.platform_message_id
            or not receiver.matches(row)):
        raise conflict("验证尚未完成、已过期或接收账号已更换")
    await lock_account(db, row.namespace, row.account)
    old = await _candidate(db, row.namespace, row.account, lock=False)
    ids = {row.subject_id, *([old.subject_id] if old else [])}
    people = {s.id: s for s in await db.scalars(
        select(Subject).where(Subject.id.in_(ids)).order_by(Subject.id)
        .with_for_update().execution_options(populate_existing=True)
    )}
    if row.subject_id not in people or people[row.subject_id].merged_into:
        raise conflict()
    if not await db.scalar(select(User.id).where(
        User.id == row.user_id, User.role == "owner", User.subject_id == row.subject_id, User.disabled.is_(False),
    )):
        raise conflict()
    target = await _candidate(db, row.namespace, row.account, lock=True)
    if (
        (target.id if target else None) != row.candidate_id
        or (target and (target.subject_id not in people or target.updated_at != row.candidate_version))
    ):
        raise conflict()
    if target:
        alias = await _check_holder(db, target, row.subject_id, receiver)
        if alias:
            alias.merged_into = row.subject_id
    if not await current(db, receiver, lock=True):
        raise conflict()
    if status(row) != "received" or await has_recall_marker(
        db, scopes=[f"connector:onebot:{row.instance_id}:recall"],
        keys=set(recall_keys(
            f"{row.namespace}:recall:{row.platform_message_id}", row.receiver,
            f"{row.namespace}:private:{row.account}",
        )),
    ):
        raise conflict("验证消息已撤回或失效，请重新验证")
    if target is None:
        target = ActorAccount(
            id=new_id("acct"), connector_instance=row.namespace,
            external_account_id=row.account, subject_id=row.subject_id, proof="pending",
        )
        db.add(target)
    route = {"instance": row.instance_id, "receiver": row.receiver, "subject": row.subject_id}
    if (target.proof not in IdentityService.PROVEN_LEVELS or target.revoked_at is not None
            or target.private_route != route):
        target.consent_revision = await db.scalar(select(ConsentRule.revision).where(
            ConsentRule.subject_id == row.subject_id, ConsentRule.scope == "memory.cross_device",
        )) or 0
        target.private_route = route
        target.proof = "proven"
        target.revoked_at = None
    row.status, row.account_id, row.confirmed_at = "confirmed", target.id, utcnow()
    from ling.infra.platform_window import begin_private_scope

    await begin_private_scope(db, row.subject_id)
    await db.flush()
    return view(row)
