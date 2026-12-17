"""Consolidate one private slice outside the interactive turn and database transaction."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.gist_proposal import (
    COMPACT,
    PROMPT,
    compact_part,
    needs_compaction,
    validate_proposal,
)
from ling.domains.memory.gist_store import TOPIC, apply_proposal, materials
from ling.domains.memory.purge import claim_still_valid
from ling.infra.db import session_scope
from ling.infra.gist_privacy import available_batch
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import Message, Subject, Window
from ling.kernel import behavior, reflection
from ling.kernel.gist_metrics import GistAttempt
from ling.models.router import ModelRouter, RequestWithdrawn
from ling.ports.config import ConfigReader
from ling.settings.window_policy import lock_dialogue_config


async def run(
    payload: dict, router: ModelRouter | None, config: Callable[[AsyncSession], ConfigReader],
    *, connector_for_window: Callable[[Window], Awaitable[object]] | None = None,
) -> None:
    attempt = GistAttempt()
    try:
        await _run(payload, router, config, connector_for_window=connector_for_window, attempt=attempt)
    except RequestWithdrawn:
        attempt.outcome, attempt.code = "denied", "withdrawn"
    except Exception:
        attempt.outcome = "failed"
        if attempt.code in {"stale", "stored", "empty", "recent", "discarded"}:
            attempt.code = "storage_error"
        raise
    finally:
        attempt.emit()


async def _run(
    payload: dict, router: ModelRouter | None, config: Callable[[AsyncSession], ConfigReader],
    *, connector_for_window: Callable[[Window], Awaitable[object]] | None, attempt: GistAttempt,
) -> None:
    lease = reflection.active_lease.get()
    if "period" in payload:
        from ling.kernel import gist_period

        attempt.stage = "period"
        await gist_period.run(payload, router, config, attempt=attempt)
        return
    if "sweep" in payload:
        from ling.domains.memory.gist_history import advance

        attempt.stage = "sweep"
        async with session_scope() as db:
            if await claim_still_valid(db) and (not lease or await lease.valid(db, topic=TOPIC)):
                added = await advance(db, payload, (await config(db).effective()).memory)
                if added is not None:
                    attempt.complete(added, "page")
        return
    candidate = select(Batch).where(
        Batch.id == payload["batch_id"], Batch.version == payload["version"],
        Batch.processed < Batch.version, Batch.sealed.is_(False),
    )
    async with session_scope() as db:
        cfg = await config(db).effective()
        origin = await db.scalar(candidate.with_only_columns(Batch.window_id))
        if not origin:
            return
        window = await db.get_one(Window, origin)
        group = window.visibility == "group_scope"

        async def pending(session: AsyncSession):
            ids = None
            if group:
                from ling.kernel.group_history import verified_history

                target = await session.get_one(Window, origin, populate_existing=True)
                access = await verified_history(
                    session, window=target, window_ref=target.platform_reference,
                    connector=await connector_for_window(target) if connector_for_window else None,
                    policy=cfg.memory,
                )
                ids = access.source_ids if access else frozenset()
            return candidate.where(available_batch(
                ready=False, retention_days=cfg.memory.max_retention_days, group_sources=ids,
            ))

        batch = await db.scalar(await pending(db))
        if not batch or not await claim_still_valid(db):
            attempt.outcome, attempt.code = "denied", "unavailable"
            return
        attempt.stage = batch.kind
        if lease and not await lease.valid(db, topic=TOPIC, lock=False):
            return
        if not cfg.memory.can_consolidate:
            attempt.code = "disabled"
            return
        if not router or not cfg.resolve_profile("memory.extract").usable:
            attempt.code = "model_unavailable"
            raise RuntimeError("记忆整理模型未就绪")
        subject, window_id = batch.subject_id, batch.window_id
        messages, previous = await materials(db, batch)
        persona = await reflection.reflection_persona(db, batch.persona_id, group=group)
        observation: dict = {
            "persona": persona,
            "messages": [
                {"id": k, "role": m.role, "text": m.text, "speaker": "对方" if m.role == "user" else "角色本人"}
                for k, m in messages.items()
            ],
            "previous": [
                {"id": k, "title": e.title, "gist": e.gist, "detail": e.detail}
                for k, e in previous.items()
            ],
        }
        if group:
            observation["audience"] = "这些发言来自同一位群成员，仅概括其在本群说过的事，不推测身份或私下偏好。"
        inputs = {k: m.text for k, m in messages.items()}
        ids = {k: m.id for k, m in messages.items()}
        old = {k: e.id for k, e in previous.items()}

    async def recheck() -> None:
        # No lock is held while waiting for the model. Reopen a short read
        # transaction after a quota wait or before submitting a second request.
        async with session_scope() as db:
            if not await claim_still_valid(db) or lease and not await lease.valid(db, topic=TOPIC, lock=False):
                raise RequestWithdrawn
            current = await config(db).effective()
            if not current.memory.can_consolidate or not await db.scalar(await pending(db)):
                raise RequestWithdrawn
            if current.revision != cfg.revision or persona != await reflection.reflection_persona(
                db, batch.persona_id, group=group,
            ):
                raise RuntimeError("记忆整理配置已变更")

    attempt.begin("propose")
    output = await behavior.request_behavior(
        router, cfg, profile="memory.extract", prompt=PROMPT, observation=observation,
        require_stop=True, allow_fallback=False, limit=8192, timeout=60, recheck_authorization=recheck,
        observe=attempt.observe, on_failure=attempt.failed,
    )
    try:
        proposal = validate_proposal(output, inputs, set(previous), before_compaction=True)
        events = []
        for event in proposal.events:
            if needs_compaction(event, inputs):
                # One candidate per request. A compact response cannot clear the recent topic
                # or silently take credit for a different event in the same slice.
                await recheck()
                refs = {k for p in [event.title, *event.gist] for k in p.refs}
                failed: list[str] = []
                attempt.begin("compact")
                compact = await behavior.request_behavior(
                    router, cfg, profile="memory.extract", prompt=COMPACT, require_stop=True,
                    observation={
                        "persona": persona, "topic": event.title.text,
                        "draft": [part.text for part in event.gist],
                        "messages": [m for m in observation["messages"] if m["id"] in refs],
                    },
                    on_failure=failed.append, limit=4096, timeout=40, allow_fallback=False,
                    recheck_authorization=recheck, observe=attempt.observe,
                )
                if failed:
                    attempt.failed(failed[-1])
                    raise RuntimeError("经历压缩未完成")
                part = compact_part(compact, refs)
                if part is None:
                    continue
                event.gist = [part]
                if needs_compaction(event, inputs):
                    raise ValueError("unusable compressed recollection")
            events.append(event)
        proposal.events = events
        validate_proposal(proposal.model_dump(exclude_unset=True), inputs, set(previous))
    except ValueError:
        if attempt.code in {"propose", "compact", "repair"}:
            attempt.code = "invalid_output"
        # Do not put pydantic errors containing conversation text into the outbox.
        raise RuntimeError("经历提案未通过校验") from None

    attempt.code = "stale"
    async with session_scope() as db:
        await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
        await db.scalar(select(Window.id).where(Window.id == window_id).with_for_update())
        await lock_dialogue_config(db)
        if not await claim_still_valid(db) or lease and not await lease.valid(db, topic=TOPIC):
            return
        await db.execute(select(Message.id).where(Message.id.in_(ids.values())).order_by(Message.id).with_for_update())
        live = await db.scalar((await pending(db)).with_for_update())
        if not live:
            return
        current = await config(db).effective()
        if not current.memory.can_consolidate:
            return
        if current.revision != cfg.revision or persona != await reflection.reflection_persona(
            db, live.persona_id, group=group,
        ):
            raise RuntimeError("记忆整理配置已变更")
        messages, previous = await materials(db, live)
        if ids != {k: m.id for k, m in messages.items()} or old != {k: e.id for k, e in previous.items()}:
            return
        await apply_proposal(db, live, proposal, messages, previous)
    attempt.complete(len(proposal.events), (
        "stored" if proposal.events else "discarded" if proposal.discard else "recent" if proposal.recent else "empty"
    ))
