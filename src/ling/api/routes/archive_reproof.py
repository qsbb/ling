"""Review the scope without disclosing any restricted text."""

from __future__ import annotations

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import DbSession, SettingsDep
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.audit import audit_event
from ling.domains.memory import archive_reproof
from ling.infra.security import load_signing_root_key
from ling.settings.service import published_memory_policy

router = APIRouter(prefix="/private-identity/{account_id}/archive")


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch: str = Field(min_length=1, max_length=64)
    proof: str = Field(min_length=1, max_length=64)
    target: str | None = Field(default=None, min_length=1, max_length=64)


class Confirmation(Selection):
    preview: str = Field(min_length=1, max_length=96)


async def _access(
    session: DbSession, auth: OwnerAuth, settings: SettingsDep, account_id: str, *, lock: bool = False,
) -> archive_reproof.Access:
    return await archive_reproof.access(
        session, user=auth.user.id, subject=auth.user.subject_id, account=account_id, actor=settings.actor_id,
        policy=await published_memory_policy(session), lock=lock,
    )


@router.get("")
async def inventory(
    account_id: str, auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return await archive_reproof.overview(session, await _access(session, auth, settings, account_id))


@router.post("/preview")
async def preview(
    account_id: str, body: Selection, auth: OwnerWrite, session: DbSession, settings: SettingsDep, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    a = await _access(session, auth, settings, account_id)
    return await archive_reproof.review(session, a, secret=load_signing_root_key(settings), **body.model_dump())


@router.post("/confirm")
async def confirm(
    account_id: str, body: Confirmation, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    a = await _access(session, auth, settings, account_id, lock=True)
    result = await archive_reproof.review(session, a, secret=load_signing_root_key(settings), **body.model_dump())
    audit_event("archive_reproof_confirmed", actor=auth.user.id, target_type="archive_reproof", target_id=result["id"],
                attributes={"originals": result["originals"], "segments": result["segments"]})
    return result


@router.delete("/{review_id}")
async def withdraw(
    account_id: str, review_id: str, auth: OwnerWriteAction, session: DbSession, settings: SettingsDep,
) -> dict:
    await archive_reproof.withdraw(
        session, user=auth.user.id, subject=auth.user.subject_id, actor=settings.actor_id,
        account=account_id, review_id=review_id,
    )
    audit_event("archive_reproof_withdrawn", actor=auth.user.id, target_type="archive_reproof", target_id=review_id)
    return {"revoked": True}
