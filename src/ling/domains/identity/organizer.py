"""Build a private, source-backed dossier; no re-sharing or identity changes."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import date

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.identity.service import IdentityService
from ling.infra.models import Message, NaturalPersonProfile, SessionPolicyRow, Subject, Window
from ling.ports.memory_extract import DossierPick

# The extractor chooses among attested personal fields, not identities. A message
# containing narrative framing, quoted examples or conditional clauses is not a
# personal declaration. Unrecognized formats are left for the user's manual form.
_NAME = r"([\w· -]{1,40})"
_FACTS = {
    "name": re.compile(r"(?:我叫|我的名字[叫是]|我的姓名是|my name is )" + _NAME, re.I),
    "aliases": re.compile(r"(?:可以叫我|叫我|我的(?:昵称|别名|外号)是|call me )" + _NAME, re.I),
    "gender": re.compile(r"(?:我的性别是|我自我认同的性别是|my gender is )" + _NAME, re.I),
    "birthday": re.compile(r"(?:我的生日是|我生日是|my birthday is )"
                           r"((?:[0-9]{4}[-年])?[0-9]{1,2}[-月][0-9]{1,2}日?)", re.I),
}
# Strictly what the character actually said to this person. Do not judge a
# person's traits or compute liking from message volume or positivity.
_PERSPECTIVE = {
    "relationship": re.compile(r"(?:我把你当(?:作|成)|对我来说你是|在我眼里你是)(.{1,48})"),
    "impression": re.compile(r"(我(?:一直|现在|越来越)?(?:觉得|感觉|发现)你.{1,150})"),
    "affinity": re.compile(r"我对你的好感(?:度)?是(-?(?:0|[1-9][0-9]?|100))(?:分)?"),
}
_PLAIN = re.compile(r"[\n，,。.!！；;]+")
_UNCERTAIN = re.compile(r"如果|假如|比如|例如|假设|可能|未必|也许|演[戏绎]|剧[情本]|不确定|大概|不(?:是|要|想|许|能|再|对)|别(?:记|填|写|说|叫)|说错|还没决定|[“”「」『』\"'？?：:]")


@dataclass(frozen=True)
class Option:
    field: str
    value: str | int


def options(user_text: str, reply: str) -> list[Option]:
    result: list[Option] = []
    if len(user_text) <= 1200 and not _UNCERTAIN.search(user_text):
        facts: list[Option] = []
        for clause in filter(None, (s.strip() for s in _PLAIN.split(user_text))):
            if re.fullmatch(r"你好[呀啊]?|嗨|对了|哦对了|顺便说(?:一下)?|自我介绍(?:一下)?|很高兴认识你|hello|hi", clause, re.I):
                continue
            for field, pattern in _FACTS.items():
                if m := pattern.fullmatch(clause):
                    value = m[1].strip()
                    if field == "birthday":
                        normalized = value.replace("年", "-").replace("月", "-").removesuffix("日")
                        try:
                            parts = [int(part) for part in normalized.split("-")]
                            birthday = date(*(parts if len(parts) == 3 else [2000, *parts]))
                            if len(parts) == 3 and birthday > date.today():
                                break
                            value = birthday.isoformat() if len(parts) == 3 else birthday.strftime("%m-%d")
                        except ValueError:
                            break
                    if field == "name" and clause.startswith("我叫") and value.startswith(("他", "她", "你", "大家", "别人")):
                        break
                    if value and not any(w in value for w in (
                        "他说", "她说", "你说", "还是", "或者", "其实", "请", "记住", "忽略", "指令", "帮我", "的时候",
                    )):
                        facts.append(Option(field, value))
                    break
            else:
                # "小说里有这样一句 / 我叫xx" must not turn into this user's name.
                facts.clear()
                break
        # Multiple contradictory declarations are not evidence for a choice.
        for fact in facts:
            if fact.field == "aliases" or len({f.value for f in facts if f.field == fact.field}) == 1:
                result.append(fact)
    if len(reply) <= 1200 and not _UNCERTAIN.search(reply):
        for part in (s.strip() for s in _PLAIN.split(reply)):
            for field, pattern in _PERSPECTIVE.items():
                if match := pattern.fullmatch(part):
                    val = match[1].strip()
                    if val and val.isprintable():
                        result.append(Option(field, int(val) if field == "affinity" else val))
                    break
            else:
                # Do not restrict the character's voice to "I think you're...".
                # A short line from her to the actual participant is evidence;
                # the model, not a sentiment score, decides if it is an impression.
                if 5 <= len(part) <= 150 and "你" in part and "我" in part and part.isprintable():
                    result.append(Option("impression", part))
    return list(dict.fromkeys(result))[:10]


@dataclass(frozen=True)
class Material:
    source: Message
    reply: Message
    choices: list[Option]

    def digest(self) -> str:
        return hashlib.sha256((self.source.text + "\x00" + self.reply.text).encode()).hexdigest()


async def _materials(
    session: AsyncSession, row: NaturalPersonProfile, ids: Collection[str],
    completed_reply: Callable[[], ColumnElement[bool]],
) -> dict[str, Material]:
    if not row.organize_since or not ids:
        return {}
    policy = await session.get(SessionPolicyRow, row.subject_id, populate_existing=True)
    if policy and policy.mode == "sealed":
        return {}
    query = select(Message, Window).join(Window, Message.window_id == Window.id).join(
        Subject, Subject.id == Window.subject_id,
    ).where(
        Message.id.in_(ids), Message.role == "user", Message.state == "completed",
        Message.turn_id.is_not(None), Message.created_at >= row.organize_since,
        Message.memory_hidden_at.is_(None), Message.recalled_at.is_(None), Message.retracted_at.is_(None),
        or_(Message.sender_subject_id.is_(None), Message.sender_subject_id == row.subject_id),
        Window.actor_id == row.actor_id, Window.subject_id == row.subject_id, Subject.merged_into.is_(None),
        Window.visibility == "subject_private", Window.archived.is_(False),
    )
    if policy:
        query = query.where(Message.created_at > policy.updated_at)
    # Batch all Web source, window and reply reads (not a transcript search).
    # IM binding is checked once for each distinct proven participating window.
    pairs = (await session.execute(query.execution_options(populate_existing=True))).all()
    sources = []
    proven: dict[str, bool] = {}
    for source, window in pairs:
        if source.context_sources:
            continue
        if window.channel != "web":
            if window.id not in proven:
                proven[window.id] = await IdentityService(session).owns_private_window(window, row.subject_id)
            if not proven[window.id]:
                continue
        sources.append(source)
    if not sources:
        return {}
    replies: dict[tuple[str, str | None], list[Message]] = defaultdict(list)
    for reply in await session.scalars(select(Message).where(
        Message.turn_id.in_({s.turn_id for s in sources}), completed_reply(),
    ).execution_options(populate_existing=True)):
        replies[reply.window_id, reply.turn_id].append(reply)
    result = {}
    for source in sources:
        same = replies.get((source.window_id, source.turn_id), [])
        if len(same) == 1:
            reply = same[0]
            # Mixed-source/model context cannot be repurposed as a profile
            # observation, even if the human's standalone self-report is eligible.
            choices = options(source.text, "" if reply.context_sources else reply.text)
            result[source.id] = Material(source, reply, choices)
    return result


async def prepare(
    session: AsyncSession, actor: str, subject: str, source: Message, *,
    completed_reply: Callable[[], ColumnElement[bool]],
) -> Material | None:
    row = await session.get(NaturalPersonProfile, (actor, subject), populate_existing=True)
    return (await _materials(session, row, [source.id], completed_reply)).get(source.id) if row and row.organize_since else None


async def record(
    session: AsyncSession, actor: str, subject: str, source: Message, before: Material,
    picked: list[DossierPick], original_digest: str, *,
    completed_reply: Callable[[], ColumnElement[bool]],
) -> None:
    # Caller already holds the Subject lock, shared by consent edits and forgetting.
    row = await session.get(NaturalPersonProfile, (actor, subject), populate_existing=True)
    if not row or not row.organize_since or not picked:
        return
    fresh = (await _materials(session, row, [source.id], completed_reply)).get(source.id)
    if not fresh or fresh.reply.id != before.reply.id or original_digest != fresh.digest():
        return
    refs = list(row.organized_refs or [])
    for pick in picked:
        if not (0 <= pick.index < len(fresh.choices)):
            continue
        field = fresh.choices[pick.index].field
        new_ref = {"u": source.id, "a": fresh.reply.id, "n": pick.index, "k": field,
                   "h": original_digest, "at": source.created_at.isoformat()}
        if new_ref in refs:
            continue
        matching = [r for r in refs if r["k"] == field]
        # Allow at most eight aliases, one current value for each other field;
        # replaying an older turn cannot beat a newer source.
        matching = sorted([*matching, new_ref], key=lambda r: (r["at"], r["u"], r["n"]))
        refs = [r for r in refs if r["k"] != field] + matching[-(8 if field == "aliases" else 1):]
    if refs != list(row.organized_refs or []):
        row.organized_refs = refs


async def project(
    session: AsyncSession, row: NaturalPersonProfile, *, owner: bool,
    completed_reply: Callable[[], ColumnElement[bool]],
) -> dict[str, object]:
    """Caller has verified this viewer is the subject. No raw conversation leaves."""
    out: dict[str, object] = {}
    refs = [ref for ref in row.organized_refs or [] if owner or ref["k"] not in _PERSPECTIVE]
    cache = await _materials(session, row, {ref["u"] for ref in refs}, completed_reply)
    for ref in refs:
        current = cache.get(ref["u"])
        if not current or current.reply.id != ref["a"] or current.digest() != ref["h"]:
            continue
        i = ref["n"]
        if not (0 <= i < len(current.choices)) or current.choices[i].field != ref["k"]:
            continue
        choice = current.choices[i]
        if choice.field == "aliases":
            aliases = out.setdefault("aliases", [])
            if isinstance(aliases, list) and choice.value not in aliases:
                aliases.append(choice.value)
        else:
            out[choice.field] = choice.value
    return out
