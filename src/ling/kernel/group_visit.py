"""An opt-in visit starts from a free slot, never from an inferred chat grant."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities import qq_activity
from ling.config import Settings
from ling.domains.awareness.service import IsolationMode
from ling.infra.memory_privacy import open_purge_exists
from ling.infra.models import ActivityRow, IntentRow, SessionPolicyRow, Window
from ling.kernel import channel_actions, tool_discovery
from ling.settings.service import published_dialogue_policy

BROWSE = {"action": "browse_groups"}
INVITATION = (
    '想浏览已开放的 QQ 群清单，先选群，只返回 {"action":"browse_groups"}。'
    "act 不能选群。选群时只看称呼和可浏览的类别，不读取群内容。"
)
PROMPT = (
    "刚才你想看看能浏览的群。称呼是标签，仅供辨认。"
    '选一个本页目标，返回 {"action":"visit","target":"对应编号"}。'
    '也可以返回 {"action":"stop"} 不进去。只返回一个 JSON 对象。'
)


@dataclass(frozen=True)
class Destination:
    window: str
    subject: str
    label: str
    revision: int
    permit: str
    readers: frozenset[str]

    def kinds(self) -> list[str]:
        return [label for key, label in qq_activity.VISIT_ROOTS.items() if key in self.readers]


def is_visit(intent: IntentRow) -> bool:
    return intent.source_kind == "self" and (intent.source_ref or "").startswith("group_visit:")


def _destination(settings: Settings, window: Window) -> Destination | None:
    grant = window.tool_grants or {}
    label = grant.get("independent_browse_label")
    if (
        not isinstance(label, str)
        or not label
        or not window.subject_id
        or window.external_tools_paused
        or window.recovery_owner_subject_id
        or not channel_actions.origin_allowed(window, window)
        or grant.get("target_window_id") != window.id
        or grant.get("binding") != channel_actions.binding(window)
        or not (readers := qq_activity.visit_readers(grant.get("tools", [])))
        or not (permit := channel_actions._permit(settings, window.id, window.id))
    ):
        return None
    return Destination(window.id, window.subject_id, label, grant["revision"], permit, readers)


async def options(
    db: AsyncSession,
    settings: Settings,
    *,
    windows: tuple[str, ...] | None = None,
    lock: bool = False,
) -> tuple[Destination, ...]:
    """Use only explicit local opt-ins. No connector probes during deliberation."""
    if not settings.autonomous_life_enabled:
        return ()
    # A missing session policy defaults to per-window. At this stage we need
    # only the isolation mode, not a cross-device consent lookup per nickname.
    closed = (
        select(SessionPolicyRow.subject_id)
        .where(
            SessionPolicyRow.subject_id == Window.subject_id,
            SessionPolicyRow.mode.not_in((IsolationMode.per_window, IsolationMode.continuous)),
        )
        .exists()
    )
    query = (
        select(Window)
        .where(
            Window.actor_id == settings.actor_id,
            Window.archived.is_(False),
            Window.channel == "onebot",
            Window.visibility == "group_scope",
            Window.tool_grants["independent_browse_label"].as_string().is_not(None),
            ~closed,
            ~open_purge_exists(Window.subject_id),
        )
        .order_by(Window.id)
        .execution_options(populate_existing=True)
    )
    if windows is not None:
        query = query.where(Window.id.in_(windows))
    rows = await db.scalars(query.with_for_update() if lock else query)
    return tuple(item for window in rows if (item := _destination(settings, window)))


async def current_page(
    db: AsyncSession, settings: Settings, page: tuple[Destination, ...], *, lock: bool = False
) -> bool:
    if not page or not (await published_dialogue_policy(db)).tools_enabled:
        return False
    keys = tuple(item.window for item in page)
    return await options(db, settings, windows=keys, lock=lock) == page


async def allowed(
    db: AsyncSession,
    settings: Settings,
    row: ActivityRow,
    intent: IntentRow,
    window: Window,
) -> frozenset[str]:
    """Re-check the visit at the same boundary as ordinary channel dispatch."""
    if (
        row.visibility != "actor_private"
        or intent.visibility != "actor_private"
        or intent.window_id != window.id
        or intent.subject_id != window.subject_id
        or not (await published_dialogue_policy(db)).tools_enabled
    ):
        return frozenset()
    choices = await options(db, settings, windows=(window.id,))
    if not choices or choices[0].permit != row.checkpoint.get("visit_permit"):
        return frozenset()
    return choices[0].readers


def pages(items: tuple[Destination, ...]) -> Iterator[dict[str, Destination]]:
    """Bound each short list of nicknames, independent of the number of grants."""
    page: dict[str, Destination] = {}
    size = 0
    for n, item in enumerate(items, 1):
        key = f"g{n}"
        cost = len(json.dumps({key: [item.label, *item.kinds()]}, ensure_ascii=False))
        if page and size + cost > tool_discovery.PAGE_TOKENS:
            yield page
            page = {}
            size = 0
        page[key] = item
        size += cost
    if page:
        yield page


async def choose(
    items: tuple[Destination, ...],
    ask: Callable[[str, dict, tuple[Destination, ...]], Awaitable[dict]],
) -> Destination | Literal["stop"] | None:
    # Never forward private goals, group titles, previous answers or platform IDs.
    seen = 0
    for page in pages(items):
        seen += len(page)
        more = seen < len(items)
        prompt = PROMPT + ('还有下一页，想翻页只返回 {"action":"next"}。' if more else "")
        data = {"可选群": {k: [v.label, *v.kinds()] for k, v in page.items()}}
        decision = await ask(prompt, data, tuple(page.values()))
        if more and decision == {"action": "next"}:
            continue
        if decision == {"action": "stop"}:
            return "stop"
        key = decision.get("target")
        if isinstance(key, str) and decision == {"action": "visit", "target": key}:
            return page.get(key)
        break
    return None
