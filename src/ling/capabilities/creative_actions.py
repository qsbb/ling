"""模拟拍照、创作草稿与不发送消息的分享预览。

硬规则：
- 平台矩阵只用于预览，不是账号已启用或消息已送达的证据。
- 处于勿扰时段或当日分享额度耗尽时必须跳过，绝不打扰用户。
- 持久化采用同目录临时文件 + ``os.replace`` 原子写入。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from ling.capabilities.platform_matrix import get_platform_capabilities
from ling.infra.json_store import atomic_write_json, lock_json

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
    generation_state: str = "none"
    generation_error: str | None = None
    recipe_metadata: dict[str, Any] = field(default_factory=dict)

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
        # Older versions stored share-preview results as if they were deliveries.
        # No version of this store has receipts; all those rows are still drafts.
        legacy_preview = raw_state != "draft"
        raw_img = data.get("image_url")
        raw_ch = data.get("target_channel")
        return cls(
            draft_id=str(data["draft_id"]),
            kind=raw_kind,  # type: ignore[arg-type]
            caption=str(data["caption"]),
            image_prompt=str(data.get("image_prompt") or ""),
            image_url=str(raw_img) if raw_img is not None and str(raw_img).strip() else None,
            state="draft",
            target_channel=(str(raw_ch) if not legacy_preview and raw_ch is not None and str(raw_ch).strip() else None),
            note="" if legacy_preview else str(data.get("note") or ""),
            created_at=str(data.get("created_at") or ""),
            generation_state=str(data.get("generation_state") or "none"),
            generation_error=data.get("generation_error"),
            recipe_metadata=dict(data.get("recipe_metadata") or {}),
        )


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
        atomic_write_json(self._path, payload)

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
        with lock_json(self._path):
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

        with lock_json(self._path):
            drafts = self._load_all()
            for index, draft in enumerate(drafts):
                if draft.draft_id != target:
                    continue
                updated = replace(
                    draft,
                    caption=caption.strip()[:1000] if caption is not None else draft.caption,
                    image_prompt=image_prompt.strip()[:2000] if image_prompt is not None else draft.image_prompt,
                    image_url=image_url if image_url is not None else draft.image_url,
                    state=cast(CreativeState, state) if state is not None else draft.state,
                    target_channel=(target_channel or "").strip().lower() or draft.target_channel,
                    note=note if note is not None else draft.note,
                )
                drafts[index] = updated
                self._save_all(drafts)
                return updated
        return None

    def claim_generation(
        self, draft_id: str, *, source: CreativeDraft | None = None,
    ) -> tuple[CreativeDraft | None, bool]:
        with lock_json(self._path):
            drafts = self._load_all()
            # Autonomous drafts live in the activity transaction. Only an explicit
            # owner generation request needs an entry in the image receipt store.
            if source and source.draft_id == draft_id and not any(d.draft_id == draft_id for d in drafts):
                drafts.append(source)
            for index, draft in enumerate(drafts):
                if draft.draft_id != draft_id:
                    continue
                if source and (draft.kind, draft.caption, draft.image_prompt) != (
                    source.kind, source.caption, source.image_prompt,
                ):
                    return None, False
                if draft.image_url or draft.generation_state not in {"none", "rejected"}:
                    return draft, False
                updated = replace(draft, generation_state="running", generation_error=None)
                drafts[index] = updated
                self._save_all(drafts)
                return updated, True
        return None, False

    def finish_generation(
        self, draft_id: str, *, status: str, error: str | None,
        image_url: str | None, recipe: dict[str, Any],
    ) -> CreativeDraft:
        with lock_json(self._path):
            drafts = self._load_all()
            for index, draft in enumerate(drafts):
                if draft.draft_id != draft_id:
                    continue
                updated = replace(
                    draft, generation_state=status, generation_error=error,
                    image_url=image_url or draft.image_url, recipe_metadata=recipe,
                )
                drafts[index] = updated
                self._save_all(drafts)
                return updated
        raise KeyError(draft_id)


def plan_share_delivery(
    draft: CreativeDraft,
    *,
    channel: str,
    dnd_active: bool = False,
    daily_remaining: int = 3,
) -> dict[str, Any]:
    """Preview how a draft could be shared; never choose a recipient or send."""
    cap = get_platform_capabilities(channel)
    base = {
        "channel": cap.channel, "draft_id": draft.draft_id, "state": "draft",
        "simulated": True, "delivered": False,
    }
    if dnd_active:
        return {**base, "decision": "skipped", "reason": "按预览设置，勿扰时段不主动分享"}
    if daily_remaining <= 0:
        return {**base, "decision": "skipped", "reason": "按预览设置，今日额度已用完"}
    if cap.supports_stickers and draft.image_url:
        return {
            **base,
            "decision": "share_with_image",
            "reason": f"在 {cap.label} 可预览图文；实际发送还取决于会话和账号权限",
            "caption": draft.caption,
            "image_url": draft.image_url,
        }
    return {
        **base,
        "decision": "text_only_share",
        "reason": "草稿无可用图片，预览为纯文字" if not draft.image_url else "该平台的预览为纯文字",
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
