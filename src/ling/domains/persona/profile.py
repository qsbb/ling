"""Versioned, audience-filtered role material for any persona consumer."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Purpose = Literal["dialogue", "proactive", "media", "agenda"]
Audience = Literal["private", "group", "background", "author"]
Section = Literal[
    "identity", "values", "interests", "cognition", "temperament",
    "relationships", "action", "expression",
]

SECTION_LABELS: dict[Section, str] = {
    "identity": "自我认同",
    "values": "价值与动机",
    "interests": "兴趣与偏好",
    "cognition": "认知与判断",
    "temperament": "气质与情绪调节",
    "relationships": "人际与边界",
    "action": "行动与处事",
    "expression": "沟通与表达",
}

EntryId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
TopicName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
EntryText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12_000)]


class TopicPreference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: TopicName
    aliases: tuple[TopicName, ...] = Field(default=(), max_length=12)
    preference: Literal["like", "neutral", "avoid"] = "like"

    @property
    def terms(self) -> set[str]:
        return {normalize_topic(term) for term in (self.name, *self.aliases)}


class ProfileEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: EntryId
    text: EntryText
    section: Section | None = None
    kind: Literal["narrative", "preference", "example"] = "narrative"
    condition: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""
    purposes: tuple[Purpose, ...] = Field(default=(), max_length=4)
    audience: Literal["shared", "private", "owner"] = "shared"
    topic: TopicPreference | None = None
    source_id: EntryId | None = None
    source_private: bool = False
    replaces: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1500)] = ""

    @model_validator(mode="after")
    def topic_is_an_interest(self) -> ProfileEntry:
        if self.topic and self.section != "interests":
            raise ValueError("主题偏好应归入兴趣")
        return self


class PersonaProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    entries: tuple[ProfileEntry, ...] = Field(default=(), max_length=96)
    inherit_interests: bool = True

    @model_validator(mode="after")
    def validate_entries(self) -> PersonaProfile:
        if len({entry.id for entry in self.entries}) != len(self.entries):
            raise ValueError("人设条目编号重复")
        if sum(len(entry.text) + len(entry.condition) for entry in self.entries) > 64_000:
            raise ValueError("人设档案文字超出容量")
        return self


def normalize_topic(topic: str) -> str:
    return unicodedata.normalize("NFKC", topic).strip().casefold()


def visible_entries(
    profile: PersonaProfile | None, *, purpose: Purpose, audience: Audience,
    decision: bool = False,
) -> tuple[ProfileEntry, ...]:
    if profile is None:
        return ()
    return tuple(
        entry for entry in profile.entries
        if (
            audience == "author" or (
                not entry.source_private and (
                    entry.audience == "shared" or (audience == "private" and entry.audience == "private")
                )
            )
        )
        and (not entry.purposes or purpose in entry.purposes)
        and (not decision or entry.section != "expression")
    )


def render_entries(entries: Iterable[ProfileEntry], *, limit: int = 12_000) -> str:
    """Render relevant authored material under a per-caller prompt budget."""
    parts: list[str] = []
    remaining = limit
    for entry in entries:
        label = SECTION_LABELS[entry.section] if entry.section else "角色叙事"
        line = f"【{label}】{entry.text}"
        if entry.condition:
            line += f"（适用情境：{entry.condition}）"
        if entry.topic:
            label = {"like": "喜欢", "neutral": "一般", "avoid": "倾向避开"}[entry.topic.preference]
            line += f"（{label}：{entry.topic.name}）"
        if remaining < len(line) and parts:
            break
        parts.append(line[:remaining])
        remaining -= len(line) + 1
        if remaining <= 0:
            break
    return "\n".join(parts)


def legacy_narrative(text: str, entries: Iterable[ProfileEntry]) -> str:
    for entry in entries:
        if entry.replaces and text.count(entry.replaces) == 1:
            text = text.replace(entry.replaces, "", 1)
    return text.strip()


def topic_preferences(
    profile: PersonaProfile | None, legacy: object, *, audience: Audience,
    purpose: Purpose = "media",
) -> tuple[TopicPreference, ...]:
    entries = visible_entries(profile, purpose=purpose, audience=audience)
    typed = tuple(entry.topic for entry in entries if entry.topic and not entry.condition)
    if (profile is not None and not profile.inherit_interests) or not isinstance(legacy, list):
        return typed
    overridden = {term for item in typed for term in item.terms}
    previous = (
        TopicPreference(name=name) for name in legacy
        if isinstance(name, str) and 0 < len(name.strip()) <= 80
        and normalize_topic(name) not in overridden
    )
    return (*typed, *previous)
