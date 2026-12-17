"""An appointment's due date comes from the live record, even after a change."""

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.domains.goals.service import GoalsService
from ling.domains.memory.gist_store import projections_current, uses_projection
from ling.infra.db import session_scope
from ling.infra.models import CommitmentRow, Message, utcnow
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_retrieval import render
from tests.integration.test_memory_gists import Router, latest, submit
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
ORIGINAL = "说好周六下午三点一起挑相片。台灯底下放着紫色便签。"
CHANGE = "改成周日下午四点，周六取消。"
QUESTION = "最后约好什么时候挑相片？"
STALE = "对方提到要在周六一起挑相片。"


async def prepare(env: TestEnv):
    await _publish(env, {"memory": {"gist_mode": "active"}})
    window = await _new_session(env)
    for text in (ORIGINAL, CHANGE):
        await submit(env, window, text)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
        original = (await db.scalars(select(Message).where(
            Message.window_id == window, Message.text == ORIGINAL,
        ))).one()
    return window, original.id


async def register(env: TestEnv, window: str, original: str) -> str:
    now = utcnow().astimezone(ZoneInfo("Asia/Shanghai"))
    saturday = (now + timedelta(days=7 + (5 - now.weekday()) % 7)).replace(
        hour=15, minute=0, second=0, microsecond=0,
    )
    async with session_scope() as db:
        view = await GoalsService(db).create_commitment(
            subject_id=env.subject_id, text=ORIGINAL, window_id=window,
            due_at=saturday, user_message_id=original,
        )
    return view.commitment_id


async def valid(env: TestEnv, window: str, sources: set[str]) -> bool:
    assert uses_projection(sources)
    async with session_scope() as db:
        return await projections_current(
            db, sources=sources, subject_id=env.subject_id, window_id=window,
        )


async def test_current_due_time_wins_over_drafts_and_a_changed_record(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = logged_in
    window, original = await prepare(env)
    proposal, prompt = await render(env, window, QUESTION)
    assert not proposal.meta.get("plan_candidate_ids") and "16:00" not in prompt
    router = Router()
    router.result = {"events": [{
        "previous": None, "title": {"text": "选照片", "refs": ["a"]},
        "gist": [{"text": STALE, "refs": ["a"]}], "detail": None,
    }]}
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        await worker.handle_memory_gist(await latest())
    story, prompt = await render(env, window, "还记得一起挑相片吗？")
    assert story.memory_ids and STALE in prompt and "待履行" not in prompt
    ident = await register(env, window, original)
    first, prompt = await render(env, window, QUESTION)
    assert first.memory_ids == [ident] and "周六" in prompt and "15:00" in prompt
    assert STALE not in prompt and "紫色便签" not in prompt
    assert await valid(env, window, first.context_sources)
    async with session_scope() as db:
        row = await db.get(CommitmentRow, ident)
        await GoalsService(db).reschedule(ident, row.due_at + timedelta(days=1, hours=1))
    assert not await valid(env, window, first.context_sources)
    revised, prompt = await render(env, window, QUESTION)
    assert revised.memory_ids == [ident] and "周日" in prompt and "16:00" in prompt
    assert "周六" in prompt and "已失效" in prompt and "15:00" not in prompt and STALE not in prompt
    assert await valid(env, window, revised.context_sources)
    async with session_scope() as db:
        await GoalsService(db).cancel(ident, subject_id=env.subject_id)
    assert not await valid(env, window, revised.context_sources)
    cancelled, prompt = await render(env, window, QUESTION)
    assert "已取消" in prompt and "待履行" not in prompt and "16:00" not in prompt
    assert cancelled.memory_ids == [ident] and await valid(env, window, cancelled.context_sources)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.id == original).values(memory_hidden_at=utcnow()))
    assert not await valid(env, window, cancelled.context_sources)
    hidden, prompt = await render(env, window, QUESTION)
    assert not hidden.memory_ids and "已取消" not in prompt and STALE not in prompt


async def test_plan_sources_cannot_be_reused_or_retargeted(logged_in: TestEnv) -> None:
    env = logged_in
    window, original = await prepare(env)
    ident = await register(env, window, original)
    other = await _new_session(env)
    result, prompt = await render(env, window, "之前挑相片的约定还有吗？")
    assert ident in result.memory_ids and "15:00" in prompt and "紫色便签" not in prompt
    assert await valid(env, window, result.context_sources)
    assert not await valid(env, other, result.context_sources)
    for target, query in (
        (other, QUESTION), (window, "最后约好什么时候挑书架？"), (window, "相片好看"),
        (window, "不用告诉我挑相片约的是几点。"), (window, "我们的约定是什么？"),
        (window, "我记得要挑相片。书架约好了什么时候送？"),
    ):
        wrong, prompt = await render(env, target, query)
        assert ident not in wrong.memory_ids and "15:00" not in prompt and "紫色便签" not in prompt


async def test_sent_does_not_establish_delivery_or_execution(logged_in: TestEnv) -> None:
    window, original = await prepare(logged_in)
    ident = await register(logged_in, window, original)
    async with session_scope() as db:
        await GoalsService(db).mark_delivery(ident, operation_id="test-op", delivery_state="sent")
    sent, prompt = await render(logged_in, window, QUESTION)
    assert "提醒已发送" in prompt and "提醒已送达" not in prompt and "履行待核实" in prompt
    assert await valid(logged_in, window, sent.context_sources)
    async with session_scope() as db:
        await GoalsService(db).mark_delivery(ident, operation_id="test-op", delivery_state="delivered")
    assert not await valid(logged_in, window, sent.context_sources)
    received, prompt = await render(logged_in, window, QUESTION)
    assert "提醒已送达" in prompt and "履行待核实" in prompt and "已履行" not in prompt
    assert await valid(logged_in, window, received.context_sources)


def test_existing_appointment_survives_upgrade_without_inventing_a_previous_date() -> None:
    import asyncio

    from tests.integration.test_migrations import (
        _current_version,
        _execute,
        _fetch,
        _run_alembic,
        _temporary_database,
    )

    before, after = "0150_video_receipts", "0151_gist_plan_time"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, before)
        asyncio.run(_execute(url, """
            INSERT INTO commitments
                (id, actor_id, subject_id, text, due_at, timezone, state, source_event_ids, created_at, updated_at)
            VALUES ('c', 'a', 's', '一起挑相片', now(), 'Asia/Shanghai', 'active', '[]', now(), now())
        """))
        _run_alembic("upgrade", url, after)
        assert asyncio.run(_fetch(url, "SELECT text, previous_due_at FROM commitments")) == [("一起挑相片", None)]
        _run_alembic("downgrade", url, before)
        assert asyncio.run(_fetch(url, "SELECT text FROM commitments")) == [("一起挑相片",)]
        _run_alembic("upgrade", url, after)
        asyncio.run(_execute(url, "UPDATE commitments SET previous_due_at = due_at - interval '1 day'"))
        with pytest.raises(RuntimeError, match="改期记录"):
            _run_alembic("downgrade", url, before)
        assert _current_version(url) == after
        assert asyncio.run(_fetch(url, "SELECT previous_due_at < due_at FROM commitments")) == [(True,)]
