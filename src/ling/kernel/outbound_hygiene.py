"""出站卫生管线 + 机器标志检测器（Outbound Hygiene & Machine-Tell Detector）。

单一管线、固定顺序、每步记命中计数，不经过 LLM：

0. 发给模型前：``repair_orphan_tool_calls`` 剥离未配对的 ``assistant.tool_calls``，
   避免上游 400 让故障切换链整体雪崩；
1. 中止标记污染清理（``Stop output.`` / ``Output stopped.``）；
2. 条件式语音占位符清理（仅 ``audio_delivered=True`` 且清理后没有互相矛盾的正文时清除）；
3. IM 去 Markdown（代码围栏内逐字保留；``web`` 等非 IM 通道原样保留）；
4. 按主体连击的反客服尾句守卫（``FollowupGuard``）；
5. 空回复看门狗与未声明工具守卫。

``detect_machine_tells`` 是同一套规则的离线只读检测器，可直接用于回归测试。
"""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Any

IM_CHANNELS: frozenset[str] = frozenset({"onebot", "qqbot", "wechat", "bilibili"})

# 管线固定顺序（命中计数字典的键始终齐全，顺序即执行顺序）。
HYGIENE_STEPS: tuple[str, ...] = (
    "control_pollution",
    "audio_placeholder",
    "im_markdown",
    "followup_closing",
    "empty_reply",
    "undeclared_tool",
)

# 机器标志名称（``detect_machine_tells`` 的返回值取自这里，顺序固定）。
TELL_CUSTOMER_SERVICE_CLOSING = "customer_service_closing"
TELL_IM_MARKDOWN = "im_markdown"
TELL_CONTROL_POLLUTION = "control_pollution"
TELL_LEAKED_AUDIO_PLACEHOLDER = "leaked_audio_placeholder"
TELL_EMPTY_REPLY = "empty_reply"
MACHINE_TELLS: tuple[str, ...] = (
    TELL_CUSTOMER_SERVICE_CLOSING,
    TELL_IM_MARKDOWN,
    TELL_CONTROL_POLLUTION,
    TELL_LEAKED_AUDIO_PLACEHOLDER,
    TELL_EMPTY_REPLY,
)


def normalize_channel(channel: str | None) -> str:
    return str(channel or "").strip().lower()


def is_im_channel(channel: str | None) -> bool:
    return normalize_channel(channel) in IM_CHANNELS


# ---------------------------------------------------------------------------
# 0. 发送前历史修复：孤儿 tool_calls
# ---------------------------------------------------------------------------


def repair_orphan_tool_calls(messages: Sequence[dict]) -> tuple[list[dict], int]:
    """剥离未配对的 ``assistant.tool_calls`` 以及孤立的 ``role="tool"`` 结果。

    配对规则：
    - ``assistant.tool_calls[i].id`` 必须在 **该 assistant 消息之后** 出现过
      ``role="tool"`` 且 ``tool_call_id`` 相同的消息；缺 id 视为未配对。
    - ``role="tool"`` 消息的 ``tool_call_id`` 必须在 **其之前** 出现过对应的
      ``assistant.tool_calls[i].id``；孤立的 ``role="tool"`` 结果一并剥离，
      防止上游 API 因孤儿工具消息返回 400。
    - 剥离后 ``tool_calls`` 为空则删除该键；若该 assistant 消息也没有正文，
      整条消息丢弃（既无正文又无调用的 assistant 消息会被上游拒绝）。

    返回 ``(修复后的新列表, 被剥离的孤儿调用/结果条数)``；入参不会被原地修改，
    未改动的消息沿用原字典对象。
    """
    items = list(messages)
    # 从后向前累积“后面出现过的 tool 结果 id”，保证配对只看后续消息。
    later_result_ids: list[set[str]] = [set() for _ in items]
    seen_results: set[str] = set()
    for idx in range(len(items) - 1, -1, -1):
        later_result_ids[idx] = set(seen_results)
        msg = items[idx]
        if isinstance(msg, dict) and msg.get("role") == "tool":
            call_id = msg.get("tool_call_id")
            if call_id:
                seen_results.add(str(call_id))

    repaired: list[dict] = []
    removed = 0
    seen_call_ids: set[str] = set()
    for idx, msg in enumerate(items):
        if not isinstance(msg, dict):
            repaired.append(msg)
            continue
        role = msg.get("role")
        if role == "tool":
            call_id = msg.get("tool_call_id")
            if call_id and str(call_id) in seen_call_ids:
                repaired.append(msg)
            else:
                removed += 1
            continue
        if role != "assistant":
            repaired.append(msg)
            continue
        calls = msg.get("tool_calls")
        if not calls:
            repaired.append(msg)
            continue
        kept: list[Any] = []
        for call in calls:
            call_id = call.get("id") if isinstance(call, dict) else None
            if call_id and str(call_id) in later_result_ids[idx]:
                kept.append(call)
                seen_call_ids.add(str(call_id))
            else:
                removed += 1
        if len(kept) == len(calls):
            repaired.append(msg)
            continue
        new_msg = dict(msg)
        if kept:
            new_msg["tool_calls"] = kept
        else:
            new_msg.pop("tool_calls", None)
            content = new_msg.get("content")
            has_content = bool(str(content).strip()) if isinstance(content, str) else bool(content)
            if not has_content:
                continue
        repaired.append(new_msg)
    return repaired, removed


# ---------------------------------------------------------------------------
# 代码围栏工具：围栏内容逐字保留
# ---------------------------------------------------------------------------

_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _split_code_fences(text: str) -> list[tuple[bool, str]]:
    """按行拆为 ``(is_code, 片段)``；围栏标记行本身与未闭合围栏的尾部都算代码。"""
    parts: list[tuple[bool, str]] = []
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        in_code = fence is not None
        if fence is None:
            match = _FENCE_OPEN.match(line)
            if match:
                fence = match.group(1)
                in_code = True
        else:
            stripped = line.lstrip(" ")
            if (
                len(line) - len(stripped) <= 3
                and stripped.startswith(fence[0] * len(fence))
                and not stripped.strip().strip(fence[0])
            ):
                fence = None
        if parts and parts[-1][0] == in_code:
            parts[-1] = (in_code, parts[-1][1] + line)
        else:
            parts.append((in_code, line))
    return parts


def _apply_outside_code(text: str, func: Callable[[str], tuple[str, int]]) -> tuple[str, int]:
    total = 0
    out: list[str] = []
    for is_code, chunk in _split_code_fences(text):
        if is_code:
            out.append(chunk)
            continue
        new_chunk, count = func(chunk)
        total += count
        out.append(new_chunk)
    return "".join(out), total


def _tidy(text: str) -> str:
    """清理后收尾：压缩 3 个以上连续换行并去掉首尾空白。"""
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---------------------------------------------------------------------------
# 1. 中止标记污染
# ---------------------------------------------------------------------------

_CONTROL_POLLUTION = re.compile(
    r"(?<![A-Za-z0-9_])(?:stop\s+output|output\s+stopped)\.[ \t]*", re.IGNORECASE
)


def scrub_control_pollution(text: str) -> tuple[str, int]:
    """清除泄漏的中止标记；围栏代码块内保持原样。返回 ``(文本, 命中数)``。"""

    def _scrub(chunk: str) -> tuple[str, int]:
        return _CONTROL_POLLUTION.subn("", chunk)

    new_text, count = _apply_outside_code(text, _scrub)
    return (_tidy(new_text), count) if count else (text, 0)


# ---------------------------------------------------------------------------
# 2. 条件式语音占位符
# ---------------------------------------------------------------------------

_AUDIO_PLACEHOLDER = re.compile(
    r"<\s*audio[\s_]+already[\s_]+sent\s*/?\s*>|[\[【]\s*语音已发送\s*[\]】]",
    re.IGNORECASE,
)
# 清掉占位符后若剩余正文声称“没发出语音”，则与“语音已送达”矛盾，不能静默清除。
_AUDIO_CONFLICT = re.compile(
    r"(?:无法|不能|没法|没办法|发不了|不会)[^。！？!?\n]{0,8}(?:语音|说话|发声)"
    r"|(?:语音|声音)[^。！？!?\n]{0,6}(?:没发|未发|发送失败|发不出)"
    r"|(?:can(?:'|’)?t|cannot|unable to)\s+(?:send|speak|record)[^.\n]{0,20}(?:voice|audio)",
    re.IGNORECASE,
)


def scrub_audio_placeholder(text: str, *, audio_delivered: bool) -> tuple[str, int]:
    """仅在语音确已发出、且清除后正文无矛盾时清除占位符。"""
    if not audio_delivered or not _AUDIO_PLACEHOLDER.search(text):
        return text, 0
    remainder = _AUDIO_PLACEHOLDER.sub("", text)
    if _AUDIO_CONFLICT.search(remainder):
        return text, 0
    new_text, count = _AUDIO_PLACEHOLDER.subn("", text)
    return _tidy(new_text), count


# ---------------------------------------------------------------------------
# 3. IM 去 Markdown
# ---------------------------------------------------------------------------

_MD_HEADING = re.compile(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+")
_MD_HR = re.compile(r"(?m)^[ \t]{0,3}(?:-{3,}|\*{3,}|_{3,})[ \t]*(?:\n|$)")
_MD_BLOCKQUOTE = re.compile(r"(?m)^[ \t]{0,3}>[ \t]+(?=[^\s\d=<>+\-_.])")
_MD_BOLD = re.compile(r"(?<![A-Za-z0-9_)\]])\*\*(?=\S)(.+?)(?<=\S)\*\*(?![A-Za-z0-9_(\[])")
_MD_LINK = re.compile(r"\[([^\[\]\n]+)\]\((https?://[^)\s]+)\)")
_MD_INLINE_CODE = re.compile(r"`([^`\n]+)`")


def _strip_markdown_chunk(chunk: str) -> tuple[str, int]:
    count = 0
    for pattern in (_MD_HR, _MD_HEADING, _MD_BLOCKQUOTE):
        chunk, n = pattern.subn("", chunk)
        count += n
    # Strip inline code delimiters only. Operators and pasted Markdown within
    # that span are literal data, even on a line that also contains bold text.
    parts = _MD_INLINE_CODE.split(chunk)
    count += len(parts) // 2
    for i in range(0, len(parts), 2):
        parts[i], n = _MD_LINK.subn(r"\1 (\2)", parts[i])
        count += n
        parts[i], n = _MD_BOLD.subn(r"\1", parts[i])
        count += n
    return "".join(parts), count


def strip_im_markdown(text: str) -> tuple[str, int]:
    """剥离代码围栏之外的 ``**粗体**`` / ``# 标题`` / ``~~删除线~~`` / 行内代码 / 链接语法 /
    引用符与分隔线，围栏代码块逐字保留。返回 ``(文本, 命中数)``。

    保留带删改语义的删除线，不动列表符与单星号（``*笑*`` 这类动作描写保持原样）。
    """
    new_text, count = _apply_outside_code(text, _strip_markdown_chunk)
    return (_tidy(new_text), count) if count else (text, 0)


# ---------------------------------------------------------------------------
# 4. 反客服尾句守卫
# ---------------------------------------------------------------------------

_SENTENCE_END = "。！？!?\n"
_TRAILING_PUNCT = "。！？!?~～…. \t"
_NOT_END = r"[^。！？!?\n]"
_CLOSING_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        rf"还有(?:什么|啥|其他|别的|任何)?{_NOT_END}{{0,10}}(?:可以|能|需要){_NOT_END}{{0,6}}(?:帮|协助|效劳|为您|为你)",
        rf"(?:如果|如有|若)(?:你|您)?(?:还)?有(?:任何|什么|其他|别的)?(?:问题|疑问|需要|不明白){_NOT_END}{{0,12}}(?:随时|请|欢迎)",
        r"(?:随时|欢迎)(?:来)?(?:告诉|联系|找|问|提问|询问)(?:我|咱)",
        rf"希望(?:这|以上|这些|我的回答)?{_NOT_END}{{0,6}}(?:帮到|帮助)(?:你|您|到你|到您)",
        r"为(?:您|你)服务(?:是我的荣幸)?",
        r"祝(?:你|您)[^。！？!?\n]{0,8}愉快",
        r"is there anything else",
        r"let me know if you (?:have|need|want)",
        r"hope (?:this|that) helps",
        r"feel free to (?:ask|reach out|contact)",
    )
)


def _last_sentence_start(text: str) -> int:
    i = len(text)
    while i > 0 and text[i - 1] in _TRAILING_PUNCT:
        i -= 1
    while i > 0:
        ch = text[i - 1]
        if ch in _SENTENCE_END or (ch == "." and text[i].isspace()):
            break
        i -= 1
    return i


def _is_closing_sentence(sentence: str) -> bool:
    return any(p.match(sentence.strip()) for p in _CLOSING_PATTERNS)


def trailing_closing_start(text: str) -> int | None:
    """若文本以客服式套话收尾，返回“尾部套话”起点下标，否则 ``None``。

    连续多句套话一并计入（``text[:返回值]`` 是去掉全部尾部套话后的正文）。
    """
    body = text.rstrip()
    start: int | None = None
    while body:
        idx = _last_sentence_start(body)
        if not _is_closing_sentence(body[idx:]):
            break
        start = idx
        body = body[:idx].rstrip()
    return start


class FollowupGuard:
    """按主体（用户/会话）记录“连续以客服套话收尾”的次数。

    - 回复以套话收尾：该主体连击数 +1；连击数达到 ``threshold`` 时剥离尾部套话；
    - 回复不含套话：连击数清零；空文本不改变连击数；
    - 整条回复只有套话时不剥离（宁可保留也不制造空回复）；
    - 最多记住 ``max_subjects`` 个主体（LRU），避免长期运行内存无界增长。
    """

    def __init__(self, *, threshold: int = 2, max_subjects: int = 1024) -> None:
        self.threshold = max(1, int(threshold))
        self.max_subjects = max(1, int(max_subjects))
        self._streaks: OrderedDict[str, int] = OrderedDict()

    def streak(self, subject_id: str) -> int:
        return self._streaks.get(str(subject_id), 0)

    def reset(self, subject_id: str | None = None) -> None:
        if subject_id is None:
            self._streaks.clear()
        else:
            self._streaks.pop(str(subject_id), None)

    def process(self, subject_id: str, text: str) -> tuple[str, int]:
        """返回 ``(处理后文本, 剥离次数 0/1)``，并更新该主体连击数。"""
        if not text or not text.strip():
            return text, 0
        key = str(subject_id)
        start = trailing_closing_start(text)
        if start is None:
            self._streaks.pop(key, None)
            return text, 0
        streak = self._streaks.pop(key, 0) + 1
        self._streaks[key] = streak
        while len(self._streaks) > self.max_subjects:
            self._streaks.popitem(last=False)
        if streak < self.threshold:
            return text, 0
        body = text[:start].rstrip()
        if not body:
            return text, 0
        return body, 1


# ---------------------------------------------------------------------------
# 5. 未声明工具守卫
# ---------------------------------------------------------------------------


def guard_undeclared_tool_call(tool_name: str | None, allowed_tools: Collection[str] | None) -> bool:
    """工具名是否在本轮声明的工具集合内；``True`` = 放行，``False`` = 应拦截。

    空名字或 ``allowed_tools`` 为 ``None`` / 空集合时一律拦截（本轮没声明任何工具，
    模型却发起调用，属于幻觉调用）。
    """
    name = str(tool_name or "").strip()
    if not name or not allowed_tools:
        return False
    return name in {str(t) for t in allowed_tools}


# ---------------------------------------------------------------------------
# 机器标志检测器
# ---------------------------------------------------------------------------


def detect_machine_tells(text: str | None, *, channel: str = "web") -> list[str]:
    """离线、确定性的“机器标志”检测，只读不改文本。

    返回值按 ``MACHINE_TELLS`` 的固定顺序去重：
    ``customer_service_closing`` / ``im_markdown`` / ``control_pollution`` /
    ``leaked_audio_placeholder`` / ``empty_reply``。
    """
    body = text or ""
    if not body.strip():
        return [TELL_EMPTY_REPLY]
    tells: list[str] = []
    if trailing_closing_start(body) is not None:
        tells.append(TELL_CUSTOMER_SERVICE_CLOSING)
    if is_im_channel(channel) and strip_im_markdown(body)[1] > 0:
        tells.append(TELL_IM_MARKDOWN)
    if _apply_outside_code(body, lambda c: _CONTROL_POLLUTION.subn("", c))[1] > 0:
        tells.append(TELL_CONTROL_POLLUTION)
    if _AUDIO_PLACEHOLDER.search(body):
        tells.append(TELL_LEAKED_AUDIO_PLACEHOLDER)
    return tells


# ---------------------------------------------------------------------------
# 管线
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HygieneReport:
    """管线结果：清理后文本、每步命中计数、残留机器标志、是否清空。"""

    text: str
    hits: dict[str, int]
    machine_tells: list[str]
    empty_after_clean: bool
    undeclared_tools: tuple[str, ...] = field(default=())


def run_outbound_hygiene(
    text: str | None,
    *,
    channel: str = "web",
    audio_delivered: bool = False,
    subject_id: str | None = None,
    guard: FollowupGuard | None = None,
    tool_names: Sequence[str] = (),
    allowed_tools: Collection[str] | None = None,
) -> HygieneReport:
    """按固定顺序执行出站卫生管线。

    仅在调用方显式提供 guard 与 subject_id 时处理重复套话。tool_names 与
    ``allowed_tools`` 用于未声明工具守卫，命中的工具名记在 ``undeclared_tools``。
    ``machine_tells`` 是**清理后**仍残留的标志。
    """
    hits = dict.fromkeys(HYGIENE_STEPS, 0)
    current = text or ""

    current, hits["control_pollution"] = scrub_control_pollution(current)
    current, hits["audio_placeholder"] = scrub_audio_placeholder(
        current, audio_delivered=audio_delivered
    )
    if is_im_channel(channel):
        current, hits["im_markdown"] = strip_im_markdown(current)
    if subject_id and guard is not None:
        current, hits["followup_closing"] = guard.process(subject_id, current)

    empty = not current.strip()
    if empty and not audio_delivered:
        hits["empty_reply"] = 1
    undeclared = tuple(
        str(name) for name in tool_names if not guard_undeclared_tool_call(name, allowed_tools)
    )
    hits["undeclared_tool"] = len(undeclared)

    tells = detect_machine_tells(current, channel=channel)
    if audio_delivered:
        tells = [t for t in tells if t != TELL_EMPTY_REPLY]
    return HygieneReport(
        text=current,
        hits=hits,
        machine_tells=tells,
        empty_after_clean=empty,
        undeclared_tools=undeclared,
    )


__all__ = [
    "HYGIENE_STEPS",
    "IM_CHANNELS",
    "MACHINE_TELLS",
    "FollowupGuard",
    "HygieneReport",
    "detect_machine_tells",
    "guard_undeclared_tool_call",
    "is_im_channel",
    "repair_orphan_tool_calls",
    "run_outbound_hygiene",
    "scrub_audio_placeholder",
    "scrub_control_pollution",
    "strip_im_markdown",
    "trailing_closing_start",
]
