"""模拟拍照、创作草稿与按平台能力裁决的主动分享逻辑。

硬规则：
- 是否支持图片直发严格以 ``get_platform_capabilities(channel)`` 为唯一事实源，
  绝不在调用点硬编码平台名单。
- 处于勿扰时段或当日分享额度耗尽时必须跳过，绝不打扰用户。
- 持久化采用同目录临时文件 + ``os.replace`` 原子写入。
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from ling.capabilities.platform_matrix import get_platform_capabilities

CREATIVE_DRAFTS_FILENAME = "creative_drafts.json"

OPTIONAL_CREATIVE_ACTIONS: tuple[str, ...] = (
    "none",
    "diary_write",
    "photo_share",
    "creative_sketch",
    "together_invite",
)

CreativeKind = Literal["photo_share", "creative_sketch"]
CreativeState = Literal["draft", "shared", "text_only_shared", "skipped"]

VALID_CREATIVE_KINDS: tuple[str, ...] = ("photo_share", "creative_sketch")
VALID_CREATIVE_STATES: tuple[str, ...] = ("draft", "shared", "text_only_shared", "skipped")


@dataclass(frozen=True)
class CreativeDraft:
    """模拟拍照或创作草稿记录。"""

    draft_id: str
    kind: CreativeKind
    caption: str
    image_prompt: str
    image_url: str | None = None
    state: CreativeState = "draft"
    target_channel: str | None = None
    note: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CreativeDraft:
        raw_kind = str(data["kind"])
        if raw_kind not in VALID_CREATIVE_KINDS:
            raise ValueError(f"不支持的创作类型: {raw_kind!r}")
        raw_state = str(data.get("state") or "draft")
        if raw_state not in VALID_CREATIVE_STATES:
            raise ValueError(f"不支持的草稿状态: {raw_state!r}")
        raw_img = data.get("image_url")
        raw_ch = data.get("target_channel")
        return cls(
            draft_id=str(data["draft_id"]),
            kind=raw_kind,  # type: ignore[arg-type]
            caption=str(data["caption"]),
            image_prompt=str(data.get("image_prompt") or ""),
            image_url=str(raw_img) if raw_img is not None and str(raw_img).strip() else None,
            state=raw_state,  # type: ignore[arg-type]
            target_channel=str(raw_ch) if raw_ch is not None and str(raw_ch).strip() else None,
            note=str(data.get("note") or ""),
            created_at=str(data.get("created_at") or ""),
        )


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


class CreativeStudioStore:
    """模拟拍照/创作草稿的本地 JSON 原子存储。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def _load_all(self) -> list[CreativeDraft]:
        if not self._path.exists():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        items = raw.get("drafts") if isinstance(raw, Mapping) else None
        if not isinstance(items, list):
            return []
        drafts: list[CreativeDraft] = []
        for item in items:
            if not isinstance(item, Mapping):
                continue
            try:
                drafts.append(CreativeDraft.from_dict(item))
            except (KeyError, TypeError, ValueError):
                continue
        return drafts

    def _save_all(self, drafts: Sequence[CreativeDraft]) -> None:
        payload = {
            "version": 1,
            "drafts": [draft.to_dict() for draft in drafts],
        }
        _atomic_write_json(self._path, payload)

    def list_drafts(self) -> list[CreativeDraft]:
        """按创建时间倒序返回全部草稿。"""
        drafts = self._load_all()
        drafts.sort(key=lambda item: item.created_at, reverse=True)
        return drafts

    def get_draft(self, draft_id: str) -> CreativeDraft | None:
        target = (draft_id or "").strip()
        if not target:
            return None
        for draft in self._load_all():
            if draft.draft_id == target:
                return draft
        return None

    def create_draft(
        self,
        kind: str,
        caption: str,
        image_prompt: str,
        image_url: str | None = None,
    ) -> CreativeDraft:
        """创建一条新的拍照/创作草稿并原子落盘。"""
        cleaned_kind = (kind or "").strip()
        if cleaned_kind not in VALID_CREATIVE_KINDS:
            raise ValueError(
                f"不支持的创作类型：{kind!r}，允许值为 {', '.join(VALID_CREATIVE_KINDS)}"
            )
        cleaned_caption = (caption or "").strip()
        if not cleaned_caption:
            raise ValueError("配文不能为空")
        cleaned_prompt = (image_prompt or "").strip()
        cleaned_image_url = image_url.strip() if isinstance(image_url, str) and image_url.strip() else None

        draft = CreativeDraft(
            draft_id=f"draft_{uuid4().hex[:12]}",
            kind=cleaned_kind,  # type: ignore[arg-type]
            caption=cleaned_caption[:1000],
            image_prompt=cleaned_prompt[:2000],
            image_url=cleaned_image_url,
            state="draft",
            target_channel=None,
            note="",
            created_at=datetime.now(UTC).isoformat(),
        )
        drafts = self._load_all()
        drafts.append(draft)
        self._save_all(drafts)
        return draft

    def update_draft(
        self,
        draft_id: str,
        *,
        state: str | None = None,
        target_channel: str | None = None,
        note: str | None = None,
        caption: str | None = None,
        image_prompt: str | None = None,
        image_url: str | None = None,
    ) -> CreativeDraft | None:
        """更新指定草稿并原子落盘；不存在时返回 None。"""
        target = (draft_id or "").strip()
        if not target:
            return None
        if state is not None and state not in VALID_CREATIVE_STATES:
            raise ValueError(
                f"不支持的草稿状态：{state!r}，允许值为 {', '.join(VALID_CREATIVE_STATES)}"
            )

        drafts = self._load_all()
        updated_record: CreativeDraft | None = None
        new_drafts: list[CreativeDraft] = []
        for draft in drafts:
            if draft.draft_id != target:
                new_drafts.append(draft)
                continue
            updated_record = CreativeDraft(
                draft_id=draft.draft_id,
                kind=draft.kind,
                caption=caption.strip()[:1000] if caption is not None else draft.caption,
                image_prompt=(
                    image_prompt.strip()[:2000] if image_prompt is not None else draft.image_prompt
                ),
                image_url=image_url if image_url is not None else draft.image_url,
                state=state if state is not None else draft.state,  # type: ignore[arg-type]
                target_channel=(
                    target_channel.strip().lower()
                    if target_channel is not None and target_channel.strip()
                    else draft.target_channel
                ),
                note=note if note is not None else draft.note,
                created_at=draft.created_at,
            )
            new_drafts.append(updated_record)

        if updated_record is None:
            return None
        self._save_all(new_drafts)
        return updated_record


def plan_share_delivery(
    draft: CreativeDraft,
    *,
    channel: str,
    dnd_active: bool = False,
    daily_remaining: int = 3,
) -> dict[str, Any]:
    """根据勿扰时段、每日额度与平台能力矩阵裁决主动分享方式。"""
    cap = get_platform_capabilities(channel)
    if dnd_active:
        return {
            "decision": "skipped",
            "reason": "当前处于勿扰时段，暂不主动分享",
            "channel": cap.channel,
            "draft_id": draft.draft_id,
            "state": "skipped",
        }
    if daily_remaining <= 0:
        return {
            "decision": "skipped",
            "reason": "今日主动分享额度已用完",
            "channel": cap.channel,
            "draft_id": draft.draft_id,
            "state": "skipped",
        }
    if cap.supports_stickers:
        return {
            "decision": "share_with_image",
            "reason": f"{cap.label}支持图片直发，可附带画面分享",
            "channel": cap.channel,
            "draft_id": draft.draft_id,
            "state": "shared",
            "caption": draft.caption,
            "image_url": draft.image_url,
        }
    return {
        "decision": "text_only_share",
        "reason": "当前平台不支持直接发图，已自动降级为纯文字分享",
        "channel": cap.channel,
        "draft_id": draft.draft_id,
        "state": "text_only_shared",
        "caption": draft.caption,
        "image_url": None,
    }


__all__ = [
    "CREATIVE_DRAFTS_FILENAME",
    "CreativeDraft",
    "CreativeKind",
    "CreativeState",
    "CreativeStudioStore",
    "OPTIONAL_CREATIVE_ACTIONS",
    "VALID_CREATIVE_KINDS",
    "VALID_CREATIVE_STATES",
    "plan_share_delivery",
]
