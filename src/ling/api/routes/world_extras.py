"""角色日记、现实位置与天气感知、模拟拍照/创作分享与共同陪伴 API 路由。

挂载于 ``/v1`` 前缀下：
- ``GET /v1/world/reality`` & ``PUT /v1/world/reality``
- ``GET /v1/world/diary`` & ``POST /v1/world/diary`` & ``DELETE /v1/world/diary/{entry_id}``
- ``GET /v1/world/creative`` & ``POST /v1/world/creative`` & ``POST /v1/world/creative/{draft_id}/share``
- ``GET /v1/world/together``
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import ConfigDep, CurrentAuth, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.capabilities.creative_actions import (
    CREATIVE_DRAFTS_FILENAME,
    OPTIONAL_CREATIVE_ACTIONS,
    CreativeDraft,
    CreativeStudioStore,
    plan_share_delivery,
)
from ling.capabilities.image_executor import ImageProviderEndpoint, execute_creative_image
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
from ling.domains.world.wardrobe import (
    OutfitFormality,
    OutfitItem,
    WardrobeStore,
    WeatherSuitability,
    select_or_get_daily_outfit,
)
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.kernel import activity_creative
from ling.ports.model import ProviderKind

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


class CreativeImageTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=200)


class CreativeImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targets: list[CreativeImageTarget] = Field(min_length=1, max_length=2)


class WardrobeItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    description_zh: str = Field(min_length=1, max_length=500)
    prompt_tags_en: str = Field(min_length=1, max_length=500)
    weather_suitability: list[WeatherSuitability] = Field(default=["any"], max_length=6)
    formality: OutfitFormality = "casual"


@router.get("/world/wardrobe")
async def list_wardrobe(_auth: OwnerAuth, settings: SettingsDep) -> dict[str, Any]:
    return {"items": [item.to_dict() for item in WardrobeStore(settings.data_dir).list_items()]}


@router.put("/world/wardrobe/{outfit_id}")
async def save_wardrobe_item(
    outfit_id: str, body: WardrobeItemRequest, _auth: OwnerWrite, settings: SettingsDep,
) -> dict[str, Any]:
    try:
        if len(outfit_id) > 64:
            raise ValueError("衣橱条目标识不能超过 64 个字符")
        item = WardrobeStore(settings.data_dir).upsert_item(OutfitItem(outfit_id=outfit_id, **body.model_dump()))
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    return {"item": item.to_dict()}


@router.delete("/world/wardrobe/{outfit_id}")
async def delete_wardrobe_item(outfit_id: str, _auth: OwnerWriteAction, settings: SettingsDep) -> dict[str, bool]:
    if not WardrobeStore(settings.data_dir).remove_item(outfit_id):
        raise not_found("衣橱条目不存在")
    return {"deleted": True}


def _generated_image_ref(value: str | None) -> str | None:
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        try:
            url = urlsplit(value)
            return value if url.hostname and not (url.username or url.password) else None
        except ValueError:
            return None
    if len(value) > 14_000_000:
        return None
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return f"data:image/png;base64,{value}"
    if data.startswith(b"\xff\xd8\xff"):
        return f"data:image/jpeg;base64,{value}"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return f"data:image/webp;base64,{value}"
    return None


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


async def _private_drafts(auth: CurrentAuth, settings: SettingsDep):
    if auth.user.role != "owner":
        return []
    async with session_scope() as db:
        return await activity_creative.lookup(db, settings.actor_id)


async def _read_draft(store: CreativeStudioStore, settings: SettingsDep, draft_id: str) -> CreativeDraft:
    if draft_id != draft_id.strip():
        raise not_found("创作草稿不存在")
    draft = store.get_draft(draft_id)
    if draft_id.startswith(activity_creative.PREFIX):
        async with session_scope() as db:
            records = await activity_creative.lookup(db, settings.actor_id, draft_id)
        if not records:
            raise not_found("创作草稿不存在")
        return _with_receipt(records[0][0], draft)
    if not draft:
        raise not_found("创作草稿不存在")
    return draft


def _with_receipt(source: CreativeDraft, receipt: CreativeDraft | None) -> CreativeDraft:
    if receipt and (receipt.kind, receipt.caption, receipt.image_prompt) == (
        source.kind, source.caption, source.image_prompt,
    ):
        return receipt
    return source


@router.get("/world/creative")
async def list_world_creative_route(
    settings: SettingsDep,
    private: list[tuple[CreativeDraft, activity_creative.Slot]] = Depends(_private_drafts),
) -> dict[str, Any]:
    drafts = _creative_store(settings).list_drafts()
    # A cached image result alone is never authority to disclose a private draft.
    receipts = {d.draft_id: d for d in drafts if d.draft_id.startswith(activity_creative.PREFIX)}
    items = [d.to_dict() for d in drafts if d.draft_id not in receipts]
    for source, slot in private:
        draft = _with_receipt(source, receipts.get(source.draft_id))
        items.append({**draft.to_dict(), "origin": {
            "activity_id": source.draft_id.removeprefix(activity_creative.PREFIX),
            "segment_id": slot.segment.id, "title": slot.segment.title,
            "start_at": slot.segment.start_at.isoformat(), "revision": slot.plan.revision,
        }})
    items.sort(key=lambda item: item["created_at"], reverse=True)
    return {
        "drafts": items,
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


@router.post("/world/creative/{draft_id}/generate")
async def generate_world_creative_route(
    draft_id: str,
    body: CreativeImageRequest,
    auth: OwnerWrite,
    settings: SettingsDep,
    config: ConfigDep,
    request: Request,
) -> dict[str, Any]:
    store = _creative_store(settings)
    draft = await _read_draft(store, settings, draft_id)
    effective = await config.effective()
    if not draft.image_prompt or effective.test_mode:
        raise LingError(ErrorCode.invalid_request, "需要生图提示词并关闭测试模式", status_code=422)
    endpoints: list[ImageProviderEndpoint] = []
    for target in body.targets:
        provider = effective.providers.get(target.provider_id)
        if (
            provider is None or provider.kind != ProviderKind.openai_compatible.value
            or not provider.base_url or not provider.enabled
            or not any(model.model_id == target.model_id and model.enabled for model in provider.models)
        ):
            raise LingError(ErrorCode.invalid_request, "请选择已启用的兼容供应商及已保存模型", status_code=422)
        if any(endpoint.name == target.provider_id and endpoint.model == target.model_id for endpoint in endpoints):
            raise LingError(ErrorCode.invalid_request, "主备生图目标不能重复", status_code=422)
        endpoints.append(ImageProviderEndpoint(
            provider.provider_id, provider.base_url, await config.read_secret(provider.provider_id) or "",
            target.model_id, min(provider.timeout_seconds, 120) if provider.timeout_seconds > 0 else 120,
        ))

    from zoneinfo import ZoneInfo

    from ling.settings.user_preferences import load_user_timezone

    async with session_scope() as session:
        zone, _ = await load_user_timezone(
            session, subject_id=auth.user.subject_id, env=settings.user_timezone,
        )
    outfit = select_or_get_daily_outfit(
        WardrobeStore(settings.data_dir), actor_id=settings.actor_id,
        date_str=utcnow().astimezone(ZoneInfo(zone)).date().isoformat(),
    )
    source = await _read_draft(store, settings, draft_id) if draft_id.startswith(activity_creative.PREFIX) else None
    draft, claimed = store.claim_generation(draft_id, source=source)
    if draft is None:
        raise not_found("创作草稿不存在")
    if not claimed:
        raise LingError(
            ErrorCode.conflict, "此草稿已生成或已有一笔生成请求需核对",
            status_code=409, detail=draft.generation_state,
        )
    error: str | None
    try:
        result = await execute_creative_image(
            draft.image_prompt, endpoints, outfit_tags=outfit.prompt_tags_en if outfit else "",
            transport=getattr(request.app.state, "creative_image_transport", None),
        )
        image_url = _generated_image_ref(result.image_url_or_b64) if result.ok else None
    except asyncio.CancelledError:
        store.finish_generation(draft_id, status="uncertain", error="cancelled", image_url=None, recipe={})
        raise
    except Exception:
        image_url = None
        error, recipe = "unknown_result", {}
    else:
        error = None if image_url else (result.error_code or "invalid_image_payload")
        recipe = result.recipe_metadata
    status = "ready" if image_url else (
        "rejected" if error in {"connect_error", "http_400", "http_401", "http_403", "http_429"}
        else "uncertain"
    )
    updated = store.finish_generation(draft_id, status=status, error=error, image_url=image_url, recipe=recipe)
    return {"draft": updated.to_dict()}


@router.post("/world/creative/{draft_id}/share")
async def share_world_creative_route(
    draft_id: str,
    body: CreativeShareRequest,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _require_owner(auth)
    store = _creative_store(settings)
    draft = await _read_draft(store, settings, draft_id)

    plan = plan_share_delivery(
        draft,
        channel=body.channel,
        dnd_active=body.dnd_active,
        daily_remaining=body.daily_remaining,
    )
    return {"plan": plan, "draft": draft.to_dict()}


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
