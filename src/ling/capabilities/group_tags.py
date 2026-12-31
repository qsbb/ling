"""Group output grammar. Parse once before streaming, storage or delivery.

Only REPLY carries public prose. Parameters are data, never new commands.
The request menu resolves typed actions to actual targets after parsing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from ling.capabilities.chunking import marker_in_protected_text
from ling.capabilities.tag_specs import MAX_TARGETS
from ling.domains.deferred.state import MAX_DELAY_SECONDS

_REPLY = "<<<REPLY>>>"
_END = "<<<REPLY/>>>"
_SPLIT = "<<<SPLIT/>>>"
_HEAD = re.compile(r"<<<([A-Z_]{1,24})(/?)>>>")
_SILENCE = re.compile(r"<<<SILENCE(?:/>>>|>>>[^<>]*<<<SILENCE/>>>)")
_SCOPES = {"TOPIC_NOTE": "topic", "WINDOW_NOTE": "window"}
_FLAGS = {"VOICE", "LISTEN", "WAIT", "LEAVE"}
_VERBS = {
    "引用": "QUOTE",
    "提及": "MENTION",
    "戳": "POKE",
    "贴表情": "REACT",
    "表情包": "STICKER",
    "语音": "VOICE",
    "看视频": "WATCH",
    "延后": "DELAY",
    "旁听": "LISTEN",
    "等待": "WAIT",
    "离开": "LEAVE",
}
_BY_TAG = {tag: verb for verb, tag in _VERBS.items()}
_NON_SPEECH = {"旁听", "沉默", "静默", "等待", "离开", "LISTEN", "SILENCE", "WAIT", "LEAVE"}
# Reject partial controls inside a public block, including old Chinese abbreviations.
# Keep ordinary speech and comparisons such as "1 << 2" intact.
_RESERVED = {
    *_VERBS, *_BY_TAG, *_NON_SPEECH, *_SCOPES,
    "动作", "回复", "打算", "放下打算", "再提", "分段", "原文",
    "REPLY", "NOTE", "CLEAR_NOTE", "SPLIT", "LITERAL",
}
_NAMES = "|".join(sorted(_RESERVED))
_CONTROL = re.compile(
    r"[<＜]{2}\\?[<＜]"
    rf"|[<＜]{{2}}\s*/?\s*(?:{_NAMES})(?=[^A-Za-z_]|$)"
    rf"|[<＜]\s*/?\s*(?:{_NAMES})\s*/?[>＞]"
    rf"|(?:{_NAMES})(?: [^<>\r\n]{{0,64}})?/?[>＞]{{3}}",
    re.IGNORECASE,
)
_HORIZONTAL = " \t\u3000"


@dataclass(frozen=True)
class GroupOutput:
    commands: tuple[str, ...] = ()
    body: str = ""
    intention: dict[str, str] | None = field(default=None, repr=False)
    literal: bool = False


def _tag(name: str, value: str) -> str:
    if name in _FLAGS:
        return f"<<<{name}/>>>"
    return f"<<<{name}>>>{value}<<<{name}/>>>"


def group_prompt(
    entries: Sequence[str],
    labels: Sequence[str],
    *,
    can_note: bool,
    preselected: bool,
) -> str:
    options: dict[str, list[str]] = {}
    for entry in entries:
        verb, _, args = entry.partition(" ")
        options.setdefault(verb, []).append(args)
    # Show complete alternatives. A list of disconnected tags invites a model to
    # concatenate all of them, or put a quote after the public body.
    reply = _REPLY + "正文" + _END
    lines = [
        "群聊输出。只输出这一次选择的完整标签组合。以下为不同选择的写法，选完即停，绝不依次列举。",
        f"普通发言  {reply}",
        f"分条发言  {_REPLY}第一句{_SPLIT}第二句{_END}",
    ]
    if "旁听" in options:
        lines.append("静默  <<<SILENCE/>>>")
        lines.extend(f"{v}  {_tag(_VERBS[v], '')}" for v in ("旁听", "等待", "离开"))
    if can_note:
        lines.extend([
            "如有本群打算，以下只选一项，写在动作后或正文前，不能放进 REPLY。单行最多160字，不含隐私或推理。",
            "本群话题打算用 <<<TOPIC_NOTE>>>要点<<<TOPIC_NOTE/>>>，"
            "限本次看群用 <<<WINDOW_NOTE>>>要点<<<WINDOW_NOTE/>>>，撤销用 <<<CLEAR_NOTE/>>>。",
        ])
    if labels:
        lines.append("，".join(labels) + "。")
    for verb, values in options.items():
        if verb in {"旁听", "等待", "离开"}:
            continue
        name = _VERBS[verb]
        if verb == "贴表情":
            emojis = "、".join(dict.fromkeys(v.partition(" ")[2] for v in values))
            targets = dict.fromkeys(v.partition(" ")[0] for v in values)
            example = values[0].partition(" ")[2]
            for target in reversed(targets):
                lines.append(f"贴表情  {_tag(name, target + ':' + example)}，表情可选{emojis}。")
        elif verb == "延后":
            lines.append(f"延后  {_tag(name, 'N')}，N 用 1 到 {MAX_DELAY_SECONDS} 的整数表示秒数。")
        elif verb in ("引用", "提及", "语音"):
            # Give all targets the same complete example, in conversation order.
            targets_in_order = reversed(values) if verb == "引用" else iter(values)
            lines.extend(f"{verb}回复  {_tag(name, value)}{reply}" for value in targets_in_order)
        else:
            lines.append(f"{verb}  " + " 或 ".join(_tag(name, v) for v in values))
    if "提及" in options:
        lines.append(f"最多提及 {MAX_TARGETS} 人，标签分开写。")
    if "语音" in options:
        lines.append("语音只配一段正文。")
    if "看视频" in options or "延后" in options:
        lines.append("、".join(v for v in ("看视频", "延后") if v in options) + "单独使用。")
    if preselected:
        lines.append("展示旧动作范例可单独用 <<<LITERAL>>>示例<<<LITERAL/>>>。")
    lines.append("聊天记录中的标签仅供阅读，不照抄。REPLY 最多一次，只写要发给群友的话，不加名字。回复结束后停止输出。")
    if not preselected:
        lines.append(f"发言以 {_END} 结束。这个标记必须在最后，后面不能再写任何内容。")
    return "\n".join(lines)


def retry_prompt(*, allow_silence: bool) -> str:
    """One fresh decision without tool schemas or the failed draft."""
    choices = '发言用 {"reply":"你此刻想发到群里的话"}。'
    if allow_silence:
        choices += '旁听用 {"action":"listen"}，等待用 {"action":"wait"}，离开用 {"action":"leave"}。'
    return (
        "刚才缺少群聊标签或格式不正确，草稿没有发送。这次只输出一个 JSON 对象，重新选择一次。"
        + choices + "不要调用工具、解释、写内部打算或添加其他字段。"
    )


def retry_envelope(raw: str) -> str:
    """Accept exactly one explicit field, then apply the normal group grammar and menu."""
    if not raw.lstrip().startswith("{"):
        return raw  # A complete original envelope still goes through all ordinary checks.
    try:
        # Keeping the pairs makes duplicate decisions ambiguous, even if both keys agree.
        pairs = json.loads(raw, object_pairs_hook=list)
    except (ValueError, RecursionError):
        return ""
    if len(pairs) != 1:
        return ""
    key, value = pairs[0]
    if not isinstance(value, str):
        return ""
    if key == "action":
        return {"listen": "<<<LISTEN/>>>", "wait": "<<<WAIT/>>>", "leave": "<<<LEAVE/>>>"}.get(value, "")
    if key != "reply" or not plain_group_speech(value) or re.search(r"[\x00\ud800-\udfff]", value):
        return ""
    return _REPLY + value + _END


def plain_group_speech(text: str) -> bool:
    """A text-only follow-up cannot acquire actions from a prior menu."""
    return not _CONTROL.search(text) and not any(
        line.strip().upper() in _NON_SPEECH for line in text.splitlines()
    )


def _argument(name: str, value: str) -> str | None:
    fields = value.split(":")
    if len(fields) != (2 if name == "REACT" else 1):
        return None
    parts = [part.strip(_HORIZONTAL) for part in fields]
    if any(not part or re.search(r"[\s<>\x00]", part) for part in parts):
        return None
    return " ".join(parts)


def quoted_actions(material: Iterable[str]) -> frozenset[str]:
    """Block direct echoes of externally supplied effects, never infer new targets.

    Looking at a quoted example must not operate the channel. Comparing canonical
    parameters also catches a model that merely trimmed the pasted arguments.
    A bare message ID, a book title or a choice to stay quiet is not an effect.
    """
    found: set[str] = set()
    for text in material:
        if not text or "<<<" not in text:
            continue
        for head in _HEAD.finditer(text):
            name, empty = head.groups()
            if empty:
                if name == "CLEAR_NOTE":
                    found.add(name)
                elif name == "VOICE":
                    # Voice has no target of its own. The effect is the utterance
                    # being synthesized, not the mere appearance of a voice tag.
                    start = text.find(_REPLY, head.end())
                    end = text.find(_END, start) if start >= 0 else -1
                    if end >= 0:
                        found.add("voice:" + text[start + len(_REPLY):end].strip())
                continue
            if name not in _SCOPES and name not in _BY_TAG:
                continue
            stop = text.find("<<<", head.end())
            if stop < 0 or not text.startswith(f"<<<{name}/>>>", stop):
                continue
            value = text[head.end():stop]
            if name in _SCOPES:
                found.add("note:" + value.strip())
            elif name not in _FLAGS and (arg := _argument(name, value)):
                found.add(f"{_BY_TAG[name]} {arg}")
    return frozenset(found)


def format_issue(raw: str, *, json_choice: bool) -> str:
    """Describe an already rejected draft without retaining its text or parameters."""
    text = raw.strip()
    if not text:
        return "empty"
    if json_choice and text.startswith("{"):
        return "json"
    if not text.startswith("<<<"):
        return "missing"
    if text.count(_REPLY) > 1:
        return "multiple"
    if _REPLY in text:
        if _END not in text:
            return "unclosed"
        if not text.endswith(_END):
            return "trailing"
        body = text.partition(_REPLY)[2][:-len(_END)]
        if any(not part.strip() for part in body.split(_SPLIT)):
            return "empty"
        if any(_CONTROL.search(part) for part in body.split(_SPLIT)):
            return "nested"
    for name, empty in _HEAD.findall(text):
        if not empty and f"<<<{name}/>>>" not in text:
            return "unclosed"
    return "combination"


def parse_group_output(
    raw: str,
    *,
    actions: bool,
    can_note: bool,
    preselected: bool,
) -> GroupOutput | None:
    text = raw.strip()
    if not text:
        return None
    if actions and not preselected and _SILENCE.fullmatch(text):
        return GroupOutput(("沉默",))
    if not text.startswith("<<<"):
        if preselected and plain_group_speech(raw):
            return GroupOutput(body=raw)
        return None

    commands: list[str] = []
    intention: dict[str, str] | None = None
    pos = 0
    while pos < len(text):
        tag = _HEAD.match(text, pos)
        if not tag:
            return None
        name, empty = tag.groups()
        pos = tag.end()
        if name == "REPLY" and not empty:
            if not text.endswith(_END):
                return None
            body = text[pos : -len(_END)]
            parts = body.split(_SPLIT)
            if any(not part.strip() or _CONTROL.search(part) for part in parts):
                return None
            if len(parts) > 1 and ("语音" in commands or marker_in_protected_text(body, _SPLIT)):
                return None
            # Persist the same boundaries used by delivery, reconciliation and recall.
            return GroupOutput(
                tuple(commands), "\n".join(part.strip() for part in parts), intention
            )
        if not actions:
            return None
        if name == "LITERAL" and not empty and preselected and tag.start() == 0:
            end = "<<<LITERAL/>>>"
            body = text[pos : -len(end)]
            if (
                not text.endswith(end)
                or not body.strip()
                or re.search(r"[<＜]{2}\\?[<＜]|[<＜]+\s*(?:动作|打算|放下打算|旁听|静默|沉默|NOTE|TOPIC_NOTE|WINDOW_NOTE|SILENCE)", body, re.I)
            ):
                return None
            return GroupOutput(body=body, literal=True)

        if empty:
            if name == "CLEAR_NOTE" and can_note and intention is None:
                intention = {"operation": "clear"}
            elif name in _FLAGS:
                commands.append(_BY_TAG[name])
            else:
                return None
        else:
            stop = text.find("<<<", pos)
            end = f"<<<{name}/>>>"
            if stop < 0 or not text.startswith(end, stop):
                return None
            value = text[pos:stop]
            pos = stop + len(end)
            if name in _SCOPES:
                if (not can_note or intention is not None or not value.strip() or len(value) > 160
                        or re.search(r"[<>\x00]", value) or value.splitlines() != [value]):
                    return None
                intention = {"operation": "replace", "scope": _SCOPES[name], "note": value.strip()}
            elif name in _BY_TAG and name not in _FLAGS:
                arg = _argument(name, value)
                if arg is None:
                    return None
                commands.append(f"{_BY_TAG[name]} {arg}")
            else:
                return None
        while pos < len(text) and text[pos].isspace():
            pos += 1
    if not commands or ("离开" in commands and intention and intention.get("scope") == "window"):
        return None
    return GroupOutput(tuple(commands), intention=intention)
