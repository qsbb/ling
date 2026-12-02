"""自然表达节律（Message Chunking & Cadence v2）。

将自然口语多句回复整理为更贴近人类打字节奏的多气泡发送计划：
- 代码块、Markdown 列表/标题、极短句（<= 18 字）或不支持多气泡的平台保持单条直发；
- 引号/括号/书名号/代码围栏安全拆句，绝不在未闭合配对符内部切分气泡；
- 普通口语多句最多拆分为 3 条非空气泡；
- 后续气泡延迟结合字数、社交电量（低电量略慢）与唤醒度（高唤醒略快）计算，
  且所有气泡的 ``delay_ms`` 之和严格 ``<= 2500``；
- 提供多段语音 WAV 时长控速（``plan_audio_segment_delays``）与通道分层回复延迟
  （``compute_channel_response_delay_ms``）。
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

MAX_CHUNKS = 3
MAX_TOTAL_DELAY_MS = 2500
_SHORT_TEXT_THRESHOLD = 18

GENTLE_DELAY_MIN_MS = 10_000
GENTLE_DELAY_MAX_MS = 180_000
REALISTIC_DELAY_MIN_MS = 300_000
REALISTIC_DELAY_MAX_MS = 1_200_000
LOW_BATTERY_THRESHOLD = 0.4

_MARKDOWN_STRUCTURE = re.compile(
    r"(?m)^\s*(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s+|\|.+\|)"
)
_SENTENCE_END_CHARS = frozenset("。！？!?~～")
_OPEN_TO_CLOSE: dict[str, str] = {
    "“": "”",
    "「": "」",
    "『": "』",
    "(": ")",
    "（": "）",
    "《": "》",
    "【": "】",
    "[": "]",
}
_CLOSE_CHARS = frozenset(_OPEN_TO_CLOSE.values())
_FENCE_LINE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


@dataclass(frozen=True)
class DeliveryChunk:
    """单条待投递气泡与发送前自然停顿时长（毫秒）。"""

    text: str
    delay_ms: int


def _clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    return max(minimum, min(float(value), maximum))


def _is_structured_markdown(text: str) -> bool:
    if "```" in text or "~~~" in text:
        return True
    return _MARKDOWN_STRUCTURE.search(text) is not None


def _split_natural_sentences(text: str) -> list[str]:
    """引号/括号/书名号/代码围栏安全的自然断句器。

    - 绝不在未闭合的 ``""`` / ``“”`` / ``「」`` / ``『』`` / ``()`` / ``（）`` /
      ``《》`` / ``【】`` / ``[]`` 或代码围栏内部切分；
    - 遇到未闭合配对符时，该配对符之前的句子照常切分，之后保持完整，绝不抛错。
    """
    segments: list[str] = []
    buf: list[str] = []
    stack: list[str] = []
    fence: str | None = None

    def _flush() -> None:
        piece = "".join(buf).strip()
        buf.clear()
        if piece:
            segments.append(piece)

    lines = text.splitlines(keepends=True)
    for line in lines:
        # 代码围栏检测（行首 0-3 空格起头的 ``` 或 ~~~）
        if fence is None:
            match = _FENCE_LINE.match(line)
            if match:
                fence = match.group(1)
                buf.append(line)
                continue
        else:
            buf.append(line)
            stripped = line.lstrip(" ")
            if (
                len(line) - len(stripped) <= 3
                and stripped.startswith(fence[0] * len(fence))
                and not stripped.strip().strip(fence[0])
            ):
                fence = None
            continue

        stripped_line = line.rstrip("\r\n")
        if not stripped_line.strip():
            if not stack:
                _flush()
            else:
                buf.append(line)
            continue

        n = len(stripped_line)
        i = 0
        while i < n:
            ch = stripped_line[i]
            buf.append(ch)
            if ch == '"':
                # 转义双引号不切换配对栈
                escaped = i > 0 and stripped_line[i - 1] == "\\"
                if not escaped:
                    if stack and stack[-1] == '"':
                        stack.pop()
                    else:
                        stack.append('"')
                i += 1
                continue

            if ch in _OPEN_TO_CLOSE:
                stack.append(_OPEN_TO_CLOSE[ch])
                i += 1
                continue

            if ch in _CLOSE_CHARS and stack and stack[-1] == ch:
                stack.pop()
                i += 1
                continue

            if ch in _SENTENCE_END_CHARS and not stack:
                # 吸收连续句末标点（如 "！！" / "？！" / "～～"）
                while i + 1 < n and stripped_line[i + 1] in _SENTENCE_END_CHARS:
                    i += 1
                    buf.append(stripped_line[i])
                _flush()
                i += 1
                continue

            i += 1

        if not stack:
            _flush()
        else:
            buf.append("\n")

    _flush()
    return segments


def _merge_to_max_chunks(segments: list[str], max_chunks: int) -> list[str]:
    """将多句平稳归并为最多 ``max_chunks`` 条气泡，避免零碎碎片。"""
    if len(segments) <= max_chunks:
        return segments
    # 尽量保持每条气泡语义完整且长度均衡，最多保留 max_chunks 条。
    buckets: list[list[str]] = [[] for _ in range(max_chunks)]
    total = len(segments)
    for idx, seg in enumerate(segments):
        bucket_idx = min(max_chunks - 1, (idx * max_chunks) // total)
        buckets[bucket_idx].append(seg)
    return ["".join(bucket).strip() for bucket in buckets if bucket]


def _compute_delay_ms(chunk_text: str, *, social_battery: float, arousal: float) -> int:
    battery = _clamp(social_battery, 0.0, 1.0)
    arousal_val = _clamp(arousal, 0.0, 1.0)
    base_ms = 260.0 + min(len(chunk_text), 40) * 24.0
    # 低电量略慢（最多 +45%），高唤醒略快（最多 -25%）。
    battery_factor = 1.0 + (1.0 - battery) * 0.45
    arousal_factor = 1.0 - arousal_val * 0.25
    return max(150, int(round(base_ms * battery_factor * arousal_factor)))


def plan_delivery_chunks(
    text: str,
    *,
    social_battery: float = 0.8,
    arousal: float = 0.4,
    supports_multi_bubble: bool = True,
) -> list[DeliveryChunk]:
    """规划自然表达节律气泡列表与停顿时长。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return []

    if (
        not supports_multi_bubble
        or len(cleaned) <= _SHORT_TEXT_THRESHOLD
        or _is_structured_markdown(cleaned)
    ):
        return [DeliveryChunk(text=cleaned, delay_ms=0)]

    segments = _split_natural_sentences(cleaned)
    if len(segments) <= 1:
        return [DeliveryChunk(text=cleaned, delay_ms=0)]

    grouped = _merge_to_max_chunks(segments, MAX_CHUNKS)
    if len(grouped) <= 1:
        return [DeliveryChunk(text=grouped[0], delay_ms=0)]

    raw_delays = [0] + [
        _compute_delay_ms(chunk, social_battery=social_battery, arousal=arousal)
        for chunk in grouped[1:]
    ]

    total_delay = sum(raw_delays)
    if total_delay > MAX_TOTAL_DELAY_MS:
        scale = MAX_TOTAL_DELAY_MS / total_delay
        scaled = [0] + [max(1, int(delay * scale)) for delay in raw_delays[1:]]
        # 整数缩放后做兜底校验，确保严格不超过硬上限。
        while sum(scaled) > MAX_TOTAL_DELAY_MS:
            for idx in range(len(scaled) - 1, 0, -1):
                if scaled[idx] > 1 and sum(scaled) > MAX_TOTAL_DELAY_MS:
                    scaled[idx] -= 1
        raw_delays = scaled

    return [
        DeliveryChunk(text=chunk, delay_ms=delay)
        for chunk, delay in zip(grouped, raw_delays, strict=True)
    ]


def plan_audio_segment_delays(
    durations_sec: Sequence[float],
    *,
    ms_per_sec: float = 850.0,
    poll_interval_ms: int = 50,
) -> list[int]:
    """按多段语音实际 WAV 时长比例计算发送间隔（毫秒），并对齐中断轮询步长。

    - 返回列表长度与 ``durations_sec`` 相同；
    - 0、负数或非有限时长（NaN/Inf）安全钳制为 0，不产生负延迟；
    - 当 ``poll_interval_ms > 0`` 时，输出严格为 ``poll_interval_ms`` 的整数倍，
      便于调用方按固定步长（默认 50ms）轮询中断信号；
    - 时长单调不减时，返回延迟单调不减。
    """
    rate = float(ms_per_sec)
    if not math.isfinite(rate) or rate <= 0.0:
        return [0 for _ in durations_sec]

    step = int(poll_interval_ms)
    delays: list[int] = []
    for raw_dur in durations_sec:
        dur = float(raw_dur)
        if not math.isfinite(dur) or dur <= 0.0:
            delays.append(0)
            continue
        raw_ms = dur * rate
        quantized = int(round(raw_ms / step)) * step if step > 0 else int(round(raw_ms))
        delays.append(max(0, quantized))
    return delays


def compute_channel_response_delay_ms(
    *,
    channel: str,
    mode: Literal["instant", "gentle", "realistic"] = "instant",
    social_battery: float = 0.8,
    is_busy: bool = False,
    user_urgent: bool = False,
) -> int:
    """按通道与模式计算异步回复前等待时长（毫秒），纯确定性函数。

    规则：
    - ``web`` 通道、``mode="instant"`` 或 ``user_urgent=True`` 始终返回 ``0``；
    - ``mode="gentle"``：返回 ``[10_000, 180_000]``（10s~3m），随低电量与忙碌度单调增大；
    - ``mode="realistic"``：
      - 当 ``is_busy=True`` 或 ``social_battery <= 0.4`` 时，进入真实慢回档
        ``[300_000, 1_200_000]``（5m~20m）；
      - 当不忙且电量充沛（``social_battery > 0.4``）时，保持轻柔响应档
        ``[10_000, 120_000]``（< 300_000），与忙碌/低电量档清晰区分。
    """
    normalized_channel = str(channel or "").strip().lower()
    normalized_mode = str(mode or "instant").strip().lower()

    if normalized_channel == "web" or normalized_mode == "instant" or user_urgent:
        return 0

    battery = _clamp(social_battery, 0.0, 1.0)
    fatigue = 1.0 - battery

    if normalized_mode == "gentle":
        load = _clamp(fatigue * 0.65 + (0.5 if is_busy else 0.0), 0.0, 1.0)
        delay = GENTLE_DELAY_MIN_MS + int(
            round(load * (GENTLE_DELAY_MAX_MS - GENTLE_DELAY_MIN_MS))
        )
        return max(GENTLE_DELAY_MIN_MS, min(delay, GENTLE_DELAY_MAX_MS))

    if normalized_mode == "realistic":
        if is_busy or battery <= LOW_BATTERY_THRESHOLD:
            load = _clamp(fatigue * 0.7 + (0.45 if is_busy else 0.0), 0.0, 1.0)
            delay = REALISTIC_DELAY_MIN_MS + int(
                round(load * (REALISTIC_DELAY_MAX_MS - REALISTIC_DELAY_MIN_MS))
            )
            return max(REALISTIC_DELAY_MIN_MS, min(delay, REALISTIC_DELAY_MAX_MS))
        # 不忙且电量充沛（battery > 0.4）：明显快于忙/低电量档，落在 [10_000, 120_000]
        idle_ratio = _clamp(fatigue / (1.0 - LOW_BATTERY_THRESHOLD), 0.0, 1.0)
        delay = GENTLE_DELAY_MIN_MS + int(round(idle_ratio * (120_000 - GENTLE_DELAY_MIN_MS)))
        return max(GENTLE_DELAY_MIN_MS, min(delay, 120_000))

    raise ValueError(f"Unsupported cadence response mode: {mode!r}")


__all__ = [
    "DeliveryChunk",
    "GENTLE_DELAY_MAX_MS",
    "GENTLE_DELAY_MIN_MS",
    "LOW_BATTERY_THRESHOLD",
    "MAX_CHUNKS",
    "MAX_TOTAL_DELAY_MS",
    "REALISTIC_DELAY_MAX_MS",
    "REALISTIC_DELAY_MIN_MS",
    "compute_channel_response_delay_ms",
    "plan_audio_segment_delays",
    "plan_delivery_chunks",
]


GroupInterestAction = Literal["ignore", "light_react", "defer_and_watch", "reply"]


@dataclass(frozen=True)
class GroupInterestPlan:
    action: GroupInterestAction
    score: float
    reason: str
    defer_seconds: int | None = None
    repeat_text: str | None = None
    repeat_chain_id: str | None = None

    def telemetry(self) -> dict[str, object]:
        return {
            "decision": self.action, "score": self.score, "reason_code": self.reason,
            "defer_seconds": self.defer_seconds, "repeat_candidate": self.repeat_text is not None,
        }

    @property
    def respond(self) -> bool:
        return self.action == "reply"


def evaluate_group_interest(
    *,
    addressed: bool = False,
    jargon_hit: bool = False,
    topic_hit: bool = False,
    repeat_text: str | None = None,
    repeat_count: int = 0,
    messages_per_minute: int = 0,
    seconds_since_reply: float = math.inf,
    activity_level: float = 0.5,
    repeat_willingness: float = 0.2,
    repeat_roll: float = 1.0,
    budget_exhausted: bool = False,
    quiet_hours: bool = False,
    can_react: bool = True,
    recheck: bool = False,
) -> GroupInterestPlan:
    """Score spontaneous interaction after applying the existing group hard limits."""
    if addressed:
        return GroupInterestPlan("reply", 1.0, "directly_addressed")
    if quiet_hours:
        return GroupInterestPlan("ignore", 0.0, "quiet_hours")
    if budget_exhausted:
        return GroupInterestPlan("ignore", 0.0, "group_budget_exceeded")

    score = round(_clamp(
        0.13 + 0.28 * _clamp(activity_level)
        + 0.52 * jargon_hit + 0.38 * topic_hit
        - min(0.35, max(0, messages_per_minute - 8) * 0.018)
        - 0.32 * _clamp((25 - seconds_since_reply) / 25),
    ), 3)
    if score >= 0.78:
        return GroupInterestPlan("reply", score, "topic_interest")
    if (
        repeat_text and repeat_count in (2, 3) and not recheck
        and seconds_since_reply >= 25 and messages_per_minute <= 16
        and repeat_roll < 0.25 * _clamp(repeat_willingness)
    ):
        return GroupInterestPlan("light_react", score, "repeat_chain", repeat_text=repeat_text)
    if score >= 0.54 and not recheck:
        return GroupInterestPlan("defer_and_watch", score, "watch_topic", defer_seconds=5)
    if score >= 0.35 and can_react:
        return GroupInterestPlan("light_react", score, "light_interest")
    fallback = "watch_complete" if recheck else "low_interest"
    return GroupInterestPlan("ignore", score, fallback)
