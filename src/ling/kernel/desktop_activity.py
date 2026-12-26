"""Choose a present action when a one-off desktop grant becomes usable."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.activity.service import ActivityService
from ling.domains.agenda.timeline import BoundaryView, boundary_view
from ling.domains.desktop import service as desktop
from ling.domains.intent.service import IntentService
from ling.infra.db import session_scope
from ling.infra.models import DesktopTaskRow, OutboxEvent
from ling.kernel.activity_focus import own_clues
from ling.kernel.independent_activity import (
    CONSIDER,
    _decision,
    desktop_recheck_id,
    search_observation,
)
from ling.kernel.private_practice import emergency_stopped
from ling.kernel.schedule_activity import Slot, serialize
from ling.models.router import ModelRouter

AUTONOMY_TOPIC = CONSIDER
RECHECK_DELAY = timedelta(seconds=15)
_PROMPT = "按你的人设、眼下的情况和真实可做的事，选这一步。"


def _slot(view: BoundaryView) -> Slot | None:
    if not view.occurrence:
        return None
    candidate = Slot(view.occurrence, view.steps)
    return None if candidate.private_calendar else candidate


async def offer_activity(
    session: AsyncSession, *, actor_id: str, view: BoundaryView, now: datetime,
) -> None:
    device = await desktop.lock_device(session, actor_id)
    if device is None or not device.token_hash or device.paused:
        return
    grant = desktop.current_grant(device, now)
    if (grant is None or grant.decision != "pending" or now < grant.start_at or not desktop.ready(device, now)
            or await desktop.active_task(session, device, now) is not None):
        return
    event_id = f"evt_desktop_{grant.request_id.hex}"
    if await session.get(OutboxEvent, event_id) is not None:
        return
    grant.decision = "deciding"
    desktop.store_grant(device, grant)
    slot = _slot(view)
    session.add(OutboxEvent(
        id=event_id, topic=AUTONOMY_TOPIC, available_at=now, created_at=now,
        payload={"request_id": str(grant.request_id),
                 "segment_id": slot.occurrence.segment_id if slot else None},
    ))


async def decide_activity(
    settings: Settings, router: ModelRouter | None, *, request_id: str, segment_id: str | None,
    clock: Callable[[], datetime], retry: bool = False,
) -> None:
    actor = settings.actor_id
    retry_id = desktop_recheck_id(request_id)

    def unavailable(session, device, grant, now):
        # The only event we can recreate is a decision. The original command id
        # remains single-use, even if a readback fails or the device disappears.
        due = now + RECHECK_DELAY
        if not retry and due < grant.end_at:
            grant.decision = "pending"
            session.add(OutboxEvent(
                id=retry_id, topic=AUTONOMY_TOPIC, available_at=due, created_at=now,
                payload={"request_id": request_id, "segment_id": segment_id, "retry": True},
            ))
        else:
            grant.decision = "unavailable"
        desktop.store_grant(device, grant)

    async def snapshot(session, *, begin=False, resting=False):
        now = clock()
        await serialize(session, actor)
        device = await desktop.lock_device(session, actor)
        grant = desktop.current_grant(device, now) if device else None
        if (grant is None or str(grant.request_id) != request_id or grant.task_id
                or now < grant.start_at or now >= grant.end_at):
            return None
        ticket = await session.get(OutboxEvent, retry_id)
        # available_at becomes the lease deadline once claimed.
        if retry != (ticket is not None) or (ticket is not None and now < ticket.created_at + RECHECK_DELAY):
            return None
        if begin and retry and grant.decision == "pending":
            grant.decision = "deciding"
            desktop.store_grant(device, grant)
        if grant.decision != "deciding" or await session.get(DesktopTaskRow, (actor, request_id)):
            return None
        if not resting and (
            not device.token_hash or device.paused or emergency_stopped(settings) or not desktop.ready(device, now)
        ):
            unavailable(session, device, grant, now)
            return None
        view = await boundary_view(session, actor_id=actor, now=now)
        return device, grant, view

    async with session_scope() as session:
        fetched = await snapshot(session, begin=True)
        if fetched is None:
            return
        device, grant, view = fetched
        offered = _slot(view)
        if offered and offered.occurrence.segment_id != segment_id:
            offered = None
        leaf = offered.occurrence if offered else None
        operations = ["search", "rest"]
        if leaf:
            operations.append("act")
        if (not device.paused and desktop.ready(device, clock())
                and not await desktop.active_task(session, device, clock())):
            operations.append("write")
        descriptions = {"search": "检索共享的本地资料", "rest": "先照旧", "act": "起一个自己的念头",
                        "write": "在这台电脑写入已授权的笔记"}
        data = {"当前时段": leaf.title if leaf else "无当前时段", "工具": operations,
                "能力说明": {key: descriptions[key] for key in operations}, **await own_clues(session, actor)}
        if offered:
            data.update(offered.details())
    try:
        decision = await _decision(settings, router, _PROMPT, data, profile="life.action")
    except OSError:
        decision = {}
    async with session_scope() as session:
        fetched = await snapshot(session, resting=decision.get("action") == "rest")
        if fetched is None:
            return
        device, grant, view = fetched
        now = clock()
        current = _slot(view)
        leaf = current.occurrence if current and current.occurrence.segment_id == segment_id else None
        action = decision.get("action")
        if (
            action not in operations
            or (action == "search" and (not isinstance(decision.get("query"), str) or not decision["query"].strip()))
            or (action == "act" and (not leaf or not isinstance(decision.get("goal"), str) or not decision["goal"].strip()))
        ):
            unavailable(session, device, grant, now)
            return
        if action in ("act", "search") and offered and not offered.still_matches(view):
            unavailable(session, device, grant, now)
            return

        async def handoff() -> None:
            if leaf and current:
                pending = await ActivityService(session, actor_id=actor).activity_for_segment(leaf.segment_id)
                if pending and pending.state == "proposed":
                    await current.resolve(
                        session, actor, pending.activity_id, "rest" if action == "rest" else "desktop", now,
                    )

        if action == "rest":
            await handoff()
            grant.decision = "rest"
        elif action == "write":
            await desktop.queue_granted_write(
                session, device, grant, now=now, segment_id=leaf.segment_id if leaf else None,
                segment_end=grant.end_at,
            )
            if grant.decision == "unavailable":
                unavailable(session, device, grant, now)
            elif grant.decision == "queued":
                await handoff()
            return
        elif action == "search":
            q = decision["query"].strip()[:200]
            await handoff()
            obs = await search_observation(session, q)
            svc = ActivityService(session, actor_id=actor)
            activity = await svc.propose(kind="knowledge_search", origin="tool_receipt", visibility="actor_private",
                                         source_event_ids=[f"desktop_offer:{request_id}"])
            await svc.transition(activity.activity_id, "running", now=now)
            await svc.observe(activity.activity_id, receipt_ref=f"search:{activity.activity_id}", at=now,
                              focus="本地资料检索", step="查询结果已返回",
                              last_operation=f"检索返回 {len(obs['items'])} 条", waiting_environment=False,
                              stopping_place="结果已返回", resume_point=f"查询：{q}")
            await svc.transition(activity.activity_id, "completed", completion_evidence=f"本地资料检索返回 {len(obs['items'])} 条",
                                 checkpoint={"observation": obs}, now=now)
            grant.decision = "available"
        elif action == "act" and leaf:
            await handoff()
            goal = decision["goal"].strip()
            await IntentService(session, actor_id=actor).propose(
                kind="act", source_kind="self", source_ref=f"segment:{segment_id}", goal=goal,
                visibility="actor_private", dedupe_key=f"desktop_offer:{request_id}", not_before=now,
            )
            grant.decision = "available"
        else:
            unavailable(session, device, grant, now)
            return
        desktop.store_grant(device, grant)
