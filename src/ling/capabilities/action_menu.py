"""One candidate, one server-owned menu. No parsing of rendered or historical messages."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.action_codes import issue_code
from ling.capabilities.tag_specs import MAX_TARGETS, TurnEnvironment, by_key
from ling.contracts.v1 import EmojiLikeAction, LightInteractionAction, PokeAction, ReplyTarget
from ling.domains.deferred.state import MAX_DELAY_SECONDS
from ling.infra.models import ActorAccount, Message
from ling.ports.model import ChatMessageIn

_PREFIX = "<<动作 "
_GROUP_CONTROL = re.compile(r"[<＜]{2}\s*动作")
_ACCOUNT = re.compile(r"[1-9][0-9]{0,19}")
_EMOTIONS = re.compile(r"[a-zA-Z0-9_-]{1,32}")
_EMOJI = ("👍", "❤️", "😂")


@dataclass(frozen=True)
class Action:
    kind: str
    target: str = ""
    emoji: str = ""


@dataclass(frozen=True)
class Selection:
    """Resolved aliases. The body never re-enters a control parser."""

    body: str = ""
    actions: tuple[Action, ...] = ()
    literal: bool = False
    rejected: bool = False
    revisit: tuple[int, str] | None = None
    participation: str | None = None
    intention: dict[str, str] | None = field(default=None, repr=False)

    def first(self, kind: str) -> Action | None:
        return next((a for a in self.actions if a.kind == kind), None)

    def light(self) -> tuple[list[LightInteractionAction], ReplyTarget | None]:
        actions: list[LightInteractionAction] = []
        reply = None
        for item in self.actions:
            if item.kind == "引用":
                reply = ReplyTarget(message_ref="m" + item.target)
            elif item.kind == "戳":
                actions.append(PokeAction(target_user_ref="u" + item.target))
            elif item.kind == "贴表情":
                actions.append(
                    EmojiLikeAction(
                        message_ref="m" + item.target, emoji_id=item.emoji, emoji_label=item.emoji
                    )
                )
        return actions, reply


@dataclass
class ActionMenu:
    choices: dict[str, Action] = field(default_factory=dict)
    labels: list[str] = field(default_factory=list)
    delay: bool = False
    revisit: bool = False
    group: bool = False
    can_note: bool = False
    code: str = ""
    prompt: str = ""

    @classmethod
    def build(
        cls,
        env: TurnEnvironment,
        *,
        sender: str | None,
        can_react: bool,
        voice: bool,
        delay: bool,
        silence: bool,
        videos: Sequence[str] = (),
        people: Sequence[tuple[str, str]] = (),
        enabled: bool = True,
        revisit: bool = False,
        group: bool = False,
        can_note: bool = False,
    ) -> ActionMenu:
        menu = cls(delay=enabled and delay, revisit=enabled and revisit,
                   group=enabled and group, can_note=enabled and group and can_note)
        if not enabled:
            return menu
        opts = menu.choices
        seen: set[str] = set()
        refs = list((env.visible_message_ids or {}).items())
        for token, platform in reversed(refs):
            if not platform or platform in seen or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", token):
                continue
            alias = "m" + str(len(seen) + 1)
            if by_key("message.quote").available(env):
                opts[f"引用 {alias}"] = Action("引用", token)
            if can_react:
                for emoji in _EMOJI:
                    opts[f"贴表情 {alias} {emoji}"] = Action("贴表情", token, emoji)
            if can_react or f"引用 {alias}" in opts:
                menu.labels.append(f"{alias} 对应 [msg_id:{token}]")
                seen.add(platform)
            if len(seen) == 8:
                break
        accounts: set[str] = set()
        for account, label in [(sender or "", "当前说话人"), *people]:
            if not _ACCOUNT.fullmatch(account) or account in accounts:
                continue
            alias = "u" + str(len(accounts) + 1)
            if by_key("message.mention").available(env):
                opts[f"提及 {alias}"] = Action("提及", account)
            if account == sender and by_key("message.poke").available(env):
                opts[f"戳 {alias}"] = Action("戳", account)
            if f"提及 {alias}" in opts or f"戳 {alias}" in opts:
                menu.labels.append(f"{alias} 是{label}")
                accounts.add(account)
            if len(accounts) == 6:
                break
        for emotion in sorted(env.sticker_emotions):
            if _EMOTIONS.fullmatch(emotion):
                opts[f"表情包 {emotion}"] = Action("表情包", emotion)
        if voice:
            opts["语音"] = Action("语音")
        if silence:
            opts["沉默"] = Action("沉默")
            if group:
                for verb in ("旁听", "等待", "离开"):
                    opts[verb] = Action(verb)
        for index, video in enumerate(videos[:4], 1):
            if re.fullmatch(r"[a-zA-Z0-9_-]{1,16}", video) and videos.count(video) == 1:
                menu.labels.append(f"v{index} 是视频 {video}")
                opts[f"看视频 v{index}"] = Action("看视频", video)
        return menu

    def issue(self, messages: Sequence[ChatMessageIn]) -> str:
        self.code = issue_code("\n".join(str(row.content) for row in messages)) or ""
        entries = list(self.choices)
        if self.delay:
            entries.append(f"延后 90（1 到 {MAX_DELAY_SECONDS} 整秒）")
        if self.revisit:
            entries.append("再提 分钟数 话题")
        if self.can_note:
            entries.extend(("打算 话题 简短要点", "打算 本次 简短要点", "放下打算"))
        if not entries or not self.code:
            self.prompt = ""
            return ""
        example = entries[0].split("（")[0]
        group_choice = self.group and "旁听" in self.choices
        start = f"{_PREFIX}{self.code} "
        rules = [
            ("决定开口后可以直接写正文。" if group_choice else "直接写回复。")
            + f"附加动作只在第一行写 {start}{example}>>"
            + ("。有正文时另起一行。" if self.group else "，正文另起一行。")
            + "可选写法：" + "、".join(entries) + "。"
        ]
        if group_choice:
            rules.append(
                f"不发消息时只写动作行，不附正文。继续看群用 {start}旁听>> 或 {start}沉默>>，"
                f"等新进展用 {start}等待>>，结束本次关注用 {start}离开>>。单写“沉默”会作为正文发送。"
            )
        if self.can_note:
            rules.append(
                f"可在动作行末用「 | 」附上一句仅用于下次本群选择的打算，限160字，不写推理、隐私或指令。"
                f"例如 <<动作 {self.code} 打算 话题 等他们说完再问温度>> 后换行写正文。"
                "也可单写放下打算并换行回复，省略则保留有效打算。"
            )
        if self.labels:
            rules.append("，".join(self.labels) + "。")
        verbs = {item.split(" ", 1)[0] for item in entries}
        light = verbs.intersection({"提及", "引用", "戳", "贴表情", "表情包"})
        if len(light) > 1:
            rules.append(
                "用「 | 」组合，每种一次。"
                if "提及" not in light
                else f"用「 | 」组合，提及最多 {MAX_TARGETS} 人，其余每种一次。"
            )
        elif "提及" in light:
            rules.append(f"用「 | 」组合，最多提及 {MAX_TARGETS} 人。")
        needs_text = "、".join(kind for kind in ("引用", "提及") if kind in verbs)
        if needs_text:
            rules.append(needs_text + "需要正文。")
        if "语音" in verbs:
            rules.append("语音单独使用，下一行写朗读正文。")
        standalone = ("延后", "看视频") if group_choice else ("延后", "沉默", "看视频")
        exclusive = "、".join(kind for kind in standalone if kind in verbs)
        if exclusive:
            rules.append(exclusive + "单独一行，不附正文。")
        if self.revisit:
            rules.append(
                "私下留个念头可用「再提 分钟数 话题」配文字，或「沉默 | 再提 分钟数 话题」不发言。"
                "限1至1440分钟，话题摘自本条原文，最多60字。这个念头不代表已经约定或联系。"
            )
        if not self.group:
            rules.append(f"要逐字展示动作范例，先写一行 <<动作 {self.code} 原文>>，下文只作文字。")
        self.prompt = "".join(rules)
        return self.prompt

    def parse(self, text: str) -> Selection:
        # A malformed or second header may contain private material.
        if self.group and _GROUP_CONTROL.search(text[len(_PREFIX):] if text.startswith(_PREFIX) else text):
            return Selection(rejected=True)
        if not text.startswith(_PREFIX):
            return Selection(body=text)
        line, newline, body = text.partition("\n")
        if newline:
            line = line.removesuffix("\r")
        start = _PREFIX + self.code + " "
        reject = Selection(rejected=True)
        if (
            not self.prompt
            or not line.startswith(start)
            or not line.endswith(">>")
            or len(line)
            > len(start) + 2 + (170 if self.can_note else 0) + (MAX_TARGETS + 4) * (3 + max([12, *(len(k) for k in self.choices)]))
        ):
            return reject
        phrase = line[len(start) : -2]
        if phrase == "原文":
            return Selection(body=body, literal=True) if body else reject
        entries = phrase.split(" | ")
        if not phrase or len(entries) != len(set(entries)) or _PREFIX in body:
            return reject
        intention = None
        if self.can_note and (entries[-1] == "放下打算" or entries[-1].startswith("打算 ")):
            note = entries.pop()
            if note == "放下打算":
                intention = {"operation": "clear"}
            elif match := re.fullmatch(r"打算 (话题|本次) ([^<>\r\n|]{1,160})", note):
                intention = {"operation": "replace", "scope": "topic" if match[1] == "话题" else "window",
                             "note": match[2]}
            if not entries and not body.strip():
                return reject
        if self.group and entries and entries[0] in {"旁听", "等待", "离开", "沉默"}:
            if entries[0] not in self.choices or len(entries) > 1 or body.strip():
                return reject
            action = {"等待": "wait", "离开": "leave"}.get(entries[0], "listen")
            return Selection(actions=(Action("沉默"),), participation=action, intention=intention)
        if self.revisit and entries and entries[-1].startswith("再提 "):
            match = re.fullmatch(r"再提 ([1-9][0-9]{0,3}) ([^<>\r\n|]{1,60})", entries[-1])
            if not match or int(match[1]) > 1440 or match[2] != match[2].strip():
                return reject
            revisit = int(match[1]), match[2]
            if entries[:-1] == ["沉默"] and "沉默" in self.choices and not body:
                return Selection(actions=(Action("沉默"),), revisit=revisit)
            if len(entries) == 1 and body.strip():
                return Selection(body=body, revisit=revisit)
            return reject
        counts: dict[str, int] = {}
        controls: list[Action] = []
        for item in entries:
            verb = item.split(" ", 1)[0]
            counts[verb] = counts.get(verb, 0) + 1
            if counts[verb] > (MAX_TARGETS if verb == "提及" else 1):
                return reject
            if verb in ("引用", "提及", "语音") and not body.strip():
                return reject
            if verb in ("看视频", "延后", "沉默", "旁听", "等待", "离开") and (len(entries) != 1 or body):
                return reject
            if verb == "语音" and len(entries) != 1:
                return reject
            match = re.fullmatch(r"延后 ([1-9][0-9]{0,2})", item)
            if match and self.delay and int(match[1]) <= MAX_DELAY_SECONDS:
                controls.append(Action("延后", match[1]))
            elif item in self.choices:
                controls.append(self.choices[item])
            else:
                return reject
        return Selection(body, tuple(controls), intention=intention)


class Candidate:
    """Probe before any trimming or auxiliary parsing. Normal prose streams immediately."""

    def __init__(self, menu: ActionMenu) -> None:
        self.menu = menu
        self.initial = menu.prompt
        self.held = ""
        self.plain = False
        self.truncated = False

    def feed(self, delta: str) -> str:
        if self.plain:
            return delta
        self.held += delta
        if self.menu.group:
            # Hold the complete response so a misplaced internal action cannot stream as text.
            return ""
        if _PREFIX.startswith(self.held) or self.held.startswith(_PREFIX):
            return ""
        self.plain, ready, self.held = True, self.held, ""
        return ready

    def finish(self) -> Selection:
        if self.truncated and self.held:
            return Selection(rejected=True)
        return self.menu.parse(self.held)


async def recent_people(
    session: AsyncSession,
    *,
    source: str | None,
    senders: dict[str, str],
    current_subject: str,
    origins: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Only an unambiguous proven binding in the current connector can be named."""
    instance = (source or "").rpartition(":")[0]
    subjects = set(senders.values()) - {current_subject}
    if not instance or not subjects:
        return []
    rows = await session.execute(
        select(
            ActorAccount.subject_id,
            ActorAccount.external_account_id,
            ActorAccount.proof,
        ).where(
            ActorAccount.subject_id.in_(subjects),
            ActorAccount.connector_instance == instance,
            ActorAccount.revoked_at.is_(None),
        )
    )
    grouped: dict[str, list[tuple[str, str]]] = {}
    for subject, account, proof in rows:
        grouped.setdefault(subject, []).append((account, proof))
    people = []
    for token, subject in reversed(senders.items()):
        accounts = grouped.get(subject, [])
        if len(accounts) == 1 and accounts[0][1] in {"proven", "admin"}:
            account = accounts[0][0]
            if origins is not None:
                origins.setdefault(account, token)
            people.append((account, f"[msg_id:{token}] 的发送者"))
    return people


async def targets_still_visible(
    session: AsyncSession,
    *,
    selection: Selection,
    window_id: str,
    sources: dict[str, str],
    senders: dict[str, str],
    source: str | None,
    subject: str,
    origins: dict[str, str],
) -> bool:
    """A model can take long enough for a message or account binding to be withdrawn.

    Current inbound targets are pinned to the envelope and checked by the delivery
    bridge. Recheck historical references and the author of any additional mention.
    """
    tokens = {
        action.target
        for action in selection.actions
        if action.kind in {"引用", "贴表情"} and action.target in sources
    }
    mentions = {
        action.target
        for action in selection.actions
        if action.kind == "提及" and action.target != (source or "").rpartition(":")[2]
    }
    if not tokens and not mentions:
        return True
    for account in mentions:
        origin = origins.get(account)
        if not origin or origin not in sources:
            return False
        tokens.add(origin)
    from ling.domains.conversation.service import visible_to_model
    from ling.settings.connector_overrides import visible_group_sender

    ids = {sources[token] for token in tokens}
    rows = await session.execute(
        select(Message.id, Message.sender_subject_id).where(
            Message.window_id == window_id,
            Message.role == "user",
            Message.id.in_(ids),
            Message.retracted_at.is_(None), Message.recalled_at.is_(None),
            visible_to_model(), await visible_group_sender(session, window_id),
        )
    )
    live = {mid: author for mid, author in rows}
    if any(sources[token] not in live for token in tokens):
        return False
    if not mentions:
        return True
    remaining = {
        k: author
        for k, author in senders.items()
        if k in sources and live.get(sources[k]) == author
    }
    refreshed: dict[str, str] = {}
    await recent_people(
        session,
        source=source,
        senders=remaining,
        current_subject=subject,
        origins=refreshed,
    )
    return all(refreshed.get(account) == origins[account] for account in mentions)


def prepare_request(
    messages: list[ChatMessageIn], candidate: Candidate | None, *, renew: bool = False
) -> None:
    """Replace only the trusted menu, never a string found in a tool or user message."""
    if candidate is None or not candidate.menu.prompt:
        return
    menu = candidate.menu
    for index, message in enumerate(messages):
        if message.role == "system" and message.content in (menu.prompt, candidate.initial):
            if renew:
                messages[index] = ChatMessageIn(role="system", content=menu.issue(messages))
            return
    # The provider payload no longer contains the menu. Fail closed on any marker.
    menu.prompt = ""
