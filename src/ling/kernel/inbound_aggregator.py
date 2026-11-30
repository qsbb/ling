"""入站聚合器与零 LLM 社交微守卫（Sprint A1）。

本模块只放**纯确定性**逻辑，不调用模型、不读时钟（时间一律由调用方以
`timestamp_ms` 传入），因此可以逐条单测。

## 提供什么

| 能力 | 入口 |
| --- | --- |
| 连发防抖 + 多气泡折叠（保留全部 `image_urls`） | `InboundAggregator` / `merge_inbound_items` |
| 生成前打断抢占分类 | `classify_steering` |
| 群聊反向唤醒（裸 `@Bot` 找回上一句） | `resolve_reverse_wake` |
| 客套闭环 / 多 Bot 互聊熔断 | `AirGuard` |
| 7 级群聊指向分类 | `classify_group_target` |
| 显式退场信号 | `SILENCE_MARKER` / `is_explicit_silence` / `strip_silence_marker` |

本模块**不得**反向依赖 `ling.kernel.autonomy`（后者会再导出这里的符号）。
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

# --------------------------------------------------------------------------
# 入站条目与折叠
# --------------------------------------------------------------------------

# Web 实时聊天保持即时；异步 IM 给用户一个"把话说完"的短窗口。
DEFAULT_DEBOUNCE_MS: Mapping[str, int] = {
    "web": 0,
    "onebot": 1000,
    "qqbot": 1000,
    "wechat": 1000,
}

SteeringKind = Literal["same_task", "new_task", "preempt_only"]
MergeMode = Literal["append", "replace"]


@dataclass(frozen=True)
class InboundTurnItem:
    """一条尚未被消费的入站消息（一个"气泡"）。"""

    text: str
    image_urls: Sequence[str] = ()
    timestamp_ms: int = 0
    sender_id: str = ""
    message_id: str = ""
    is_bare_at: bool = False

    def __post_init__(self) -> None:
        # 统一成 tuple：frozen dataclass 里要用 object.__setattr__。
        object.__setattr__(self, "image_urls", tuple(self.image_urls))


@dataclass(frozen=True)
class MergedInboundTurn:
    """多个气泡折叠后的一轮输入。"""

    text: str
    image_urls: tuple[str, ...]
    sender_id: str
    sender_ids: tuple[str, ...]
    message_ids: tuple[str, ...]
    first_timestamp_ms: int
    last_timestamp_ms: int
    count: int


def _dedupe_keep_order(urls: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return tuple(out)


def merge_inbound_items(
    items: Sequence[InboundTurnItem],
    *,
    mode: MergeMode = "append",
) -> MergedInboundTurn:
    """把连发的多条入站消息折叠成一轮。纯函数，结果只取决于入参。

    - 按 `timestamp_ms` 稳定排序（同刻保持传入顺序）。
    - `append`：文本按顺序以换行拼接；`replace`：只保留最后一条非空文本。
    - **无论哪种模式，所有 `image_urls` 都保留**（按首次出现去重）——被
      后一条"取代"的气泡里的图不能丢。
    """
    if mode not in ("append", "replace"):
        raise ValueError(f"unknown merge mode: {mode!r}")
    if not items:
        raise ValueError("merge_inbound_items needs at least one item")

    ordered = sorted(items, key=lambda it: it.timestamp_ms)  # sorted 是稳定排序
    texts = [it.text.strip() for it in ordered if it.text and it.text.strip()]
    text = "\n".join(texts) if mode == "append" else texts[-1] if texts else ""

    images: list[str] = []
    for it in ordered:
        images.extend(it.image_urls)

    sender_ids: list[str] = []
    for it in ordered:
        if it.sender_id not in sender_ids:
            sender_ids.append(it.sender_id)

    return MergedInboundTurn(
        text=text,
        image_urls=_dedupe_keep_order(images),
        sender_id=ordered[-1].sender_id,
        sender_ids=tuple(sender_ids),
        message_ids=tuple(it.message_id for it in ordered if it.message_id),
        first_timestamp_ms=ordered[0].timestamp_ms,
        last_timestamp_ms=ordered[-1].timestamp_ms,
        count=len(ordered),
    )


class InboundAggregator:
    """按会话键缓冲连发消息；到点（静默满 debounce）后一次性取出。

    不起线程、不 sleep、不读时钟：调用方在自己的事件循环里用
    `ready_at_ms()` 决定何时醒来，用 `is_ready(now_ms)` 复核，再 `take()`。
    """

    def __init__(
        self,
        debounce_ms_by_channel: Mapping[str, int] | None = None,
        *,
        default_debounce_ms: int = 0,
    ) -> None:
        table = dict(DEFAULT_DEBOUNCE_MS)
        if debounce_ms_by_channel:
            table.update(debounce_ms_by_channel)
        for channel, ms in table.items():
            if ms < 0:
                raise ValueError(f"debounce for {channel!r} must be >= 0, got {ms}")
        if default_debounce_ms < 0:
            raise ValueError("default_debounce_ms must be >= 0")
        self._debounce = table
        self._default = default_debounce_ms
        self._pending: dict[str, list[InboundTurnItem]] = {}
        self._channel: dict[str, str] = {}

    def debounce_ms_for(self, channel: str) -> int:
        return self._debounce.get(channel, self._default)

    def push(self, key: str, channel: str, item: InboundTurnItem) -> SteeringKind | None:
        """缓冲一条消息。返回它相对"已缓冲文本"的打断分类（首条返回 None）。"""
        bucket = self._pending.setdefault(key, [])
        steering: SteeringKind | None = None
        if bucket:
            prev_text = merge_inbound_items(bucket).text
            steering = classify_steering(prev_text, item.text)
        bucket.append(item)
        self._channel[key] = channel
        return steering

    def pending(self, key: str) -> tuple[InboundTurnItem, ...]:
        """还没被消费的消息（给反向唤醒用）。"""
        return tuple(self._pending.get(key, ()))

    def ready_at_ms(self, key: str) -> int | None:
        bucket = self._pending.get(key)
        if not bucket:
            return None
        last = max(it.timestamp_ms for it in bucket)
        return last + self.debounce_ms_for(self._channel.get(key, ""))

    def is_ready(self, key: str, now_ms: int) -> bool:
        at = self.ready_at_ms(key)
        return at is not None and now_ms >= at

    def take(self, key: str, *, mode: MergeMode = "append") -> MergedInboundTurn | None:
        """取出并清空该键下的缓冲；没有缓冲返回 None。不检查是否到点。"""
        bucket = self._pending.pop(key, None)
        self._channel.pop(key, None)
        if not bucket:
            return None
        return merge_inbound_items(bucket, mode=mode)


# --------------------------------------------------------------------------
# 生成前打断抢占
# --------------------------------------------------------------------------

_PUNCT = re.compile(r"[\s\u3000，。！？、；：,.!?;:~～…\"'“”‘’（）()\[\]【】]+")

_PREEMPT_ONLY = re.compile(
    r"(等等|等一下|等下|稍等|等会|先别|先别回|别回了|不用回了|别说了|先别说|算了|停|停一下"
    r"|wait|stop|holdon|nevermind)+",
    re.IGNORECASE,
)

_SAME_TASK_PREFIX = re.compile(
    r"^(还有|另外|补充|对了|不对|不是|我是说|我的意思|更正|改一下|应该是|再加|以及|而且|顺便|错了"
    r"|哦不|呃不|我说错|也就是|就是说|and|also|actually|imean|sorry|no)",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    return _PUNCT.sub("", text or "").lower()


def _bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def classify_steering(prev_text: str, new_text: str) -> SteeringKind:
    """上一条还没回完时又来一条，该怎么处理。

    - `preempt_only`：只是"等等/停/算了"这类打断，本身不带新任务；
    - `same_task`：补充、更正，或与上一条高度相关——应并入同一轮；
    - `new_task`：话题另起——应放弃/不并入前一条。
    """
    new_norm = _normalize(new_text)
    prev_norm = _normalize(prev_text)
    if not new_norm:
        return "same_task"  # 空内容（如纯图）不改变任务归属
    if _PREEMPT_ONLY.fullmatch(new_norm):
        return "preempt_only"
    if not prev_norm:
        return "new_task"
    if _SAME_TASK_PREFIX.match(new_norm):
        return "same_task"
    a, b = _bigrams(prev_norm), _bigrams(new_norm)
    overlap = len(a & b) / min(len(a), len(b))
    return "same_task" if overlap >= 0.5 else "new_task"


# --------------------------------------------------------------------------
# 群聊反向唤醒
# --------------------------------------------------------------------------


def resolve_reverse_wake(
    recent_unconsumed: Sequence[InboundTurnItem],
    current: InboundTurnItem,
    *,
    max_gap_ms: int = 30_000,
) -> InboundTurnItem:
    """`current` 是裸 `@Bot` 时，找回同一发送者紧邻的上一条未消费消息。

    找不到（别人发的 / 超出 `max_gap_ms` / 上一条也是裸 @ / 没内容）
    就原样返回 `current`。找到时返回一条新的 `InboundTurnItem`：正文与图片取自
    上一条，时间与 id 取自 `current`，`is_bare_at=False`。
    """
    if not current.is_bare_at:
        return current

    best: InboundTurnItem | None = None
    for it in recent_unconsumed:
        if it.sender_id != current.sender_id:
            continue
        if it.is_bare_at:
            continue
        if it.message_id and it.message_id == current.message_id:
            continue
        gap = current.timestamp_ms - it.timestamp_ms
        if gap < 0 or gap > max_gap_ms:
            continue
        if not it.text.strip() and not it.image_urls:
            continue
        if best is None or it.timestamp_ms >= best.timestamp_ms:
            best = it
    if best is None:
        return current
    return InboundTurnItem(
        text=best.text,
        image_urls=best.image_urls,
        timestamp_ms=current.timestamp_ms,
        sender_id=current.sender_id,
        message_id=current.message_id,
        is_bare_at=False,
    )


# --------------------------------------------------------------------------
# AirGuard：客套闭环 / 多 Bot 互聊熔断
# --------------------------------------------------------------------------

_FAREWELL = re.compile(
    r"晚安|早点睡|早些睡|好梦|拜拜|再见|先忙|去忙|回头聊|改天聊|明天聊|下次聊|睡了|去睡|你先睡|先睡"
    r"|goodnight|bye|ttyl|cya",
    re.IGNORECASE,
)
_ACK = re.compile(
    r"(好的?|好哒|好嘞|嗯+|行|可以|收到|ok|okay|哦+|嗷|知道了|了解)+",
    re.IGNORECASE,
)
_CLOSURE_MAX_LEN = 12

ClosureKind = Literal["farewell", "ack", "other"]


def _closure_kind(text: str) -> ClosureKind:
    if "?" in text or "？" in text:
        return "other"
    norm = _normalize(text)
    if not norm or len(norm) > _CLOSURE_MAX_LEN:
        return "other"
    if _ACK.fullmatch(norm):
        return "ack"
    if _FAREWELL.search(norm):
        return "farewell"
    return "other"


@dataclass(frozen=True)
class AirGuardDecision:
    allow: bool
    reason: str = "ok"


@dataclass(frozen=True)
class _Event:
    speaker_id: str
    is_bot: bool
    kind: ClosureKind
    timestamp_ms: int


@dataclass
class AirGuard:
    """每个会话窗口一条滑动窗口，零 LLM。

    `observe()` 记录一条已发生的消息（人的或 Bot 的，含自己刚发出的），
    并返回"对这条消息，Bot 还应不应该接话"。

    - **客套闭环**：窗口末尾已有 >= `closure_turns` 条连续的告别/应答短句
      （其中至少一条是告别、且来自 >= 2 个说话人），再来一条告别/应答 → 拒绝。
    - **多 Bot 互聊**：窗口末尾连续的 Bot 消息（中间没有人类插话、相邻间隔
      <= `bot_gap_ms`、涉及 >= 2 个 Bot）达到 `bot_run_limit` 条时，再来 Bot 消息 → 拒绝。
    """

    closure_turns: int = 2
    bot_run_limit: int = 4
    bot_gap_ms: int = 15_000
    window_ms: int = 600_000
    max_events: int = 24
    _windows: dict[str, deque[_Event]] = field(default_factory=dict, init=False, repr=False)

    def observe(
        self,
        window_id: str,
        text: str,
        *,
        speaker_id: str,
        is_bot: bool,
        timestamp_ms: int,
    ) -> AirGuardDecision:
        events = self._windows.setdefault(window_id, deque(maxlen=self.max_events))
        while events and timestamp_ms - events[0].timestamp_ms > self.window_ms:
            events.popleft()

        current = _Event(speaker_id, is_bot, _closure_kind(text), timestamp_ms)
        decision = self._decide(tuple(events), current)
        events.append(current)
        return decision

    def reset(self, window_id: str) -> None:
        self._windows.pop(window_id, None)

    def _decide(self, prior: tuple[_Event, ...], cur: _Event) -> AirGuardDecision:
        if cur.kind != "other":
            run: list[_Event] = []
            for ev in reversed(prior):
                if ev.kind == "other":
                    break
                run.append(ev)
            if (
                len(run) >= self.closure_turns
                and any(ev.kind == "farewell" for ev in run + [cur])
                and len({ev.speaker_id for ev in run + [cur]}) >= 2
            ):
                return AirGuardDecision(False, "polite_closure_loop")

        if cur.is_bot:
            bots: list[_Event] = []
            for ev in reversed(prior):
                if not ev.is_bot:
                    break
                bots.append(ev)
            chain = [cur, *bots]
            fast = all(
                chain[i].timestamp_ms - chain[i + 1].timestamp_ms <= self.bot_gap_ms
                for i in range(len(chain) - 1)
            )
            if (
                len(bots) >= self.bot_run_limit
                and fast
                and len({ev.speaker_id for ev in chain}) >= 2
            ):
                return AirGuardDecision(False, "bot_ping_pong")
        return AirGuardDecision(True, "ok")


# --------------------------------------------------------------------------
# 7 级群聊指向分类
# --------------------------------------------------------------------------

GroupTarget = Literal["to_bot", "to_other", "to_group", "ambiguous"]


def classify_group_target(
    *,
    is_at_bot: bool,
    is_reply_to_bot: bool,
    is_reply_to_other: bool,
    mentions_bot_name: bool,
    mentions_other_name: bool,
    is_group_broadcast: bool,
    recent_bot_speaker_match: bool,
) -> GroupTarget:
    """按固定优先级（强信号在前）判断这条群消息是对谁说的。

    1. @Bot → to_bot
    2. 回复 Bot 的消息 → to_bot
    3. 回复别人的消息 → to_other（同时点了 Bot 名字则 ambiguous）
    4. 提到 Bot 名字 → to_bot（同时提到别人名字则 ambiguous）
    5. 提到别人名字 → to_other
    6. 群广播（@全体/大家） → to_group
    7. Bot 刚说过话且发言人正是它的对话对象 → to_bot
    其余 → ambiguous
    """
    if is_at_bot:
        return "to_bot"
    if is_reply_to_bot:
        return "to_bot"
    if is_reply_to_other:
        return "ambiguous" if mentions_bot_name else "to_other"
    if mentions_bot_name:
        return "ambiguous" if mentions_other_name else "to_bot"
    if mentions_other_name:
        return "to_other"
    if is_group_broadcast:
        return "to_group"
    if recent_bot_speaker_match:
        return "to_bot"
    return "ambiguous"


# --------------------------------------------------------------------------
# 显式退场信号
# --------------------------------------------------------------------------

SILENCE_MARKER = "<SILENCE/>"
_SILENCE_RE = re.compile(r"<\s*SILENCE\s*/\s*>", re.IGNORECASE)


def strip_silence_marker(text: str) -> str:
    """去掉所有退场标记并 strip。"""
    return _SILENCE_RE.sub("", text or "").strip()


def is_explicit_silence(text: str) -> bool:
    """回复里含退场标记、且去掉标记后没有任何正文 → 显式选择沉默。"""
    if not text or not _SILENCE_RE.search(text):
        return False
    return strip_silence_marker(text) == ""


__all__ = [
    "DEFAULT_DEBOUNCE_MS",
    "SILENCE_MARKER",
    "AirGuard",
    "AirGuardDecision",
    "GroupTarget",
    "InboundAggregator",
    "InboundTurnItem",
    "MergedInboundTurn",
    "SteeringKind",
    "classify_group_target",
    "classify_steering",
    "is_explicit_silence",
    "merge_inbound_items",
    "resolve_reverse_wake",
    "strip_silence_marker",
]
