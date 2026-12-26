"""Keep booking text out of the planner, including inherited calendar preparation."""

from __future__ import annotations

from collections.abc import Sequence

from ling.domains.agenda.calendar import PRIVATE_APPOINTMENT, calendar_source_refs
from ling.infra.models import ScheduleSegmentRow


def private_booking_ids(rows: Sequence[ScheduleSegmentRow]) -> set[str]:
    """A step can inherit a booking with only a parent reference on the step itself."""
    private = set()
    for row in rows:
        refs = getattr(row, "source_event_ids", None) or ()
        if (
            row.kind == "commitment" or getattr(row, "anchor_kind", "") == "commitment"
            or calendar_source_refs(refs)
            or any(isinstance(ref, str) and ref.startswith(("commitment:", "agenda_plan:")) for ref in refs)
        ):
            private.add(row.id)
    for _ in range(2):  # block → hour → minute
        private.update(row.id for row in rows if getattr(row, "parent_id", None) in private)
    return private


def planning_title(row: ScheduleSegmentRow, private: set[str], withdrawn: frozenset[str]) -> str:
    if row.id in withdrawn:
        return "原安排的依据已撤回"
    if row.id in private:
        return "约定" if row.kind == "commitment" else PRIVATE_APPOINTMENT
    return row.title
