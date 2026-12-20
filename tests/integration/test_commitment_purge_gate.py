"""来源承诺必须在主体锁内读取本事务的清除状态。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, null, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.goals.service import GoalsService
from ling.domains.memory import purge
from ling.infra import memory_privacy
from ling.infra.db import get_session_factory, independent_session_scope, session_scope
from ling.infra.models import CommitmentRow, MemoryPurgeTombstone, Message, Turn, Window, utcnow
from tests.integration.conftest import TestEnv


async def _conversation(env: TestEnv) -> datetime:
    created = utcnow()
    async with session_scope() as session:
        session.add(Window(
            id="private", subject_id=env.subject_id, actor_id=env.settings.actor_id,
            persona_id=env.settings.persona_id,
        ))
        await session.flush()
        session.add(Turn(id="turn", client_turn_id="client", window_id="private", state="completed"))
        for sequence, role in enumerate(("user", "actor"), 1):
            session.add(Message(
                id=role, role=role, sender_subject_id=env.subject_id if role == "user" else None,
                window_id="private", turn_id="turn", text="记得带伞", created_at=created,
                sequence=sequence,
            ))
    return created


async def _from_user(session: AsyncSession, env: TestEnv) -> str:
    view = await GoalsService(session, actor_id=env.settings.actor_id).create_commitment(
        subject_id=env.subject_id, text="出门带伞", due_at=utcnow() + timedelta(hours=1),
        window_id="private", user_message_id="user",
    )
    return view.commitment_id


async def _sources() -> dict[str, list[str]]:
    async with independent_session_scope() as session:
        return {row.id: row.source_event_ids for row in await session.scalars(select(CommitmentRow))}


@pytest.mark.parametrize(
    ("state", "offset", "allowed"),
    [("pending", -1, False), ("running", -1, False), ("failed", -1, False),
     ("done", -1, True), ("done", 0, False), ("done", 1, False)],
)
async def test_origin_and_open_purge_are_separate_checks(
    logged_in: TestEnv, state: str, offset: int, allowed: bool,
) -> None:
    created = await _conversation(logged_in)
    async with session_scope() as session:
        session.add_all([
            MemoryPurgeTombstone(
                id="own", subject_id=logged_in.subject_id, generation=1, state=state,
                requested_at=created + timedelta(seconds=offset),
            ),
            MemoryPurgeTombstone(id="other", subject_id="other", generation=1, state="failed"),
        ])
        await session.flush()
        assert await purge.has_open_purge(session, subject_id=logged_in.subject_id) is (state != "done")
        assert await purge.open_purge_subjects(session, subject_ids=[logged_in.subject_id, "other"]) == (
            {"other"} if state == "done" else {"other", logged_in.subject_id}
        )
    response = await logged_in.client.post("/v1/commitments", json={
        "text": "记得带伞", "due_at": (utcnow() + timedelta(hours=1)).isoformat(),
        "window_id": "private", "source_event_ids": ["message:actor"],
    })
    assert response.status_code == (200 if allowed else 422), response.text
    assert await _sources() == ({response.json()["commitment_id"]: ["message:actor"]} if allowed else {})


async def test_uncommitted_cleanup_and_shared_rule(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = await _conversation(logged_in) - timedelta(seconds=1)
    async with session_scope() as session:
        await purge.request_purge(session, subject_id=logged_in.subject_id, now=before)
        with pytest.raises(ValueError, match="可用的原始发言"):
            await _from_user(session, logged_in)
        # 仅改变权威判据，复制了一份状态列表的调用者不应通过。
        monkeypatch.setattr(memory_privacy, "OPEN_PURGE_STATES", ("failed",))
        assert not await purge.has_open_purge(session, subject_id=logged_in.subject_id)
        created = await _from_user(session, logged_in)
        assert await _sources() == {}
    assert await _sources() == {created: ["turn:turn", "message:user"]}


@pytest.mark.parametrize("missing", [False, True], ids=["exception", "no-answer"])
async def test_unavailable_ledger_does_not_authorize_a_source_or_block_unrelated_work(
    logged_in: TestEnv, missing: bool,
) -> None:
    await _conversation(logged_in)

    def fail_read(state):
        if state.is_select and "memory_purge_tombstones.state" in str(state.statement):
            if missing:
                return state.session.execute(select(null()))
            raise RuntimeError("清除状态不可读")

    async with session_scope() as session:
        event.listen(session.sync_session, "do_orm_execute", fail_read)
        with pytest.raises(RuntimeError, match="清除状态"):
            await _from_user(session, logged_in)
        goals = GoalsService(session)
        assert (await goals.create_goal(title="整理书桌")).title == "整理书桌"
        plain = await goals.create_commitment(
            subject_id=logged_in.subject_id, text="整理书桌", due_at=utcnow() + timedelta(hours=1),
        )
    assert await _sources() == {plain.commitment_id: []}


@pytest.mark.parametrize("commit", [True, False])
async def test_wait_for_purge_writer_before_registering(logged_in: TestEnv, commit: bool) -> None:
    before = await _conversation(logged_in) - timedelta(seconds=1)
    factory = get_session_factory()
    async with factory() as writer, session_scope() as reader:
        await purge.request_purge(writer, subject_id=logged_in.subject_id, now=before)
        pid = await reader.scalar(text("SELECT pg_backend_pid()"))
        waiter = asyncio.create_task(_from_user(reader, logged_in))
        try:
            async with asyncio.timeout(10):
                while not await writer.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid},
                ):
                    assert not waiter.done(), "登记承诺没有等到清除请求释放主体锁"
                    await asyncio.sleep(0.01)
                if commit:
                    await writer.commit()
                    with pytest.raises(ValueError, match="可用的原始发言"):
                        await waiter
                    expected = {}
                else:
                    await writer.rollback()
                    expected = {await waiter: ["turn:turn", "message:user"]}
        finally:
            if not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
    assert await _sources() == expected
