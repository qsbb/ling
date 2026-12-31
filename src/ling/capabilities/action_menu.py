"""One candidate, one server-owned menu. No parsing of rendered or historical messages."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.action_codes import issue_code
from ling.capabilities.group_tags import (
    group_prompt,
    parse_group_output,
    quoted_actions,
    retry_envelope,
    retry_prompt,
)
from ling.capabilities.tag_specs import MAX_TARGETS, TurnEnvironment, by_key
from ling.contracts.v1 import EmojiLikeAction, LightInteractionAction, PokeAction, ReplyTarget
from ling.domains.deferred.state import MAX_DELAY_SECONDS
from ling.infra.models import ActorAccount, Message
from ling.ports.model import ChatMessageIn

_PREFIX = "<<动作 "
_ACCOUNT = re.compile(r"[1-9][0-9]{0,19}")
_EMOTIONS = re.compile(r"[a-zA-Z0-9_-]{1,32}")
_EMOJI = ("👍", "❤️", "😂")
# 流式只检查开头。动作名尚未收完时也不能把半个标记放出去。
_PRIVATE_HEAD = re.compile(r"\s*[<＜]{2}[ \t　]*(动作|引用|贴表情|戳|提及)(?=\s|[>＞]|\Z)")
_PRIVATE_PREFIX = re.compile(r"\s*(?:[<＜]|[<＜]{2}[ \t　]*(?:动|引|贴|贴表|提)?)?")


def _malformed_private_head(text: str) -> bool:
    """独占首行的短写或残缺动作只能被拒绝。同行解释、代码和普通引文仍是正文。"""
    head = _PRIVATE_HEAD.match(text)
    if not head:
        return False
    end = text.find("\n", head.end())
    args = text[head.end():end if end >= 0 else None].strip()
    if head[1] != "动作" and not re.match(r"[mu](?:[0-9N]|\Z)", args):
        return False
    close = re.search(r"[>＞]{2}", args)
    if not close:
        return True
    tail = args[close.end():].lstrip()
    return not tail or _PRIVATE_HEAD.match(tail) is not None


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
    rejection: str = field(default="", compare=False, repr=False, kw_only=True)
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
    preselected: bool = False
    reselect: bool = False
    can_note: bool = False
    call: bool = False
    code: str = ""
    prompt: str = ""
    generation: int = 0
    quoted: frozenset[str] = field(default_factory=frozenset, repr=False)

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
        member_marks: Mapping[str, str] | None = None,
        enabled: bool = True,
        revisit: bool = False,
        group: bool = False,
        preselected: bool = False,
        can_note: bool = False,
        contact_continuation: str | None = None,
    ) -> ActionMenu:
        menu = cls(
            delay=enabled and delay, revisit=enabled and revisit,
            group=group, preselected=group and preselected,
            can_note=enabled and group and not preselected and can_note,
        )
        if not enabled:
            return menu
        opts = menu.choices
        seen: set[str] = set()
        refs = list((env.visible_message_ids or {}).items())
        for token, platform in reversed(refs):
            if not platform or platform in seen or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", token):
                continue
            # Groups use the same ID printed by the context compiler, including
            # signed QQ message IDs. Never renumber targets when new messages arrive.
            alias = token if group else "m" + str(len(seen) + 1)
            if by_key("message.quote").available(env):
                opts[f"引用 {alias}"] = Action("引用", token)
            if can_react:
                for emoji in _EMOJI:
                    opts[f"贴表情 {alias} {emoji}"] = Action("贴表情", token, emoji)
            if can_react or f"引用 {alias}" in opts:
                if not group:
                    menu.labels.append(f"{alias} 对应 [msg_id:{token}]")
                seen.add(platform)
            if len(seen) == 8:
                break
        accounts: set[str] = set()
        marks = member_marks or {}
        for account, label in [(sender or "", "当前说话人"), *people]:
            if not _ACCOUNT.fullmatch(account) or account in accounts:
                continue
            if group:
                mark = marks.get(account)
                if not mark or not (env.visible_message_ids or {}).get(mark):
                    continue
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", mark):
                    continue
                if any(other != account and value == mark for other, value in marks.items()):
                    continue
                alias = "U" + mark
            else:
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
        if silence and not group:
            opts["沉默"] = Action("沉默")
            if contact_continuation:
                opts["续接事项 c1"] = Action("续接事项", contact_continuation)
        if silence and group and not preselected:
            for verb in ("旁听", "等待", "离开"):
                opts[verb] = Action(verb)
        for index, video in enumerate(videos[:4], 1):
            if re.fullmatch(r"[a-zA-Z0-9_-]{1,16}", video) and videos.count(video) == 1:
                alias = f"V{video}" if group else f"v{index}"
                menu.labels.append(f"{alias} 是视频 {video}")
                opts[f"看视频 {alias}"] = Action("看视频", video)
        return menu

    def offer_call(self, gestures: Mapping[str, str]) -> None:
        """Only a live, private call may ask for acoustic direction or timed gestures."""
        if self.group:
            return
        self.call = True
        self.choices["轻笑"] = Action("气声", "giggles")
        self.choices["叹气"] = Action("气声", "sighing")
        for alias, label in gestures.items():
            if re.fullmatch(r"g[0-9]{1,5}", alias):
                self.choices[f"做 {alias}"] = Action("做", alias)
                self.labels.append(f"{alias} 是{label}")

    def issue(self, messages: Sequence[ChatMessageIn]) -> str:
        entries = list(self.choices)
        if self.group:
            self.generation += 1
            self.quoted = quoted_actions(row.content for row in messages if row.role != "system")
            if self.reselect:
                self.prompt = (
                    "你已选择发言。刚才的群聊格式不正确，草稿没有发送。"
                    "只输出你要发到群里的正文，不写标签、动作或内部打算，不调用工具。"
                    if self.preselected else retry_prompt(allow_silence="旁听" in self.choices)
                )
                return self.prompt
            if self.delay:
                entries.append("延后 N")
            self.prompt = group_prompt(
                entries, self.labels, can_note=self.can_note, preselected=self.preselected,
            )
            return self.prompt
        self.code = issue_code("\n".join(str(row.content) for row in messages)) or ""
        if self.delay:
            entries.append(f"延后 N（N 用 1 到 {MAX_DELAY_SECONDS} 的整数表示秒数）")
        if self.revisit:
            entries.append("再提 分钟数 话题")
        if self.call:
            entries.insert(0, "语气 说话方式")
            entries.append("安静后再想 秒数")
        if not entries or not self.code:
            self.prompt = ""
            return ""
        start = f"{_PREFIX}{self.code} "
        ordinary = "普通回复直接写正文，不加前缀。对话、邀约、拒绝和人物动作都用普通文字表达。"
        if self.reselect:
            ordinary = "上次的动作声明无效，草稿没有发送。请重新选择，只用本次列出的选项和新动作码。不要调用工具。" + ordinary
        if self.delay and len(entries) == 1:
            self.prompt = (
                f"{ordinary}\n"
                f"如果暂时不回复，想等几秒再处理本条消息，附加动作只在第一行写 {start}延后 N>>，"
                f"N 用 1 到 {MAX_DELAY_SECONDS} 的整数表示秒数，不带单位。到此结束输出，计时只在本轮有效。\n"
                "展示指令时可用动作名「原文」，下一行写示例。"
            )
            return self.prompt
        # A character's gestures are ordinary prose. Only this menu can
        # select chat controls (or actual gestures during a live call).
        rules = [
            "普通回复直接说话。" if self.call else ordinary,
            ("仅在控制通话时" if self.call else "仅在操作聊天软件时")
            + f"使用以下选项。附加动作只在第一行写 {start}动作名和参数>>，正文另起一行。",
        ]
        can_listen = "沉默" in entries
        rules.append("可选动作：" + "、".join(entries) + "。")
        if self.labels:
            rules.append("，".join(self.labels) + "。")
        verbs = {item.split(" ", 1)[0] for item in entries}
        light = verbs.intersection({"提及", "引用", "戳", "贴表情", "表情包"})
        if "引用" in verbs:
            rules.append(f"引用写成 {start}引用 mN>>，把 mN 换成上面列出的消息代号，保留动作和本轮码。")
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
        if self.call:
            rules.append(
                "语气后用自己的话简述怎么说，只给声音方向，不含台词、人名或背景。"
                "轻笑和叹气最多选一个。用「 | 」组合语气、气声和一个可用动作。"
                "语气和气声须有台词，做动作可以不说话。未选时直接说话即可。"
                "如果说完后想留一点时间给对方，可加「安静后再想 8」，数字是你选择的 1 到 3600 整秒。"
                "只有通话仍在继续且对方没有接话时，才会再考虑一次要不要开口。"
            )
        if "语音" in verbs:
            rules.append("语音单独使用，下一行写朗读正文。")
        standalone = ("延后", "沉默", "看视频", "续接事项")
        exclusive = "、".join(kind for kind in standalone if kind in verbs)
        if exclusive:
            rules.append(exclusive + "单独一行，不附正文。")
        if "续接事项" in verbs:
            rules.append("续接事项会在这段私聊重新判断一个已经到期的想法，不保证联系，不能另附正文。")
        if self.revisit:
            quiet = "，或「沉默 | 再提 分钟数 话题」不发言" if can_listen else ""
            rules.append(
                f"给自己留个念头用「再提 分钟数 话题」配下一行的正文{quiet}。"
                "限1至1440分钟，话题摘自本条原文，最多60字。不代表已经约定或联系。"
            )
        rules.append("展示动作指令本身时可用动作名「原文」，下一行写示例。")
        self.prompt = "\n".join(rules)
        return self.prompt

    def parse(self, text: str) -> Selection:
        if self.group:
            if self.reselect and self.prompt:
                text = retry_envelope(text)
            output = parse_group_output(
                text, actions=bool(self.prompt) and not (self.preselected and self.reselect), can_note=self.can_note,
                preselected=self.preselected,
            )
            if output is None:
                if self.quoted and self.quoted.intersection(quoted_actions((text,))):
                    return Selection(rejected=True, rejection="group_quoted_command")
                return Selection(rejected=True, rejection="group_format")
            if self.quoted.intersection(output.commands) or (
                "语音" in output.commands and "voice:" + output.body.strip() in self.quoted
            ):
                return Selection(rejected=True, rejection="group_quoted_command")
            if self.reselect and (output.intention or any(
                item not in {"旁听", "等待", "离开", "沉默"} for item in output.commands
            )):
                # The shorter retry menu never offers chat effects or note changes.
                return Selection(rejected=True, rejection="group_unoffered")
            if output.intention:
                effect = "note:" + output.intention["note"] if "note" in output.intention else "CLEAR_NOTE"
                if effect in self.quoted:
                    return Selection(rejected=True, rejection="group_quoted_command")
            if output.literal:
                return Selection(body=output.body, literal=True)
            return self._resolve(output.commands, output.body, output.intention)
        # A text-only follow-up no longer has a menu. It still must not echo a
        # stray control line from the previous draft.
        check_head = not self.call
        if not text.startswith(_PREFIX):
            if check_head and _malformed_private_head(text):
                return Selection(rejected=True, rejection="private_action_format")
            return Selection(body=text)
        line, newline, body = text.partition("\n")
        if newline:
            line = line.removesuffix("\r")
        start = _PREFIX + self.code + " "
        reject = Selection(rejected=True, rejection="private_action_format")
        if not self.prompt or not line.startswith(start):
            return Selection(rejected=True, rejection="private_action_code")
        if (
            not line.endswith(">>")
            or len(line)
            > len(start) + 2 + (MAX_TARGETS + 4) * (3 + max([12, *(len(k) for k in self.choices)]))
        ):
            return reject
        phrase = line[len(start) : -2]
        if phrase == "原文":
            return Selection(body=body, literal=True) if body else reject
        entries = phrase.split(" | ")
        if not phrase or _PREFIX in body or (check_head and _malformed_private_head(body)):
            return reject
        return self._resolve(entries, body)

    def _resolve(
        self, entries: Sequence[str], body: str, intention: dict[str, str] | None = None,
    ) -> Selection:
        reject = Selection(rejected=True, rejection="group_format" if self.group else "private_action_format")
        if len(entries) != len(set(entries)):
            return reject
        if self.group and entries and entries[0] in {"旁听", "等待", "离开", "沉默"}:
            if len(entries) != 1 or body:
                return reject
            if entries[0] == "沉默" and "旁听" in self.choices:
                return Selection(actions=(Action("沉默"),))
            if entries[0] not in self.choices:
                return Selection(rejected=True, rejection="group_unoffered")
            action = {"等待": "wait", "离开": "leave"}.get(entries[0], "listen")
            return Selection(actions=(Action("沉默"),), participation=action, intention=intention)
        if self.revisit and entries and entries[-1].startswith("再提 "):
            match = re.fullmatch(r"再提 ([1-9][0-9]{0,3}) ([^<>\r\n|]{1,60})", entries[-1])
            if not match or int(match[1]) > 1440 or match[2] != match[2].strip():
                return reject
            revisit = int(match[1]), match[2]
            if tuple(entries[:-1]) == ("沉默",) and "沉默" in self.choices and not body:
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
            if self.call:
                if verb in ("轻笑", "叹气", "语气") and not body.strip():
                    return reject
                if verb in ("轻笑", "叹气") and any(a.kind == "气声" for a in controls):
                    return reject
                if verb == "安静后再想":
                    match = re.fullmatch(r"安静后再想 ([1-9][0-9]{0,3})", item)
                    if not match or int(match[1]) > 3600 or not body.strip():
                        return reject
                    controls.append(Action(verb, match[1]))
                    continue
                if verb == "语气":
                    tone = item.removeprefix("语气 ").strip()
                    if not item.startswith("语气 ") or not re.fullmatch(
                        r"[^\x00-\x1f\x7f<>\[\]{}|]{1,60}", tone
                    ):
                        return reject
                    controls.append(Action("语气", tone))
                    continue
            if verb in ("引用", "提及", "语音") and not body.strip():
                return reject
            if verb in ("看视频", "延后", "沉默", "旁听", "等待", "离开", "续接事项") and (
                len(entries) != 1 or body or intention
            ):
                return reject
            if verb == "语音" and len(entries) != 1:
                return reject
            match = re.fullmatch(r"延后 ([1-9][0-9]{0,2})", item)
            if match and self.delay and int(match[1]) <= MAX_DELAY_SECONDS:
                controls.append(Action("延后", match[1]))
            elif item in self.choices:
                controls.append(self.choices[item])
            else:
                return Selection(rejected=True, rejection="group_unoffered" if self.group else "private_action_unoffered")
        return Selection(body, tuple(controls), intention=intention)


class Candidate:
    """Hold groups until validation. Private prose can stream as soon as it is unambiguous."""

    def __init__(self, menu: ActionMenu) -> None:
        self.menu = menu
        self.generation = menu.generation
        self.finished = False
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
        if not self.menu.call and (_PRIVATE_HEAD.match(self.held) or _PRIVATE_PREFIX.fullmatch(self.held)):
            return ""
        self.plain, ready, self.held = True, self.held, ""
        return ready

    def finish(self) -> Selection:
        if self.menu.group:
            if self.finished or self.generation != self.menu.generation:
                return Selection(rejected=True, rejection="group_target_changed")
            self.finished = True
        if self.truncated and (self.menu.group or self.held):
            return Selection(rejected=True, rejection="group_truncated" if self.menu.group else "private_action_truncated")
        return self.menu.parse(self.held)

    def reselect_private(self, selection: Selection) -> bool:
        """只丢弃未对外可见的无效声明，保留原始菜单定位，下一次请求换码。"""
        if (self.menu.group or self.menu.call or self.menu.reselect or not self.menu.prompt
                or self.plain or self.truncated or not self.held
                or selection.rejection not in {
                    "private_action_format", "private_action_code", "private_action_unoffered",
                }):
            return False
        self.held = ""
        self.menu.reselect = True
        return True

    def reselect_group(self, selection: Selection) -> str | None:
        """Only a held, malformed draft can renew the same group's trusted menu."""
        if (not self.menu.group or self.menu.reselect or not self.menu.prompt or not self.held
                or selection.rejection != "group_format"):
            return None
        self.menu.reselect = True
        if not self.menu.preselected and not self.held.lstrip().startswith("<<<"):
            return "group_missing_label"
        return "group_format"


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
) -> Candidate | None:
    """Replace only the trusted menu, never a string found in a tool or user message."""
    if candidate is None or not candidate.menu.prompt:
        return candidate
    menu = candidate.menu
    if menu.group and (candidate.finished or candidate.generation != menu.generation):
        return candidate
    for index, message in enumerate(messages):
        if message.role == "system" and message.content in (menu.prompt, candidate.initial):
            if renew:
                messages[index] = ChatMessageIn(role="system", content=menu.issue(messages))
                if menu.group:
                    return Candidate(menu)
            return candidate
    # The provider payload no longer contains the menu. Fail closed on any marker.
    menu.prompt = ""
    if menu.group:
        menu.generation += 1
    return candidate
