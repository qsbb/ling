"""Owner-only, group-scoped OneBot transfer. Never log configuration or private senders."""

from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from ling.api.deps import DbSession, connection_auth
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.audit import audit_event
from ling.kernel import group_transfer, onebot_gap

router = APIRouter(prefix="/instances/{instance_id}/handover")


async def _refresh(request, session):
    return (await connection_auth(request, session)).user


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,15}$")


class Cutover(Target):
    token: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["prepare", "disconnect", "activate", "restore", "release"]


@router.get("")
async def choices(request: Request, response: Response, instance_id: str, auth: OwnerAuth, session: DbSession) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return await group_transfer.choices(
        session, request.app.state.settings.actor_id, auth.user.subject_id, instance_id,
    )


@router.post("/{group_id}/inspect")
async def inspect(request: Request, response: Response, instance_id: str, group_id: str, body: Target,
                  auth: OwnerWrite, session: DbSession) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return await group_transfer.transfer(session, request.app, auth.user, group_id, instance_id, body.target,
                                         refresh=lambda: _refresh(request, session))


@router.put("/{group_id}")
async def apply(request: Request, response: Response, instance_id: str, group_id: str, body: Cutover,
                auth: OwnerWrite, session: DbSession) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    result = await group_transfer.transfer(session, request.app, auth.user, group_id, instance_id, body.target,
                                           action=body.action, token=body.token,
                                           refresh=lambda: _refresh(request, session))
    audit_event("onebot_group_transfer", actor=auth.user.id, target_type="group", target_id=group_id,
                attributes={"action": body.action, "state": result["transition"]["state"],
                            "revision": result["revision"], "assignment": result["assignment"]})
    return result


class History(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: AwareDatetime
    end: AwareDatetime
    candidates: int | None = Field(default=None, ge=0)
    token: str = ""


@router.post("/{group_id}/history/{action}")
async def reconcile(
    request: Request, response: Response, instance_id: str, group_id: str, body: History,
    action: Literal["preview", "record", "archive"], auth: OwnerWrite, session: DbSession,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"

    result = await onebot_gap.reconcile(
        session, request.app, auth.user, group_id, instance_id,
        onebot_gap.Period(body.start, body.end, body.candidates),
        action=action, token=body.token, refresh=lambda: _refresh(request, session),
    )
    if action != "preview":
        audit_event("onebot_group_history", actor=auth.user.id, target_type="group", target_id=group_id,
                    attributes={"action": action, "receipt": result["receipt"], "added": result["added"]})
    return result


@router.get("/{group_id}/records")
async def records(request: Request, response: Response, instance_id: str, group_id: str,
                  auth: OwnerAuth, session: DbSession) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return await group_transfer.ledger(session, request.app, auth.user, group_id, instance_id)
