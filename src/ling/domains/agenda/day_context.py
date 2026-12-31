"""Private day planning. Calendar constraints are evidence for choices, never attendance."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ling.domains.agenda.calendar import calendar_context
from ling.infra.agenda_source_refs import current_authored_references
from ling.infra.models import ScheduleSegmentRow

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.domains.agenda.timeline import Anchor, MemoryZone
    from ling.infra.models import DayPlanRow


def _stamp(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class FixedTime:
    source: str
    revision: str
    start: datetime
    fields: dict[str, Any]

    def preparation(self, end_at: datetime) -> tuple[str, str]:
        if "prepare_at" not in self.fields:
            raise ValueError("只有日历中注明准备条件的安排才能关联准备")
        if not end_at <= self.start <= end_at + timedelta(days=1):
            raise ValueError("准备须在对应活动前一天内结束，不能占用活动本身")
        return self.source, self.revision


@dataclass(frozen=True)
class DayContext:
    zone: ZoneInfo
    fixed: dict[str, FixedTime]
    changes: list[dict[str, Any]]
    later: list[dict[str, Any]]
    snapshot: str

    @property
    def targets(self) -> dict[str, FixedTime]:
        return {item.fields["ref"]: item for item in self.fixed.values() if "prepare_at" in item.fields}

    def anchor(self, anchor: Anchor) -> dict[str, object]:
        """Give the planner one copy of each hard window, with safe cross-timezone labels."""
        data = anchor.as_dict()
        if anchor.source_id.startswith(("commitment:", "agenda_plan:", "recurrence:")):
            # The planner does not need private message text, names, addresses,
            # or the body of a notice. Exact titles stay on the authorized calendar.
            data["title"] = "约定" if not anchor.protective else "约定（保护窗，时长未知）"
        item = self.fixed.get(anchor.source_id)
        if item:
            data.pop("title", None)
            data.update(item.fields)
            data["start_at"] = anchor.start_at.astimezone(self.zone).isoformat()
            data["end_at"] = anchor.end_at.astimezone(self.zone).isoformat()
            if anchor.reason_codes:
                data["conflict"] = list(anchor.reason_codes)
        return data

    def enrich(self, snapshot: dict[str, object]) -> str:
        if self.changes:
            snapshot["calendar_changes"] = self.changes
        if self.later:
            snapshot["next_fixed"] = self.later
        help_text = ""
        if self.fixed or self.changes:
            help_text = (
                "班课与变动只约束对应安排，地点代号相同才表示同处，放假仍可能兼职。"
                "只依据有效时段考虑休息与准备，不能据此认定到场。"
            )
        if self.targets:
            help_text += (
                '可为有 prepare_at 的安排另留准备时间，不重复排原活动。'
                '例如 "prepare_for":"c1","based_on":[]。班课代号只填在 prepare_for，'
                'based_on 只填 life.facts 的 id，标题和正文用自然语言。'
            )
        return help_text


async def day_context(
    session: AsyncSession, *, actor_id: str, start: datetime, end: datetime, timezone: str,
) -> DayContext:
    """Also offer tomorrow's earliest preparation, even when it starts after midnight."""
    from ling.domains.agenda.timeline import plan_day_window, resolve_zone

    zone = resolve_zone(timezone)
    tomorrow = end.astimezone(zone).date()
    _, tomorrow_end = plan_day_window(tomorrow, zone.key)
    context = await calendar_context(
        session, actor_id=actor_id, window_start=start, window_end=tomorrow_end, timezone=zone.key,
    )
    fixed: dict[str, FixedTime] = {}
    later: list[dict[str, Any]] = []
    places: dict[str, str] = {}
    events = cast(list[dict[str, Any]], context.get("events", []))
    next_preparation = min((
        datetime.fromisoformat(item["prepare_at"]) for item in events
        if item.get("prepare_at") and end <= datetime.fromisoformat(item["start_at"]) < tomorrow_end
    ), default=None)
    relevant = []
    for item in events:
        begin = datetime.fromisoformat(item["start_at"])
        if begin >= end:
            if not item.get("prepare_at") or begin >= tomorrow_end:
                continue
            prep = datetime.fromisoformat(item["prepare_at"])
            if prep >= end and prep != next_preparation:
                continue
        relevant.append(item)
    for index, item in enumerate(relevant, 1):
        ref = f"c{index}"
        begin = datetime.fromisoformat(item["start_at"])
        fields = {key: item[key] for key in (
            "category", "actions", "teaching_week", "origin_day", "conflict",
        ) if key in item}
        fields["ref"] = ref
        if place := item.get("location"):
            fields["place"] = places.setdefault(place, f"地点{len(places) + 1}")
        if item.get("prepare_at"):
            fields["prepare_at"] = datetime.fromisoformat(item["prepare_at"]).astimezone(zone).isoformat()
        if begin >= end:
            later.append({**fields, "start_at": begin.astimezone(zone).isoformat()})
        source = item["source_id"]
        fixed[source] = FixedTime(source, item["revision_ref"], begin, fields)
    changes = [
        {key: note[key] for key in ("day", "category", "action") if key in note}
        for note in cast(list[dict[str, Any]], context.get("notes", []))
        if note["day"] == start.astimezone(zone).date().isoformat()
    ]
    return DayContext(zone, fixed, changes, later, _stamp([relevant, changes]))


def _memory_proofs(zone: MemoryZone) -> list[str]:
    # Keep only digests of source content; refreshing the owner view never
    # brings a withdrawn or newly replaced sentence back from a saved prompt.
    return [
        _stamp((name, item.text))
        for name in ("core_memories", "owner_summaries", "evidenced_experiences", "relationship_notes")
        for item in getattr(zone, name)
    ]


def _reservations(anchors: Sequence[Anchor]) -> str:
    """The clock can invalidate a choice without retaining anyone's note or name."""
    return _stamp(sorted(
        (anchor.source_id, anchor.start_at.isoformat(), anchor.end_at.isoformat(), anchor.protective)
        for anchor in anchors if anchor.source_id.startswith("commitment:")
    ))


def outline_record(
    *, choice: str, focus: str | None, persona_id: str, calendar: DayContext,
    refs: tuple[str, ...], memory: MemoryZone, anchors: Sequence[Anchor],
) -> dict | None:
    if not focus and choice not in {"leave_open", "keep"}:
        return None
    return {
        "choice": choice, "focus": focus,
        **source_proofs(persona_id=persona_id, calendar=calendar, refs=refs, memory=memory, anchors=anchors),
    }


def source_proofs(
    *, persona_id: str, calendar: DayContext, refs: tuple[str, ...], memory: MemoryZone, anchors: Sequence[Anchor],
) -> dict:
    return {
        "persona": persona_id, "calendar": calendar.snapshot,
        "refs": list(refs), "memory": _memory_proofs(memory), "reservations": _reservations(anchors),
    }


async def main_schedule_stamp(db: AsyncSession, plan: DayPlanRow) -> str:
    """Bind the sentence to the main plan, independently of steps, receipts and polling time."""
    seg = ScheduleSegmentRow
    rows = await db.execute(select(
        seg.id, seg.kind, seg.start_at, seg.end_at, seg.title, seg.detail, seg.attention, seg.place_id,
        seg.anchor_kind, seg.commitment_level, seg.visibility, seg.intention_id,
    ).where(
        seg.actor_id == plan.actor_id, seg.plan_id == plan.id, seg.status == "current",
        seg.parent_id.is_(None), seg.kind != "contact",
    ).order_by(seg.id))
    return _stamp([
        plan.id, plan.plan_day.isoformat(), plan.timezone, plan.timezone_revision, plan.routine_revision, plan.night,
        [[key, kind, start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat(), *rest]
         for key, kind, start, end, *rest in rows],
    ])


async def bind_heading(db: AsyncSession, plan: DayPlanRow) -> None:
    if plan.outline:
        await db.flush()
        data = {**plan.outline, "schedule": await main_schedule_stamp(db, plan)}
        # Free text written with a question may itself say "wait until breakfast".
        # A later question alone must never bind or prolong an earlier heading.
        if data.get("focus") and (question := data.get("revisit")):
            data["focus_revisit"] = question["request_id"]
        plan.outline = data


def clear_heading(plan: DayPlanRow) -> None:
    plan.outline = {key: value for key, value in (plan.outline or {}).items()
                    if key in {"revisit", "merged_activities"}} or None


@dataclass(frozen=True)
class DayHeading:
    choice: str
    focus: str | None
    refs: tuple[str, ...]
    memory: tuple[str, ...]


async def read_day_heading(
    db: AsyncSession, plan: DayPlanRow | None, *, actor_id: str, now: datetime, is_owner: bool,
    verified_revisit: str | None = None,
) -> DayHeading | None:
    from ling.domains.agenda import timeline as t

    if not is_owner or plan is None or plan.actor_id != actor_id or plan.calendar_refresh_required:
        return None
    data = plan.outline
    if not isinstance(data, dict) or plan.state != "ready" or data.get("choice") not in ("keep", "leave_open", "revise"):
        return None
    if "schedule" in data:
        if data["schedule"] != await main_schedule_stamp(db, plan):
            return None
    elif plan.revision != 1:
        # Previously saved choices have no proof that they survived a revision.
        return None
    if not await valid_sources(db, plan, data, now):
        return None
    try:
        focus = data.get("focus")
        if "focus_revisit" in data and (not verified_revisit or data["focus_revisit"] != verified_revisit):
            focus = None
        return DayHeading(data["choice"], t.plan_detail(focus), tuple(data["refs"]), tuple(data["memory"]))
    except ValueError:
        return None


async def valid_sources(db: AsyncSession, plan: DayPlanRow, data: dict, now: datetime) -> bool:
    from ling.domains.agenda import timeline as t

    actor_id = plan.actor_id
    refs, memory = data.get("refs"), data.get("memory")
    if not (
        isinstance(refs, list) and isinstance(memory, list)
        and all(isinstance(item, str) for item in (*refs, *memory))
        and data.get("persona") == await t._resolve_persona_id(db)
    ):
        return False
    if refs and not set(refs) <= await current_authored_references(db, actor_id, now, refs):
        return False
    if memory and not set(memory) <= set(_memory_proofs(await t.build_memory_zone(db, actor_id=actor_id, now=now))):
        return False
    current = await day_context(
        db, actor_id=actor_id, start=plan.window_start_at, end=plan.window_end_at, timezone=plan.timezone,
    )
    if data.get("calendar") != current.snapshot:
        return False
    reservations = await t.load_personal_commitment_anchors(
        db, actor_id=actor_id, window_start=plan.window_start_at, window_end=plan.window_end_at,
        subject_id=None,
    )
    return bool(data.get("reservations") == _reservations(reservations))


async def read_day_focus(
    db: AsyncSession, plan: DayPlanRow | None, *, actor_id: str, now: datetime, is_owner: bool,
) -> str | None:
    value = await read_day_heading(db, plan, actor_id=actor_id, now=now, is_owner=is_owner)
    return value.focus if value else None


async def revised_proofs(
    db: AsyncSession, plan: DayPlanRow, *, prior: DayHeading | None, refs: Sequence[str],
    memory: Sequence[str] = (),
) -> dict:
    """A local update inherits every dependency of previous material shown in the request."""
    from ling.domains.agenda import timeline as t

    current = await day_context(
        db, actor_id=plan.actor_id, start=plan.window_start_at, end=plan.window_end_at, timezone=plan.timezone,
    )
    reservations = await t.load_personal_commitment_anchors(
        db, actor_id=plan.actor_id, window_start=plan.window_start_at, window_end=plan.window_end_at,
        subject_id=None,
    )
    return {
        "persona": await t._resolve_persona_id(db),
        "calendar": current.snapshot, "reservations": _reservations(reservations),
        "refs": list(dict.fromkeys([*(prior.refs if prior else ()), *refs])),
        "memory": list(dict.fromkeys([*(prior.memory if prior else ()), *memory])),
    }


async def revise_heading(db: AsyncSession, plan: DayPlanRow, *, focus: str, proofs: dict) -> None:
    clear_heading(plan)
    plan.outline = {**(plan.outline or {}), "choice": "revise", "focus": focus, **proofs}
    await bind_heading(db, plan)
