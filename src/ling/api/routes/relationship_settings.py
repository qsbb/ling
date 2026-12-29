"""Owner-only editing, separate from the subject's facts and Ling's observations."""

import hashlib
import json
import unicodedata
from typing import Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWriteAction
from ling.contracts.v1 import ErrorCode
from ling.domains.group_audience import group_address as address
from ling.domains.group_audience import group_receiver_version
from ling.domains.relationship.settings import (
    current_setting,
    group_windows,
    matches_group,
    retire_reappraisals,
)
from ling.infra.memory_privacy import has_open_purge
from ling.infra.models import NaturalPersonProfile, RelationshipSetting, Subject, Window
from ling.infra.security import new_id
from ling.kernel.visibility import group_id_from_window_ref

router = APIRouter(prefix="/relationship", tags=["relationship"])
Kind = Literal["person", "group"]


class SettingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, hide_input_in_errors=True)

    revision: str = Field(min_length=64, max_length=64)
    relationship: str = Field(max_length=280)
    impression: str = Field(max_length=280)

    @field_validator("relationship", "impression")
    @classmethod
    def plain(cls, value: str) -> str:
        if any(c not in "\r\n" and unicodedata.category(c) in {"Cc", "Cs", "Cf"} for c in value):
            raise ValueError("请填写普通文字")
        return value.replace("\r\n", "\n").replace("\r", "\n")


@router.get("/groups")
async def groups(_auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
                 after: str = "") -> dict:
    response.headers["Cache-Control"] = "no-store"
    rows = (await session.execute(group_windows(settings.actor_id).where(
        Window.id > after,
    ).order_by(Window.id).limit(101))).all()
    from ling.infra.group_identity import current_sources
    from ling.infra.models import GroupIdentity, GroupSource

    visible_groups = {wid: gid for wid, gid in await session.execute(current_sources().where(
        Window.id.in_([w.id for w, _ in rows[:100]]), Window.subject_id == _auth.user.subject_id,
        GroupSource.excluded.is_(False), GroupSource.evidence == "native",
    ).with_only_columns(Window.id, GroupIdentity.id))}
    return {
        "items": [
            {"id": w.id, "name": w.display_name_override or w.title, "channel": w.channel,
             "group_id": visible_groups.get(w.id), "receiver": w.platform_account_ref,
             "number": group_id_from_window_ref(w.platform_reference) or w.platform_reference,
             "instance": w.origin_instance_id, "account": name}
            for w, name in rows[:100] if address(w)
        ],
        "next": rows[99][0].id if len(rows) > 100 else None,
    }


def _conflict() -> LingError:
    return LingError(ErrorCode.conflict, "设定或对象已变更，请重新加载", status_code=409)


async def _setting(session: DbSession, actor: str, kind: Kind, target: str, body: SettingUpdate | None) -> dict:
    person = None
    window = None
    profile = None
    receiver = None
    retired = None
    if kind == "person":
        query = select(Subject).where(Subject.id == target)
        person = await session.scalar(query.with_for_update() if body else query)
        if not person or person.merged_into:
            raise not_found("找不到此人")
        if await has_open_purge(session, subject_id=target):
            raise _conflict()
        profile = await session.get(NaturalPersonProfile, (actor, target), populate_existing=True)
        row = await current_setting(session, actor, subject_id=target)
    else:
        group = group_windows(actor).where(Window.id == target)
        window = await session.scalar(group.with_for_update(of=Window) if body else group)
        if not window or not address(window):
            raise not_found("找不到能确认接收账号的群聊")
        receiver = await group_receiver_version(session, window, lock=body is not None)
        if not receiver:
            raise not_found("请先确认群聊的接收账号")
        row = await session.scalar(select(RelationshipSetting).where(RelationshipSetting.window_id == target))
        if row and not matches_group(row, window, receiver):
            # A new receiver starts empty. An explicit save against its own revision
            # retires the previous window contents without ever showing them.
            retired, row = row, None

    def view() -> dict:
        previous = profile.actor_view if profile and not row else None
        legacy = previous if previous and any(v is not None for v in previous.values()) else None
        basis = [actor, kind, target, person.forget_generation if person else None,
                 address(window) if window else None, receiver,
                 row.revision if row else None, profile.revision if profile and legacy else None]
        return {
            "revision": hashlib.sha256(json.dumps(basis).encode()).hexdigest(),
            "relationship": row.relationship if row else "", "impression": row.impression if row else "",
            "legacy": legacy,
        }

    if body is not None:
        before = view()
        if before["revision"] != body.revision:
            raise _conflict()
        if row:
            if (row.relationship, row.impression) == (body.relationship, body.impression):
                return before
            await retire_reappraisals(session, row)
        else:
            if not (body.relationship or body.impression):
                return before
            if retired:
                await retire_reappraisals(session, retired)
                await session.delete(retired)
                await session.flush()
            row = RelationshipSetting(
                actor_id=actor, subject_id=target if person else None, window_id=target if window else None,
                channel=window.channel if window else None, instance_id=window.origin_instance_id if window else None,
                group_ref=window.connector_window_ref if window else None,
                account_ref=receiver, legacy=before["legacy"],
            )
            session.add(row)
            if profile and before["legacy"]:
                profile.actor_view = {}
                profile.revision += 1
        row.revision = new_id("relation")
        row.relationship, row.impression = body.relationship, body.impression
        await session.flush()
    return view()


@router.get("/settings/{kind}/{target_id}")
async def get_setting(kind: Kind, target_id: str, _auth: OwnerAuth, session: DbSession,
                      settings: SettingsDep, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return await _setting(session, settings.actor_id, kind, target_id, None)


@router.put("/settings/{kind}/{target_id}")
async def put_setting(kind: Kind, target_id: str, body: SettingUpdate, _auth: OwnerWriteAction,
                      session: DbSession, settings: SettingsDep, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return await _setting(session, settings.actor_id, kind, target_id, body)
