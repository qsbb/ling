"""Web login side of native, one-use private sender verification."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import DbSession
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.audit import audit_event
from ling.capabilities.channels import connector_for_instance
from ling.domains.identity import qq_claim
from ling.kernel.qq_verification import receiver_for

router = APIRouter(prefix="/instances/{instance_id}/private-claims")


class ClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(pattern=r"^[1-9][0-9]{0,31}$")


async def _verified(request: Request, instance_id: str) -> qq_claim.Receiver:
    connector = connector_for_instance(request.app, "onebot", instance_id)
    verify = getattr(connector, "verified_recovery_receiver", None)
    route = receiver_for(request.app, connector, instance_id)
    if route is None or not callable(verify):
        raise qq_claim.conflict("请先配置接收机器人 QQ 并连接该实例")
    if await verify(refresh=True) != route.account:
        raise qq_claim.conflict("未能核实当前机器人登录账号，请检查连接和实际登录 QQ")
    if connector_for_instance(request.app, "onebot", instance_id) is not connector or (
        receiver_for(request.app, connector, instance_id) != route
    ):
        raise qq_claim.conflict()
    return route


@router.post("")
async def issue(
    request: Request, response: Response, instance_id: str, body: ClaimRequest, auth: OwnerWrite, session: DbSession,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    await session.commit()
    receiver = await _verified(request, instance_id)
    return await qq_claim.issue(session, auth.user, receiver, body.account)


@router.get("/{claim_id}")
async def status(
    request: Request, response: Response, instance_id: str, claim_id: str, auth: OwnerAuth, session: DbSession,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    row = await qq_claim.find(session, auth.user, request.app.state.settings.actor_id, instance_id, claim_id)
    return qq_claim.view(row)


@router.delete("/{claim_id}")
async def cancel(
    request: Request, instance_id: str, claim_id: str, auth: OwnerWriteAction, session: DbSession,
) -> dict:
    row = await qq_claim.find(session, auth.user, request.app.state.settings.actor_id, instance_id, claim_id, lock=True)
    if row.status == "confirmed":
        raise qq_claim.conflict("已完成验证，请到关联账号管理此绑定")
    row.status, row.digest = "cancelled", None
    return qq_claim.view(row)


@router.post("/{claim_id}/confirm")
async def confirm(
    request: Request, instance_id: str, claim_id: str, auth: OwnerWriteAction, session: DbSession,
) -> dict:
    actor = request.app.state.settings.actor_id
    row = await qq_claim.find(session, auth.user, actor, instance_id, claim_id)
    if row.status == "confirmed":
        return qq_claim.view(row)
    if qq_claim.status(row) != "received":
        raise qq_claim.conflict("请先通过指定 QQ 私聊发送有效的验证指令")
    await session.commit()
    receiver = await _verified(request, instance_id)
    row = await qq_claim.find(session, auth.user, actor, instance_id, claim_id, lock=True)
    if row.status == "confirmed":
        return qq_claim.view(row)
    receipt = await qq_claim.confirm(session, row, receiver)
    audit_event("qq_sender_confirmed", actor=auth.user.id, target_type="account", target_id=receipt["account_id"])
    return receipt
