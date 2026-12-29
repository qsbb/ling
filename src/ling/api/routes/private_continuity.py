"""Preview and save an explicit direction without changing the identity proof."""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select

from ling.api.deps import CurrentAuth, DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import SameOriginWrite
from ling.audit import audit_event
from ling.contracts.v1 import ErrorCode
from ling.domains.memory.astrbot_import import TOKEN_TTL
from ling.domains.private_continuity import Endpoint, Scope, digest, load_scope
from ling.infra.memory_privacy import has_open_purge, verified_archive
from ling.infra.models import MemoryGist, MemoryGistBatch, MemoryRow, Subject, utcnow
from ling.infra.security import load_signing_root_key

router = APIRouter(prefix="/consents/private-continuity")


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(min_length=1, max_length=64)
    target: str = Field(min_length=1, max_length=64)
    preview: str = Field(max_length=96)
    enabled: StrictBool
    batches: list[str] = Field(default_factory=list)
    until: AwareDatetime | None = None


def _changed() -> LingError:
    return LingError(ErrorCode.conflict, "来源、授权或账号已变化，请重新查看接续范围", status_code=409)


async def _inventory(db: DbSession, subject: str, target: Endpoint) -> list:
    if await has_open_purge(db, subject_id=subject):
        return []
    r = MemoryRow
    meta = r.import_source
    now = utcnow()
    # Group by actual archive + original destination, never by a display name.
    return list(await db.execute(select(
        r.source_account, meta["target_window"].as_string().label("home"),
        r.import_batch, func.count().label("total"), func.count().filter(r.kind == "assertion").label("statements"),
        func.min(meta["bot_qq"].as_string()).label("exporter"),
        func.min(r.created_at).label("first_at"), func.max(r.created_at).label("last_at"),
        func.max(r.updated_at).label("last_change"),
    ).where(
        r.subject_id == subject, r.source_visibility == "subject_private", r.visibility == "subject_private",
        r.import_batch.is_not(None), r.import_key.is_not(None), r.archived_at.is_(None),
        r.retracted.is_(False), r.superseded_by.is_(None), verified_archive(subject),
        r.created_at + func.make_interval(0, 0, 0, r.retention_days) > now,
        (r.valid_until.is_(None) | (r.valid_until > now)), (r.valid_from.is_(None) | (r.valid_from <= now)),
        meta["target_actor"].as_string() == target.window.actor_id,
        meta["target_persona"].as_string() == target.window.persona_id,
    ).group_by(r.source_account, "home", r.import_batch).order_by(r.import_batch)))


def _sources(rows: list, source: Endpoint) -> list[dict]:
    items: dict[str, dict] = {}
    for r in rows:
        if (r.home and r.home != source.id) or (not r.home and r.source_account != source.account):
            continue
        item = items.setdefault(r.import_batch, {
            "id": r.import_batch, "exporter": r.exporter, "originals": 0, "statements": 0,
            "first_at": r.first_at, "last_at": r.last_at, "version": r.last_change,
        })
        item["originals"] += r.total
        item["statements"] += r.statements
        item["first_at"] = min(item["first_at"], r.first_at)
        item["last_at"] = max(item["last_at"], r.last_at)
        item["version"] = max(item["version"], r.last_change)
    return list(items.values())


def _ticket(
    settings: SettingsDep, scope: Scope, user: str, target: Endpoint, source: Endpoint, batches: list, at: int,
) -> str:
    seed = digest("ling:private-continuity:v1", user, scope.ledger.subject_id, scope.ledger.revision,
                  scope.active, scope.valid_until, target.id, target.proof, source.id, source.proof, batches, at)
    return str(at) + "." + hmac.digest(load_signing_root_key(settings), seed.encode(), "sha256").hex()


@router.get("")
async def view(
    response: Response, auth: CurrentAuth, session: DbSession, settings: SettingsDep, target: str | None = None,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    subject = auth.user.subject_id
    scope = await load_scope(session, subject, actor=settings.actor_id)
    if scope is None:
        if target:
            raise not_found("未找到该私聊")
        return {"targets": [], "sources": [], "active": False}
    result: dict = {
        "targets": [w.summary() for w in scope.endpoints.values()], "sources": [], "active": scope.active,
        "grant": scope.grant, "mode": scope.mode, "valid_until": scope.valid_until, "revision": scope.ledger.revision,
    }
    if target is None:
        return result
    selected = scope.endpoints.get(target)
    if selected is None:
        raise not_found("未找到该私聊")
    rows = await _inventory(session, subject, selected)
    now = int(utcnow().timestamp())
    sources = scope.eligible(selected)
    b = MemoryGistBatch
    from ling.infra.gist_privacy import available_batch
    from ling.settings.service import published_memory_policy

    policy = await published_memory_policy(session)
    counts = {key: n for key, n in await session.execute(select(b.window_id, func.count()).join(
        MemoryGist, MemoryGist.batch_id == b.id,
    ).where(
        b.subject_id == subject, b.window_id.in_([s.id for s in sources]), b.kind != "confirmed",
        available_batch(retention_days=policy.max_retention_days),
    ).group_by(b.window_id))} if sources and policy.gist_mode == "active" else {}
    for source in sources:
        batches = _sources(rows, source)
        _, choice, legacy = scope.edge(source, selected)
        result["sources"].append({
            **source.summary(), "batches": batches, "original": legacy, "enabled": bool(legacy or choice),
            "selected": (choice or {}).get("batches", []), "until": (choice or {}).get("until"),
            "experiences": counts.get(source.id, 0),
            "preview": _ticket(settings, scope, auth.user.id, selected, source, batches, now),
        })
    return result


@router.put("")
async def save(
    body: Selection, auth: SameOriginWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    subject = auth.user.subject_id
    await session.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    scope = await load_scope(session, subject, actor=settings.actor_id, lock=True)
    if not scope:
        raise _changed()
    source = scope.endpoints.get(body.source)
    target = scope.endpoints.get(body.target)
    if not source or not target or source not in scope.eligible(target):
        raise _changed()
    ledger = scope.ledger
    key, current, _ = scope.edge(source, target)
    request = digest(auth.user.id, body.model_dump(mode="json"))
    previous = ledger.choices.get(key)
    if previous and previous["request"] == request and (not body.enabled or current):
        return previous["receipt"]
    now = utcnow()
    if body.enabled and (not scope.active or (body.until is not None and (
        body.until <= now or (scope.valid_until is not None and body.until > scope.valid_until)
    ))):
        raise _changed()
    issued = body.preview.partition(".")[0]
    if not issued.isascii() or not issued.isdecimal() or not 0 <= now.timestamp() - int(issued) < TOKEN_TTL.total_seconds():
        raise _changed()
    batches = _sources(await _inventory(session, subject, target), source)
    expected = _ticket(settings, scope, auth.user.id, target, source, batches, int(issued))
    if not body.preview.isascii() or not hmac.compare_digest(expected, body.preview):
        raise _changed()
    if not set(body.batches) <= {b["id"] for b in batches}:
        raise _changed()
    ledger.revision += 1
    until = (body.until or scope.valid_until) if body.enabled else None
    receipt = {
        "revision": ledger.revision, "source": source.id, "target": target.id, "enabled": body.enabled,
        "batches": sorted(set(body.batches)) if body.enabled else [], "until": until.isoformat() if until else None,
    }
    ledger.choices = {**ledger.choices, key: {
        **receipt, "request": request, "receipt": receipt, "proof": digest(source.proof, target.proof),
    }}
    await session.flush()
    audit_event("private_continuity_changed", actor=auth.user.id, target_type="window", target_id=target.id,
                attributes={"source": source.id, "enabled": body.enabled, "revision": ledger.revision})
    return receipt
