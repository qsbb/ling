"""Purpose-bound reads. Consumers own prompt budgets, decisions and any later writes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import Visibility
from ling.domains.activity_phrasing import simulation_text
from ling.domains.activity_sources import source_current
from ling.domains.agenda.observation import ObserveRequest
from ling.domains.desktop.local_workshop import matches_original_save
from ling.domains.evidence_kinds import EvidenceKind, parse_completion_evidence, schedule_choice
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.persona.living_state import (
    LIVING_STATE_FILENAME,
    LivingStateStore,
    render_living_state_hint,
)
from ling.domains.presence.service import PresenceService, PresenceView
from ling.domains.proactive.unsent_drafts import DraftSelection, UnsentDraftStore
from ling.domains.work import plan
from ling.domains.work.service import current, digest
from ling.infra.agenda_source_refs import source_timestamp
from ling.infra.models import (
    ActivityRow,
    GoalRow,
    IntentRow,
    PresenceState,
    SelfExperienceRow,
    User,
    WorkRow,
)
from ling.kernel.calendar_lineage import CalendarLineage
from ling.ports.config import LifePolicy
from ling.settings.service import published_life_policy


@dataclass(frozen=True, slots=True)
class ChatScope:
    actor_id: str
    now: datetime
    subject_id: str
    window_id: str
    sealed: bool
    is_group: bool
    policy: LifePolicy | None = None
    purge_open: bool = False
    window_visibility: str | None = None


@dataclass(frozen=True, slots=True)
class WorkScope:
    actor_id: str
    now: datetime
    work_id: str
    subject_id: str | None
    window_id: str | None
    revision: int
    goal_id: str | None
    inspiration: str | None = None

    @classmethod
    def capture(cls, work: WorkRow, now: datetime) -> WorkScope:
        return cls(
            work.actor_id,
            now,
            work.id,
            work.subject_id,
            work.window_id,
            work.revision,
            work.source.get("goal"),
            digest(work.source["inspiration"]) if "inspiration" in work.source else None,
        )


@dataclass(frozen=True, slots=True)
class Commission:
    material: str | None = field(repr=False)
    direction: dict[str, object] | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class PresenceReading:
    status: PresenceView
    meters: Mapping[str, int]
    revision: int | None


@dataclass(frozen=True, slots=True)
class StateReading:
    text: str = field(repr=False)
    revision: str = field(repr=False)
    explicit_mood: str = field(default="", repr=False)
    retained_revision: str | None = field(default=None, repr=False)


def _workshop_goal(activity: ActivityRow, intent: IntentRow) -> str:
    """Keep the actor's purpose separate from the receipt and the saved content."""
    cp = activity.checkpoint or {}
    if (
        activity.kind != "independent" or activity.visibility != "actor_private"
        or activity.origin != "tool_receipt" or cp.get("inspiration")
        or intent.source_kind != "self" or intent.kind != "act" or intent.state != "handed_off"
        or intent.visibility != "actor_private" or intent.window_id or intent.subject_id
        or intent.handoff_ref != f"activity:{activity.id}" or intent.goal != cp.get("goal")
    ):
        return ""
    kind, summary = parse_completion_evidence(activity.completion_evidence)
    if kind != EvidenceKind.observed or not summary or not matches_original_save(activity.id, cp, summary):
        return ""
    return intent.goal.strip()


@dataclass(frozen=True, slots=True)
class ExperienceReading:
    key: str
    revision: str
    occurred_at: datetime
    summary: str = field(repr=False)
    origin: str
    visibility: Visibility
    message_ids: tuple[str, ...] = field(default=(), repr=False)
    workshop_goal: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class Simulation:
    action: str = field(repr=False)
    visibility: Visibility
    scheduled: bool


@dataclass(frozen=True, slots=True)
class TimelineReading:
    experiences: tuple[ExperienceReading, ...] = ()
    simulation: Simulation | None = None


@dataclass(frozen=True, slots=True)
class MaterialReader:
    db: AsyncSession
    request: ObserveRequest | ChatScope | WorkScope

    async def presence(self) -> PresenceReading | None:
        """Use the published meters only for planning and work. No initialization or settlement."""
        q = self.request
        if isinstance(q, ObserveRequest) and q.audience != "actor":
            return None
        if isinstance(q, ChatScope) and q.sealed:
            return None

        # The agenda distinguishes a missing observation from a simulated default.
        # A work slice can still use the domain's neutral defaults in that case.
        row = await self.db.get(PresenceState, q.actor_id, populate_existing=True)
        if row is None and not isinstance(q, WorkScope):
            return None
        policy = q.policy if isinstance(q, ChatScope) else await published_life_policy(self.db)
        service = PresenceService(self.db, actor_id=q.actor_id, policy=policy)
        meters = {} if isinstance(q, ChatScope) else await service.planning(q.now)
        status = await service.snapshot(now=q.now)
        return PresenceReading(status, meters, row.revision if row is not None else None)

    def living_state(self, data_dir: Path) -> StateReading | None:
        q = self.request
        if isinstance(q, WorkScope):
            return None
        if isinstance(q, ObserveRequest):
            if q.audience != "actor" or q.mode == "work":
                return None
        elif q.sealed or q.purge_open:
            return None

        state = LivingStateStore(data_dir / LIVING_STATE_FILENAME).get(q.actor_id)
        if state is None:
            return None
        if isinstance(q, ChatScope):
            hint = render_living_state_hint(state, now=q.now)
            mood = ""
            if (not q.is_group and q.window_visibility in {"subject_private", "window_private"}
                    and state.mood_source in {"owner", "self_assessment"} and state.mood_label.strip()):
                source = "所有者设置" if state.mood_source == "owner" else "角色自评"
                mood = f"心情（{source}）为{state.mood_label.strip()[:40]}"
            return StateReading(hint, state.updated_at, mood) if hint or mood else None
        # This revision is part of existing agenda bindings. An equal value
        # with a changed attribution is a different observation.
        revision = (
            f"{state.mood_source}:{state.mood_label[:40]}:"
            f"{state.battery_source}:{state.social_battery:.2f}"
        )
        # Changing an estimate is ordinary life. Keep the provenance, any
        # free-form words (including legacy labels) and non-estimated values.
        mood = "" if state.mood_source in {"estimated", "default"} else state.mood_label[:40]
        battery = "" if state.battery_source == "estimated" else f"{state.social_battery:.2f}"
        retained = f"{state.mood_source}:{mood}:{state.battery_source}:{battery}"
        return StateReading(state.observation(), revision, retained_revision=retained)

    def draft(self, store: UnsentDraftStore) -> DraftSelection | None:
        q = self.request
        if not isinstance(q, ChatScope) or q.sealed or q.is_group or q.purge_open:
            return None
        if q.window_visibility not in {"window_private", "subject_private"}:
            return None
        if not q.subject_id or not q.window_id:
            return None
        # Drafts are addressed to a subject. Only the caller knows whether the
        # full text survived budgeting or reached a committed turn.
        return store.candidate(
            subject_id=q.subject_id,
            is_group=q.is_group,
            purge_open=q.purge_open,
            now=q.now,
        )

    async def _chat_roles(self) -> set[str]:
        q = self.request
        if not isinstance(q, ChatScope) or q.sealed or q.is_group or q.purge_open:
            return set()
        return set(await self.db.scalars(select(User.role).where(
            User.subject_id == q.subject_id, User.disabled.is_(False),
        ).distinct()))

    async def is_owner_chat(self) -> bool:
        return "owner" in await self._chat_roles()

    async def timeline(self, keys: frozenset[str] | None = None) -> TimelineReading:
        q = self.request
        if isinstance(q, WorkScope):
            return TimelineReading()
        since: datetime | None
        include_workshop_goal = False
        if isinstance(q, ChatScope):
            if q.sealed or q.is_group or q.purge_open or keys == frozenset():
                return TimelineReading()
            since = q.now - timedelta(days=1)
            roles = await self._chat_roles()
            private = "owner" in roles
            # A subject may have several logins. A member can read shared window history.
            include_workshop_goal = roles == {"owner"} and q.window_visibility == "subject_private"
            limit = None
        else:
            if q.mode == "work":
                return TimelineReading()
            private = q.audience == "actor"
            # Previously selected facts are rechecked by exact key, independently
            # of the rolling preview and the number of newer activities.
            since = q.now - timedelta(days=3) if keys is None else None
            limit = 5 if keys is None else None

        timeline = SelfTimelineService(self.db, actor_id=q.actor_id)
        calendar = CalendarLineage(self.db, q.actor_id) if isinstance(q, ChatScope) else None
        pairs: list[tuple[SelfExperienceRow, ActivityRow]] = []
        if isinstance(q, ChatScope) and since is not None:
            # Verify an in-flight answer by its exact receipts. Newer independent
            # arrivals must not push them out of the three-item chat preview.
            pairs.extend(
                await timeline.conversation_records(
                    q.window_id, q.subject_id, since=since, experience_ids=keys,
                    limit=3 if keys is None else len(keys),
                )
            )
        pairs.extend(
            await timeline.library_records(
                allow_actor_private=private,
                since=since,
                limit=limit,
                experience_ids=keys,
            )
        )
        visible: list[ExperienceReading] = []
        for experience, activity in pairs:
            if experience.occurred_at > q.now:
                continue
            if calendar and await calendar.activity(activity):
                continue
            visibility = Visibility.actor_private
            if experience.visibility == activity.visibility == "public":
                visibility = Visibility.public
            elif calendar and activity.visibility in {"subject_private", "window_private"}:
                visibility = Visibility.subject_private
            references = list(activity.source_event_ids or [])
            workshop_goal = ""
            if isinstance(q, ChatScope) and activity.intent_id:
                intent = await self.db.get(IntentRow, activity.intent_id, populate_existing=True)
                if intent and intent.source_kind == "message":
                    references.append(intent.source_ref)
                if include_workshop_goal and intent and experience.visibility == "actor_private":
                    workshop_goal = _workshop_goal(activity, intent)
            visible.append(
                ExperienceReading(
                    experience.id,
                    source_timestamp(experience.updated_at),
                    experience.occurred_at,
                    experience.summary,
                    experience.origin,
                    visibility,
                    tuple(sorted({
                        ref.partition(":")[2] for ref in references
                        if isinstance(ref, str) and ref.startswith(("message:", "msg:")) and ref.partition(":")[2]
                    })),
                    workshop_goal=workshop_goal,
                )
            )
            if calendar and keys is None and len(visible) == 3:
                break
        if calendar and since is not None and keys is None:
            for row in await timeline.simulated_records(allow_actor_private=private, since=since):
                if row.ended_at > q.now or not await source_current(self.db, row) or await calendar.activity(row):
                    continue
                action = simulation_text(row, ended=True) if row.schedule_segment_id else row.simulation_action
                if action:
                    scope = Visibility.actor_private if schedule_choice(row) == "body" else Visibility(row.visibility)
                    return TimelineReading(
                        tuple(visible), Simulation(action, scope, scheduled=bool(row.schedule_segment_id)),
                    )
        return TimelineReading(tuple(visible))

    async def _goal_rows(self, keys: frozenset[str] | None = None) -> Sequence[GoalRow]:
        """Resolve the selected keys again, never widening a work grant to other active goals."""
        q = self.request
        if isinstance(q, ChatScope):
            return ()
        query = select(GoalRow).where(GoalRow.actor_id == q.actor_id)
        if isinstance(q, WorkScope):
            if not q.goal_id or keys is not None:
                return ()
            # A paused/dropped direction is still useful to the work explicitly linked to it.
            query = query.where(GoalRow.id == q.goal_id)
        else:
            if q.audience != "actor" or q.mode == "work":
                return ()
            query = query.where(GoalRow.state == "active").order_by(
                GoalRow.updated_at.desc(), GoalRow.id
            )
            query = query.limit(8) if keys is None else query.where(GoalRow.id.in_(keys))
        return (await self.db.scalars(query.execution_options(populate_existing=True))).all()

    async def goals(self, keys: frozenset[str] | None = None) -> Sequence[GoalRow]:
        if not isinstance(self.request, ObserveRequest):
            return ()
        return await self._goal_rows(keys)

    async def commission(
        self, work: WorkRow, *, settings=None, now: datetime | None = None, lock: bool = False,
    ) -> Commission | None:
        """Read the locked work row's own material after checking its sources and recipient."""
        q = self.request
        if not isinstance(q, WorkScope) or q != WorkScope.capture(work, q.now):
            return None
        if q.inspiration:
            from ling.kernel.life_creation import work_current

            if not settings or not await work_current(self.db, settings, work, now or q.now, lock=lock):
                return None
        if not await current(self.db, work):
            return None
        # Keep the refreshed row in this session for the domain's projection.
        # Its shape and revision must agree with the wake-up condition.
        linked = await self._goal_rows()
        direction = await plan.goal(self.db, work) if linked else None
        return Commission(work.progress.get("material"), direction)
