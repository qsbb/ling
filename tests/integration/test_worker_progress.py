"""Owner health must distinguish actual queue work, polling and unknown delivery."""

from datetime import timedelta

from ling.api.routes.ops import OUTBOX_OLDEST_WARN_MINUTES
from ling.infra.db import session_scope
from ling.infra.models import ConsoleEvent, DeferredReply, Operation, OutboxEvent, utcnow


async def _items(env):
    response = await env.client.get("/v1/health/ops")
    assert response.status_code == 200
    assert "never-export" not in response.text
    return {item["name"]: item for item in response.json()["items"]}


async def test_polling_cannot_mask_overdue_or_invent_work(logged_in):
    now = utcnow()
    old = now - timedelta(minutes=OUTBOX_OLDEST_WARN_MINUTES + 1)
    future = now + timedelta(hours=1)
    async with session_scope() as session:
        session.add(OutboxEvent(id="future", topic="memory.extract", available_at=future, created_at=old))
        for stage, process in (("main_poll", "worker"), ("media_poll", "api")):
            session.add(ConsoleEvent(levelno=20, diag_time=now, payload={
                "domain": "service", "action": "worker", "outcome": "running",
                "process": process, "stage": stage, "message": "never-export",
            }))
    items = await _items(logged_in)
    assert items["outbox_pending"]["value"] == 0
    assert items["outbox_pending"]["severity"] == "ok"
    assert items["worker_main"]["state"] == items["worker_media"]["state"] == "idle"
    assert items["worker_main"]["last_poll_at"] and not items["worker_media"]["last_poll_at"]
    async with session_scope() as session:
        session.add_all([
            OutboxEvent(id="due", topic="memory.extract", created_at=old, available_at=old),
            OutboxEvent(id="other", topic="schedule.outline", state="done", processed_at=now),
            OutboxEvent(id="active", topic="media.video.read", state="in_flight", available_at=future),
            OutboxEvent(id="recent", topic="media.video.read", state="done", processed_at=now),
        ])
    items = await _items(logged_in)
    main = items["worker_main"]
    assert main["state"] == "stalled" and main["severity"] == "warn"
    assert main["value"] == 1 and main["last_poll_at"] and main["stalled_topics"] == 1
    assert items["worker_media"]["state"] == "processing"
    async with session_scope() as session:
        session.add(OutboxEvent(id="ack", topic="memory.extract", state="done", processed_at=now))
        session.add(OutboxEvent(id="expired", topic="work.video.read", state="in_flight", available_at=old))
    items = await _items(logged_in)
    assert items["worker_main"]["state"] == "progressing" and items["worker_main"]["last_ack_at"]
    assert items["worker_media"]["state"] == "stalled" and items["worker_media"]["expired"] == 1


async def test_unknown_external_result_is_independent_of_queue_progress(logged_in):
    old = utcnow() - timedelta(minutes=OUTBOX_OLDEST_WARN_MINUTES + 1)
    async with session_scope() as session:
        for index, (kind, state) in enumerate([
            ("delivery", "uncertain"), ("delivery", "succeeded"), ("other", "uncertain"),
            ("turn.checking", "proposed"), ("delivery.pending", "running"),
        ]):
            session.add(Operation(
                id=f"op-{index}", actor_id="actor_ling", kind=kind, state=state, created_at=old,
                payload={"body": "never-export", "reason": "turn_checking"},
            ))
        session.add(DeferredReply(
            id="late", actor_id="actor_ling", window_id="window", source_turn_id="original",
            state="claimed", reason="turn_checking", chosen_due_at=old, hard_deadline_at=utcnow(),
        ))
    items = await _items(logged_in)
    assert items["worker_main"]["state"] == items["worker_media"]["state"] == "idle"
    unknown = items["delivery_uncertain"]
    assert unknown["value"] == 1 and unknown["severity"] == "warn"
    assert unknown["oldest_minutes"] >= OUTBOX_OLDEST_WARN_MINUTES
    assert items["turn_checking"]["value"] == 3
    async with session_scope() as session:
        op = await session.get_one(Operation, "op-0")
        op.state = "succeeded"
    items = await _items(logged_in)
    assert items["delivery_uncertain"]["value"] == 0
    assert items["turn_checking"]["value"] == 3
