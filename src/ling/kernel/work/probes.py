"""Bounded offline probes run on the worker that would actually start an assistant."""

import asyncio
import contextlib
import logging
from datetime import timedelta

from sqlalchemy import select

from ling.capabilities import agent_runners
from ling.domains.work import service
from ling.infra.db import session_scope
from ling.infra.models import WorkRunnerProbe, utcnow
from ling.infra.security import new_id

logger = logging.getLogger(__name__)
PENDING = {"queued", "running"}
# A probe cannot authorize a task. Expired jobs need a new explicit request.
LIFETIME = timedelta(minutes=2)


def fingerprint(spec):
    return service.digest(spec.model_dump(mode="json"))


def present(row, now):
    state = row.state
    if state in PENDING and row.expires_at <= now:
        state = "expired"
    return {
        "via": "worker",
        "state": state,
        "id": row.probe_id,
        "requested_at": row.requested_at,
        "checked_at": row.checked_at,
        "available": state == "done",
        **{
            k: v
            for k, v in row.result.items()
            if k in {"protocol", "interface", "handshake", "version", "reason"}
        },
    }


async def overview(db, actor, revision):
    bindings = {}
    issues = {}
    probes = {}
    rows = await db.scalars(
        select(WorkRunnerProbe).where(
            WorkRunnerProbe.actor_id == actor, WorkRunnerProbe.revision == revision
        )
    )
    latest = {row.name: row for row in rows}
    now = utcnow()
    for name in agent_runners.NAMES:
        spec, reason = agent_runners.declaration(name)
        if not spec:
            issues[name] = reason
            continue
        bindings[name] = {
            "engine": spec.engine,
            "image": spec.image,
            "provider": spec.provider,
            "model": spec.model,
            "network": spec.network,
            "protocol": agent_runners.protocol(name, spec),
        }
        row = latest.get(name)
        if row and row.binding == fingerprint(spec):
            probes[name] = present(row, now)
    return {"bindings": bindings, "binding_issues": issues, "probes": probes}


async def enqueue(db, actor, name, expected, key):
    await service.serialize(db, actor)
    revision, _ = await service.policy(db, actor)
    spec, _ = agent_runners.declaration(name)
    service.ensure(spec and revision == expected, "执行器未绑定或设置已变化，请重新读取")
    binding = fingerprint(spec)
    now = utcnow()
    token = service.digest([actor, name, key])
    row = await db.get(WorkRunnerProbe, (actor, name), with_for_update=True)
    if (
        row
        and row.revision == revision
        and row.binding == binding
        and (row.request_key == token or (row.state in PENDING and row.expires_at > now))
    ):
        return present(row, now)
    item = WorkRunnerProbe(
        actor_id=actor,
        name=name,
        probe_id=new_id("probe"),
        revision=revision,
        request_key=token,
        binding=binding,
        state="queued",
        requested_at=now,
        expires_at=now + LIFETIME,
        result={},
        checked_at=None,
    )
    await db.merge(item)
    return present(item, now)


def finish(row, now, result):
    row.checked_at = now
    if row.expires_at <= now:
        row.state = "expired"
        row.result = {}
        return
    row.state = "done" if result.get("available") else "failed"
    row.result = result


def mismatch(row):
    spec, issue = agent_runners.declaration(row.name)
    if not spec:
        return issue
    if row.binding != fingerprint(spec):
        return "binding_changed"
    return None


async def advance(settings, *, clock=utcnow):
    actor = settings.actor_id
    async with session_scope() as db:
        now = clock()
        row = await db.scalar(
            select(WorkRunnerProbe)
            .where(
                WorkRunnerProbe.actor_id == actor,
                WorkRunnerProbe.state == "queued",
                WorkRunnerProbe.expires_at > now,
            )
            .order_by(WorkRunnerProbe.requested_at, WorkRunnerProbe.name)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not row:
            return False
        revision, _ = await service.policy(db, actor)
        if revision != row.revision:
            await db.delete(row)
            return True
        if reason := mismatch(row):
            finish(row, now, {"reason": reason})
            return True
        name, token = row.name, row.probe_id
        row.state = "running"
    # No database lease is held during the native process.
    result = await agent_runners.probe(name)
    async with session_scope() as db:
        row = await db.get(WorkRunnerProbe, (actor, name), with_for_update=True)
        if not row or row.probe_id != token or row.state != "running":
            return True
        revision, _ = await service.policy(db, actor)
        if row.revision != revision:
            await db.delete(row)
            return True
        if reason := mismatch(row):
            result = {"reason": reason}
        finish(row, clock(), result)
    return True


async def pump(stop, settings):
    while not stop.is_set():
        try:
            if await advance(settings):
                continue
        except Exception as exc:
            logger.warning("暂时无法核对助手环境 %s", type(exc).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=3)
