"""A contact is a tentative private slot, never a simulated conversation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ling.infra.models import ScheduleSegmentRow

CONTACT_REF = "private_contact:"
CONTACT_TITLE = "考虑私聊"
# Optional, audience-neutral hints. Specific topics can be any verified public
# plan or experience. The mixed-audience planner's free-form title stays private.
CUES = ("聊聊", "网购请教", "求助", "借东西", "分享小事", "心里话", "未来打算")
CONTACT_INSTRUCTION = (
    '结合人设、身心、关系和需求，自选时机留一个或多个独立的 social 段，也可不联系。'
    '私聊段的 title 自由写动机，加 "contact":{"to":"people代号"}，可在 contact 内补 cue（选 cues）'
    '和 about（选 topics 代号）。到时只凭方向和可用话题再决定，不能代购或承诺。'
    '不与 intention_id 合用。其余段不填 contact，标题不写代号、他人资料或私事。'
)


@dataclass(frozen=True)
class Contact:
    alias: str
    cue: str
    motive: str
    topic_ref: str | None

    @property
    def reference(self) -> str:
        return CONTACT_REF + self.cue + (f"#{self.topic_ref}" if self.topic_ref else "")


@dataclass(frozen=True)
class PlanningContext:
    situation: dict[str, object] = field(default_factory=dict)
    people: dict[str, dict[str, object]] = field(default_factory=dict)
    register: Callable[[ScheduleSegmentRow, Contact], Awaitable[None]] | None = None
    topics: dict[str, tuple[str, str]] = field(default_factory=dict)
    has_private_state: bool = False

    @property
    def private_output(self) -> bool:
        # The planner can paraphrase private inputs in *any* of its titles.
        return bool(self.people) or self.has_private_state

    def snapshot(self) -> dict[str, object]:
        if not self.people:
            return self.situation
        topics = {key: title for key, (_ref, title) in self.topics.items()}
        return {**self.situation, "people": self.people, "cues": CUES, "topics": topics}

    def contact(self, raw: dict, title: str) -> Contact | None:
        item = raw.get("contact")
        if item is None:
            return None
        if (
            not isinstance(item, dict) or set(item) - {"to", "cue", "about"}
            or raw.get("kind") != "social" or raw.get("intention_id") is not None
            or not isinstance(item.get("to"), str) or item["to"] not in self.people
            or item.get("cue", "聊聊") not in CUES or self.register is None
            or ("about" in item and (not isinstance(item["about"], str) or item["about"] not in self.topics))
        ):
            raise ValueError("私聊仅用本次 people、cues 和 topics，单列为 social 段")
        topic = self.topics[item["about"]][0] if "about" in item else None
        return Contact(item["to"], item.get("cue", "聊聊"), title, topic)


PlanningReader = Callable[[date, datetime, bool], Awaitable[PlanningContext]]


def contact_cue(row: ScheduleSegmentRow) -> str | None:
    for ref in row.source_event_ids or ():
        if isinstance(ref, str) and ref.startswith(CONTACT_REF):
            return ref.removeprefix(CONTACT_REF)
    return None
