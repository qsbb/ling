"""Execution tickets are bound to one export manifest and one host configuration."""

import asyncio
import logging
from contextlib import suppress

from sqlalchemy import select

from ling.capabilities import agent_runners
from ling.domains.awareness.service import AwarenessService
from ling.domains.work import grants, plan
from ling.domains.work.reviews import (
    exchanges_current,
    export_basis,
    export_current,
    original_report,
    review_current,
)
from ling.domains.work.service import artifact, current, digest, policy, record, serialize
from ling.infra.db import session_scope
from ling.infra.models import Window, WorkAttempt, WorkEvent, WorkRow, utcnow
from ling.kernel.tool_scope import external_allowed
from ling.kernel.work import probes
from ling.ports.agent import AgentRequest

logger = logging.getLogger(__name__)


async def recover(settings):
    from ling.kernel.work.children import wake

    async def stopped(operation):
        async with session_scope() as db:
            w = await db.scalar(
                select(WorkRow)
                .join(WorkAttempt, WorkAttempt.work_id == WorkRow.id)
                .where(WorkRow.actor_id == settings.actor_id, WorkAttempt.id == operation)
                .with_for_update(of=WorkRow)
            )
            if not w or w.state == "forgotten":
                return
            a = await db.get(WorkAttempt, operation)
            if (
                not a
                or a.runner not in agent_runners.NAMES
                or a.state not in {"active", "stopping", "unknown", "stop_unconfirmed", "failed"}
                or a.receipt.get("local_stopped") is True
            ):
                return
            # Exit only settles the local process. A remote request could have been charged.
            a.receipt = {**a.receipt, "local_stopped": True}
            if a.state != "failed":
                a.state = "unknown"
                seq = a.receipt.get("withheld_event")
                if a.receipt.get("input_withheld") is True and type(seq) is int:
                    ev = await db.get(WorkEvent, (w.id, seq))
                    if (
                        ev
                        and ev.kind == "child"
                        and ev.revision == a.revision
                        and ev.data.get("target") == a.id
                        and ev.data.get("state") == "stop_unconfirmed"
                        and ev.data.get("input_withheld") is True
                    ):
                        a.state = "cancelled"
                if a.state == "unknown" and "input_withheld" in a.receipt:
                    # An uncorroborated flag is not proof that the task stayed here.
                    a.receipt = {
                        k: v
                        for k, v in a.receipt.items()
                        if k not in {"input_withheld", "withheld_event"}
                    }
            wake(db, w, a, utcnow())

    return await agent_runners.recover(stopped)


async def cleanup(stop, settings):
    while not stop.is_set():
        try:
            await recover(settings)
        except Exception as exc:
            logger.warning("暂时无法核对助手工作目录 %s", type(exc).__name__)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=60)


async def scope(db, w):
    if w.progress.get("external_blocked"):
        return None
    authority = await grants.principal(db, w.subject_id)
    if not authority:
        return None
    if not w.window_id:
        return {"authority": authority}
    win = await db.get(Window, w.window_id)
    if win is None:
        return None
    privacy = await AwarenessService(db).policy(w.subject_id)
    if not await external_allowed(
        db,
        actor=w.actor_id,
        subject=w.subject_id,
        window_id=w.window_id,
        revision=win.external_tools_revision,
        privacy_revision=privacy.revision,
    ):
        return None
    return {
        "window": win.external_tools_revision,
        "privacy": privacy.revision,
        "authority": authority,
    }


async def ticket(db, w, name, *, require_runtime=True):
    spec = agent_runners.binding(name)
    if spec is None and not require_runtime:
        # API hosts need the same declaration but no access to the worker runtime.
        spec, _ = agent_runners.declaration(name)
    if spec is None:
        return None
    origin = await scope(db, w)
    if origin is None:
        return None
    check = await probes.execution_check(db, w.actor_id, name, spec)
    if check is None:
        return None
    return {
        **check,
        "destination": spec.provider,
        "model": spec.model,
        "network": spec.network,
        "binding": digest(spec.model_dump(mode="json")),
        # Accepted evidence depends on the source; new dispatch also needs a current approver.
        "authority": origin.pop("authority"),
        "origin": origin,
        "protocol": agent_runners.protocol(name, spec),
    }


async def authorized(db, w, a, *, require_runtime=True):
    if a.state == "accepted":
        return await review_current(db, w, a)
    if a.state in {"returned", "question", "rejected"}:
        if not await original_report(db, w, a):
            return False
    elif not await exchanges_current(db, w, a):
        return False
    if w.revision != a.revision or w.epoch != a.epoch or not plan.matches(w, a):
        return False
    if not await material_current(db, w, a):
        return False
    if a.runner == "internal":
        return True
    if not await export_current(db, w, a):
        return False
    proof = await ticket(db, w, a.runner, require_runtime=require_runtime)
    if not proof or a.package.get("ticket") != proof:
        return False
    rev, opt = await policy(db, w.actor_id)
    if rev != a.package.get("policy") or not opt.enabled or a.runner not in opt.runners:
        return False
    return await current(db, w)


async def material_current(db, w, a):
    if a.package.get("base") != digest(a.package.get("input")):
        return False
    if not a.package.get("ref"):
        return True
    ev = await artifact(db, w, a.package["ref"])
    return ev is not None and ev.data["digest"] == a.package["base"]


async def perform(settings, wid, attempt, *, clock=utcnow):
    from ling.kernel.work.children import valid, wake

    spec = agent_runners.binding(attempt.runner)
    basis = export_basis(attempt)

    async def same_request(db, w, a):
        return (
            a.state == "active"
            and spec is not None
            and attempt.package.get("ticket", {}).get("binding")
            == digest(spec.model_dump(mode="json"))
            and basis == export_basis(a)
            and await valid(db, w, a, settings, clock())
        )

    async def permitted():
        async with session_scope() as db:
            w = await db.get(WorkRow, wid)
            a = await db.get(WorkAttempt, attempt.id)
            return await same_request(db, w, a)

    async def log(kind, sid, turn):
        async with session_scope() as db:
            w = await db.get(WorkRow, wid, with_for_update=True)
            a = await db.get(WorkAttempt, attempt.id)
            if w.state == "forgotten":
                return
            # Opaque native IDs only, never tool transcripts or reasoning.
            a.receipt = {**a.receipt, "session": sid[:160], "turn": turn[:160], "native": kind}
            record(db, w, "native", {"target": attempt.id, "state": kind})

    withheld = False
    released = False

    async def release_input(write):
        nonlocal released, withheld
        # The process can spend time negotiating a native session. Serialize the
        # final check with policy changes, work control and probe requests only
        # while placing the assignment on its pipe. A write error remains unknown.
        async with session_scope() as db:
            await serialize(db, settings.actor_id)
            w = await db.get(WorkRow, wid, with_for_update=True)
            a = await db.get(WorkAttempt, attempt.id)
            if released:
                return False
            if withheld or not w or not a or not await same_request(db, w, a):
                withheld = True
                return False
            released = True
            write()
            return True

    local_stopped = False

    def stopped():
        nonlocal local_stopped
        local_stopped = True

    state = "cancelled"
    result = {}
    if spec and await permitted():
        state = "unknown"
        task = asyncio.create_task(
            agent_runners.execute(
                attempt.runner,
                spec,
                log,
                AgentRequest(
                    attempt.id,
                    attempt.package["task"],
                    attempt.package["input"],
                    on_local_stop=stopped,
                    release_input=release_input,
                ),
            )
        )
        try:
            while not task.done():
                if not await permitted():
                    task.cancel()
                    break
                await asyncio.wait({task}, timeout=1)
            if not task.cancelled():
                result = await task
                state = "returned"
        except asyncio.CancelledError:
            if not task.cancelled() or asyncio.current_task().cancelling():
                raise
        except Exception:
            state = "unknown"
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    async with session_scope() as db:
        w = await db.get(WorkRow, wid, with_for_update=True)
        a = await db.get(WorkAttempt, attempt.id)
        now = clock()
        if w.state == "forgotten":
            a.state = "discarded"
            return
        if state == "cancelled":
            # No launch occurred. Only a started dispatch can have an unknown outcome.
            a.state = "cancelled"
        elif withheld:
            a.state = "cancelled" if local_stopped else "stop_unconfirmed"
            a.receipt = {**a.receipt, "input_withheld": True}
        elif not await same_request(db, w, a):
            if state == "returned":
                a.state = "discarded"
            else:
                a.state = "unknown" if local_stopped else "stop_unconfirmed"
        elif state == "returned":
            a.state = state
            a.receipt = {**a.receipt, **result, "digest": digest(result["report"])}
        else:
            a.state = "failed" if a.receipt.get("native") in {"interrupted", "failed"} else state
        if state == "unknown":
            a.receipt = {**a.receipt, "local_stopped": local_stopped}
        wake(db, w, a, now)
