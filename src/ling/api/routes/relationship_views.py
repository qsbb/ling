"""Owner-only inspection of personal and group views with live source checks."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from sqlalchemy import or_, select

from ling.api.deps import ConfigDep, DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWriteAction
from ling.contracts.v1 import ErrorCode
from ling.domains.relationship.concepts import display_revision
from ling.domains.relationship.service import GROUP_REVIEWS, PERSONAL_REVIEWS
from ling.infra.models import Message, RelationshipEvent, Subject, Turn, Window, utcnow
from ling.infra.security import new_id
from ling.kernel import relationship_review as review
from ling.kernel.forget_source import apply_source_forget
from ling.kernel.group_history import verified_history
from ling.kernel.relationship_setting import background
from ling.settings.window_policy import locked_window_policy

router = APIRouter(prefix="/relationship/reflections")


def _windows(actor: str, subject: str):
    return select(Window).where(
        Window.actor_id == actor, Window.subject_id == subject, Window.archived.is_(False),
        Window.recovery_owner_subject_id.is_(None),
        Window.visibility.in_(("subject_private", "window_private", "group_scope")),
    )


async def _load(
    request: Request, session: DbSession, config: ConfigDep, window: Window, *, details: bool,
) -> list[dict]:
    from ling.api.routes.sessions import _window_connector

    selected = await locked_window_policy(session, config, window.id)
    policy = selected.config.memory
    subject = window.subject_id
    group = window.visibility == "group_scope"
    sources: frozenset[str] = frozenset()
    if group:
        access = await verified_history(
            session, window=window, window_ref=window.platform_reference,
            connector=_window_connector(request, window), policy=policy,
        )
        sources = access.source_ids if access else frozenset()
    latest = await review.current(
        session, window=window, subject_id=subject, policy=policy, group=group,
        group_sources=sources, local=True, persona_id=selected.resolved.persona_id.value or "",
    )
    if not latest:
        return []
    learned = await review.habits(
        session, window=window, subject_id=subject, view=latest, policy=policy, group_sources=sources, local=True, limit=None,
    )
    setting = await background(session, actor_id=window.actor_id, window_id=window.id, subject_id=subject, group=group)
    later = await review.reappraisal(
        session, window=window, subject_id=subject, view=latest, setting=setting,
        policy=policy, group_sources=sources, local=True,
    ) if setting else None
    if not latest.note and not learned and not later:
        return []
    current_ids = {h.event_id for h in learned}
    if later:
        current_ids.add(later.event_id)
    if latest.note:
        current_ids.add(latest.event_id)
    heads = list(await session.scalars(select(RelationshipEvent).where(
        RelationshipEvent.id.in_(current_ids),
    ).order_by(RelationshipEvent.occurred_at.desc(), RelationshipEvent.id.desc())))
    if not heads:
        return []
    if not details:
        return [{"revision": heads[0].id}]
    history = list(await session.scalars(review.events(window, subject, group=group).limit(20))) if latest.note else []
    if history and history[0].id != latest.event_id:
        return []
    earlier = history[1:]
    if later and setting:
        event = RelationshipEvent
        lineage = await session.scalars(select(event).where(
            event.actor_id == window.actor_id, event.subject_id == (window.id if group else subject),
            event.kind == ("group_reappraisal" if group else "personal_reappraisal"),
            event.source_event_ids[3].as_string() == f"window:{window.id}",
            event.source_event_ids[5].as_string() == setting.binding,
        ).order_by(event.occurred_at.desc(), event.id.desc()).limit(20))
        for row in lineage:
            if row.note == "{}" or tuple(row.source_event_ids[:3]) != latest.refs[:3]:
                break
            if row.id != later.event_id:
                earlier.append(row)
        earlier.sort(key=lambda e: (e.occurred_at, e.id), reverse=True)
    entries = [*heads, *earlier[:19]]
    versions = []
    for row in entries:
        refs = tuple(row.source_event_ids)
        if row.note == "{}" or refs[:3] != latest.refs[:3]:
            break
        if not row.note:
            continue
        messages = await review.evidence(
            session, window=window, subject_id=subject, refs=refs,
            policy=policy, group_sources=sources, local=True,
        )
        if not messages:
            if row.id in current_ids:
                return []
            continue
        content = display_revision(row.note)
        if setting and row.kind in ("personal_reappraisal", "group_reappraisal"):
            content = {"nodes": [], "starting_point": {
                "relationship": setting.relationship, "impression": setting.impression,
                "message_ids": [msg.id for msg in messages], **content,
            }}
        versions.append({
            "revision": row.id, "created_at": row.occurred_at.isoformat(),
            "reason": "reread" if "reason:reread" in refs else "exchange",
            **content,
            "evidence": [{
                "message_id": msg.id, "window_id": window.id,
                "speaker": "Ling" if msg.role == "actor" else ("群成员" if group else "我"),
                "text": msg.text[:480],
                "can_forget": bool(msg.role == "user" and msg.turn_id and not group
                                   and msg.sender_subject_id in (None, subject)),
            } for msg in messages],
        })
    if len(heads) > 1:
        # Present all active, separately sourced habits as current. A later
        # habit cannot reclassify another live one as obsolete history.
        active = versions[:len(heads)]
        merged = dict(active[0])
        merged["nodes"] = [node for v in active for node in v["nodes"]]
        merged["evidence"] = list({e["message_id"]: e for v in active for e in v["evidence"]}.values())
        merged["change"] = "；".join(v["change"] for v in active if v.get("change"))
        for item in active:
            if "starting_point" in item:
                merged["starting_point"] = item["starting_point"]
        return [merged, *versions[len(heads):]]
    return versions


@router.get("")
async def scopes(
    request: Request, response: Response, auth: OwnerAuth, session: DbSession, settings: SettingsDep, config: ConfigDep,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    subject = auth.user.subject_id
    person = await session.get_one(Subject, subject)
    # Limit lookups to windows with an actual revision, including pre-upgrade notes.
    has_view = select(RelationshipEvent.id).outerjoin(Turn, Turn.id == RelationshipEvent.turn_id).where(
        RelationshipEvent.actor_id == settings.actor_id, RelationshipEvent.note.is_not(None),
        or_(Turn.window_id == Window.id,
            RelationshipEvent.source_event_ids[3].as_string() == "window:" + Window.id),
        or_(
            (RelationshipEvent.kind.in_(PERSONAL_REVIEWS)) & (RelationshipEvent.subject_id == subject),
            (RelationshipEvent.kind.in_(GROUP_REVIEWS)) & (RelationshipEvent.subject_id == Window.id),
        ),
    ).exists()
    results = []
    for window in await session.scalars(_windows(settings.actor_id, subject).where(has_view).order_by(Window.id)):
        if not await _load(request, session, config, window, details=False):
            continue
        group = window.visibility == "group_scope"
        title = window.display_name_override or window.title
        results.append({
            "scope_id": window.id, "subject_id": None if group else subject,
            "subject_name": title if group else person.display_name,
            "kind": "group" if group else "person", "window_id": window.id,
            "window_title": title, "channel": window.channel,
        })
    return {"scopes": results}


async def _detail(
    scope_id: str, request: Request, session: DbSession, config: ConfigDep,
    actor: str, subject: str, *, writing: bool = False,
) -> tuple[Window, list[dict]]:
    query = _windows(actor, subject).where(Window.id == scope_id)
    if writing:
        await session.execute(select(Subject.id).where(Subject.id == subject).with_for_update())
        query = query.with_for_update()
    window = await session.scalar(query)
    if window is not None:
        items = await _load(request, session, config, window, details=True)
        if items:
            return window, items
    raise not_found("这份看法已不可查看")


@router.get("/{scope_id}")
async def detail(
    scope_id: str, request: Request, response: Response, auth: OwnerAuth, session: DbSession,
    settings: SettingsDep, config: ConfigDep,
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    _, items = await _detail(scope_id, request, session, config, settings.actor_id, auth.user.subject_id)
    return {"scope_id": scope_id, "current": items[0], "history": items[1:], "can_clear": True}


@router.delete("/{scope_id}")
async def clear(
    scope_id: str, revision: str, request: Request, auth: OwnerWriteAction, session: DbSession,
    settings: SettingsDep, config: ConfigDep,
) -> dict:
    window, items = await _detail(
        scope_id, request, session, config, settings.actor_id, auth.user.subject_id, writing=True,
    )
    if items[0]["revision"] != revision:
        raise LingError(ErrorCode.conflict, "看法已有更新，请刷新后重试", status_code=409)
    old = await session.get_one(RelationshipEvent, revision)
    await review.record(
        session, window=window, group=window.visibility == "group_scope",
        subject_id=auth.user.subject_id, task_id=new_id("clear"), note="{}",
        refs=(*old.source_event_ids[:3], f"window:{window.id}", "reason:clear"),
    )
    return {"ok": True}


@router.delete("/{scope_id}/sources/{message_id}")
async def forget(
    scope_id: str, message_id: str, revision: str, request: Request, auth: OwnerWriteAction,
    session: DbSession, settings: SettingsDep, config: ConfigDep,
) -> dict:
    subject = auth.user.subject_id
    window, items = await _detail(scope_id, request, session, config, settings.actor_id, subject, writing=True)
    allowed = any(
        entry["message_id"] == message_id and entry["can_forget"]
        for item in items if item["revision"] == revision for entry in item["evidence"]
    )
    if not allowed:
        raise not_found("这条依据已不可用")
    source = await session.get(Message, message_id, with_for_update=True, populate_existing=True)
    if not source or not source.turn_id or source.window_id != window.id or source.sender_subject_id not in (None, subject):
        raise not_found("这条依据已不可用")
    await apply_source_forget(
        session, subject_id=subject, message_id=source.id, window_id=window.id,
        turn_id=source.turn_id, forgotten_at=utcnow(),
    )
    return {"ok": True}
