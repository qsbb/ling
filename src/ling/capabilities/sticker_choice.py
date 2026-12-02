"""表情包：把「可以顺手甩一张表情包」告诉她，发不发、发哪种由她选。

## 为什么不是按情绪自动附图

最初的设计（W2.3）是"按当前情绪自动附带表情包"。那和 `expression_choice`
里删掉的"群里回复就 @ 发言人"是同一类做法——**代码替人设做决定**。这里沿用
@ / 引用 / 拍一拍的分工：

1. 告诉她这一轮能用哪些情绪的表情包（`render_sticker_help`）；
2. 从她的回复里解析出选择、剥掉标记（`parse_sticker_choice`）；
3. 投递层在正文全部送达后真的发出去，并记一次冷却（`pick_sticker_ref` /
   `record_sticker_sent`）。

## 代码只守三条边界

- **渠道真的能发**：平台能力矩阵说支持，且投递层确实接了（目前只有 OneBot）。
  Web 面板矩阵上标了支持，但聊天界面还不会渲染她发的图，不宣告；
- **库里真的有**：只列出有可发送图片（已上传的 data URL 或 http(s) 链接）的情绪；
- **频率设置**：「从不」不宣告；「偶尔」「活跃」按窗口冷却（30 / 5 分钟），冷却中
  不宣告。宣告与执行用同一份判据：编译时算一次写进快照，投递前再核一次。

## 标记语法

``[sticker:happy]``——可单独使用，也可以放在正文末尾。情绪须在本轮宣告的范围内。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ling.capabilities.platform_matrix import get_platform_capabilities
from ling.domains.media.stickers import EMOTION_TAGS, StickerRecord, StickerStore
from ling.infra.json_store import as_utc, atomic_write_json, lock_json

logger = logging.getLogger("ling.capabilities.sticker_choice")

STICKERS_FILENAME = "stickers.json"
STICKER_SENDS_FILENAME = "sticker_sends.json"

#: 投递层真的接了表情包发送的渠道。矩阵说"支持"不够：Web 聊天界面不渲染她发的图。
DELIVERABLE_CHANNELS: frozenset[str] = frozenset({"onebot"})

#: 每个窗口两次表情包之间至少隔多久。
COOLDOWN_BY_FREQUENCY: dict[str, timedelta] = {
    "occasional": timedelta(minutes=30),
    "active": timedelta(minutes=5),
}

#: 与控制台表情包面板同一套中文名（`StickerExpressionPanel.EMOTION_LABELS`）。
EMOTION_LABELS: dict[str, str] = {
    "happy": "开心",
    "playful": "调皮/撒娇",
    "speechless": "无语",
    "confused": "疑惑",
    "shy": "害羞",
    "goodnight": "晚安",
    "cheer": "加油/鼓励",
}

#: 候选标记：宽松匹配（大小写、空格、中文名），合法性另判。
_MARKER = re.compile(r"\[\s*sticker\s*[:：]\s*([^\]\n]{0,24})\]", re.IGNORECASE)
_LABEL_TO_TAG: dict[str, str] = {
    alias: tag
    for tag, label in EMOTION_LABELS.items()
    for alias in (tag, *label.split("/"))
}


def _sendable_ref(record: StickerRecord) -> str | None:
    """OneBot 能直接用的图片引用；不能发的返回 None。"""
    url = (record.image_url or "").strip()
    if url.startswith(("http://", "https://")):
        return url
    header, sep, data = url.partition(",")
    lowered = header.lower()
    if sep and lowered.startswith("data:image/") and lowered.endswith(";base64") and data:
        return f"base64://{data}"
    return None


def _read_sends(path: Path) -> dict[str, str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return {}
    windows = raw.get("windows") if isinstance(raw, dict) else None
    return {str(k): str(v) for k, v in windows.items()} if isinstance(windows, dict) else {}


def _in_cooldown(data_dir: Path, window_id: str, frequency: str, now: datetime) -> bool:
    cooldown = COOLDOWN_BY_FREQUENCY.get(frequency)
    if cooldown is None:
        return True
    last = _read_sends(Path(data_dir) / STICKER_SENDS_FILENAME).get(window_id)
    if not last:
        return False
    try:
        return as_utc(now) - as_utc(last) < cooldown
    except (TypeError, ValueError):
        return False


def sticker_offer(
    data_dir: Path,
    *,
    channel: str,
    window_id: str,
    now: datetime | None = None,
) -> tuple[str, ...]:
    """这一轮可以宣告的情绪（按 `EMOTION_TAGS` 顺序）。任何一条不满足就返回空。"""
    if channel not in DELIVERABLE_CHANNELS or not window_id:
        return ()
    if not get_platform_capabilities(channel).supports_stickers:
        return ()
    store = StickerStore(Path(data_dir) / STICKERS_FILENAME)
    state = store.list_state()
    frequency = str(state.get("frequency") or "")
    if frequency == "never" or _in_cooldown(Path(data_dir), window_id, frequency, now or datetime.now(UTC)):
        return ()
    available = {
        emotion
        for record in store.list_records()
        if _sendable_ref(record) is not None
        for emotion in record.emotions
    }
    return tuple(tag for tag in EMOTION_TAGS if tag in available)


def render_sticker_help(emotions: Collection[str]) -> str:
    """给她的说明。没有可用情绪时返回空串（零内容零 token）。"""
    listed = [tag for tag in EMOTION_TAGS if tag in set(emotions)]
    if not listed:
        return ""
    names = "、".join(f"{tag}（{EMOTION_LABELS.get(tag, tag)}）" for tag in listed)
    return (
        "- `[sticker:情绪]`：可单独发一张表情包，也可放在正文最后。"
        f"想发才发，一轮最多一张；情绪只能是：{names}。"
    )


def parse_sticker_choice(text: str, *, allowed: Collection[str]) -> tuple[str, str | None]:
    """剥掉所有表情包标记，返回 (正文, 她选的情绪或 None)。

    - **一律剥掉**：不合法、没宣告、重复的标记也不能留在发出去的话里；
    - 只认**最后一个**合法且本轮宣告过的情绪（一轮最多一张）；
    - 只有合法标记时，返回空正文及所选情绪。
    """
    if not text or "[" not in text:
        return text, None
    allowed_set = set(allowed)
    choice: str | None = None
    for match in _MARKER.finditer(text):
        tag = _LABEL_TO_TAG.get(match.group(1).strip().lower())
        if tag is not None and tag in allowed_set:
            choice = tag
    cleaned = _MARKER.sub("", text)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned).strip()
    return cleaned, choice


def _match_terms(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.casefold())
    return {
        term
        for word in words
        for term in (
            (word[i:i + 2] for i in range(len(word) - 1))
            if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1
            else (word,)
        )
    }


def pick_sticker_ref(
    data_dir: Path,
    *,
    channel: str,
    window_id: str,
    emotion: str,
    context: str = "",
    sticker_id: str | None = None,
    seed: int = 0,
    now: datetime | None = None,
) -> tuple[str, str] | None:
    """投递前二次核对并选出具体图片：返回 (sticker_id, 平台图片引用)。"""
    if emotion not in sticker_offer(data_dir, channel=channel, window_id=window_id, now=now):
        return None
    store = StickerStore(Path(data_dir) / STICKERS_FILENAME)
    candidates = [
        record
        for record in store.list_records()
        if emotion in record.emotions and _sendable_ref(record) is not None
        and (sticker_id is None or record.sticker_id == sticker_id)
    ]
    if not candidates:
        return None
    terms = _match_terms(context)
    ranked = [
        (len(terms & _match_terms(f"{record.scene_hint} {record.caption}")), record)
        for record in candidates
    ]
    best = max(score for score, _ in ranked)
    matches = [record for score, record in ranked if score == best]
    picked = matches[seed % len(matches)]
    ref = _sendable_ref(picked)
    return (picked.sticker_id, ref) if ref else None


def record_sticker_sent(
    data_dir: Path, window_id: str, *, sticker_id: str | None = None, now: datetime | None = None,
) -> None:
    """记下这个窗口刚发过表情包（冷却从这一刻算）。失败只记日志。"""
    path = Path(data_dir) / STICKER_SENDS_FILENAME
    moment = as_utc(now or datetime.now(UTC))
    try:
        with lock_json(path):
            windows: dict[str, Any] = dict(_read_sends(path))
            windows[window_id] = moment.isoformat()
            atomic_write_json(path, {"schema_version": 1, "windows": windows})
        if sticker_id is not None:
            StickerStore(Path(data_dir) / STICKERS_FILENAME).mark_used(sticker_id, moment)
    except Exception as exc:  # noqa: BLE001 - 冷却记账失败不影响已经发出的消息
        logger.debug("表情包冷却记录失败 window=%s type=%s", window_id, type(exc).__name__)


__all__ = [
    "COOLDOWN_BY_FREQUENCY",
    "DELIVERABLE_CHANNELS",
    "EMOTION_LABELS",
    "STICKER_SENDS_FILENAME",
    "parse_sticker_choice",
    "pick_sticker_ref",
    "record_sticker_sent",
    "render_sticker_help",
    "sticker_offer",
]
