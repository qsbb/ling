"""Owner-initiated native history lookup. Read the exact route, never inject old events."""
from __future__ import annotations

from fastapi import APIRouter, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import select

from ling.api.deps import DbSession, connection_auth
from ling.api.errors import not_found
from ling.api.guards import OwnerWrite
from ling.capabilities.channels import connector_for_instance
from ling.domains.conversation.service import ConversationService
from ling.domains.identity.service import IdentityService
from ling.infra import group_identity
from ling.infra.models import ActorAccount, Window, utcnow
from ling.infra.platform_window import split_window_ref
from ling.kernel import onebot_gap, onebot_readiness
from ling.kernel.group_transfer import conflict
from ling.kernel.qq_verification import receiver_for

router = APIRouter()


class HistoryCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None


@router.post("/sessions/{session_id}/qq-history")
async def lookup(
    session_id: str, body: HistoryCheck, request: Request, response: Response, auth: OwnerWrite, session: DbSession,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    app, settings = request.app, request.app.state.settings
    actor = settings.actor_id
    user_id, subject = auth.user.id, auth.user.subject_id
    conversation = ConversationService(session, actor_id=actor)

    async def scope():
        room = await conversation.get_window(session_id, subject_id=subject)
        key = room.trusted_instance_key
        parts = split_window_ref(room.platform_reference)
        if (room.actor_id != actor or room.channel != "onebot" or not key or key[0] != "onebot" or not parts
                or room.archived or room.historical_parent_id or room.origin_manually_bound
                or room.contact_unavailable or room.recovery_owner_subject_id or not room.platform_account_ref
                or room.visibility != ("group_scope" if parts[1] == "group" else "subject_private")):
            raise not_found("请选择原接收账号的当前 QQ 会话")
        connector = connector_for_instance(app, *key)
        proof = receiver_for(app, connector, key[1])
        if not connector or not proof or proof.account != room.platform_account_ref or proof.namespace != parts[0]:
            raise conflict("请先连接并核实原 QQ 接收账号")
        return room, connector, proof, parts

    room, connector, proof, parts = await scope()
    peer = parts[2]
    route = {"window": room.id, "instance": proof.instance, "namespace": parts[0],
             "receiver": proof.account, "peer": peer, "generation": proof.generation}
    now = utcnow()
    start, end = body.start, body.end
    if start is None and end is None:
        gaps = await onebot_gap.disconnects(session, actor, route, room.created_at, now)
        if not gaps:
            raise conflict("没有可核实的断线时段，可手动指定时间查询平台记录")
        start, end = gaps[-1]
    if not start or not end or start >= end or end > now:
        raise conflict("请填写已结束的时间段")
    period = onebot_gap.Period(start, end, None)

    async def refresh():
        return (await connection_auth(request, session)).user

    if parts[1] == "group":
        group = await group_identity.current_group(session, room.id)
        if not group:
            raise not_found("无法核实当前群来源")
        return await onebot_gap.reconcile(
            session, app, auth.user, group.id, proof.instance, period, refresh=refresh, preview_window=room.id,
        )

    async def contact(window: Window):
        account = await session.scalar(select(ActorAccount).where(
            ActorAccount.connector_instance == proof.namespace, ActorAccount.external_account_id == peer,
            ActorAccount.proof.in_(IdentityService.PROVEN_LEVELS),
            ActorAccount.subject_id == window.subject_id, ActorAccount.revoked_at.is_(None),
        ).execution_options(populate_existing=True))
        if not account:
            raise not_found("当前私聊联系人已变化")
        return account.id, account.subject_id, account.consent_revision

    original_contact = await contact(room)
    link = onebot_readiness.current_link(connector)
    await session.commit()
    if await connector.verified_recovery_receiver(refresh=True) != proof.account:
        raise conflict("请先核对原 QQ 接收账号的登录状态")
    rows, coverage = await connector.conversation_archive(peer, int(start.timestamp()), private=True)
    if await connector.verified_recovery_receiver(refresh=True) != proof.account:
        raise conflict("读取期间登录状态变化，请重新核对")
    session.expire_all()
    viewer = await refresh()
    if viewer.id != user_id or viewer.subject_id != subject or viewer.role != "owner":
        raise not_found("会话已变化")
    fresh, current, confirmed, target = await scope()
    if (current is not connector or confirmed != proof or parts != target
            or onebot_readiness.current_link(current) != link or await contact(fresh) != original_contact):
        raise conflict("读取期间联系人或接收账号已变化，请重新核对")
    info, counts = onebot_gap.originals(connector, rows, peer, route, period, private=True)
    # Private history stays in this response. It cannot claim the live private ticket,
    # create a new contact or be supplied to a model as a fresh message.
    missing = []
    keys = list(info)
    for i in range(0, len(keys), 2000):
        batch, _ = await onebot_gap.classify(
            session, settings, None, route, subject, period, {k: info[k] for k in keys[i:i + 2000]}, counts, end,
        )
        missing.extend(batch)
    return {"period": period.binding(), "receiver": proof.account, "coverage": coverage,
            "messages": onebot_gap.history_messages(missing, set()), "eligible": 0, "counts": dict(counts)}
