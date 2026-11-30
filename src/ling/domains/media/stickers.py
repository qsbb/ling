"""情绪联动表情包存储、平台安全降级选择与 VLM 自动情绪打标（P1-1 / E2）。

持久化采用同目录临时文件 + ``os.replace`` 原子写入，避免并发读取或崩溃留下半截 JSON。
外发选择入口 ``select_sticker_for_channel`` 会先查平台能力矩阵：对不支持表情包的平台
严格返回 ``None``，绝不向外部平台发破图或失效链接。
自动打标 ``auto_tag_stickers`` 严格跳过 ``manual_edited=True`` 的人工编辑记录。
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from ling.capabilities.platform_matrix import get_platform_capabilities
from ling.infra.json_store import atomic_write_json, lock_json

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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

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
        )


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
