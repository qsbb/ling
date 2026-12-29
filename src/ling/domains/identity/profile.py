"""Private subject dossier; proven Subject identity remains independent."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from datetime import date
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.errors import LingError
from ling.contracts.v1 import ErrorCode
from ling.domains.identity.service import IdentityService
from ling.infra.models import (
    NaturalPersonProfile,
    RelationshipSetting,
    RelationshipState,
    Subject,
    Window,
)
from ling.ports.audience import AudienceView

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=280)]
FactField = Literal["birthday", "gender", "aliases"]


class ProfileData(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


def _plain(value: str | None) -> str | None:
    if value is not None and any(unicodedata.category(c) in {"Cc", "Cs", "Cf"} for c in value):
        raise ValueError("请填写不含控制字符的普通文字")
    return value


class PersonFacts(ProfileData):
    birthday: Annotated[str, StringConstraints(pattern=r"^(?:[0-9]{4}-)?[0-9]{2}-[0-9]{2}$")] | None = None
    gender: Short | None = None
    aliases: list[Short] = Field(default_factory=list, max_length=8)
    use_in_private_chat: list[FactField] = Field(default_factory=list, max_length=3)

    @field_validator("birthday")
    @classmethod
    def valid_birthday(cls, value: str | None) -> str | None:
        if value is None:
            return None
        # The leap year validates month/day only. It is never stored, displayed,
        # or interpreted as the person's age or birth year.
        actual = date.fromisoformat(value if len(value) == 10 else f"2000-{value}")
        if len(value) == 10 and actual > date.today():
            raise ValueError("生日不能在未来")
        return value

    @field_validator("gender")
    @classmethod
    def valid_gender(cls, value: str | None) -> str | None:
        return _plain(value)

    @field_validator("aliases")
    @classmethod
    def valid_aliases(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for value in values:
            _plain(value)
            key = unicodedata.normalize("NFKC", value).casefold()
            if key not in seen:
                result.append(value)
                seen.add(key)
        return result

    @model_validator(mode="after")
    def meaningful_flags(self) -> PersonFacts:
        self.use_in_private_chat = [name for name in dict.fromkeys(self.use_in_private_chat) if getattr(self, name)]
        return self


class ActorPerspective(ProfileData):
    relationship: Short | None = None
    impression: Note | None = None
    affinity: Annotated[int, Field(ge=-100, le=100)] | None = None

    @field_validator("relationship", "impression")
    @classmethod
    def valid_note(cls, value: str | None) -> str | None:
        return _plain(value)


class ProfileUpdate(ProfileData):
    revision: Annotated[int, Field(ge=0)]
    generation: Annotated[int, Field(ge=0)]
    facts: PersonFacts | None = None
    actor_view: ActorPerspective | None = None
    auto_organize: bool | None = None


def _denied() -> LingError:
    return LingError(ErrorCode.forbidden, "不能读取或修改此档案", status_code=403)


def _conflict() -> LingError:
    return LingError(ErrorCode.conflict, "档案已变更或身份已合并，请刷新", status_code=409)


class ProfileService:
    def __init__(
        self, session: AsyncSession, actor_id: str, viewer: str, *,
        owner: bool, completed_reply: Callable[[], ColumnElement[bool]],
    ) -> None:
        self.completed_reply = completed_reply
        self.session, self.actor, self.viewer, self.owner = session, actor_id, viewer, owner

    async def _subject(self, subject_id: str, *, lock: bool = False) -> Subject:
        if not self.owner and self.viewer != subject_id:
            raise _denied()
        stmt = select(Subject).where(Subject.id == subject_id)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        subject = await self.session.scalar(stmt)
        if subject is None:
            raise LingError(ErrorCode.not_found, "身份不存在", status_code=404)
        if subject.merged_into is not None:
            raise _conflict()
        return subject

    async def view(self, subject_id: str) -> dict[str, object]:
        subject = await self._subject(subject_id)
        row = await self.session.get(NaturalPersonProfile, (self.actor, subject_id))
        source = row.facts_source if row else None
        facts_editable = source != "self" or self.viewer == subject_id
        facts_visible = (source == "self" and self.viewer == subject_id) or (
            source == "owner_note" and self.owner and self.viewer != subject_id
        )
        facts = PersonFacts.model_validate(row.facts) if row and facts_visible else PersonFacts()
        perspective = ActorPerspective.model_validate(row.actor_view) if row and self.owner else None
        state = None
        if self.owner:
            state = (await self.session.execute(select(RelationshipState.familiarity, RelationshipState.trust)
                .where(RelationshipState.actor_id == self.actor, RelationshipState.subject_id == subject_id))).one_or_none()
        from ling.domains.identity.organizer import project

        enabled = bool(row and row.organize_since and self.viewer == subject_id)
        return {
            "auto_organize": enabled,
            "organized": await project(self.session, row, owner=self.owner, completed_reply=self.completed_reply) if enabled and row else {},
            "subject_id": subject_id, "display_name": subject.display_name, "generation": subject.forget_generation,
            "revision": row.revision if row else 0, "facts_source": source if facts_visible else None,
            "facts_editable": facts_editable, "facts": facts, "actor_view": perspective,
            "observed": {"familiarity": state[0], "trust": state[1]} if state else None,
        }

    async def update(self, subject_id: str, body: ProfileUpdate) -> dict[str, object]:
        subject = await self._subject(subject_id, lock=True)
        row = await self.session.get(NaturalPersonProfile, (self.actor, subject_id))
        if body.generation != subject.forget_generation or body.revision != (row.revision if row else 0):
            raise _conflict()
        if body.actor_view is not None and not self.owner:
            raise _denied()
        if body.actor_view is not None and await self.session.scalar(select(RelationshipSetting.revision).where(
            RelationshipSetting.actor_id == self.actor, RelationshipSetting.subject_id == subject_id,
        )):
            raise _conflict()
        if body.facts is not None and self.viewer != subject_id and (
            body.facts.use_in_private_chat or (row and row.facts_source == "self")
        ):
            raise _denied()
        if body.auto_organize is not None and self.viewer != subject_id:
            raise _denied()
        if body.facts is None and body.actor_view is None and body.auto_organize is None:
            raise LingError(ErrorCode.invalid_request, "没有要保存的修改", status_code=422)
        if row is None:
            row = NaturalPersonProfile(actor_id=self.actor, subject_id=subject_id, revision=0, facts={}, actor_view={})
            self.session.add(row)
        if body.facts is not None:
            row.facts = body.facts.model_dump(mode="json")
            row.facts_source = "self" if self.viewer == subject_id else "owner_note"
        if body.actor_view is not None:
            row.actor_view = body.actor_view.model_dump(mode="json")
        if body.auto_organize is not None:
            from ling.infra.models import utcnow

            if not body.auto_organize:
                row.organize_since, row.organized_refs = None, None
            elif row.organize_since is None:
                row.organize_since, row.organized_refs = utcnow(), None
        row.revision += 1
        await self.session.flush()
        return await self.view(subject_id)


_RELEVANCE: dict[FactField, re.Pattern[str]] = {
    "birthday": re.compile(r"生日|出生(?:年月日|日期|年月|[年月日])|birthday\b|birth date\b", re.I),
    "gender": re.compile(r"性别|代词|gender\b|pronouns?\b", re.I),
    "aliases": re.compile(r"别名|外号|昵称|nicknames?\b|aliases\b", re.I),
}
_OWNER = re.compile(r"我(?:本人)?的?(?:(?:个人)?(?:资料|名片|档案)(?:里|上|中)?(?:写|记|填)?的?|有(?:一个|个))?\s*|\bmy\s+", re.I)
_LIST = re.compile(r"\s*(?:以及|还有|和|跟|与|及|、|[,，]|\band\b)\s*", re.I)


def _self_fields(message: str) -> set[FactField]:
    """Match a field to its owner, including lists such as 我的生日和昵称."""
    from ling.domains.memory.recall_query import personal_fact_question

    fields: set[FactField] = set()
    question = personal_fact_question(message)
    if question and question.slot == "birthday" and not question.past:
        fields.add("birthday")
    if re.search(r"怎么(?:称呼|叫)我|该叫我|叫我什么|\bcall me\b", message, re.I):
        fields.add("aliases")
    for owner in _OWNER.finditer(message):
        cursor = owner.end()
        while True:
            for key, pattern in _RELEVANCE.items():
                if match := pattern.match(message, cursor):
                    fields.add(key)
                    break
            else:
                break
            conjunction = _LIST.match(message, match.end())
            if not conjunction:
                break
            cursor = conjunction.end()
    return fields


async def private_profile_facts(
    session: AsyncSession, snapshot: AudienceView, window: Window, *, actor_id: str, message: str,
) -> dict[str, str | list[str]]:
    """Project only self-shared, directly relevant fields to that private participant."""
    if (
        snapshot.window_id != window.id or snapshot.window_visibility != "subject_private"
        or window.visibility != "subject_private" or snapshot.subject_id != window.subject_id
        or actor_id != window.actor_id or window.archived or not snapshot.allows_long_term_memory()
    ):
        return {}
    fields = _self_fields(message)
    if not fields:
        return {}
    # Do not open a savepoint on unrelated turns; isolate the optional reads
    # so a storage error cannot lose the caller's ordinary relationship context.
    async with session.begin_nested():
        if window.channel != "web" and not await IdentityService(session).owns_private_window(window, snapshot.subject_id):
            return {}
        raw = await session.scalar(
            select(NaturalPersonProfile.facts)
            .join(Subject, NaturalPersonProfile.subject_id == Subject.id)
            .where(NaturalPersonProfile.actor_id == actor_id, Subject.id == snapshot.subject_id,
                   Subject.merged_into.is_(None), NaturalPersonProfile.facts_source == "self")
        )
    if not raw:
        return {}
    facts = PersonFacts.model_validate(raw)
    return {field: raw[field] for field in facts.use_in_private_chat if field in fields}
