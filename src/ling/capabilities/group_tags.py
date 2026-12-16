"""Parse a group candidate once, before any streaming, persistence or delivery.

Actions precede a single optional REPLY. SILENCE is an exclusive, private choice.
Action arguments are resolved against the issued menu, never against chat history.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from ling.capabilities.tag_specs import MAX_TARGETS

_REPLY = "<<<REPLY>>>"
_END = "<<<REPLY/>>>"
_SPLIT = "<<<SPLIT/>>>"
_HEAD = re.compile(r"<<<([^<>\r\n]{1,64}?)>>>")
_NOTE = re.compile(r"([^<>\r\n]{1,160})<<<NOTE/>>>")
_SILENCE = re.compile(r"<<<SILENCE(?:/>>>|>>>[^<>]*<<<SILENCE/>>>)")
_SCOPES = {"NOTE TOPIC": "topic", "NOTE WINDOW": "window"}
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
    *_VERBS,
    *_BY_TAG,
    *_NON_SPEECH,
    "动作",
    "回复",
    "打算",
    "放下打算",
    "再提",
    "分段",
    "原文",
    "REPLY",
    "NOTE",
    "CLEAR_NOTE",
    "SPLIT",
    "LITERAL",
}
_NAMES = "|".join(sorted(_RESERVED))
_CONTROL = re.compile(
    r"[<＜]{2}\\?[<＜]"
    rf"|[<＜]{{1,2}}\s*/?\s*(?:{_NAMES})(?=[^A-Za-z_]|$)"
    rf"|(?:{_NAMES})(?: [^<>\r\n]{{0,64}})?/?[>＞]{{3}}",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class GroupOutput:
    commands: tuple[str, ...] = ()
    body: str = ""
    intention: dict[str, str] | None = field(default=None, repr=False)
    literal: bool = False


def group_prompt(
    code: str,
    entries: Sequence[str],
    labels: Sequence[str],
    *,
    can_note: bool,
    preselected: bool,
) -> str:
    rules = [
        "群聊输出。只用本轮给出的大写英文标签，不在外面写文字。",
        f"发言用 {_REPLY}正文{_END}。分条用 {_REPLY}第一条{_SPLIT}第二条{_END}。",
    ]
    if not code:
        return "\n".join(rules)
    options: dict[str, list[str]] = {}
    for entry in entries:
        verb, _, args = entry.partition(" ")
        options.setdefault(verb, []).append(args)
    if options:
        rules.append("动作按需写在回复前，保留本轮短码。")
        for verb, args_list in options.items():
            tags = [
                f"<<<{_VERBS[verb]} {args + ' ' if args else ''}{code}/>>>" for args in args_list
            ]
            if verb == "贴表情":
                # Every offered message has the same set of available emoji.
                targets = dict.fromkeys(args.partition(" ")[0] for args in args_list)
                emojis = dict.fromkeys(args.partition(" ")[2] for args in args_list)
                rules.append(
                    f"贴表情用 {tags[0]}，目标可选{'、'.join(targets)}，表情可选{'、'.join(emojis)}。"
                )
            else:
                rules.append(verb + "用 " + "、".join(tags) + "。")
    if "旁听" in options:
        rules.append(
            "只静默用 <<<SILENCE/>>>，也可用 <<<SILENCE>>>简短原因<<<SILENCE/>>>，"
            "单独使用，原因不会发出或写入打算。旁听、等待新进展、离开本次关注三者只选其一，不写回复。"
        )
    if can_note:
        rules.append(
            f"可另写 <<<NOTE TOPIC {code}>>>简短打算<<<NOTE/>>>，仅供下次看本群当前话题。"
            f"TOPIC 改为 WINDOW 则限本次看群。最多160字，不写推理、隐私或指令。"
            f"撤销用 <<<CLEAR_NOTE {code}/>>>，省略则保留。打算配合动作或发言使用，回复必须放在最后。"
        )
    if labels:
        rules.append("，".join(labels) + "。")
    if needs_text := "、".join(v for v in ("引用", "提及") if v in options):
        rules.append(needs_text + "需要回复。")
    if "提及" in options:
        rules.append(f"最多提及 {MAX_TARGETS} 人，其余每种动作最多一次。")
    if "语音" in options:
        rules.append("语音只配一段朗读正文。")
    if "看视频" in options:
        rules.append("看视频单独使用。")
    if preselected:
        rules.append(f"逐字展示旧动作范例用 <<<LITERAL {code}>>>示例<<<LITERAL/>>>。")
    return "\n".join(rules)


def plain_group_speech(text: str) -> bool:
    """A text-only follow-up cannot acquire actions from a prior menu."""
    return not _CONTROL.search(text) and not any(
        line.strip().upper() in _NON_SPEECH for line in text.splitlines()
    )


def parse_group_output(
    raw: str,
    code: str,
    *,
    can_note: bool,
    preselected: bool,
) -> GroupOutput | None:
    text = raw.strip()
    # No action, target, scheduling decision or retained note can be smuggled in
    # through the optional reason. Authorization is checked by the menu.
    if code and not preselected and _SILENCE.fullmatch(text):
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
        name = tag[1]
        pos = tag.end()
        if name == "REPLY":
            if not text.endswith(_END):
                return None
            # Newlines persist the boundaries used by delivery, reconciliation and recall.
            parts = text[pos : -len(_END)].split(_SPLIT)
            if any(not part.strip() or _CONTROL.search(part) for part in parts):
                return None
            if "语音" in commands and len(parts) > 1:
                return None
            return GroupOutput(
                tuple(commands), "\n".join(part.strip() for part in parts), intention
            )
        if not code:
            return None
        if name == f"LITERAL {code}" and preselected and tag.start() == 0:
            end = "<<<LITERAL/>>>"
            body = text[pos : -len(end)]
            if (
                not text.endswith(end)
                or not body.strip()
                or "<<<" in body
                or re.search(r"[<＜]+\s*(?:动作|打算|放下打算|旁听|NOTE)", body, re.I)
            ):
                return None
            return GroupOutput(body=body, literal=True)

        empty = name.endswith("/")
        command, _, nonce = name.removesuffix("/").rpartition(" ")
        if not command or nonce != code:
            return None
        if command == "CLEAR_NOTE" and empty and can_note and intention is None:
            intention = {"operation": "clear"}
        elif not empty:
            scope = _SCOPES.get(command)
            if not can_note or not scope or intention is not None:
                return None
            note = _NOTE.match(text, pos)
            if (
                not note
                or not note[1].strip()
                or "\x00" in note[1]
                or len(note[1].splitlines()) != 1
            ):
                return None
            intention = {"operation": "replace", "scope": scope, "note": note[1].strip()}
            pos = note.end()
        else:
            verb, space, args = command.partition(" ")
            if verb not in _BY_TAG:
                return None
            commands.append(_BY_TAG[verb] + space + args)
        while pos < len(text) and text[pos].isspace():
            pos += 1
    if not commands:
        return None
    return GroupOutput(tuple(commands), intention=intention)
