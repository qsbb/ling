"""A contact is a tentative private slot, never a simulated conversation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import select

from ling.domains.agenda.observation import Observation, ObservedFact
from ling.domains.agenda.original_expression import (
    invitation_need,
    opportunity_source,
    public_result_need,
)
from ling.infra.models import ProactiveDraftBinding, ProactiveOpportunity
from ling.ports.agenda import REASON_SCHEDULE_CONTACT

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.domains.agenda.revisit import Offer
    from ling.infra.models import ScheduleSegmentRow

CONTACT_REF = "private_contact:"
CONTACT_PLAN_REF = "agenda-plan:"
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
    authored_refs: tuple[str, ...] = ()
    need_ref: str | None = None
    purpose_ref: str | None = None

    @property
    def reference(self) -> str:
        return CONTACT_REF + self.cue + (f"#{self.topic_ref}" if self.topic_ref else "")


class PlanningObservation(Protocol):
    @property
    def private(self) -> bool: ...
    def model_facts(self) -> list[dict[str, object]]: ...


class RegisterContactWindow(Protocol):
    async def __call__(
        self, start: datetime, end: datetime, choice: Contact, *, plan_id: str, revision: int,
    ) -> str | None: ...


@dataclass(frozen=True)
class PlanningContext:
    situation: dict[str, object] = field(default_factory=dict)
    people: dict[str, dict[str, object]] = field(default_factory=dict)
    register: Callable[[ScheduleSegmentRow, Contact], Awaitable[None]] | None = None
    topics: dict[str, tuple[str, str]] = field(default_factory=dict)
    has_private_state: bool = False
    register_window: RegisterContactWindow | None = None
    observation: PlanningObservation | None = None
    selected_facts: tuple[dict[str, object], ...] | None = None
    strict_contact: bool = False
    scoped_topics: dict[str, str] = field(default_factory=dict)
    topic_times: dict[str, str] = field(default_factory=dict)
    revisit: Offer | None = None

    @property
    def facts(self) -> tuple[dict[str, object], ...]:
        if self.selected_facts is not None:
            return self.selected_facts
        if self.observation is None:
            return ()
        return tuple(self.observation.model_facts())

    @property
    def fact_aliases(self) -> frozenset[str]:
        return frozenset(key for fact in self.facts if isinstance(key := fact.get("id"), str))

    @property
    def private_output(self) -> bool:
        # The planner can paraphrase private inputs in *any* of its titles.
        return bool(self.people) or self.has_private_state or bool(getattr(self.observation, "private", False))

    def snapshot(self) -> dict[str, object]:
        data = dict(self.situation)
        if self.facts:
            data["facts"] = list(self.facts)
        if not self.people:
            return data
        topics = {key: title for key, (_ref, title) in self.topics.items()}
        result = {**data, "people": self.people, "topics": topics}
        if self.strict_contact:
            result["topics"] = {
                key: {
                    "to": self.scoped_topics[key], "speaker": self.scoped_topics[key],
                    **({"said_at": self.topic_times[key]} if key in self.topic_times else {}),
                    "text": title,
                }
                for key, title in topics.items()
                if self.scoped_topics.get(key) in self.people
            }
        elif self.register is not None:
            result["cues"] = CUES
        return result

    def contact(
        self, raw: dict, title: str, *, authored_refs: tuple[str, ...] = (),
        need_ref: str | None = None, purpose_ref: str | None = None,
    ) -> Contact | None:
        item = raw.get("contact")
        if item is None:
            return None
        if (
            not isinstance(item, dict) or set(item) - {"to", "cue", "about"}
            or raw.get("kind") != "social" or raw.get("intention_id") is not None
            or not isinstance(item.get("to"), str) or item["to"] not in self.people
            or (self.register is None and self.register_window is None)
            or (not self.strict_contact and self.register is not None and item.get("cue", "聊聊") not in CUES)
            or ("cue" in item and not isinstance(item["cue"], str))
            or ("about" in item and (not isinstance(item["about"], str) or item["about"] not in self.topics))
        ):
            raise ValueError("私聊仅用本次 people、cues 和 topics，单列为 social 段")
        if self.strict_contact:
            about = item.get("about", "")
            if self.scoped_topics.get(about) != item["to"]:
                raise ValueError("联系需要仅此收件人可说的独立依据")
            if not need_ref or need_ref not in {contact_need_ref(self, alias) for alias in self.fact_aliases}:
                raise ValueError("联系需要本轮已知的独立需求")
        if not self.strict_contact and (need_ref is not None or purpose_ref is not None):
            raise ValueError("旧联系不接受新版请求引用")
        topic = self.topics[item["about"]][0] if "about" in item else None
        cue = item.get("cue", "聊聊")
        if not cue.strip() or len(cue) > 120:
            raise ValueError("私聊主题必须简短")
        return Contact(item["to"], cue, title, topic, authored_refs, need_ref, purpose_ref)


def contact_need_ref(planning: PlanningContext, alias: str) -> str | None:
    """Resolve only a known item actually admitted to this model request."""
    observation = planning.observation
    if not isinstance(observation, Observation) or alias not in planning.fact_aliases:
        return None
    for item in observation.facts:
        if item.alias == alias:
            return _fact_need_ref(item)
    return None


def _fact_need_ref(item: ObservedFact) -> str | None:
    if item.source == "life_motive" or item.fact.status != "known" or item.fact.volatile:
        return None
    data = json.dumps([item.fact.actor_id, item.source, item.fact.key], ensure_ascii=False)
    return "need:" + hashlib.sha256(data.encode()).hexdigest()


def contact_need_alias(observation: Observation, reference: str) -> str | None:
    """A live need must remain visible to the role considering its original request."""
    return next((item.alias for item in observation.facts if _fact_need_ref(item) == reference), None)


class PlanningReader(Protocol):
    async def __call__(
        self, day: date, now: datetime, refining: bool, *,
        target_subject_id: str | None = None, scope_start: datetime | None = None,
        scope_end: datetime | None = None, target: str | None = None,
    ) -> PlanningContext: ...


def contact_cue(row: ScheduleSegmentRow) -> str | None:
    for ref in row.source_event_ids or ():
        if isinstance(ref, str) and ref.startswith(CONTACT_REF):
            return ref.removeprefix(CONTACT_REF)
    return None


def fixed_contact_window(reference: str | None) -> bool:
    """An invitation or a public result has its own expiry and reconsideration time."""
    return bool(invitation_need(reference) or public_result_need(reference))


async def edit_planned_window(
    db: AsyncSession, *, actor_id: str, action_id: str, now: datetime,
    start: datetime | None = None, end: datetime | None = None,
    expected_plan_id: str | None = None,
    expected_window: tuple[datetime, datetime] | None = None,
) -> bool:
    """Edit the existing action, never a submitted/uncertain operation."""
    if (start is None) != (end is None) or (
        start is not None and end is not None and (start < now or end <= start)
    ):
        return False
    row = await db.scalar(select(ProactiveOpportunity).where(
        ProactiveOpportunity.id == action_id, ProactiveOpportunity.actor_id == actor_id,
        ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
    ).with_for_update().execution_options(populate_existing=True))
    if (
        row is None or not (row.source_event_id or "").startswith(CONTACT_PLAN_REF)
        or row.state not in {"candidate", "bound_candidate"} or row.expires_at <= now
        or row.delivery_operation_id is not None or row.delivery_state is not None
        or row.not_before is None or (start is not None and row.not_before <= now)
        or (expected_plan_id is not None and row.source_event_id != CONTACT_PLAN_REF + expected_plan_id)
        or (expected_window is not None and (row.not_before, row.expires_at) != expected_window)
    ):
        return False
    if start is not None and (reference := opportunity_source(row)):
        if fixed_contact_window(reference):
            return False
        from ling.domains.agenda.original_expression import authorized_originals

        if not await authorized_originals(
            db, actor_id=actor_id, window_id=row.target_window_id or "", subject_id=row.subject_id,
            consent_revision=row.source_consent_revision or 0,
            target_fingerprint=row.source_target_fingerprint or "", now=now, reference=reference,
            window_start=start, window_end=end, exact_interval=True, lock=True,
        ):
            return False
    binding = await db.get(ProactiveDraftBinding, row.id, populate_existing=True)
    if binding is not None:
        if binding.state != "ready":
            return False
        await db.delete(binding)
    row.draft_text = None
    row.output_modality = "text"
    if start is None or end is None:
        row.state = "rejected"
        row.rejected_reason = "联系计划已取消"
    else:
        row.state = "candidate"
        row.not_before = start
        row.best_until = row.expires_at = end
    await db.flush()
    return True
