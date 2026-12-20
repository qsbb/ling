"""Read-only worker diagnostics. Queue acknowledgement and external effects are separate facts."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.media.jobs import MEDIA_READ_TOPIC, STICKER_TAG_TOPIC, WORK_VIDEO_TOPIC
from ling.infra.models import ConsoleEvent, DeferredReply, Operation, OutboxEvent

MEDIA_CONSUMER_TOPICS = (MEDIA_READ_TOPIC, WORK_VIDEO_TOPIC, STICKER_TAG_TOPIC)


def _age(now: datetime, value: datetime | None) -> float | None:
    return round((now - value).total_seconds() / 60, 1) if value else None


async def worker_progress(session: AsyncSession, now: datetime, *, warning_minutes: int) -> list[dict]:
    """Report recent evidence by consumer. No heartbeat is not proof of a stall."""
    cutoff = now - timedelta(minutes=warning_minutes)
    payload = ConsoleEvent.payload
    stage = payload["stage"].as_string()
    polls = dict((await session.execute(
        select(stage, func.max(ConsoleEvent.diag_time)).where(
            ConsoleEvent.diag_time.between(cutoff, now),
            payload["process"].as_string() == "worker", payload["domain"].as_string() == "service",
            payload["action"].as_string() == "worker", payload["outcome"].as_string() == "running",
            stage.in_(("main_poll", "media_poll")),
        ).group_by(stage)
    )).tuples().all())

    # available_at is a due time for pending rows and a lease expiry for in_flight.
    due = OutboxEvent.available_at <= now
    active = OutboxEvent.state == "in_flight"
    rows = (await session.execute(
        select(
            OutboxEvent.topic, func.min(OutboxEvent.available_at).filter(due).label("oldest"),
            func.count().filter(due).label("due"), func.count().filter(active & due).label("expired"),
            func.count().filter(~due).label("active"),
        ).where(active | ((OutboxEvent.state == "pending") & due)).group_by(OutboxEvent.topic)
    )).all()
    # Only look for acknowledgements of topics with work. In particular, avoid
    # scanning historical completed events on every empty health check.
    acks: dict[str, datetime] = {}
    if rows:
        recent = (await session.execute(
            select(OutboxEvent.topic, func.max(OutboxEvent.processed_at)).where(
                OutboxEvent.topic.in_([row.topic for row in rows]), OutboxEvent.state == "done",
                OutboxEvent.processed_at.between(cutoff, now),
            ).group_by(OutboxEvent.topic)
        )).tuples().all()
        acks = {topic: at for topic, at in recent if at is not None}
    items = []
    for consumer in ("main", "media"):
        lane = [row for row in rows if (row.topic in MEDIA_CONSUMER_TOPICS) == (consumer == "media")]
        stalled = [row for row in lane if row.oldest and row.oldest <= cutoff and row.topic not in acks]
        progressing = [row for row in lane if row.oldest and row.topic in acks and acks[row.topic] >= row.oldest]
        last_ack = max((acks[row.topic] for row in lane if row.topic in acks), default=None)
        last_poll = polls.get(f"{consumer}_poll")
        oldest = min((row.oldest for row in lane if row.oldest), default=None)
        claimed = sum(row.active for row in lane)
        state = ("stalled" if stalled else "progressing" if progressing else "processing" if claimed
                 else "due" if oldest else "idle")
        items.append({
            "name": f"worker_{consumer}", "state": state, "value": sum(row.due for row in lane),
            "active": claimed, "expired": sum(row.expired for row in lane), "stalled_topics": len(stalled),
            "oldest_minutes": _age(now, oldest),
            "last_poll_at": last_poll.isoformat() if last_poll else None,
            "last_ack_at": last_ack.isoformat() if last_ack else None,
            "observation_minutes": warning_minutes, "severity": "warn" if stalled else "ok",
            "action": "检查对应消费者的轮询、任务租约和处理错误" if stalled else None,
        })

    # Count the original operations, not receipt rows or retry attempts. The
    # checking marker is a separate task even when it waits on a delivery.
    uncertain = (Operation.kind == "delivery") & (Operation.state == "uncertain")
    checking = (
        ((Operation.kind == "turn.checking") & (Operation.state == "proposed"))
        | ((Operation.kind == "delivery.pending") & (Operation.state.in_(("proposed", "running")))
           & (Operation.payload["reason"].as_string() == "turn_checking"))
    )
    pending, first, markers, created = (await session.execute(select(
        func.count().filter(uncertain), func.min(Operation.created_at).filter(uncertain),
        func.count().filter(checking), func.min(Operation.created_at).filter(checking),
    ).where(uncertain | checking))).one()
    deferred, chosen = (await session.execute(select(
        func.count(), func.min(DeferredReply.chosen_due_at),
    ).where(
        DeferredReply.state.in_(("claimed", "uncertain")),
        DeferredReply.reason.in_(("turn_checking", "turn_dispatching")),
    ))).one()
    for name, count, since, advice in (
        ("delivery_uncertain", pending, first, "核对原操作的平台回执，避免重复发送"),
        ("turn_checking", markers + deferred, min(filter(None, (created, chosen)), default=None),
         "核对原轮次的提交或投递记录，避免重复生成"),
    ):
        warn = bool(since and since <= cutoff)
        items.append({
            "name": name, "value": count, "oldest_minutes": _age(now, since),
            "severity": "warn" if warn else "ok", "action": advice if warn else None,
        })
    return items
