"""Owner-only visual identity, wardrobe and an explicit per-generation selection."""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Response
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.contracts.v1 import ErrorCode
from ling.domains.persona.current import effective_persona_id
from ling.domains.world.wardrobe import (
    DailyOutfit,
    OutfitFormality,
    OutfitItem,
    WardrobeStore,
    WeatherSuitability,
    select_or_get_daily_outfit,
)
from ling.infra.models import Persona, PersonaAppearanceRow, utcnow
from ling.settings.user_preferences import load_user_timezone

router = APIRouter()
MAX_UPLOAD = 5 * 1024 * 1024


class AppearanceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0)
    character_prompt: str = Field(max_length=2000)
    reference_image: str | None = Field(default=None, max_length=7_000_000)


class ImageSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    signature: str = Field(default="", max_length=64)
    config_revision: int | None = Field(default=None, ge=0)
    use_prompt: bool = False
    use_reference: bool = False
    use_outfit: bool = False


class WearInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: str = Field(min_length=10, max_length=10)
    outfit_id: str | None = Field(max_length=64)


def _changed() -> LingError:
    return LingError(ErrorCode.conflict, "人设或穿搭已变化，请刷新后重新选择。", status_code=409)


def _decode(value: str) -> bytes:
    try:
        prefix, data = value.split(",", 1)
        raw = base64.b64decode(data, validate=True)
        if len(raw) > MAX_UPLOAD:
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as image:
            if (
                prefix != f"data:{image.get_format_mimetype()};base64"
                or image.width * image.height > 16_000_000 or getattr(image, "is_animated", False)
            ):
                raise ValueError
            # The provider receives just the pixels, without EXIF, GPS or text chunks.
            clean = ImageOps.exif_transpose(image).convert("RGBA")
            clean.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
            clean.info.clear()
            result = io.BytesIO()
            clean.save(result, format="PNG")
            return result.getvalue()
    except (ValueError, OSError, SyntaxError, binascii.Error, Image.DecompressionBombError):
        raise LingError(
            ErrorCode.invalid_request, "请使用 5 MB、1600 万像素以内的 PNG、JPEG 或 WebP 静态图片。",
            status_code=422,
        ) from None


def _visual(row: PersonaAppearanceRow | None) -> dict[str, Any]:
    return {
        "revision": row.revision if row else 0,
        "character_prompt": row.character_prompt if row else "",
        "reference_image": ("data:image/png;base64," + base64.b64encode(row.reference_png).decode("ascii")
                            if row and row.reference_png else None),
    }


@router.get("/personas/{persona_id}/appearance")
async def get_appearance(persona_id: str, _auth: OwnerAuth, session: DbSession, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if not await session.get(Persona, persona_id):
        raise not_found("人设不存在")
    return _visual(await session.get(PersonaAppearanceRow, persona_id))


@router.put("/personas/{persona_id}/appearance")
async def save_appearance(
    persona_id: str, body: AppearanceInput, _auth: OwnerWrite, session: DbSession, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    png = await run_in_threadpool(_decode, body.reference_image) if body.reference_image is not None else None
    if not await session.get(Persona, persona_id, with_for_update=True):
        raise not_found("人设不存在")
    row = await session.get(PersonaAppearanceRow, persona_id)
    if (row.revision if row else 0) != body.revision:
        raise _changed()
    if not row:
        row = PersonaAppearanceRow(persona_id=persona_id)
        session.add(row)
    row.character_prompt = body.character_prompt.strip()
    if "reference_image" in body.model_fields_set:
        row.reference_png = png
    row.revision = body.revision + 1
    await session.flush()
    return _visual(row)


@dataclass(frozen=True)
class Wardrobe:
    store: WardrobeStore
    actor: str
    day: str
    persona_id: str
    name: str
    visual: PersonaAppearanceRow | None
    today: DailyOutfit | None

    def signature(self) -> str:
        # Pin the actual daily snapshot, not just the reusable outfit id.
        fields = [self.persona_id, self.visual.revision if self.visual else 0, self.day,
                  self.today.to_dict() if self.today else None]
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


async def _wardrobe(
    session: AsyncSession, settings: SettingsDep, subject: str, persona_id: str | None = None,
) -> Wardrobe:
    pid = await effective_persona_id(session) if persona_id is None else persona_id
    persona = await session.get(Persona, pid)
    if persona_id is not None and not persona:
        raise not_found("人设不存在")
    visual = await session.get(PersonaAppearanceRow, pid) if persona else None
    zone, _ = await load_user_timezone(session, subject_id=subject, env=settings.user_timezone)
    day = utcnow().astimezone(ZoneInfo(zone)).date().isoformat()
    # The bootstrap persona retains the original wardrobe.json on upgrade.
    path = settings.data_dir
    if pid != settings.persona_id:
        path = path / "wardrobes" / hashlib.sha256(pid.encode()).hexdigest()
    store = WardrobeStore(path)
    today = store.get_daily_outfit(settings.actor_id, day)
    return Wardrobe(store, settings.actor_id, day, pid, persona.display_name if persona else "", visual, today)


async def image_inputs(
    session: AsyncSession, settings: SettingsDep, subject: str, selection: ImageSelection | None,
) -> tuple[str, str, bytes | None]:
    if selection and not (selection.use_prompt or selection.use_reference or selection.use_outfit):
        return "", "", None
    scope = await _wardrobe(session, settings, subject)
    if selection is None:
        # Old clients requested automatic clothing. Never infer permission for a portrait.
        auto = select_or_get_daily_outfit(scope.store, actor_id=scope.actor, date_str=scope.day)
        return auto.prompt_tags_en if auto else "", "", None
    if selection.signature != scope.signature():
        raise _changed()
    prompt = scope.visual.character_prompt if scope.visual else ""
    reference = scope.visual.reference_png if scope.visual else None
    if ((selection.use_reference and not reference) or (selection.use_prompt and not prompt)
            or (selection.use_outfit and not scope.today)):
        raise _changed()
    return (
        scope.today.prompt_tags_en if scope.today and selection.use_outfit else "",
        prompt if selection.use_prompt else "",
        reference if selection.use_reference else None,
    )


@router.get("/world/wardrobe")
async def list_wardrobe(
    auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response, persona_id: str | None = None,
):
    response.headers["Cache-Control"] = "no-store"
    scope = await _wardrobe(session, settings, auth.user.subject_id, persona_id)
    return {
        "items": [item.to_dict() for item in scope.store.list_items()],
        "today": scope.today.to_dict() if scope.today else None,
        "date": scope.day, "persona_id": scope.persona_id, "name": scope.name,
        "signature": scope.signature(), "has_prompt": bool(scope.visual and scope.visual.character_prompt),
        "has_reference": bool(scope.visual and scope.visual.reference_png),
    }


@router.put("/personas/{persona_id}/today-outfit")
async def change_today(
    persona_id: str, body: WearInput, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
):
    scope = await _wardrobe(session, settings, auth.user.subject_id, persona_id)
    if body.date != scope.day:
        raise _changed()
    if body.outfit_id is None:
        scope.store.clear_daily_outfit(scope.actor, scope.day)
        return {"today": None}
    outfit = scope.store.change_daily_outfit(actor_id=scope.actor, date_str=scope.day, outfit_id=body.outfit_id)
    if not outfit:
        raise not_found("衣橱条目不存在")
    return {"today": outfit.to_dict()}


class WardrobeItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    description_zh: str = Field(min_length=1, max_length=500)
    prompt_tags_en: str = Field(min_length=1, max_length=500)
    weather_suitability: list[WeatherSuitability] = Field(default=["any"], max_length=6)
    formality: OutfitFormality = "casual"


@router.put("/world/wardrobe/{outfit_id}")
async def save_wardrobe_item(
    outfit_id: str, body: WardrobeItemRequest, auth: OwnerWrite, settings: SettingsDep,
    session: DbSession, persona_id: str | None = None,
):
    scope = await _wardrobe(session, settings, auth.user.subject_id, persona_id)
    try:
        if len(outfit_id) > 64:
            raise ValueError("衣橱条目标识不能超过 64 个字符")
        item = scope.store.upsert_item(OutfitItem(outfit_id=outfit_id, **body.model_dump()))
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    return {"item": item.to_dict()}


@router.delete("/world/wardrobe/{outfit_id}")
async def delete_wardrobe_item(
    outfit_id: str, auth: OwnerWriteAction, settings: SettingsDep, session: DbSession, persona_id: str | None = None,
):
    scope = await _wardrobe(session, settings, auth.user.subject_id, persona_id)
    if not scope.store.remove_item(outfit_id, today=(scope.actor, scope.day)):
        raise not_found("衣橱条目不存在")
    return {"deleted": True}
