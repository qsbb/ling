"""Owner-facing drafts, document conversion and publication of persona profiles."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from typing import Annotated

from fastapi import APIRouter, File, Form, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import AuthContext, ConfigDep, DbSession, RouterDep, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction, OwnerWriteUpload
from ling.api.routes.role_inheritance import _complete, _consent, _model, _problem
from ling.contracts.v1 import ErrorCode
from ling.domains.media.feed import FeedCandidate, rank_candidates
from ling.domains.persona.profile import (
    Audience,
    PersonaProfile,
    ProfileEntry,
    Purpose,
    TopicName,
    fit_entries,
    media_material,
    topic_preferences,
    visible_entries,
    without_replacements,
)
from ling.domains.persona.profile_import import (
    MAX_DOCUMENT_BYTES,
    analyze_parts,
    document_focus,
    document_parts,
    document_text,
)
from ling.domains.persona.profile_store import ProfileAuthor, ProfileError, ProfileStore
from ling.domains.persona.service import (
    PersonaConflictError,
    PersonaNotFoundError,
    PersonaService,
    empty_persona_view,
    view_is_empty,
)
from ling.domains.role_inheritance.extraction import MAX_MIXED_SOURCE, InheritanceError
from ling.infra.models import PersonaProfileDraft, utcnow
from ling.infra.security import new_id

router = APIRouter(prefix="/persona-profiles")

_ERRORS = {
    "profile_not_found": (404, "找不到人设草稿或修订"),
    "profile_name_required": (422, "先填写人设显示名"),
    "profile_draft_changed": (409, "草稿已有更新，请刷新后重试"),
    "profile_base_changed": (409, "发布的人设已有新修订，请从新版另建草稿"),
    "profile_source_changed": (409, "续跑需使用同一份文档和同一人物，可另建草稿导入新材料"),
    "profile_focus_required": (422, "无法确定唯一人物，请填写要导入的角色名"),
}


def _error(code: str) -> LingError:
    status, message = _ERRORS[code]
    return LingError(
        {404: ErrorCode.not_found, 409: ErrorCode.conflict, 422: ErrorCode.invalid_request}[status],
        message, status_code=status, detail=code,
    )


def _store(session: DbSession, auth: AuthContext, settings: SettingsDep) -> ProfileStore:
    return ProfileStore(session, ProfileAuthor(settings.actor_id, auth.user.id, auth.user.subject_id))


def _summary(row: PersonaProfileDraft) -> dict:
    return {
        "id": row.id, "persona_id": row.persona_id, "display_name": row.display_name,
        "base_revision": row.base_revision, "revision": row.revision,
        "published_revision": row.published_revision, "updated_at": row.updated_at,
    }


def _detail(row: PersonaProfileDraft) -> dict:
    return {**_summary(row), "profile": row.profile, "import_state": row.import_state}


class DraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: str | None = Field(default=None, min_length=1, max_length=64)
    display_name: str = Field(default="", max_length=64)


class RevisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)


class DraftSave(RevisionInput):
    display_name: str = Field(max_length=64)
    profile: PersonaProfile


class PreviewInput(RevisionInput):
    purpose: Purpose
    audience: Audience
    message: str = Field(default="", max_length=2000)
    situation: str = Field(default="", max_length=2000)
    model_ref: str = Field(default="", max_length=64)
    allow_model_transfer: bool = False
    candidate_topics: tuple[TopicName, ...] = Field(default=(), max_length=12)


@router.get("/drafts")
async def drafts(auth: OwnerAuth, settings: SettingsDep, session: DbSession) -> list[dict]:
    return [_summary(row) for row in await _store(session, auth, settings).list()]


@router.post("/drafts", status_code=201)
async def create_draft(body: DraftCreate, auth: OwnerWrite, settings: SettingsDep, session: DbSession) -> dict:
    try:
        row = await _store(session, auth, settings).create(
            draft_id=new_id("pdraft"), persona_id=body.persona_id, display_name=body.display_name,
        )
    except PersonaNotFoundError as exc:
        raise _error("profile_not_found") from exc
    except ProfileError as exc:
        raise _error(exc.code) from exc
    return _detail(row)


@router.get("/drafts/{draft_id}")
async def draft(draft_id: str, auth: OwnerAuth, settings: SettingsDep, session: DbSession) -> dict:
    try:
        return _detail(await _store(session, auth, settings).get(draft_id))
    except ProfileError as exc:
        raise _error(exc.code) from exc


@router.put("/drafts/{draft_id}")
async def save_draft(
    draft_id: str, body: DraftSave, auth: OwnerWrite, settings: SettingsDep, session: DbSession,
) -> dict:
    store = _store(session, auth, settings)
    try:
        row = await store.get(draft_id, lock=True)
        store.save(
            row, expected_revision=body.expected_revision, profile=body.profile, display_name=body.display_name,
        )
    except ProfileError as exc:
        raise _error(exc.code) from exc
    return _detail(row)


@router.post("/drafts/{draft_id}/publish")
async def publish(
    draft_id: str, body: RevisionInput, auth: OwnerWrite, settings: SettingsDep, session: DbSession,
) -> dict:
    try:
        persona_id, revision = await _store(session, auth, settings).publish(draft_id, body.expected_revision)
    except PersonaNotFoundError as exc:
        raise _error("profile_not_found") from exc
    except PersonaConflictError as exc:
        raise _error("profile_base_changed") from exc
    except ProfileError as exc:
        raise _error(exc.code) from exc
    return {"persona_id": persona_id, "revision": revision}


@router.delete("/drafts/{draft_id}", status_code=204)
async def withdraw(draft_id: str, auth: OwnerWriteAction, settings: SettingsDep, session: DbSession) -> Response:
    try:
        await _store(session, auth, settings).withdraw(draft_id)
    except ProfileError as exc:
        raise _error(exc.code) from exc
    return Response(status_code=204)


@router.get("/{persona_id}/versions")
async def versions(persona_id: str, auth: OwnerAuth, settings: SettingsDep, session: DbSession) -> list[dict]:
    store = _store(session, auth, settings)
    try:
        rows = await store.versions(persona_id)
    except PersonaNotFoundError as exc:
        raise _error("profile_not_found") from exc
    sources = await store.source_drafts(persona_id, [row.revision for row in rows])
    return [
        {
            "revision": row.revision, "display_name": row.display_name, "created_at": row.created_at,
            "source_draft_id": sources.get(row.revision),
        }
        for row in rows
    ]


@router.post("/{persona_id}/versions/{revision}/restore")
async def restore(
    persona_id: str, revision: int, body: RevisionInput,
    auth: OwnerWrite, settings: SettingsDep, session: DbSession,
) -> dict:
    try:
        view = await _store(session, auth, settings).restore(
            persona_id, revision=revision, expected_revision=body.expected_revision,
        )
    except PersonaConflictError as exc:
        raise _error("profile_base_changed") from exc
    except ProfileError as exc:
        raise _error(exc.code) from exc
    return {"persona_id": view.persona_id, "revision": view.revision}


@router.post("/drafts/{draft_id}/preview")
async def preview(
    draft_id: str, body: PreviewInput, auth: OwnerWrite, settings: SettingsDep, session: DbSession,
    config: ConfigDep, models: RouterDep,
) -> dict:
    store = _store(session, auth, settings)
    try:
        row = await store.get(draft_id)
        store.require_editable(row, body.expected_revision)
    except ProfileError as exc:
        raise _error(exc.code) from exc
    profile = await store.active_draft_profile(row)
    base = await PersonaService(session).get_or_none(row.persona_id) if row.persona_id else None
    view = replace(base or empty_persona_view(""), profile=profile)
    visible = visible_entries(profile, purpose=body.purpose, audience=body.audience)
    expression = body.purpose in {"dialogue", "proactive"}
    eligible = tuple(e for e in visible if expression or not e.expression_only)
    if body.purpose == "media":
        text, entries = media_material(profile, view.traits.get("interests"), audience=body.audience)
    else:
        text, entries = fit_entries(eligible)
    scenario = body.audience if body.purpose == "dialogue" and body.audience in {"private", "group"} else None
    profile_text = view.decision_context(
        scenario, purpose=body.purpose, audience=body.audience, decision=False,
    ) if expression else text
    comparison = {}
    if body.purpose == "dialogue" and scenario:
        if not view_is_empty(view, profile_text=text, entries=visible) and (
            guidance := view.dialogue_guidance(entries, group=scenario == "group")
        ):
            profile_text = f"{profile_text}\n\n{guidance}"
        choices = ("group_unaddressed", "group_mentioned") if scenario == "group" else ("private",)
        comparison = {key: view.decision_context(key, audience=body.audience) for key in choices}
    counts = {
        "filtered": len(profile.entries) - len(visible),
        "expression_only": sum(e.expression_only for e in visible),
        "omitted": len(eligible) - len(entries),
        "unmatched": without_replacements(view.system_prompt, visible)[1],
    }
    topics = topic_preferences(
        profile, base.traits.get("interests") if base else None, audience=body.audience,
    ) if body.purpose == "media" else ()
    candidates = [
        FeedCandidate(str(i), topic, (topic,)) for i, topic in enumerate(body.candidate_topics)
    ] if body.purpose == "media" else []
    response = {
        "revision": row.revision,
        "entries": entries,
        "omitted_entry_ids": [entry.id for entry in eligible if entry not in entries],
        "profile_text": profile_text,
        "decision_text": comparison,
        "counts": counts,
        "topics": topics,
        "ranking": [asdict(item) for item in rank_candidates(candidates, topics)],
        "reply": "",
    }
    if body.message.strip() and body.purpose in {"dialogue", "proactive"}:
        effective = await config.effective()
        info, model = _model(effective, "trial")
        _consent(info, body.model_ref, allow_transfer=body.allow_model_transfer)
        # Keep both author-supplied inputs in user data, outside the profile.
        # A trial never resolves a real participant or reads conversation history.
        instruction = "这是隔离的人设试用。结合角色设定和输入场景自然回应。"
        message = body.message
        if scenario and body.situation.strip():
            audience_label = "群聊" if scenario == "group" else "私聊"
            instruction += (
                f"这次模拟{audience_label}。「试用情境」是作者虚构的背景，分清人物和各自的状态。"
                "只回应「对方来信」。"
            )
            message = json.dumps({"试用情境": body.situation.strip(), "对方来信": message}, ensure_ascii=False)
        await session.commit()
        try:
            reply = await _complete(
                models, effective, model,
                instruction
                + "只写会说出口的话。若决定暂不开口，只返回 <<等待>>。试用不会执行动作或发消息。\n\n"
                + profile_text,
                message,
            )
            if reply.strip() == "<<等待>>":
                response["waiting"] = True
            else:
                response["reply"] = reply
        except InheritanceError as exc:
            raise _problem(exc.code) from exc
        try:
            latest = await store.get(draft_id)
            store.require_editable(latest, body.expected_revision)
            if await store.active_draft_profile(latest) != profile:
                raise ProfileError("profile_draft_changed")
        except ProfileError as exc:
            raise _error(exc.code) from exc
    return response


@router.post("/drafts/{draft_id}/import")
async def import_document(
    draft_id: str, auth: OwnerWriteUpload, settings: SettingsDep, session: DbSession, config: ConfigDep,
    models: RouterDep,
    expected_revision: Annotated[int, Form(ge=1)],
    model_ref: Annotated[str, Form(max_length=64)],
    focus: Annotated[str, Form(max_length=96)] = "",
    text: Annotated[str, Form(max_length=MAX_MIXED_SOURCE)] = "",
    allow_model_transfer: Annotated[bool, Form()] = False,
    file: Annotated[UploadFile | None, File()] = None,
) -> dict:
    store = _store(session, auth, settings)
    try:
        row = await store.get(draft_id)
        store.require_editable(row, expected_revision)
        if file is not None:
            if text.strip():
                raise InheritanceError("invalid_source")
            text = document_text(await file.read(MAX_DOCUMENT_BYTES + 1), file.filename or "")
        parts = document_parts(text)
        digest = hashlib.sha256(text.encode()).hexdigest()
        previous = row.import_state
        name = focus.strip() or previous.get("focus", "")
        if previous and (previous["digest"] != digest or (previous.get("focus") and previous["focus"] != name)):
            raise ProfileError("profile_source_changed")
        effective = await config.effective()
        info, model = _model(effective, "extract")
        _consent(info, model_ref, allow_transfer=allow_model_transfer)
        await session.commit()

        async def complete(system: str, message: str) -> str:
            return await _complete(models, effective, model, system, message)

        if not name:
            name, discovery = await document_focus(parts, complete, previous)
            if not name:
                row = await store.get(draft_id, lock=True)
                store.require_editable(row, expected_revision)
                row.import_state = {**discovery, "digest": digest, "focus": "", "needs_focus": True}
                row.revision += 1
                row.updated_at = utcnow()
                return _detail(row)
        result = await analyze_parts(
            parts=parts, focus=name, source_id=draft_id, previous=previous, complete=complete,
        )
        row = await store.get(draft_id, lock=True)
        store.require_editable(row, expected_revision)
        profile = PersonaProfile.model_validate(row.profile)
        filled = {entry.id for entry in profile.entries}
        def meaning(entry: ProfileEntry) -> tuple:
            return (entry.text, entry.condition, entry.kind, entry.section, entry.topic,
                    entry.purposes, entry.audience, entry.source_private, entry.replaces)

        existing = {meaning(entry) for entry in profile.entries}
        entries = list(profile.entries)
        budget = sum(len(entry.text) + len(entry.condition) for entry in entries)
        for key, candidate in result["candidates"].items():
            if key in previous.get("candidates", {}) or not candidate["prefill"] or key in filled:
                continue
            entry = ProfileEntry.model_validate(candidate["entry"])
            if meaning(entry) in existing or len(entries) == 96 or budget + len(entry.text) + len(entry.condition) > 64_000:
                continue
            entries.append(entry)
            existing.add(meaning(entry))
            budget += len(entry.text) + len(entry.condition)
        row.profile = profile.model_copy(update={"entries": tuple(entries)}).model_dump(mode="json")
        row.import_state = {**result, "digest": digest, "focus": name}
        row.display_name = row.display_name or name[:64]
        row.revision += 1
        row.updated_at = utcnow()
    except ProfileError as exc:
        raise _error(exc.code) from exc
    except InheritanceError as exc:
        raise (_error(exc.code) if exc.code in _ERRORS else _problem(exc.code)) from exc
    return _detail(row)
