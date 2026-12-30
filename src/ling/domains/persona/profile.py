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
_TOPIC_NAME_LIMIT = 80
TopicName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=_TOPIC_NAME_LIMIT)]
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

    @property
    def expression_only(self) -> bool:
        return self.section == "expression" or self.kind == "example"

    @property
    def relationship_preference(self) -> bool:
        return self.section == "relationships" and self.kind == "preference"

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
        and (not decision or not entry.expression_only)
    )


def render_entries(entries: Iterable[ProfileEntry], *, limit: int | None = None) -> str:
    return fit_entries(entries, limit=limit)[0]


def fit_entries(
    entries: Iterable[ProfileEntry], *, limit: int | None = None,
) -> tuple[str, tuple[ProfileEntry, ...]]:
    """Keep a statement, its scope and exceptions together. Try later independent entries too."""
    # The per-entry input limit is not a limit on the whole profile.
    # For a bounded purpose reserve complete replacements first, but preserve
    # the author's order in the rendered material.
    lines: list[tuple[int, ProfileEntry, str]] = []
    remaining = limit
    ordered = sorted(enumerate(entries), key=lambda pair: not pair[1].replaces)
    for index, entry in ordered:
        label = SECTION_LABELS[entry.section] if entry.section else "角色叙事"
        if entry.kind == "example":
            label += " · 行为或例句，仅作示例"
        content = entry.text
        if entry.condition and entry.condition not in entry.text:
            if entry.relationship_preference:
                # Read the situation before the inclination. Neither part
                # should survive on its own if the whole line does not fit.
                end = "" if entry.condition.endswith(("。", "！", "？", ".", "!", "?")) else "。"
                content = f"适用情境：{entry.condition}{end}{entry.text}"
            else:
                content += f"（适用情境：{entry.condition}）"
        line = f"【{label}】{content}"
        if entry.topic and entry.kind != "example":
            label = {"like": "喜欢", "neutral": "一般", "avoid": "倾向避开"}[entry.topic.preference]
            line += f"（{label}：{entry.topic.name}）"
        if remaining is not None:
            if len(line) > remaining:
                continue
            remaining -= len(line) + 1
        lines.append((index, entry, line))
    lines.sort(key=lambda item: item[0])
    return "\n".join(line for _, _, line in lines), tuple(entry for _, entry, _ in lines)


def fit_lines(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    lines = []
    for line in text.splitlines():
        if len(line) <= limit:
            lines.append(line)
            limit -= len(line) + 1
    return "\n".join(lines).strip()


def without_replacements(text: str, entries: Iterable[ProfileEntry]) -> tuple[str, int]:
    """Locate every quote in the immutable original, including overlapping occurrences."""
    ranges = []
    unmatched = 0
    for entry in entries:
        quote = entry.replaces
        if not quote:
            continue
        start = text.find(quote)
        if start == -1 or text.find(quote, start + 1) != -1:
            unmatched += 1
        else:
            ranges.append((start, start + len(quote)))
    kept = []
    cursor = 0
    for start, end in sorted(ranges):
        if start > cursor:
            kept.append(text[cursor:start])
        cursor = max(cursor, end)
    kept.append(text[cursor:])
    return "".join(kept).strip(), unmatched


def legacy_narrative(text: str, entries: Iterable[ProfileEntry]) -> str:
    return without_replacements(text, entries)[0]


def inherited_interests(
    profile: PersonaProfile | None, legacy: object, entries: Iterable[ProfileEntry],
) -> tuple[str, ...]:
    """Resolve legacy interests against this audience's authored preferences, including conditions."""
    if isinstance(legacy, str):
        legacy = [legacy]
    if (profile and not profile.inherit_interests) or not isinstance(legacy, list):
        return ()
    covered = {term for entry in entries if entry.topic and not entry.expression_only for term in entry.topic.terms}
    result: list[str] = []
    for value in legacy:
        if not isinstance(value, str) or not value.strip():
            continue
        term = normalize_topic(value)
        if term not in covered:
            covered.add(term)
            result.append(value.strip())
    return tuple(result)


def media_material(
    profile: PersonaProfile | None, legacy: object, *, audience: Audience,
) -> tuple[str, tuple[ProfileEntry, ...]]:
    """The preview and the real choice see the same complete entries and inherited interests."""
    entries = visible_entries(profile, purpose="media", audience=audience, decision=True)
    text, included = fit_entries(entries, limit=4000)
    for name in inherited_interests(profile, legacy, entries):
        line = f"【沿用的兴趣】{name}"
        if len(text) + bool(text) + len(line) <= 4000:
            text = f"{text}\n{line}" if text else line
    return text, included


def topic_preferences(
    profile: PersonaProfile | None, legacy: object, *, audience: Audience,
    purpose: Purpose = "media",
) -> tuple[TopicPreference, ...]:
    entries = visible_entries(profile, purpose=purpose, audience=audience, decision=True)
    # Repetition is extra evidence, not an extra vote. Retain complementary aliases.
    unique: dict[tuple[str, str], TopicPreference] = {}
    for entry in entries:
        if entry.topic is None or entry.condition:
            continue
        item = entry.topic
        key = (normalize_topic(item.name), item.preference)
        if prior := unique.get(key):
            aliases = tuple(dict.fromkeys((*prior.aliases, *item.aliases)))
            item = prior.model_copy(update={"aliases": aliases[:12]})
        unique[key] = item
    # Only legacy lists supplied short labels for ranking. A description
    # or a long entry is still available to the model as authored material.
    if isinstance(legacy, list):
        for name in inherited_interests(profile, legacy, entries):
            if len(name) <= _TOPIC_NAME_LIMIT:
                unique[(normalize_topic(name), "like")] = TopicPreference(name=name)
    return tuple(unique.values())
