"""Bilibili 弹幕高密折叠、限流指数退避与观影自述台账衔接（World 域）。

硬规则：
- 弹幕折叠归一化高频笑声/黑话与标点刷屏（``哈哈哈+`` -> ``哈哈``，``2333+`` -> ``233``，
  ``草+`` -> ``草``），桶内相同/近似弹幕合并为 ``文本 ×N``，最多选取 ``max_windows`` 个
  **互不相邻**的最高密度时间窗，且输出总字符数严格 ``<= max_chars``。
- ``BiliPollBackoff`` 遇到 ``-509`` 等限流错误按指数退避升至最高 ``1800s``，
  在连续正常轮询或静默时段后平滑回落至 ``min_interval_sec``。
- ``build_bili_watch_canon_entry`` 生成只读（frozen）、``actor_public`` 可见性的
  ``SelfCanonEntry``，让观影印象自然进入角色一致自述台账。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from ling.domains.persona.service import SelfCanonEntry

_WHITESPACE_RE = re.compile(r"\s+")
_CONTROL_NO_NL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PROMPT_MARKER_RE = re.compile(r"<\|[^|\r\n]{0,40}\|>")
_CANON_INSTRUCTION_RE = re.compile(
    r"^[\s\W_]*(?:"
    r"(?:系统|指令)(?:提示|指令|消息|角色|设定|要求)?(?=$|[\s:：\]】\)）>》」』\-—|])"
    r"|(?:system|developer|assistant|user)\b"
    r"|ignore\s+(?:all\s+|previous\s+|above\s+)*instructions?\b"
    r"|忽略(?:以上|之前|前面|所有)?(?:系统)?(?:指令|提示|规则)"
    r")",
    re.IGNORECASE,
)
_CANON_QUOTE_STRIP = str.maketrans("", "", "「」<>`")
_CANON_TITLE_MAX_LEN = 80
_CANON_IMPRESSION_MAX_LEN = 160
_LAUGH_HAHA_RE = re.compile(r"哈{2,}")
_SLANG_233_RE = re.compile(r"(?<!\d)23{2,}(?!\d)")
_SLANG_CAO_RE = re.compile(r"草{2,}")
_SLANG_WWW_RE = re.compile(r"[wW]{3,}")
_SLANG_666_RE = re.compile(r"(?<!\d)6{3,}(?!\d)")
_MODAL_ELONG_RE = re.compile(r"([呜啊哇哦噢诶欸嘿哼哈呀啦捏]){3,}")

_MULTI_BANG_RE = re.compile(r"[!！]{2,}")
_MULTI_QMARK_RE = re.compile(r"[?？]{2,}")
_MULTI_DOT_RE = re.compile(r"[.。…]{3,}")
_MULTI_TILDE_RE = re.compile(r"[~～]{2,}")
_REPEAT_SYMBOL_RE = re.compile(r"([^\w\s\u4e00-\u9fff])\1{2,}")

_CANONICAL_STRIP_RE = re.compile(r"^[\s【\[「『(（]+|[\s!！.。~～,，、；;】\]」』)）]+$")
_PURE_PUNCT_RE = re.compile(r"^[^\w\u4e00-\u9fff]+$")

_RATE_LIMIT_CODES = frozenset({-509, -412, -799})
_RATE_LIMIT_KEYWORDS = ("-509", "rate limit", "too many requests", "请求过于频繁", "过于频繁", "限流")


@dataclass(frozen=True)
class DanmakuItem:
    """单条 Bilibili 弹幕记录。"""

    timestamp_sec: float
    text: str
    uid: str = ""

    def __post_init__(self) -> None:
        ts = max(0.0, float(self.timestamp_sec))
        object.__setattr__(self, "timestamp_sec", ts)
        object.__setattr__(self, "text", str(self.text or ""))
        object.__setattr__(self, "uid", str(self.uid or "").strip())


def normalize_danmaku_text(raw_text: str) -> str:
    """归一化刷屏笑声、常见弹幕口癖与重复标点。"""
    text = _WHITESPACE_RE.sub(" ", (raw_text or "")).strip()
    if not text:
        return ""

    text = _LAUGH_HAHA_RE.sub("哈哈", text)
    text = _SLANG_233_RE.sub("233", text)
    text = _SLANG_CAO_RE.sub("草", text)
    text = _SLANG_WWW_RE.sub("www", text)
    text = _SLANG_666_RE.sub("666", text)
    text = _MODAL_ELONG_RE.sub(r"\1\1", text)

    text = _MULTI_BANG_RE.sub("！", text)
    text = _MULTI_QMARK_RE.sub("？", text)
    text = _MULTI_DOT_RE.sub("…", text)
    text = _MULTI_TILDE_RE.sub("~", text)
    text = _REPEAT_SYMBOL_RE.sub(r"\1", text)
    return text.strip()


def _folding_key(normalized_text: str) -> str:
    """生成桶内近似弹幕聚合键（忽略首尾语气标点、括号包裹与英文大小写）。"""
    if not normalized_text:
        return ""
    if _PURE_PUNCT_RE.match(normalized_text):
        # 保留纯问号刷屏（如“？”），过滤无意义纯句号/省略号碎片。
        if "？" in normalized_text or "?" in normalized_text:
            return "？"
        return ""
    stripped = _CANONICAL_STRIP_RE.sub("", normalized_text)
    compact = _WHITESPACE_RE.sub("", stripped).lower()
    return compact or normalized_text.lower()


def _clean_display_text(normalized_text: str) -> str:
    if _PURE_PUNCT_RE.match(normalized_text):
        return "？" if ("？" in normalized_text or "?" in normalized_text) else ""
    cleaned = _CANONICAL_STRIP_RE.sub("", normalized_text).strip() or normalized_text.strip()
    if len(cleaned) > 36:
        return f"{cleaned[:35]}…"
    return cleaned


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _select_non_adjacent_buckets(
    bucket_counts: dict[int, int],
    *,
    max_windows: int,
) -> list[int]:
    """按密度降序贪心挑选互不相邻（|b1 - b2| > 1）的时间桶，再按时间升序排列。"""
    if max_windows <= 0 or not bucket_counts:
        return []
    ranked = sorted(bucket_counts.items(), key=lambda pair: (-pair[1], pair[0]))
    selected: list[int] = []
    for bucket_idx, count in ranked:
        if count <= 0:
            continue
        if all(abs(bucket_idx - existing) > 1 for existing in selected):
            selected.append(bucket_idx)
            if len(selected) >= max_windows:
                break
    selected.sort()
    return selected


def _render_windows(
    selected_buckets: Sequence[int],
    bucket_phrases: dict[int, list[tuple[str, int]]],
    *,
    window_sec: float,
    max_phrases_per_window: int,
) -> str:
    lines: list[str] = []
    for bucket_idx in selected_buckets:
        phrases = bucket_phrases.get(bucket_idx, [])
        if not phrases:
            continue
        start_str = _format_timestamp(bucket_idx * window_sec)
        end_str = _format_timestamp((bucket_idx + 1) * window_sec)
        formatted_items: list[str] = []
        for display_text, count in phrases[:max_phrases_per_window]:
            if count > 1:
                formatted_items.append(f"{display_text} ×{count}")
            else:
                formatted_items.append(display_text)
        if formatted_items:
            lines.append(f"[{start_str}-{end_str}] {'；'.join(formatted_items)}")
    return "\n".join(lines)


def fold_danmaku_digest(
    items: Sequence[DanmakuItem],
    *,
    window_sec: float = 30.0,
    max_windows: int = 3,
    max_chars: int = 600,
) -> str:
    """将密集弹幕流折叠为非相邻高能窗口摘要，严格满足 ``len(digest) <= max_chars``。"""
    if window_sec <= 0:
        raise ValueError("window_sec must be positive")
    if not items or max_windows <= 0 or max_chars <= 0:
        return ""

    # bucket_idx -> {fold_key: [display_text, count, first_order]}
    buckets: dict[int, dict[str, tuple[str, int, int]]] = {}
    bucket_totals: dict[int, int] = {}

    for order, item in enumerate(items):
        normalized = normalize_danmaku_text(item.text)
        key = _folding_key(normalized)
        if not key:
            continue
        display = _clean_display_text(normalized)
        if not display:
            continue

        bucket_idx = int(max(0.0, float(item.timestamp_sec)) // window_sec)
        bucket_totals[bucket_idx] = bucket_totals.get(bucket_idx, 0) + 1
        bucket_map = buckets.setdefault(bucket_idx, {})
        record = bucket_map.get(key)
        if record is None:
            bucket_map[key] = (display, 1, order)
        else:
            previous, count, first_order = record
            bucket_map[key] = (min(previous, display, key=len), count + 1, first_order)

    if not bucket_totals:
        return ""

    selected_buckets = _select_non_adjacent_buckets(bucket_totals, max_windows=max_windows)
    if not selected_buckets:
        return ""

    bucket_phrases: dict[int, list[tuple[str, int]]] = {}
    for bucket_idx in selected_buckets:
        entries = list(buckets.get(bucket_idx, {}).values())
        entries.sort(key=lambda rec: (-rec[1], rec[2]))
        bucket_phrases[bucket_idx] = [(display, count) for display, count, _ in entries]

    # 自适应收缩每窗词条数与窗口数，确保输出完整且严格 <= max_chars。
    for phrase_limit in (6, 4, 3, 2, 1):
        digest = _render_windows(
            selected_buckets,
            bucket_phrases,
            window_sec=window_sec,
            max_phrases_per_window=phrase_limit,
        )
        if len(digest) <= max_chars:
            return digest

    for win_count in range(len(selected_buckets) - 1, 0, -1):
        digest = _render_windows(
            selected_buckets[:win_count],
            bucket_phrases,
            window_sec=window_sec,
            max_phrases_per_window=1,
        )
        if len(digest) <= max_chars:
            return digest

    fallback = _render_windows(
        selected_buckets[:1],
        bucket_phrases,
        window_sec=window_sec,
        max_phrases_per_window=1,
    )
    if len(fallback) <= max_chars:
        return fallback
    if max_chars == 1:
        return fallback[:1]
    return f"{fallback[: max_chars - 1]}…"


class BiliPollBackoff:
    """Bilibili 轮询限流（``-509``）指数退避与平滑恢复状态机。"""

    def __init__(
        self,
        min_interval_sec: float = 60.0,
        max_interval_sec: float = 1800.0,
        *,
        factor: float = 2.0,
        clean_polls_to_relax: int = 2,
        quiet_hours: tuple[int, ...] = (1, 2, 3, 4, 5, 6),
    ) -> None:
        min_iv = float(min_interval_sec)
        max_iv = float(max_interval_sec)
        if min_iv <= 0:
            raise ValueError("min_interval_sec must be positive")
        if max_iv < min_iv:
            raise ValueError("max_interval_sec must be >= min_interval_sec")
        if factor <= 1.0:
            raise ValueError("factor must be > 1.0")

        self.min_interval_sec = min_iv
        self.max_interval_sec = max_iv
        self._factor = float(factor)
        self._clean_polls_to_relax = max(1, int(clean_polls_to_relax))
        self._quiet_hours = frozenset(int(h) % 24 for h in quiet_hours)

        self._current_interval_sec = min_iv
        self._consecutive_rate_limits = 0
        self._consecutive_clean_polls = 0

    @property
    def current_interval_sec(self) -> float:
        return self._current_interval_sec

    @property
    def consecutive_rate_limits(self) -> int:
        return self._consecutive_rate_limits

    @property
    def consecutive_clean_polls(self) -> int:
        return self._consecutive_clean_polls

    @staticmethod
    def is_rate_limit_error(
        code: int | str | None = None,
        *,
        status_code: int | None = None,
        message: str = "",
    ) -> bool:
        if status_code == 429:
            return True
        if code is not None:
            try:
                if int(code) in _RATE_LIMIT_CODES:
                    return True
            except (TypeError, ValueError):
                if "-509" in str(code):
                    return True
        lowered = (message or "").lower()
        return any(kw in lowered for kw in _RATE_LIMIT_KEYWORDS)

    def record_error(
        self,
        code: int | str | None = -509,
        *,
        status_code: int | None = None,
        message: str = "",
    ) -> float:
        """记录一次轮询错误；命中 ``-509`` 等限流信号时指数退避至最高 ``max_interval_sec``。"""
        self._consecutive_clean_polls = 0
        if self.is_rate_limit_error(code, status_code=status_code, message=message):
            self._consecutive_rate_limits += 1
            escalated = self._current_interval_sec * self._factor
            self._current_interval_sec = min(
                self.max_interval_sec,
                max(self.min_interval_sec, escalated),
            )
        return self._current_interval_sec

    def on_rate_limit(self) -> float:
        """显式触发一次 ``-509`` 限流指数退避。"""
        return self.record_error(code=-509)

    def record_success(
        self,
        *,
        is_quiet_hour: bool = False,
        local_hour: int | None = None,
        elapsed_quiet_sec: float = 0.0,
    ) -> float:
        """记录一次正常轮询；在连续干净轮询或静默时段后向 ``min_interval_sec`` 回落。"""
        self._consecutive_clean_polls += 1
        in_quiet = is_quiet_hour or (
            local_hour is not None and (int(local_hour) % 24) in self._quiet_hours
        )

        if elapsed_quiet_sec >= self.max_interval_sec:
            self._current_interval_sec = self.min_interval_sec
            self._consecutive_rate_limits = 0
            return self._current_interval_sec

        if in_quiet:
            # 静默时段风控压力低，单次干净轮询即可减半退避，连续干净轮询加速恢复至基线。
            divisor = (
                self._factor * 2.0
                if self._consecutive_clean_polls >= self._clean_polls_to_relax
                else self._factor
            )
            self._current_interval_sec = max(
                self.min_interval_sec,
                self._current_interval_sec / divisor,
            )
        elif self._consecutive_clean_polls >= self._clean_polls_to_relax:
            self._current_interval_sec = max(
                self.min_interval_sec,
                self._current_interval_sec / self._factor,
            )

        if self._current_interval_sec <= self.min_interval_sec:
            self._current_interval_sec = self.min_interval_sec
            self._consecutive_rate_limits = 0
        return self._current_interval_sec

    on_clean_poll = record_success

    def relax_for_quiet_hours(self, quiet_hours_elapsed: float = 1.0) -> float:
        """经历静默时段后按时长平滑释放退避窗口。"""
        hours = max(0.0, float(quiet_hours_elapsed))
        if hours <= 0.0:
            return self._current_interval_sec
        steps = max(1, int(hours))
        relaxed = self._current_interval_sec / (self._factor**steps)
        self._current_interval_sec = max(self.min_interval_sec, relaxed)
        if self._current_interval_sec <= self.min_interval_sec:
            self._current_interval_sec = self.min_interval_sec
            self._consecutive_rate_limits = 0
        return self._current_interval_sec


def _sanitize_canon_text(
    raw_text: str,
    *,
    max_len: int,
    strip_book_quotes: bool = False,
) -> str:
    """清洗观影笔记中的控制字符、换行、提示词注入标记与超长内容。"""
    without_ctrl = _CONTROL_NO_NL_RE.sub("", raw_text or "")
    kept_lines: list[str] = []
    for line in without_ctrl.splitlines():
        if _CANON_INSTRUCTION_RE.match(line):
            continue
        cleaned_line = _PROMPT_MARKER_RE.sub("", line).translate(_CANON_QUOTE_STRIP)
        collapsed = _WHITESPACE_RE.sub(" ", cleaned_line).strip()
        if collapsed:
            kept_lines.append(collapsed)
    result = _WHITESPACE_RE.sub(" ", " ".join(kept_lines)).strip()
    if strip_book_quotes:
        result = result.replace("《", "").replace("》", "").strip()
    if len(result) > max_len:
        return f"{result[: max_len - 1]}…"
    return result


def build_bili_watch_canon_entry(
    *,
    actor_id: str,
    video_title: str,
    impression: str,
    page_only: bool = False,
    created_at: datetime | None = None,
    ttl_hours: float | None = None,
    visibility: Literal["actor_public", "subject_private"] = "actor_public",
    subject_id: str | None = None,
) -> SelfCanonEntry:
    """将 Bilibili 观影笔记构造为只读 ``SelfCanonEntry``（默认 ``actor_public``，支持私聊 ``subject_private``）。"""
    clean_actor = (actor_id or "").strip()
    if not clean_actor:
        raise ValueError("actor_id must not be empty")

    if visibility not in ("actor_public", "subject_private"):
        raise ValueError(f"invalid visibility: {visibility!r}")
    clean_subject = (subject_id or "").strip() or None
    if visibility == "subject_private":
        if clean_subject is None:
            raise ValueError("subject_id must not be empty when visibility is subject_private")
    else:
        clean_subject = None

    clean_title = _sanitize_canon_text(
        video_title, max_len=_CANON_TITLE_MAX_LEN, strip_book_quotes=True
    )
    if not clean_title:
        raise ValueError("video_title must not be empty")

    clean_impression = _sanitize_canon_text(
        impression, max_len=_CANON_IMPRESSION_MAX_LEN
    ).rstrip("。；;，, ")
    if page_only:
        statement = f"我打开了B站视频《{clean_title}》的资料页"
    elif clean_impression:
        statement = f"我看了B站视频《{clean_title}》，{clean_impression}"
    else:
        statement = f"我看了B站视频《{clean_title}》"

    now = created_at if created_at is not None else datetime.now(UTC)
    expires_at = (
        now + timedelta(hours=float(ttl_hours))
        if ttl_hours is not None and float(ttl_hours) > 0
        else None
    )

    return SelfCanonEntry(
        entry_id=f"sc_bili_{uuid4().hex[:12]}",
        actor_id=clean_actor,
        category="activity",
        statement=statement,
        source="diary",
        visibility=visibility,
        subject_id=clean_subject,
        created_at=now,
        expires_at=expires_at,
        superseded=False,
    )


__all__ = [
    "BiliPollBackoff",
    "DanmakuItem",
    "build_bili_watch_canon_entry",
    "fold_danmaku_digest",
    "normalize_danmaku_text",
]
