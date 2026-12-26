"""Offer a saved private draft to its own planner, with no text or delivery rights."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ling.domains.agenda.observation import ObservationSource, ObserveRequest, OfferedFact
from ling.domains.agenda.observation_sources import autonomous_life_paused, guarded_source
from ling.domains.work import plan, service
from ling.domains.work.observations import observed_drafts
from ling.infra.models import ActivityRow, WorkEvent, WorkRow

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.config import Settings


async def _saved(
    db: AsyncSession, work: WorkRow, now: datetime, draft: int | None, checked: int | None,
) -> tuple[WorkEvent, WorkEvent | None, datetime] | None:
    if draft is None:
        draft = (await service.progress_view(db, work)).get("latest")
    if type(draft) is not int:
        return None
    saved = await service.artifact(db, work, draft)
    if not saved:
        return None
    activity = await db.get(ActivityRow, saved.activity_id, populate_existing=True)
    if not activity or not activity.ended_at or activity.ended_at > now:
        return None
    if checked == 0 or "inspiration" in work.source:
        return saved, None, activity.ended_at
    query = select(WorkEvent).where(
        WorkEvent.work_id == work.id, WorkEvent.kind == "check",
        WorkEvent.revision == work.revision, WorkEvent.seq > saved.seq,
        WorkEvent.data["ref"].as_string() == str(saved.seq),
    )
    if checked is not None:
        query = query.where(WorkEvent.seq == checked)
    check = await db.scalar(query.order_by(WorkEvent.seq.desc()).limit(1).execution_options(populate_existing=True))
    if (
        check and type(check.data.get("match")) is bool and check.data.get("digest") == saved.data["digest"]
        and await observed_drafts(db, work, [check])
    ):
        seen = await db.get(ActivityRow, check.activity_id, populate_existing=True)
        if seen and seen.ended_at and activity.ended_at <= seen.ended_at <= now:
            return saved, check, seen.ended_at
    return saved, None, activity.ended_at


async def _describe(
    db: AsyncSession, request: ObserveRequest, work: WorkRow, draft: int | None, checked: int | None,
) -> OfferedFact | None:
    events = await _saved(db, work, request.now, draft, checked)
    if not events:
        return None
    saved, check, observed = events
    title = "私人创作" if "inspiration" in work.source else work.objective.strip()[:100]
    text = [f"{title}，已保存稿号{saved.seq}。"]
    if check:
        text.append("上次核对时找到了要查的文字。" if check.data["match"] else "上次核对时未找到要查的文字。")
    if await plan.eligible(db, work, request.now):
        text.append("现在可以继续。")
    elif work.wake_at and work.wake_at > request.now and await plan.eligible(db, work, work.wake_at):
        resume = work.wake_at.astimezone(ZoneInfo(request.timezone))
        text.append(f"可在{resume.isoformat(timespec='minutes')}再看。")
    elif work.state == "completed":
        text.append("这件事已经收尾。")
    else:
        text.append("当前不能直接继续。")
    proof = service.digest([
        work.fingerprint, work.revision, work.source, title, saved.data["digest"],
        check.data if check else None,
    ])
    return OfferedFact(
        f"{work.id}:{saved.seq}:{check.seq if check else 0}", work.actor_id, "自己留下的稿件",
        service.digest([proof, work.cursor, work.state, text]), text="".join(text), observed_at=observed,
        retained_revision=proof,
    )


def progress_source(db: AsyncSession, settings: Settings | None) -> ObservationSource:
    async def read(q: ObserveRequest, keys: frozenset[str] | None = None) -> Iterable[OfferedFact]:
        if (
            not settings or not settings.autonomous_life_enabled or not settings.agenda_observation_enabled
            or q.actor_id != settings.actor_id or q.audience != "actor" or q.subject_id
            or q.mode not in {"outline", "refine", "replan"}
            or await autonomous_life_paused(db, q.actor_id)
        ):
            return ()
        from ling.kernel import life_creation

        _, policy = await service.policy(db, q.actor_id)
        if not policy.enabled:
            return ()
        query = select(WorkRow).where(
            WorkRow.actor_id == q.actor_id, WorkRow.subject_id.is_(None), WorkRow.window_id.is_(None),
            WorkRow.source["kind"].as_string() == "life", WorkRow.source["segment"].as_string().startswith("segment:"),
            WorkRow.delivery["mode"].as_string() == "none", WorkRow.created_at <= q.now,
            WorkRow.state.not_in(("forgotten", "cancelled")),
        )
        requested: dict[str, list[tuple[int | None, int | None]]] = {}
        if keys is None:
            query = query.order_by(WorkRow.updated_at.desc(), WorkRow.id).limit(plan.LIFE_WORK_LIMIT)
        else:
            for key in keys:
                parts = key.split(":")
                if len(parts) == 3 and all(
                    n.isascii() and n.isdigit() and len(n) <= 10 and int(n) < 2**31 for n in parts[1:]
                ):
                    requested.setdefault(parts[0], []).append((int(parts[1]), int(parts[2])))
            if not requested:
                return ()
            query = query.where(WorkRow.id.in_(requested))
        facts = []
        # A work may have started from an older day that saw another work.
        # Resolve each origin once in this traversal. A loop cannot prove itself.
        memo_key = "agenda.work_origins"
        root = memo_key not in db.info
        origins = db.info.setdefault(memo_key, {})
        try:
            rows = await db.scalars(query.execution_options(populate_existing=True))
            for work in rows:
                if work.id not in origins:
                    origins[work.id] = False
                    origins[work.id] = await service.current(db, work) and await life_creation.work_current(
                        db, settings, work, q.now,
                    )
                if not origins[work.id]:
                    continue
                for draft, checked in requested.get(work.id, [(None, None)]):
                    if fact := await _describe(db, q, work, draft, checked):
                        facts.append(fact)
        finally:
            if root:
                db.info.pop(memo_key, None)
        return facts

    return guarded_source(db, "work_progress", "自己的稿件进展", read, resolve=read)
