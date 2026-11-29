"""角色日记、现实位置与天气感知、模拟拍照/创作分享与共同陪伴 API 路由。

挂载于 ``/v1`` 前缀下：
- ``GET /v1/world/reality`` & ``PUT /v1/world/reality``
- ``GET /v1/world/diary`` & ``POST /v1/world/diary`` & ``DELETE /v1/world/diary/{entry_id}``
- ``GET /v1/world/creative`` & ``POST /v1/world/creative`` & ``POST /v1/world/creative/{draft_id}/share``
- ``GET /v1/world/together``
"""

from __future__ import annotations

from typing import Any, Literal

import httpx
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import CurrentAuth, SettingsDep
from ling.api.errors import LingError, not_found
from ling.capabilities.creative_actions import (
    CREATIVE_DRAFTS_FILENAME,
    OPTIONAL_CREATIVE_ACTIONS,
    CreativeStudioStore,
    plan_share_delivery,
)
from ling.capabilities.together import TogetherService, TogetherSession
from ling.contracts.v1 import ErrorCode
from ling.domains.world.diary import DIARY_FILENAME, DiaryStore
from ling.domains.world.reality import (
    REALITY_FILENAME,
    LocationConfig,
    RealityService,
    RealityStore,
    render_reality_prompt_block,
)
from ling.infra.db import session_scope

router = APIRouter(tags=["world_extras"])


class RealityUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    city: str = Field(default="", max_length=80)
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    enabled: bool = False


class DiaryCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=4000)
    mood: str = Field(default="calm", min_length=1, max_length=32)
    weather_note: str | None = Field(default=None, max_length=200)
    date: str | None = Field(default=None, max_length=32)
    source_activity_ids: list[str] = Field(default_factory=list)


class CreativeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["photo_share", "creative_sketch"]
    caption: str = Field(min_length=1, max_length=1000)
    image_prompt: str = Field(default="", max_length=2000)
    image_url: str | None = Field(default=None, max_length=2048)


class CreativeShareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str = Field(min_length=1, max_length=64)
    dnd_active: bool = False
    daily_remaining: int = Field(default=3, ge=0, le=100)


def _require_owner(auth: CurrentAuth) -> None:
    if auth.user.role != "owner":
        raise LingError(ErrorCode.forbidden, "此操作仅限 owner 执行", status_code=403)


def _diary_store(settings: SettingsDep) -> DiaryStore:
    return DiaryStore(settings.data_dir / DIARY_FILENAME)


def _reality_store(settings: SettingsDep) -> RealityStore:
    return RealityStore(settings.data_dir / REALITY_FILENAME)


def _creative_store(settings: SettingsDep) -> CreativeStudioStore:
    return CreativeStudioStore(settings.data_dir / CREATIVE_DRAFTS_FILENAME)


def _get_reality_transport(request: Request) -> httpx.AsyncBaseTransport | None:
    # Starlette State 的 __getattr__ 在缺键时会直接抛 AttributeError，不用 getattr(..., None)。
    try:
        transport = request.app.state.reality_transport
    except AttributeError:
        return None
    return transport if isinstance(transport, httpx.AsyncBaseTransport) else None


def _serialize_together_session(session: TogetherSession) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "kind": session.kind,
        "title": session.title,
        "host_subject_id": session.host_subject_id,
        "participants": [
            {
                "subject_id": participant.subject_id,
                "display_name": participant.display_name,
                "joined_at": participant.joined_at.isoformat() if participant.joined_at else None,
            }
            for participant in session.participants
        ],
        "progress": dict(session.progress or {}),
        "state": session.state,
        "created_at": session.created_at.isoformat() if session.created_at else None,
        "updated_at": session.updated_at.isoformat() if session.updated_at else None,
    }


@router.get("/world/reality")
async def get_world_reality_route(
    _auth: CurrentAuth,
    settings: SettingsDep,
    request: Request,
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    service = RealityService(
        _reality_store(settings),
        transport=_get_reality_transport(request),
    )
    location = service.get_location()
    weather = await service.get_weather(force_refresh=refresh)
    return {
        "location": location.to_dict(),
        "weather": weather.to_dict(),
        "prompt_block": render_reality_prompt_block(weather),
    }


@router.put("/world/reality")
async def update_world_reality_route(
    body: RealityUpdateRequest,
    auth: CurrentAuth,
    settings: SettingsDep,
    request: Request,
) -> dict[str, Any]:
    _require_owner(auth)
    service = RealityService(
        _reality_store(settings),
        transport=_get_reality_transport(request),
    )
    try:
        location = service.update_location(
            LocationConfig(
                city=body.city,
                latitude=body.latitude,
                longitude=body.longitude,
                enabled=body.enabled,
            )
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    weather = await service.get_weather(force_refresh=True)
    return {
        "location": location.to_dict(),
        "weather": weather.to_dict(),
        "prompt_block": render_reality_prompt_block(weather),
    }


@router.get("/world/diary")
async def list_world_diary_route(
    _auth: CurrentAuth,
    settings: SettingsDep,
    limit: int = Query(default=30, ge=1, le=200),
) -> dict[str, Any]:
    entries = _diary_store(settings).list_entries(limit=limit)
    return {"entries": [entry.to_dict() for entry in entries]}


@router.post("/world/diary", status_code=201)
async def create_world_diary_route(
    body: DiaryCreateRequest,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _require_owner(auth)
    try:
        entry = _diary_store(settings).add_entry(
            title=body.title,
            content=body.content,
            mood=body.mood,
            weather_note=body.weather_note,
            date_str=body.date,
            source_activity_ids=body.source_activity_ids,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    return {"entry": entry.to_dict()}


@router.delete("/world/diary/{entry_id}")
async def delete_world_diary_route(
    entry_id: str,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _require_owner(auth)
    deleted = _diary_store(settings).delete_entry(entry_id)
    if not deleted:
        raise not_found("日记不存在")
    return {"deleted": True, "entry_id": entry_id}


@router.get("/world/creative")
async def list_world_creative_route(
    _auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    drafts = _creative_store(settings).list_drafts()
    return {
        "drafts": [draft.to_dict() for draft in drafts],
        "optional_actions": list(OPTIONAL_CREATIVE_ACTIONS),
    }


@router.post("/world/creative", status_code=201)
async def create_world_creative_route(
    body: CreativeCreateRequest,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _require_owner(auth)
    try:
        draft = _creative_store(settings).create_draft(
            kind=body.kind,
            caption=body.caption,
            image_prompt=body.image_prompt,
            image_url=body.image_url,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    return {"draft": draft.to_dict()}


@router.post("/world/creative/{draft_id}/share")
async def share_world_creative_route(
    draft_id: str,
    body: CreativeShareRequest,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _require_owner(auth)
    store = _creative_store(settings)
    draft = store.get_draft(draft_id)
    if draft is None:
        raise not_found("创作草稿不存在")

    plan = plan_share_delivery(
        draft,
        channel=body.channel,
        dnd_active=body.dnd_active,
        daily_remaining=body.daily_remaining,
    )
    decision_to_state = {
        "share_with_image": "shared",
        "text_only_share": "text_only_shared",
        "skipped": "skipped",
    }
    next_state = decision_to_state.get(str(plan.get("decision")), "skipped")
    updated = store.update_draft(
        draft_id,
        state=next_state,
        target_channel=str(plan.get("channel") or body.channel),
        note=str(plan.get("reason") or ""),
    )
    if updated is None:
        raise not_found("创作草稿不存在")
    return {"plan": plan, "draft": updated.to_dict()}


@router.get("/world/together")
async def list_world_together_route(_auth: CurrentAuth) -> dict[str, Any]:
    """读取当前活跃共处会话；数据库未就绪或异常时安全返回空列表。"""
    try:
        async with session_scope() as session:
            sessions = await TogetherService(session).list_sessions(limit=50)
    except Exception:  # noqa: BLE001
        return {"sessions": []}
    active = [item for item in sessions if item.state != "ended"]
    return {"sessions": [_serialize_together_session(item) for item in active]}
