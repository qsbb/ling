"""情绪联动表情包存储、平台安全降级选择与 VLM 自动情绪打标（P1-1 / E2）。

持久化采用同目录临时文件 + ``os.replace`` 原子写入，避免并发读取或崩溃留下半截 JSON。
外发选择入口 ``select_sticker_for_channel`` 会先查平台能力矩阵：对不支持表情包的平台
严格返回 ``None``，绝不向外部平台发破图或失效链接。
自动打标 ``auto_tag_stickers`` 严格跳过 ``manual_edited=True`` 的人工编辑记录。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import os
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import uuid4

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.platform_matrix import get_platform_capabilities
from ling.infra.json_store import as_utc, atomic_write_json, lock_json
from ling.infra.sticker_candidates import StickerCandidate

EMOTION_TAGS: tuple[str, ...] = (
    "happy",
    "playful",
    "speechless",
    "confused",
    "shy",
    "goodnight",
    "cheer",
)

ALLOWED_EMOTION_TAGS: tuple[str, ...] = EMOTION_TAGS

STICKER_FREQUENCIES: tuple[str, ...] = ("never", "occasional", "active")

DEFAULT_STICKER_FREQUENCY = "occasional"

# 1.5 MiB 上限：既覆盖常见静态/动图表情包，又防止 stickers.json 膨胀。
MAX_STICKER_BYTES = int(1.5 * 1024 * 1024)
MAX_LABEL_LENGTH = 80
MAX_AUTO_STICKERS = 100
AUTO_STICKER_CONFIDENCE = 0.75
_CANDIDATE_LOCK_KEY = 0x6C696E67_73746B72


@dataclass(frozen=True)
class StickerRecord:
    """单条表情包元数据与图片引用。"""

    sticker_id: str
    label: str
    emotion: str
    image_url: str
    mime_type: str
    created_at: str
    manual_edited: bool = False
    emotion_tags: tuple[str, ...] = ()
    scene_hint: str = ""
    caption: str = ""
    sha256: str | None = None
    auto_collected: bool = False
    last_used_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        values = asdict(self)
        values["emotion_tags"] = list(self.emotion_tags)
        return values

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StickerRecord:
        return cls(
            sticker_id=str(data["sticker_id"]),
            label=str(data["label"]),
            emotion=str(data.get("emotion") or ""),
            image_url=str(data["image_url"]),
            mime_type=str(data.get("mime_type") or "image/png"),
            created_at=str(data["created_at"]),
            manual_edited=bool(data.get("manual_edited", bool(data.get("emotion")))),
            emotion_tags=tuple(data.get("emotion_tags") or ()),
            scene_hint=str(data.get("scene_hint") or ""),
            caption=str(data.get("caption") or ""),
            sha256=data.get("sha256"),
            auto_collected=bool(data.get("auto_collected", False)),
            last_used_at=data.get("last_used_at"),
        )

    @property
    def emotions(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(tag for tag in (self.emotion, *self.emotion_tags) if tag))


StickerEntry = StickerRecord


def _validate_label(label: str) -> str:
    cleaned = label.strip()
    if not cleaned:
        raise ValueError("表情包名称不能为空")
    if len(cleaned) > MAX_LABEL_LENGTH:
        raise ValueError(f"表情包名称不能超过 {MAX_LABEL_LENGTH} 个字符")
    return cleaned


def _validate_emotion(emotion: str) -> str:
    cleaned = emotion.strip().lower()
    if cleaned not in ALLOWED_EMOTION_TAGS:
        raise ValueError(
            f"不支持的情绪标签：{emotion!r}，允许值为 {', '.join(ALLOWED_EMOTION_TAGS)}"
        )
    return cleaned


def _validate_frequency(frequency: str) -> str:
    cleaned = frequency.strip().lower()
    if cleaned not in STICKER_FREQUENCIES:
        raise ValueError(
            f"不支持的发送频率：{frequency!r}，允许值为 {', '.join(STICKER_FREQUENCIES)}"
        )
    return cleaned


def _validate_mime_type(mime_type: str) -> str:
    cleaned = mime_type.strip().lower()
    if not cleaned.startswith("image/") or len(cleaned) <= len("image/"):
        raise ValueError("mime_type 必须是以 image/ 开头的合法图片类型")
    return cleaned


def _validate_image_url(image_url: str) -> str:
    cleaned = image_url.strip()
    if not cleaned:
        raise ValueError("图片地址不能为空")
    lower = cleaned.lower()

    if lower.startswith("data:image/"):
        header, sep, payload = cleaned.partition(",")
        if not sep or not payload:
            raise ValueError("data:image/ 地址缺少有效图片数据")
        # 无论按原始编码还是解码后的字节数衡量，均不得超过 1.5MB。
        if len(cleaned.encode("utf-8")) > MAX_STICKER_BYTES:
            raise ValueError("表情包大小不能超过 1.5MB")
        if ";base64" in header.lower():
            try:
                decoded = base64.b64decode(payload, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("data:image/ 的 base64 数据格式无效") from exc
            if not decoded:
                raise ValueError("表情包图片数据为空")
            if len(decoded) > MAX_STICKER_BYTES:
                raise ValueError("表情包大小不能超过 1.5MB")
        return cleaned

    if lower.startswith(("http://", "https://")):
        if any(ch.isspace() for ch in cleaned):
            raise ValueError("图片链接不能包含空白字符")
        if len(cleaned.encode("utf-8")) > MAX_STICKER_BYTES:
            raise ValueError("表情包链接长度超过 1.5MB 限制")
        parsed = urlsplit(cleaned)
        if not parsed.netloc:
            raise ValueError("图片链接缺少主机地址")
        return cleaned

    raise ValueError("image_url 必须以 data:image/、http:// 或 https:// 开头")


def _image_url_sha256(image_url: str) -> str | None:
    header, sep, payload = image_url.partition(",")
    if sep and header.lower().startswith("data:image/") and header.lower().endswith(";base64"):
        try:
            return hashlib.sha256(base64.b64decode(payload, validate=True)).hexdigest()
        except ValueError:
            return None
    return None


class StickerStore:
    """基于本地 JSON 文件的原子读写表情包仓库。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _read_raw(self) -> tuple[str, list[StickerRecord]]:
        if not self.path.exists():
            return DEFAULT_STICKER_FREQUENCY, []
        raw_text = self.path.read_text(encoding="utf-8")
        if not raw_text.strip():
            return DEFAULT_STICKER_FREQUENCY, []
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            return DEFAULT_STICKER_FREQUENCY, []
        freq_raw = str(data.get("frequency") or DEFAULT_STICKER_FREQUENCY).strip().lower()
        frequency = freq_raw if freq_raw in STICKER_FREQUENCIES else DEFAULT_STICKER_FREQUENCY
        raw_items = data.get("items")
        records: list[StickerRecord] = []
        if isinstance(raw_items, list):
            for entry in raw_items:
                if isinstance(entry, Mapping) and entry.get("sticker_id"):
                    records.append(StickerRecord.from_dict(entry))
        return frequency, records

    def _write_atomic(self, frequency: str, records: list[StickerRecord]) -> None:
        atomic_write_json(self.path, {
            "frequency": frequency,
            "items": [record.to_dict() for record in records],
        })

    def list_records(self) -> list[StickerRecord]:
        _, records = self._read_raw()
        return records

    def list_state(self) -> dict[str, Any]:
        frequency, records = self._read_raw()
        return {
            "frequency": frequency,
            "items": [record.to_dict() for record in records],
        }

    def add_sticker(
        self,
        label: str,
        emotion: str,
        image_url: str,
        mime_type: str = "image/png",
        *,
        manual_edited: bool = True,
    ) -> StickerRecord:
        clean_label = _validate_label(label)
        if not manual_edited and not emotion.strip():
            clean_emotion = ""
        else:
            clean_emotion = _validate_emotion(emotion)
        clean_url = _validate_image_url(image_url)
        clean_mime = _validate_mime_type(mime_type)

        with lock_json(self.path):
            frequency, records = self._read_raw()
            record = StickerRecord(
                sticker_id=f"stk_{uuid4().hex[:12]}",
                label=clean_label,
                emotion=clean_emotion,
                image_url=clean_url,
                mime_type=clean_mime,
                created_at=datetime.now(UTC).isoformat(),
                manual_edited=bool(manual_edited),
                sha256=_image_url_sha256(clean_url),
            )
            records.append(record)
            self._write_atomic(frequency, records)
            return record

    def add_unlabeled_sticker(
        self,
        label: str,
        image_url: str,
        mime_type: str = "image/png",
    ) -> StickerRecord:
        return self.add_sticker(
            label=label,
            emotion="",
            image_url=image_url,
            mime_type=mime_type,
            manual_edited=False,
        )

    def update_sticker_emotion(
        self,
        sticker_id: str,
        emotion: str,
        *,
        manual_edited: bool = True,
    ) -> StickerRecord:
        target = sticker_id.strip()
        if not target:
            raise ValueError("sticker_id 不能为空")
        clean_emotion = _validate_emotion(emotion)
        with lock_json(self.path):
            frequency, records = self._read_raw()
            updated_record: StickerRecord | None = None
            new_records: list[StickerRecord] = []
            for record in records:
                if record.sticker_id == target:
                    updated_record = replace(
                        record,
                        emotion=clean_emotion,
                        emotion_tags=() if manual_edited else record.emotion_tags,
                        manual_edited=bool(manual_edited),
                    )
                    new_records.append(updated_record)
                else:
                    new_records.append(record)
            if updated_record is None:
                raise KeyError(f"表情包不存在：{target}")
            self._write_atomic(frequency, new_records)
            return updated_record

    def set_frequency(self, frequency: str) -> str:
        clean_frequency = _validate_frequency(frequency)
        with lock_json(self.path):
            _, records = self._read_raw()
            self._write_atomic(clean_frequency, records)
            return clean_frequency

    def delete_sticker(self, sticker_id: str) -> bool:
        target = sticker_id.strip()
        if not target:
            return False
        with lock_json(self.path):
            frequency, records = self._read_raw()
            remaining = [record for record in records if record.sticker_id != target]
            if len(remaining) == len(records):
                return False
            self._write_atomic(frequency, remaining)
            return True

    @staticmethod
    def _find(records: list[StickerRecord], sha256: str, source_url: str = "") -> StickerRecord | None:
        return next((
            record for record in records
            if (source_url and record.image_url == source_url)
            or (record.sha256 or _image_url_sha256(record.image_url)) == sha256
        ), None)

    def contains_image(self, sha256: str, source_url: str) -> bool:
        return self._find(self.list_records(), sha256, source_url) is not None

    def publish_candidate(self, candidate: StickerCandidate, data: bytes, *, automatic: bool) -> None:
        sticker_id = f"stk_{candidate.id}"
        with lock_json(self.path):
            frequency, records = self._read_raw()
            existing = self._find(records, candidate.sha256)
            if existing is not None and existing.sticker_id != sticker_id:
                return
            tags = tuple(candidate.emotion_tags)
            record = StickerRecord(
                sticker_id=sticker_id,
                label=(candidate.caption or candidate.scene_hint or ", ".join(tags) or "表情包")[:MAX_LABEL_LENGTH],
                emotion=next((tag for tag in tags if tag in EMOTION_TAGS), ""),
                image_url=f"data:{candidate.mime_type};base64,{base64.b64encode(data).decode('ascii')}",
                mime_type=candidate.mime_type,
                created_at=existing.created_at if existing else datetime.now(UTC).isoformat(),
                manual_edited=not automatic,
                emotion_tags=tags,
                scene_hint=candidate.scene_hint,
                caption=candidate.caption,
                sha256=candidate.sha256,
                auto_collected=automatic,
                last_used_at=existing.last_used_at if existing else None,
            )
            updated = [item for item in records if item.sticker_id != sticker_id] + [record]
            auto = sorted(
                (item for item in updated if item.auto_collected),
                key=lambda item: (as_utc(item.last_used_at or item.created_at), item.sticker_id),
            )
            evicted = {item.sticker_id for item in auto[:max(0, len(auto) - MAX_AUTO_STICKERS)]}
            self._write_atomic(frequency, [item for item in updated if item.sticker_id not in evicted])

    def mark_used(self, sticker_id: str, now: datetime) -> None:
        with lock_json(self.path):
            frequency, records = self._read_raw()
            updated = [
                replace(record, last_used_at=now.isoformat())
                if record.sticker_id == sticker_id and record.auto_collected
                and (record.last_used_at is None or as_utc(record.last_used_at) < now)
                else record
                for record in records
            ]
            if updated != records:
                self._write_atomic(frequency, updated)


class CandidateStatus(StrEnum):
    pending_tag = "pending_tag"
    pending_review = "pending_review"
    approved = "approved"
    rejected = "rejected"
    blocked = "blocked"




StickerEmotion = Annotated[str, Field(max_length=64, pattern=r"^[^\x00]*$")]
StickerDescription = Annotated[str, Field(max_length=400, pattern=r"^[^\x00]*$")]


class StickerTagOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")

    emotion_tags: list[StickerEmotion] | None = Field(default=None, max_length=16)
    scene_hint: StickerDescription | None = None
    caption: StickerDescription | None = None


class StickerTags(StickerTagOverrides):
    model_config = ConfigDict(strict=True, extra="forbid")

    emotion_tags: list[StickerEmotion] = Field(max_length=16)
    scene_hint: StickerDescription
    caption: StickerDescription
    is_nsfw: bool
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)


@dataclass(frozen=True)
class StickerSighting:
    sha256: str
    data: bytes
    mime_type: str
    source_url: str

    @classmethod
    def from_image(cls, data: bytes, source_url: str) -> StickerSighting | None:
        if not data or len(data) > MAX_STICKER_BYTES:
            return None
        try:
            with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as image:
                if image.width * image.height > 4_000_000:
                    return None
                mime_type = Image.MIME.get(image.format or "")
                if mime_type is None:
                    return None
                image.verify()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            return None
        return cls(hashlib.sha256(data).hexdigest(), data, mime_type, source_url)


class CandidateConflict(ValueError):
    """操作与候选当前状态冲突。"""


class StickerCandidates:
    def __init__(self, session: AsyncSession, data_dir: Path) -> None:
        self.session = session
        self.root = data_dir / "sticker_candidates"
        self.library = StickerStore(data_dir / "stickers.json")

    async def lock(self) -> None:
        # 串行化全局日配额及候选状态与正式库之间的写入。下载和模型调用在事务外。
        await self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _CANDIDATE_LOCK_KEY})

    def _store_image(self, sighting: StickerSighting) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        destination = self.root / sighting.sha256
        if destination.exists():
            return
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(sighting.data)
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:
                handle.close()
                with suppress(OSError):
                    temporary.unlink()
                raise
        try:
            os.replace(temporary, destination)
        finally:
            with suppress(FileNotFoundError):
                temporary.unlink()

    async def observe(
        self, sighting: StickerSighting, *, group_id: str, daily_quota: int,
        now: datetime | None = None,
    ) -> StickerCandidate | None:
        await self.lock()
        if self.library.contains_image(sighting.sha256, sighting.source_url):
            return None
        candidate = await self.session.scalar(
            select(StickerCandidate).where(StickerCandidate.sha256 == sighting.sha256)
        )
        if candidate is not None and candidate.status == CandidateStatus.blocked:
            return None
        moment = as_utc(now or datetime.now(UTC))
        if candidate is not None:
            candidate.seen_count += 1
            candidate.updated_at = moment
            return candidate

        day = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        count = await self.session.scalar(select(func.count()).select_from(StickerCandidate).where(
            StickerCandidate.created_at >= day, StickerCandidate.created_at < day + timedelta(days=1),
        ))
        if count is None or count >= daily_quota:
            return None
        self._store_image(sighting)
        candidate = StickerCandidate(
            id=uuid4().hex,
            sha256=sighting.sha256,
            storage_key=sighting.sha256,
            mime_type=sighting.mime_type,
            source_group_id=group_id,
            seen_count=1,
            status=CandidateStatus.pending_tag,
            created_at=moment,
            updated_at=moment,
        )
        self.session.add(candidate)
        await self.session.flush()
        return candidate

    async def list(
        self, *, status: CandidateStatus | None, group_id: str | None, limit: int, offset: int,
    ) -> list[StickerCandidate]:
        query = select(StickerCandidate)
        if status is not None:
            query = query.where(StickerCandidate.status == status)
        if group_id is not None:
            query = query.where(StickerCandidate.source_group_id == group_id)
        query = query.order_by(StickerCandidate.created_at.desc(), StickerCandidate.id).limit(limit).offset(offset)
        return list(await self.session.scalars(query))

    def read_image(self, candidate: StickerCandidate) -> bytes:
        # 地址只由内容摘要生成，预览和发布也检查落盘内容的完整性。
        data = (self.root / candidate.sha256).read_bytes()
        if hashlib.sha256(data).hexdigest() != candidate.sha256:
            raise OSError("表情包图像摘要不匹配")
        return data

    async def get(self, candidate_id: str) -> StickerCandidate:
        candidate = await self.session.get(StickerCandidate, candidate_id, populate_existing=True)
        if candidate is None:
            raise KeyError(candidate_id)
        return candidate

    @staticmethod
    def _apply_tags(candidate: StickerCandidate, tags: StickerTagOverrides) -> None:
        if tags.emotion_tags is not None:
            candidate.emotion_tags = list(dict.fromkeys(
                tag.strip().lower() for tag in tags.emotion_tags if tag.strip()
            ))
        if tags.scene_hint is not None:
            candidate.scene_hint = tags.scene_hint.strip()
        if tags.caption is not None:
            candidate.caption = tags.caption.strip()

    async def _approve(self, candidate: StickerCandidate, *, automatic: bool) -> None:
        image = self.read_image(candidate)
        candidate.status = CandidateStatus.approved
        await self.session.flush()
        self.library.publish_candidate(candidate, image, automatic=automatic)

    async def approve(self, candidate_id: str, tags: StickerTagOverrides) -> StickerCandidate:
        await self.lock()
        candidate = await self.get(candidate_id)
        if candidate.status == CandidateStatus.blocked:
            raise CandidateConflict("该表情包已永久拉黑")
        self._apply_tags(candidate, tags)
        candidate.updated_at = datetime.now(UTC)
        await self._approve(candidate, automatic=False)
        return candidate

    async def reject(self, candidate_id: str, *, block: bool) -> StickerCandidate:
        await self.lock()
        candidate = await self.get(candidate_id)
        if candidate.status != CandidateStatus.blocked:
            candidate.status = CandidateStatus.blocked if block else CandidateStatus.rejected
            candidate.updated_at = datetime.now(UTC)
            await self.session.flush()
            self.library.delete_sticker(f"stk_{candidate.id}")
        return candidate

    async def finish_tagging(self, candidate_id: str, tags: StickerTags, *, mode: str) -> None:
        await self.lock()
        candidate = await self.get(candidate_id)
        if candidate.status != CandidateStatus.pending_tag:
            return
        self._apply_tags(candidate, tags)
        candidate.confidence = tags.confidence
        candidate.updated_at = datetime.now(UTC)
        if tags.is_nsfw:
            candidate.status = CandidateStatus.blocked
        elif mode == "auto" and tags.confidence >= AUTO_STICKER_CONFIDENCE:
            await self._approve(candidate, automatic=True)
        else:
            candidate.status = CandidateStatus.pending_review


async def auto_tag_stickers(
    store: StickerStore,
    classifier_fn: Callable[[StickerEntry], Awaitable[str | None]],
) -> dict[str, int]:
    """批量对未标注或自动标注的表情包进行情绪归类，严格保护 ``manual_edited=True`` 的人工编辑项。"""
    original = {record.sticker_id: record for record in store.list_records()}
    predictions: dict[str, str] = {}
    skipped_manual = 0
    skipped_invalid = 0

    for key, record in original.items():
        if record.manual_edited:
            skipped_manual += 1
            continue
        prediction = (await classifier_fn(record) or "").strip().lower()
        if prediction in ALLOWED_EMOTION_TAGS:
            predictions[key] = prediction
        else:
            skipped_invalid += 1

    tagged = 0
    with lock_json(store.path):
        frequency, current = store._read_raw()
        updated: list[StickerRecord] = []
        for record in current:
            key = record.sticker_id
            if key in predictions:
                if record.manual_edited:
                    skipped_manual += 1
                elif record == original[key]:
                    record = replace(record, emotion=predictions[key])
                    tagged += 1
            updated.append(record)
        if updated != current:
            store._write_atomic(frequency, updated)

    return {
        "total": len(original),
        "tagged": tagged,
        "skipped_manual": skipped_manual,
        "skipped_invalid": skipped_invalid,
    }


def select_sticker_for_channel(
    store: StickerStore,
    *,
    channel: str,
    emotion: str,
    seed: int = 0,
) -> StickerRecord | None:
    """按目标平台能力、发送策略与情绪标签确定性选取表情包。

    不支持表情包的平台（如 ``qqbot``、``bilibili``、``stage``、``desktop`` 及未知渠道）
    直接返回 ``None``，绝不外发破图或失效链接。
    """
    capabilities = get_platform_capabilities(channel)
    if not capabilities.supports_stickers:
        return None

    state = store.list_state()
    if state.get("frequency") == "never":
        return None

    target_emotion = (emotion or "").strip().lower()
    if not target_emotion:
        return None

    matches = [
        StickerRecord.from_dict(item)
        for item in state.get("items", [])
        if str(item.get("emotion", "")).strip().lower() == target_emotion
    ]
    if not matches:
        return None
    return matches[seed % len(matches)]
