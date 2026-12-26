"""Do not let a private calendar event reappear as a scene or a past activity."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.calendar import calendar_source_refs
from ling.domains.agenda.contacts import contact_cue
from ling.domains.evidence_kinds import SCHEDULE_STEP
from ling.domains.presence.service import SceneView
from ling.infra.agenda_source_refs import stale_schedule_observations
from ling.infra.models import ActivityRow, AgendaPlanRow, ScheduleSegmentRow, utcnow
from ling.kernel.schedule_visibility import excluded_commitments, visible_to


class CalendarLineage:
    """Per-build ORM reads, never a cache shared across people or revisions."""
    def __init__(
        self, session: AsyncSession, actor_id: str, *,
        member_subject_id: str | None = None, now: datetime | None = None,
    ) -> None:
        self.session = session
        self.actor_id = actor_id
        self.member_subject_id = member_subject_id
        self.now = now

    async def _segment(self, segment_id: str) -> bool:
        # Actual hierarchy is block -> hour -> minute. Broken/cyclic ancestry
        # isn't evidence that a source was public.
        seen: dict[str, ScheduleSegmentRow] = {}
        while segment_id:
            if segment_id in seen or len(seen) >= 8:
                return True
            segment = await self.session.get(ScheduleSegmentRow, segment_id, populate_existing=True)
            if not segment or segment.actor_id != self.actor_id or calendar_source_refs(segment.source_event_ids):
                return True
            if self.member_subject_id is not None and (
                segment.status != "current" or contact_cue(segment) or not visible_to(segment.visibility, is_owner=False)
            ):
                return True
            seen[segment_id] = segment
            segment_id = segment.parent_id or ""
        if self.member_subject_id is None:
            return False
        # Only the cited step and its ancestors constrain the activity, never its siblings.
        rows = tuple(seen.values())
        return bool(await excluded_commitments(
            self.session, rows, actor_id=self.actor_id, subject_id=self.member_subject_id,
        ) or await stale_schedule_observations(
            self.session, actor_id=self.actor_id, rows=rows, now=self.now or utcnow(),
        ))

    async def referenced(self, refs: Sequence[object] | None) -> bool:
        if calendar_source_refs(refs):
            return True
        prefixes: tuple[str, ...] = ("schedule_segment:", SCHEDULE_STEP)
        if self.member_subject_id is not None:
            prefixes += ("segment:",)
        for ref in refs or []:
            if not isinstance(ref, str) or not ref.startswith(prefixes):
                continue
            segment_id = ref.partition(":")[2]
            if not segment_id or await self._segment(segment_id):
                return True
        return False

    async def scene(self, scene: SceneView) -> bool:
        """Scene facts from calendar ancestry have no ordinary chat/model witness."""
        if await self.referenced(scene.source_event_ids):
            return True
        activity_id = scene.activity_id or scene.expired_activity_id
        if not activity_id:
            return False
        activity = await self.session.get(ActivityRow, activity_id, populate_existing=True)
        return await self.activity(activity)

    async def activity(self, row: ActivityRow | None) -> bool:
        if row is None or row.actor_id != self.actor_id or await self.referenced(row.source_event_ids):
            return True
        if row.plan_id:
            if self.member_subject_id is not None and row.plan_id.startswith("lcal_"):
                return True
            refs = await self.session.scalar(select(AgendaPlanRow.source_event_ids).where(
                AgendaPlanRow.id == row.plan_id, AgendaPlanRow.actor_id == self.actor_id,
            ))
            if refs is None or calendar_source_refs(refs):
                return True
        return bool(row.schedule_segment_id and await self._segment(row.schedule_segment_id))
