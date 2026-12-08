"""Schedule work and promises independently without creating a new executor."""

from typing import Self

from fastapi import APIRouter, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import select

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.contracts.v1 import ErrorCode
from ling.domains.activity.service import InvalidTransition
from ling.domains.desktop import service as desktop
from ling.infra.models import ActivityCompletionNotice as Notice
from ling.infra.models import utcnow
from ling.kernel import activity_continuity as continuity
from ling.kernel import activity_device_review as device_review

router = APIRouter(tags=["activity"])


class Amendment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    not_before: AwareDatetime | None = None
    cancel: StrictBool = False

    def selections(self):
        return int(self.cancel) + int(self.not_before is not None)

    @model_validator(mode="after")
    def exclusive(self) -> Self:
        if self.selections() != 1:
            raise ValueError("请选择一种更改")
        return self


class WorkAmendment(Amendment):
    reassess: StrictBool = False

    def selections(self):
        return super().selections() + int(self.reassess)


def notice_view(notice):
    return {
        "notice_id": notice.id,
        "activity_id": notice.activity_id,
        "window_id": notice.window_id,
        "message_id": notice.message_id,
        "not_before": notice.not_before,
        "cancelled_at": notice.cancelled_at,
    }


@router.get("/activity/{activity_id}/notices")
async def list_notices(
    activity_id: str, auth: OwnerAuth, session: DbSession, settings: SettingsDep
):
    try:
        await continuity.work_row(session, settings.actor_id, activity_id)
    except KeyError as exc:
        raise not_found("活动不存在") from exc
    return {
        "notices": [
            notice_view(n)
            for n in await session.scalars(select(Notice).where(Notice.activity_id == activity_id))
        ]
    }


@router.patch("/activity/{activity_id}/schedule")
async def move_work(
    activity_id: str,
    body: WorkAmendment,
    auth: OwnerWrite,
    session: DbSession,
    settings: SettingsDep,
):
    try:
        await desktop.lock_device(session, settings.actor_id)
        row = await continuity.work_row(session, settings.actor_id, activity_id)
        if body.reassess:
            await continuity.reassess(session, row, utcnow())
        else:
            await continuity.move_work(
                session, row, due=body.not_before, cancel=body.cancel, now=utcnow()
            )
    except KeyError as exc:
        raise not_found("活动不存在") from exc
    except InvalidTransition as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    return {
        "activity_id": row.id,
        "state": row.state,
        "step": row.checkpoint["step"],
        "not_before": row.checkpoint.get("not_before"),
    }


@router.patch("/activity/{activity_id}/notices/{notice_id}")
async def move_notice(
    activity_id: str,
    notice_id: str,
    body: Amendment,
    auth: OwnerWrite,
    session: DbSession,
    settings: SettingsDep,
):
    try:
        row = await continuity.work_row(session, settings.actor_id, activity_id)
        notice = await continuity.move_notice(
            session, row, notice_id, due=body.not_before, cancel=body.cancel, now=utcnow()
        )
    except KeyError as exc:
        raise not_found("承诺不存在") from exc
    except InvalidTransition as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    return notice_view(notice)


# A device can only check a local file the operator chose. It never receives text to write.


class FileReadback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step: int = Field(ge=0)
    challenge: str = Field(min_length=32, max_length=64)
    file: str = Field(min_length=1, max_length=160)
    sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


async def _review_pair(request, session, settings, activity_id):
    from ling.api.routes.desktop import _companion

    device = await _companion(request, session, settings.actor_id)
    if device.paused:
        raise LingError(ErrorCode.conflict, "设备已暂停", status_code=409)
    try:
        row = await continuity.work_row(session, settings.actor_id, activity_id)
    except KeyError as exc:
        raise not_found("活动不存在") from exc
    return device, row


@router.post("/desktop/companion/checkpoints/{activity_id}/challenge")
async def challenge(activity_id: str, request: Request, session: DbSession, settings: SettingsDep):
    device, row = await _review_pair(request, session, settings, activity_id)
    try:
        return device_review.challenge(row, device, utcnow())
    except InvalidTransition as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc


@router.post("/desktop/companion/checkpoints/{activity_id}/verify")
async def verify(
    activity_id: str,
    body: FileReadback,
    request: Request,
    session: DbSession,
    settings: SettingsDep,
):
    device, row = await _review_pair(request, session, settings, activity_id)
    try:
        return device_review.confirm(session, row, device, body, utcnow())
    except InvalidTransition as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
