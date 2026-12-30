"""Keep booking text out of the planner, including inherited calendar preparation."""

from __future__ import annotations

import json
from base64 import urlsafe_b64decode
from collections.abc import Sequence

from ling.domains.agenda.calendar import PRIVATE_APPOINTMENT, calendar_source_refs
from ling.infra.agenda_source_refs import MODULE_REFERENCE_PREFIX
from ling.infra.models import ScheduleSegmentRow


def uses_private_wish(refs: Sequence[object]) -> bool:
    """Only the adapter identity matters here. A plan can outlive a wish."""
    for ref in refs:
        if not isinstance(ref, str) or not ref.startswith(MODULE_REFERENCE_PREFIX):
            continue
        code = ref.removeprefix(MODULE_REFERENCE_PREFIX).partition(":")[0]
        if len(code) > 4096:
            return True
        try:
            data = json.loads(urlsafe_b64decode(code + "=" * (-len(code) % 4)))
        except (ValueError, UnicodeError):
            return True
        if not isinstance(data, list) or not data or data[0] == "life_motive":
            return True
    return False


def private_booking_ids(rows: Sequence[ScheduleSegmentRow], *, conversation: bool = False) -> set[str]:
    """A step can inherit a booking with only a parent reference on the step itself."""
    private = set()
    for row in rows:
        refs = getattr(row, "source_event_ids", None) or ()
        if (
            row.kind == "commitment" or getattr(row, "anchor_kind", "") == "commitment"
            or calendar_source_refs(refs) or (conversation and uses_private_wish(refs))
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
