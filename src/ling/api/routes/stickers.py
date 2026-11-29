"""平台能力差异矩阵与情绪联动表情包管理 API 路由。

挂载于 ``/v1`` 前缀下：
- ``GET /v1/platform-capabilities``：查看全部接入平台能力差异矩阵（需登录）
- ``GET /v1/stickers``：查看当前表情包列表、发送频率策略、情绪标签与平台能力（需登录）
- ``POST /v1/stickers``：新增表情包（需 owner）
- ``PATCH /v1/stickers/policy``：更新表情包发送频率策略（需 owner）
- ``DELETE /v1/stickers/{sticker_id}``：删除指定表情包（需 owner，不存在返回 404）
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import CurrentAuth, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth
from ling.capabilities.platform_matrix import list_platform_capabilities
from ling.contracts.v1 import ErrorCode
from ling.domains.media.stickers import EMOTION_TAGS, StickerStore

router = APIRouter(tags=["stickers"])


class StickerCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    emotion: str = Field(min_length=1, max_length=32)
    image_url: str = Field(min_length=1)
    mime_type: str = Field(default="image/png", min_length=1, max_length=64)


class StickerPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frequency: str = Field(min_length=1, max_length=32)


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
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    return {"item": record.to_dict()}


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
