"""Window-bound background expressions use the API's durable queue, no second link."""

from datetime import timedelta

from ling.domains.activity.service import ActivityService
from ling.infra.db import session_scope
from ling.infra.models import OutboxEvent
from ling.kernel.activity_continuity import enqueue
from ling.universal import dialogue
from ling.universal import service as s


async def offers(settings, source, aid, revision):
    async with session_scope() as db:
        choices = await dialogue.options(db, settings, source, background=True)
        if not choices or not (await s.published_dialogue_policy(db)).tools_enabled:
            return {}, []
        return {o.alias: o for o in choices}, dialogue.project(
            settings, choices, f"activity:{aid}:{revision}", 0, ""
        )


async def choose(db, settings, row, revision, now, option, args):
    svc = ActivityService(db, actor_id=settings.actor_id)
    try:
        op = await option.submit(db, settings, f"activity:{row.id}:{revision}", 0, args)
    except ValueError:
        await svc.transition(
            row.id, "paused", checkpoint={**row.checkpoint, "outcome": "source_changed"}, now=now
        )
        return
    cp = {**row.checkpoint, "step": revision + 1, "device_pending": op.id}
    cp.pop("observation", None)
    await svc.save_checkpoint(row.id, cp)
    enqueue(db, row, now + timedelta(seconds=1))


async def witnessed(db, settings, row, obs):
    op = await db.get(s.Call, obs.get("id"))
    if (
        not op
        or op.turn_id != f"activity:{row.id}:{obs.get('revision')}"
        or op.state != obs.get("status")
    ):
        return False
    try:
        ep = await s.endpoint(db, settings.actor_id, op.endpoint, lock=False)
        rule = await db.get(s.Rule, op.rule)
        if not rule or rule.version != op.context["rule"] or rule.policy != "allow_activity":
            return False
        await s.bound(db, ep, rule)
        return s.permit(settings, op.source) == op.context["gate"]
    except s.Rejected:
        return False


async def wait_for_result(db, settings, row, now):
    cp = dict(row.checkpoint)
    oid = cp.pop("device_pending", None)
    if not oid:
        return False
    op = await db.get(s.Call, oid)
    service = ActivityService(db, actor_id=settings.actor_id)
    revision = cp["step"] - 1
    if op and op.turn_id == f"activity:{row.id}:{revision}":
        if op.state in (*s.SENT, *s.PENDING) and now < op.expires:
            db.add(
                OutboxEvent(
                    id=s.uid(),
                    topic="activity.intent.step",
                    available_at=now + timedelta(seconds=2),
                    payload={"activity_id": row.id, "step": cp["step"]},
                )
            )
            return True
        obs = dict(tool="universal", id=op.id, revision=revision, status=op.state)
        if op.state in ("completed", "failed", "rejected", "cancelled") and await witnessed(
            db, settings, row, obs
        ):
            row.checkpoint = {**cp, "observation": obs}
            await db.flush()
            return False
    if row.state == "running":
        await service.transition(
            row.id,
            "paused",
            checkpoint={**row.checkpoint, "outcome": "receipt_unavailable"},
            now=now,
        )
    return True
