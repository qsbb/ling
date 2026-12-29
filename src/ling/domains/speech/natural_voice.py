"""E1 自然语音升级：双轨口语稿提取、TTS 朗读清洗、FishAudio 情绪标签映射与语境驱动语音决策。

设计原则：
1. ``extract_dual_reply_and_speech`` 支持主模型在展示正文旁附带 ``<speech>口语朗读稿</speech>``，
   提取口语稿的同时将其从展示文本中干净剥离，绝不向前端泄漏 ``<speech>`` 标签。
2. ``normalize_speech_text`` 确定性剥离代码块、行内代码、Markdown 标记、裸链接与舞台括号动作
   （如 ``(笑)``、``（叹气）``），并规整数字与停顿标点以适配自然 TTS 朗读。
3. ``normalize_fishaudio_emotion_cues`` 将中文情绪副语言标记映射为 FishAudio S1/S2 合法标签，
   且默认严格剔除 ``panting`` / ``groaning`` / ``moaning`` / ``喘息`` / ``呻吟`` 等敏感或越界词，
   仅在 ``allow_intense=True`` 时显式放行。
4. ``should_reply_with_voice`` 纯确定性、零随机骰子：先判渠道能力、代码/链接与社交电量硬否决项，
   再依据模态镜像（用户发语音）、深夜温情陪伴（22..2 点且篇幅柔和）或高情绪唤醒度触发语音回复。
"""

from __future__ import annotations

import re

# ------------------------------------------------------------------ 常量与映射表

_SPEECH_BLOCK_RE = re.compile(r"<speech\b[^>]*>(.*?)</speech>", re.IGNORECASE | re.DOTALL)
_SPEECH_OPEN_RE = re.compile(r"<speech\b[^>]*>", re.IGNORECASE)
_SPEECH_CLOSE_RE = re.compile(r"</speech>", re.IGNORECASE)
_SPEECH_TAIL_RE = re.compile(
    r"</?(?:s(?:p(?:e(?:e(?:c(?:h\b[^>]*)?)?)?)?)?)?$", re.IGNORECASE
)
_SPEECH_PREFIXES = ("<speech", "</speech>")
_SILENCE_TAG_RE = re.compile(r"<\s*SILENCE\s*/\s*>", re.IGNORECASE)
_SILENCE_TAIL_RE = re.compile(
    r"<\s*(?:s(?:i(?:l(?:e(?:n(?:c(?:e\s*(?:/\s*)?)?)?)?)?)?)?)?$", re.IGNORECASE
)

_FENCED_CODE_RE = re.compile(r"(?:```[\s\S]*?```|~~~[\s\S]*?~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(\s*(?:https?://|www\.|mailto:|/|#)[^)]*\)",
    re.IGNORECASE,
)
_RAW_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>\"')\uff09\u3001\uff0c\u3002\uff01\uff1f\uff1b\uff1a\u3011]+",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>\n]*>")
_STAGE_PARENS_RE = re.compile(r"(?:\(([^()\n]*)\)|（([^（）\n]*)）)")
_MD_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s+")
_MD_QUOTE_RE = re.compile(r"(?m)^[ \t]*>[ \t]+(?=[^\s\d=<>+\-_.])")
_MD_LIST_MARKER_RE = re.compile(r"(?m)^\s*[-*+]\s+")
_MD_BOLD_ITALIC_RE = re.compile(
    r"(\*\*\*|___|\*\*|__|~~|\*)(?=\S)(.+?)(?<=\S)\1"
)

SAFE_FISHAUDIO_CUES: frozenset[str] = frozenset(
    {
        "laugh",
        "sigh",
        "soft",
        "chuckle",
        "sob",
        "pause",
        "whisper",
        "cough",
        "breath",
    }
)

INTENSE_FISHAUDIO_CUES: frozenset[str] = frozenset(
    {
        "panting",
        "groaning",
        "moaning",
    }
)

CJK_TO_FISHAUDIO_CUE: dict[str, str] = {
    "开心": "laugh",
    "高兴": "laugh",
    "笑": "laugh",
    "哈哈": "laugh",
    "大笑": "laugh",
    "笑声": "laugh",
    "轻笑": "laugh",
    "偷笑": "laugh",
    "微笑": "laugh",
    "叹气": "sigh",
    "叹息": "sigh",
    "无奈": "sigh",
    "轻声": "soft",
    "小声": "soft",
    "低语": "soft",
    "耳语": "soft",
    "温柔": "soft",
    "哭": "sob",
    "抽泣": "sob",
    "哽咽": "sob",
    "呜咽": "sob",
    "停顿": "pause",
    "沉默": "pause",
    "咳": "cough",
    "咳嗽": "cough",
    "清嗓": "cough",
}

UNSAFE_CUE_ALIASES: dict[str, str] = {
    "panting": "panting",
    "pant": "panting",
    "heavy breathing": "panting",
    "breathless": "panting",
    "gasping": "panting",
    "gasp": "panting",
    "groaning": "groaning",
    "groan": "groaning",
    "moaning": "moaning",
    "moan": "moaning",
    "喘息": "panting",
    "喘气": "panting",
    "粗喘": "panting",
    "娇喘": "moaning",
    "呻吟": "moaning",
    "哼唧": "moaning",
}

_BRACKET_CUE_RE = re.compile(r"\[([^\[\]\n]{1,32})\]")
_PAREN_UNSAFE_CUE_RE = re.compile(r"(?:\(([^()\n]{1,32})\)|（([^（）\n]{1,32})）)")

_DIGITS_MAP = {
    "0": "零",
    "1": "一",
    "2": "二",
    "3": "三",
    "4": "四",
    "5": "五",
    "6": "六",
    "7": "七",
    "8": "八",
    "9": "九",
}

_DATE_RE = re.compile(r"(?<![A-Za-z0-9])(\d{4})-(\d{1,2})-(\d{1,2})(?![A-Za-z0-9])")
_YEAR_RE = re.compile(r"(?<![A-Za-z0-9])(\d{4})年")
_PERCENT_RE = re.compile(r"(?<![A-Za-z0-9])(\d+(?:\.\d+)?)%")
_DECIMAL_RE = re.compile(r"(?<![A-Za-z0-9])(\d+)\.(\d+)(?![A-Za-z0-9.])")
_INT_RE = re.compile(r"(?<![A-Za-z0-9])(\d+)(?![A-Za-z0-9])")

# 语音回复判定阈值常量
MIN_VOICE_SOCIAL_BATTERY = 0.2
HIGH_AROUSAL_THRESHOLD = 0.72
LATE_NIGHT_MAX_TEXT_LENGTH = 140
AROUSAL_MAX_TEXT_LENGTH = 200
MIRROR_MAX_TEXT_LENGTH = 600


# ------------------------------------------------------------------ 数字转中文辅助


def _digits_verbatim(num_str: str) -> str:
    return "".join(_DIGITS_MAP.get(ch, ch) for ch in num_str)


def _int_under_10000_to_zh(val: int) -> str:
    if val == 0:
        return "零"
    units = ("", "十", "百", "千")
    digits = ("零", "一", "二", "三", "四", "五", "六", "七", "八", "九")
    parts: list[str] = []
    zero_pending = False
    str_val = str(val)
    length = len(str_val)
    for idx, ch in enumerate(str_val):
        d = int(ch)
        pos = length - 1 - idx
        if d == 0:
            zero_pending = True
        else:
            if zero_pending and parts:
                parts.append("零")
            zero_pending = False
            if d == 1 and pos == 1 and not parts:
                parts.append("十")
            else:
                parts.append(digits[d] + units[pos])
    return "".join(parts)


def _int_to_spoken_zh(num_str: str) -> str:
    if len(num_str) > 1 and num_str.startswith("0"):
        return _digits_verbatim(num_str)
    if len(num_str) >= 6:
        return _digits_verbatim(num_str)
    val = int(num_str)
    if val < 10000:
        return _int_under_10000_to_zh(val)
    wan, rem = divmod(val, 10000)
    wan_part = _int_under_10000_to_zh(wan) + "万"
    if rem == 0:
        return wan_part
    if rem < 1000:
        return wan_part + "零" + _int_under_10000_to_zh(rem)
    return wan_part + _int_under_10000_to_zh(rem)


def _spoken_number_str(raw_num: str) -> str:
    if "." in raw_num:
        int_part, frac_part = raw_num.split(".", 1)
        return f"{_int_to_spoken_zh(int_part)}点{_digits_verbatim(frac_part)}"
    return _int_to_spoken_zh(raw_num)


def _normalize_numbers_for_tts(text: str) -> str:
    def _replace_date(match: re.Match[str]) -> str:
        y, m, d = match.group(1), match.group(2), match.group(3)
        return f"{_digits_verbatim(y)}年{_int_to_spoken_zh(str(int(m)))}月{_int_to_spoken_zh(str(int(d)))}日"

    text = _DATE_RE.sub(_replace_date, text)
    text = _YEAR_RE.sub(lambda m: f"{_digits_verbatim(m.group(1))}年", text)
    text = _PERCENT_RE.sub(lambda m: f"百分之{_spoken_number_str(m.group(1))}", text)
    text = _DECIMAL_RE.sub(
        lambda m: f"{_int_to_spoken_zh(m.group(1))}点{_digits_verbatim(m.group(2))}",
        text,
    )
    text = _INT_RE.sub(lambda m: _int_to_spoken_zh(m.group(1)), text)
    return text


# ------------------------------------------------------------------ 公开接口


def extract_dual_reply_and_speech(raw_output: str) -> tuple[str, str | None]:
    """从主模型原始输出中提取展示文本与可选的 ``<speech>...</speech>`` 口语朗读稿。

    - 若存在一个或多个非空 ``<speech>`` 块，拼接提取口语稿，并将其从展示正文中干净移除；
    - 若不存在或 ``<speech>`` 内容全为空白，``speech`` 返回 ``None``，同时确保标签不残留于展示文本。
    """
    if not raw_output:
        return "", None

    display, _ = stream_safe_speech(raw_output)
    speech_segments = [match.strip() for match in _SPEECH_BLOCK_RE.findall(raw_output)]
    return display, "，".join(filter(None, speech_segments)) or None


def stream_safe_speech(text: str) -> tuple[str, str]:
    """Hide script blocks and retain a possible split tag for the next delta."""
    visible: list[str] = []
    while opened := _SPEECH_OPEN_RE.search(text):
        visible.append(_SPEECH_CLOSE_RE.sub("", text[:opened.start()]))
        closed = _SPEECH_CLOSE_RE.search(text, opened.end())
        if closed is None:
            return "".join(visible), text[opened.start():]
        text = text[closed.end():]
    text = _SPEECH_CLOSE_RE.sub("", text)
    tail = _SPEECH_TAIL_RE.search(text)
    if tail is not None:
        candidate = tail.group().lower()
        if any(prefix.startswith(candidate) or candidate.startswith(prefix) for prefix in _SPEECH_PREFIXES):
            return "".join(visible) + text[:tail.start()], tail.group()
    return "".join(visible) + text, ""


def stream_safe_voice_and_silence(text: str) -> tuple[str, str]:
    ready, held = stream_safe_speech(text)
    ready = _SILENCE_TAG_RE.sub("", ready)
    if pending := _SILENCE_TAIL_RE.search(ready):
        return ready[:pending.start()], pending.group() + held
    return ready, held


def normalize_speech_text(text: str) -> str:
    """将口语稿或回复文本清洗为适合 TTS 自然朗读的纯文本。

    剥离代码块、行内代码、Markdown 链接/加粗/标题/引用、裸 URL、HTML 标签与舞台动作括号
    （如 ``(笑)``、``（叹气）``），同时保护方括号情绪标签 ``[...]``，并规范化数字与停顿标点。
    """
    if not text or not text.strip():
        return ""

    cleaned = _FENCED_CODE_RE.sub(" ", text)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    cleaned = _MD_IMAGE_RE.sub(" ", cleaned)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _RAW_URL_RE.sub(" ", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)

    # Parentheses may carry conditions, names or a whole utterance. Only
    # known standalone performance cues are nonverbal.
    def stage_direction(match: re.Match[str]) -> str:
        cue = (match[1] or match[2] or "").strip().casefold()
        if cue in CJK_TO_FISHAUDIO_CUE or cue in SAFE_FISHAUDIO_CUES or cue in UNSAFE_CUE_ALIASES:
            return ""
        return match.group()

    cleaned = _STAGE_PARENS_RE.sub(stage_direction, cleaned)
    cleaned = re.sub(r"(?m)^[ \t]*>\s*(?=[+-]?\d)", "大于", cleaned)

    cleaned = _MD_HEADING_RE.sub("", cleaned)
    cleaned = _MD_QUOTE_RE.sub("", cleaned)
    cleaned = _MD_LIST_MARKER_RE.sub("", cleaned)

    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = _MD_BOLD_ITALIC_RE.sub(r"\2", cleaned)

    # 清除残余零散 Markdown 修饰符
    cleaned = cleaned.replace("**", "").replace("__", "").replace("~~", "").replace("`", "")

    # 保护 [...] 标签内容不被数字/标点清洗破坏
    protected_cues: list[str] = []

    def _stash_cue(match: re.Match[str]) -> str:
        idx = len(protected_cues)
        protected_cues.append(match.group(0))
        return f"\x00CUE{idx}\x00"

    cleaned = _BRACKET_CUE_RE.sub(_stash_cue, cleaned)

    # 数字口语化
    cleaned = _normalize_numbers_for_tts(cleaned)

    # 停顿与标点规范化：省略号、破折号、波浪号与换行转为自然呼吸停顿
    cleaned = re.sub(r"(?:\.{2,}|…+|。{2,}|—+|-{2,}|~+|～+)", "，", cleaned)
    cleaned = re.sub(r"[!！]{2,}", "！", cleaned)
    cleaned = re.sub(r"[?？]{2,}", "？", cleaned)
    cleaned = re.sub(r"\s*\n+\s*", "，", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"，([。！？；：,.!?;:])", r"\1", cleaned)
    cleaned = re.sub(r"([，。！？；：])[，、]+", r"\1", cleaned)
    cleaned = re.sub(r"，{2,}", "，", cleaned)
    cleaned = cleaned.strip(" ，、")

    for idx, cue in enumerate(protected_cues):
        cleaned = cleaned.replace(f"\x00CUE{idx}\x00", cue)

    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def normalize_fishaudio_emotion_cues(
    speech_text: str,
    *,
    allow_intense: bool = False,
) -> str:
    """将中文情绪标签映射为 FishAudio S1/S2 合法副语言标签，并默认拦截敏感/NSFW 喘息呻吟词。"""
    if not speech_text:
        return ""

    def _resolve_paren_unsafe(match: re.Match[str]) -> str:
        raw_inner = (match.group(1) or match.group(2) or "").strip()
        key = re.sub(r"\s+", " ", raw_inner.lower())
        if key in UNSAFE_CUE_ALIASES:
            if allow_intense:
                return f"[{UNSAFE_CUE_ALIASES[key]}]"
            return ""
        return match.group(0)

    processed = _PAREN_UNSAFE_CUE_RE.sub(_resolve_paren_unsafe, speech_text)

    def _resolve_bracket(match: re.Match[str]) -> str:
        raw_inner = match.group(1).strip()
        key = re.sub(r"\s+", " ", raw_inner.lower())

        if key in UNSAFE_CUE_ALIASES:
            if allow_intense:
                return f"[{UNSAFE_CUE_ALIASES[key]}]"
            return ""

        if raw_inner in CJK_TO_FISHAUDIO_CUE:
            return f"[{CJK_TO_FISHAUDIO_CUE[raw_inner]}]"

        if key in SAFE_FISHAUDIO_CUES:
            return f"[{key}]"

        if key in INTENSE_FISHAUDIO_CUES:
            return f"[{key}]" if allow_intense else ""

        # 兜底：若内部包含敏感词子串（如 [轻轻喘息]、[low moaning]），默认严格剥离
        for unsafe_token, mapped in UNSAFE_CUE_ALIASES.items():
            if len(unsafe_token) >= 2 and unsafe_token in key:
                return f"[{mapped}]" if allow_intense else ""

        # Preserve an ordinary annotation without sending unknown control syntax.
        return raw_inner

    processed = _BRACKET_CUE_RE.sub(_resolve_bracket, processed)

    # 若正文裸露敏感舞台词（仅在 allow_intense=False 时清理残留空白）
    processed = re.sub(r"[ \t]{2,}", " ", processed).strip()
    return processed


def should_reply_with_voice(
    *,
    channel_supports_voice: bool,
    user_sent_voice: bool,
    local_hour: int,
    arousal: float,
    social_battery: float,
    has_code_or_links: bool,
    text_length: int,
) -> tuple[bool, str]:
    """基于对话语境的确定性语音回复决策（无随机骰子）。

    硬否决项优先：
    1. 渠道不支持语音 -> ``(False, "channel_unsupported")``
    2. 回复包含代码块或链接 -> ``(False, "contains_code_or_links")``
    3. 社交电量低于 ``0.2`` -> ``(False, "low_social_battery")``
    4. 空文本 -> ``(False, "empty_text")``

    正向触发项：
    1. 用户发送了语音（模态镜像，且非超长刷屏） -> ``(True, "modality_mirroring")``
    2. 深夜时段（22..2 点）且篇幅温和柔和 -> ``(True, "late_night_companionship")``
    3. 情绪高唤醒（``arousal >= 0.72``）且篇幅适中 -> ``(True, "high_emotional_arousal")``
    """
    if not channel_supports_voice:
        return False, "channel_unsupported"

    if has_code_or_links:
        return False, "contains_code_or_links"

    if social_battery < MIN_VOICE_SOCIAL_BATTERY:
        return False, "low_social_battery"

    if text_length <= 0:
        return False, "empty_text"

    if user_sent_voice:
        if text_length <= MIRROR_MAX_TEXT_LENGTH:
            return True, "modality_mirroring"
        return False, "text_too_long_for_voice"

    normalized_hour = local_hour % 24
    is_late_night = normalized_hour >= 22 or normalized_hour <= 2
    if is_late_night and text_length <= LATE_NIGHT_MAX_TEXT_LENGTH:
        return True, "late_night_companionship"

    if arousal >= HIGH_AROUSAL_THRESHOLD and text_length <= AROUSAL_MAX_TEXT_LENGTH:
        return True, "high_emotional_arousal"

    return False, "text_preferred_by_context"
