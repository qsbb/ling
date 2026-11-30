"""平台能力差异矩阵与情绪联动表情包管理 API 路由。

挂载于 ``/v1`` 前缀下：
- ``GET /v1/platform-capabilities``：查看全部接入平台能力差异矩阵（需登录）
- ``GET /v1/stickers``：查看当前表情包列表、发送频率策略、情绪标签与平台能力（需登录）
- ``POST /v1/stickers``：新增表情包（需 owner）
- ``PATCH /v1/stickers/policy``：更新表情包发送频率策略（需 owner）
- ``DELETE /v1/stickers/{sticker_id}``：删除指定表情包（需 owner，不存在返回 404）
"""

from __future__ import annotations

import base64
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import ConfigDep, CurrentAuth, DbSession, RouterDep, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.capabilities.platform_matrix import list_platform_capabilities
from ling.contracts.v1 import ErrorCode
from ling.domains.media.describe import MediaDescribeError, MediaDescriber
from ling.domains.media.service import MediaEvidenceService
from ling.domains.media.stickers import (
    EMOTION_TAGS,
    MAX_STICKER_BYTES,
    StickerEntry,
    StickerStore,
    auto_tag_stickers,
)
from ling.ports.model import ModelError

router = APIRouter(tags=["stickers"])


class StickerCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    emotion: str = Field(default="", max_length=32)
    image_url: str = Field(min_length=1)
    mime_type: str = Field(default="image/png", min_length=1, max_length=64)


class StickerPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frequency: str = Field(min_length=1, max_length=32)


class StickerEmotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    emotion: str = Field(min_length=1, max_length=32)


def _store(settings: SettingsDep) -> StickerStore:
    return StickerStore(settings.data_dir / "stickers.json")


@router.get("/platform-capabilities")
async def get_platform_capabilities_route(_auth: CurrentAuth) -> dict[str, Any]:
    return {"platforms": list_platform_capabilities()}


@router.get("/stickers")
async def list_stickers_route(
    _auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    state = _store(settings).list_state()
    return {
        "frequency": state["frequency"],
        "items": state["items"],
        "emotion_tags": list(EMOTION_TAGS),
        "platforms": list_platform_capabilities(),
    }


@router.post("/stickers", status_code=201)
async def create_sticker_route(
    body: StickerCreateRequest,
    _auth: OwnerAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    store = _store(settings)
    try:
        record = store.add_sticker(
            label=body.label,
            emotion=body.emotion,
            image_url=body.image_url,
            mime_type=body.mime_type,
            manual_edited=bool(body.emotion.strip()),
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    return {"item": record.to_dict()}


@router.patch("/stickers/{sticker_id}/emotion")
async def update_sticker_emotion(
    sticker_id: str, body: StickerEmotionRequest, _auth: OwnerWrite, settings: SettingsDep,
) -> dict[str, Any]:
    try:
        item = _store(settings).update_sticker_emotion(sticker_id, body.emotion)
    except KeyError:
        raise not_found("表情包不存在") from None
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    return {"item": item.to_dict()}


@router.post("/stickers/auto-tag")
async def classify_stickers(
    _auth: OwnerWriteAction, settings: SettingsDep, config: ConfigDep, router_: RouterDep,
    session: DbSession,
) -> dict[str, Any]:
    effective = await config.effective()
    if effective.test_mode or not effective.resolve_profile("perception.vision").enabled:
        raise LingError(ErrorCode.config_invalid, "请配置视觉模型并关闭测试模式", status_code=409)

    async def no_fetch(_: str) -> tuple[bytes, str]:
        raise ValueError("自动分类只接受已上传的图片")

    classifier = MediaDescriber(
        router=router_, config_reader=config, fetch_media=no_fetch,
        service=MediaEvidenceService(session, actor_id=settings.actor_id),
    )

    async def classify(record: StickerEntry) -> str | None:
        header, _, data = record.image_url.partition(",")
        if not header.lower().startswith("data:image/") or not header.lower().endswith(";base64"):
            return None
        try:
            raw = base64.b64decode(data, validate=True)
            if not raw or len(raw) > MAX_STICKER_BYTES:
                return None
            return await classifier.classify_sticker(raw, header[5:-7].lower(), EMOTION_TAGS)
        except (ValueError, MediaDescribeError, ModelError):
            return None

    return await auto_tag_stickers(_store(settings), classify)


@router.patch("/stickers/policy")
async def update_sticker_policy_route(
    body: StickerPolicyRequest,
    _auth: OwnerAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    store = _store(settings)
    try:
        frequency = store.set_frequency(body.frequency)
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    return {"frequency": frequency}


@router.delete("/stickers/{sticker_id}")
async def delete_sticker_route(
    sticker_id: str,
    _auth: OwnerAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    deleted = _store(settings).delete_sticker(sticker_id)
    if not deleted:
        raise not_found("表情包不存在")
    return {"deleted": True, "sticker_id": sticker_id}
