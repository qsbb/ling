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
from ling.domains.audience import AudienceSnapshot
from ling.infra.memory_privacy import open_purge_exists
from ling.infra.models import ActivityRow, IntentRow, Window
from ling.kernel import channel_actions, tool_discovery
from ling.settings.service import published_dialogue_policy

BROWSE = {"action": "browse_groups"}
INVITATION = (
    '若想先看看哪些 QQ 群允许自己浏览清单，只返回 {"action":"browse_groups"}。这一步不读取群内容。'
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


async def destination(db: AsyncSession, settings: Settings, window: Window) -> Destination | None:
    grant = window.tool_grants or {}
    label = grant.get("independent_browse_label")
    if (
        not settings.autonomous_life_enabled
        or not isinstance(label, str)
        or not label
        or window.actor_id != settings.actor_id
        or not window.subject_id
        or window.visibility != "group_scope"
        or window.channel != "onebot"
        or window.external_tools_paused
        or window.recovery_owner_subject_id
        or not channel_actions.origin_allowed(window, window)
        or grant.get("target_window_id") != window.id
        or grant.get("binding") != channel_actions.binding(window)
        or not (readers := qq_activity.visit_readers(grant.get("tools", [])))
        or not (permit := channel_actions._permit(settings, window.id, window.id))
        or await db.scalar(select(open_purge_exists(window.subject_id)))
    ):
        return None
    audience = await AudienceSnapshot.freeze(
        db,
        window_id=window.id,
        subject_id=window.subject_id,
        window_visibility=window.visibility,
    )
    if audience.mode.value == "sealed":
        return None
    return Destination(window.id, window.subject_id, label, grant["revision"], permit, readers)


async def options(db: AsyncSession, settings: Settings) -> tuple[Destination, ...]:
    """Use only explicit local opt-ins. No connector probes during deliberation."""
    windows = await db.scalars(
        select(Window)
        .where(
            Window.actor_id == settings.actor_id,
            Window.archived.is_(False),
            Window.channel == "onebot",
            Window.visibility == "group_scope",
            Window.tool_grants["independent_browse_label"].as_string().is_not(None),
        )
        .order_by(Window.id)
    )
    return tuple([item for window in windows if (item := await destination(db, settings, window))])


async def current(
    db: AsyncSession, settings: Settings, item: Destination, *, lock: bool = False
) -> bool:
    window = await db.get(Window, item.window, with_for_update=lock, populate_existing=True)
    return bool(
        window
        and (await published_dialogue_policy(db)).tools_enabled
        and await destination(db, settings, window) == item
    )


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
    item = await destination(db, settings, window)
    if not item or item.permit != row.checkpoint.get("visit_permit"):
        return frozenset()
    return item.readers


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
