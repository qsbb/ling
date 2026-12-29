"""PostgreSQL coverage for incremental summaries and evidence-bound joint extraction."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.domains.memory.extract import ImpressionPick, parse_candidates
from ling.domains.memory.service import ACTOR_IMPRESSION_SLOT
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, MemoryRow, Message, OutboxEvent, WindowContext, utcnow
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_pipeline import _send
from tests.integration.test_window_summary import ORIGINAL, _read, _seed

pytestmark = pytest.mark.w0_web


class Router:
    def __init__(self) -> None:
        self.finish = "stop"
        self.answer = "整理后。" + ORIGINAL
        self.seen: list[str] = []
        self.instructions: list[str] = []
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    async def stream(self, config, *, profile, messages, allow_fallback, **kwargs):
        assert profile == "memory.extract" and not allow_fallback
        self.instructions.append("\n".join(m.content for m in messages if m.role == "system"))
        self.seen.append(messages[-1].content)
        self.started.set()
        await asyncio.wait_for(self.resume.wait(), timeout=10)
        yield ModelChunk(delta=self.answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason=self.finish), StreamOutcome(text=self.answer)


@pytest.fixture
def router(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> Router:
    instance = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", instance)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    return instance


async def test_summary_skips_next_day_until_material_changes(
    router: Router, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = "reflection"
    await _seed(window)
    now = utcnow()
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    counts = await asyncio.gather(*(worker.enqueue_window_summaries() for _ in range(2)))
    assert sum(counts) == 1
    async with session_scope() as session:
        payload = (await session.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.topic == "window.summary",
        ))).one()
    await worker.handle_window_summary(payload)
    assert (await _read(window)).summary == router.answer
    # Any non-summary update also refreshes updated_at. Make sure our next
    # day's control would be eligible for scheduling despite the 24h cutoff.
    now += timedelta(days=1)
    async with session_scope() as session:
        await session.execute(update(WindowContext).values(updated_at=now, topic="新话题"))
        stamp = (await session.scalars(select(IdempotencyKey.result_ref).where(
            IdempotencyKey.key == window,
        ))).one()
        assert stamp and len(stamp) == 64 and "阿岚" not in stamp
    assert await worker.enqueue_window_summaries() == 0
    await worker.handle_window_summary(payload)
    assert router.seen == [ORIGINAL]

    async with session_scope() as session:
        await session.execute(update(WindowContext).values(summary_through_sequence=43, updated_at=now))
    assert await worker.enqueue_window_summaries() == 1
    await worker.handle_window_summary(payload)
    assert router.seen == [ORIGINAL, router.answer]
    replacement = "更正。" + ORIGINAL
    async with session_scope() as session:
        await session.execute(update(WindowContext).values(summary=replacement, updated_at=now))
    await worker.handle_window_summary(payload)
    assert router.seen[-1] == replacement


async def test_inflight_rewrite_never_blocks_or_replaces_correction(router: Router) -> None:
    await _seed("race")
    payload = {"window_id": "race"}
    router.resume.clear()
    original = asyncio.create_task(worker.handle_window_summary(payload))
    correction = "下周三的体检取消了，不用提醒。"
    try:
        await asyncio.wait_for(router.started.wait(), timeout=5)
        await asyncio.wait_for(worker.handle_window_summary(payload), timeout=3)
        async with session_scope() as session:
            await session.execute(update(WindowContext).values(
                summary=correction, updated_at=WindowContext.updated_at,
            ))
    finally:
        router.resume.set()
        await original
    assert (await _read("race")).summary == correction
    assert router.seen == [ORIGINAL]
    router.answer = ""
    await worker.handle_window_summary(payload)
    router.answer = "复查取消。" + correction
    await worker.handle_window_summary(payload)
    assert router.seen == [ORIGINAL, correction, correction]
    assert (await _read("race")).summary == router.answer


async def test_recheck_source_at_same_coverage(logged_in: TestEnv, router: Router) -> None:
    window = (await logged_in.client.post("/v1/sessions", json={"title": "来源"})).json()["session_id"]
    await _send(logged_in.client, window, "我叫阿岚")
    async with session_scope() as session:
        source_id = (await session.scalars(select(Message.id).where(Message.role == "user"))).one()
    await _seed("sources")
    payload = {"window_id": "sources"}
    await worker.handle_window_summary(payload)
    async with session_scope() as session:
        await session.execute(update(WindowContext).where(WindowContext.window_id == "sources").values(
            context_sources=[f"message:{source_id}"],
        ))
    await worker.handle_window_summary(payload)
    assert len(router.seen) == 2
    async with session_scope() as session:
        await session.execute(update(Message).where(Message.id == source_id).values(retracted_at=utcnow()))
        await session.execute(update(WindowContext).where(WindowContext.window_id == "sources").values(
            summary=ORIGINAL,
        ))
    await worker.handle_window_summary(payload)
    assert len(router.seen) == 2
    assert (await _read("sources")).summary == ORIGINAL


FIRST = "我感觉今晚有点冷。"
SECOND = "我觉得你看稿很细心。"


@pytest.mark.parametrize("case", ["pick", "skip", "absent", "single", "undelivered", "group", "withdrawn", "end_turn", "incomplete"])
async def test_one_extraction_two_kinds_of_evidence(logged_in: TestEnv, router: Router, case: str) -> None:
    if case in {"end_turn", "incomplete"}:
        router.finish = case
    window = (await logged_in.client.post("/v1/sessions", json={"title": "一起校稿"})).json()["session_id"]
    await _send(logged_in.client, window, "我喜欢下雨天")
    reply = {"absent": "知道啦。", "single": SECOND}.get(case, FIRST + SECOND)
    async with session_scope() as session:
        packet = (await session.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.topic == "memory.extract",
        ))).one()
        await session.execute(update(Message).where(Message.role == "actor").values(
            text=reply, delivery_confirmed_at=None,
        ))
    packet.update(actor_text=reply, is_group=case == "group", read_confirmed_reply=case == "undelivered")
    pick = '' if case == "skip" else ',{"impression_index":1}'
    router.answer = '[{"slot":"likes","value":"下雨天","attribution":"user"}' + pick + "]"
    if case == "withdrawn":
        router.resume.clear()
    task = asyncio.create_task(worker.handle_memory_extract(packet))
    try:
        await asyncio.wait_for(router.started.wait(), timeout=5)
        if case == "withdrawn":
            async with session_scope() as session:
                await session.execute(update(Message).where(Message.role == "actor").values(recalled_at=utcnow()))
    finally:
        router.resume.set()
        await task
    assert len(router.seen) == 1
    prompt = router.seen[0]
    assert ("impression_index" in prompt) == (case in {"pick", "skip", "withdrawn", "end_turn", "incomplete"})
    assert prompt.count(SECOND) == int(case not in {"absent", "undelivered"})
    async with session_scope() as session:
        rows = list(await session.scalars(select(MemoryRow).where(MemoryRow.turn_id == packet["turn_id"])))
    if case == "incomplete":
        assert not rows
        return
    assert [(row.slot, row.value) for row in rows if row.kind == "assertion"] == [("likes", "下雨天")]
    impressions = [row for row in rows if row.slot == ACTOR_IMPRESSION_SLOT]
    if case in {"pick", "single", "end_turn"}:
        assert len(impressions) == 1
        row = impressions[0]
        assert row.text == SECOND and row.visibility == "window_private" and row.kind == "episode"
        assert f"message:{row.value}" in row.source_event_ids
    else:
        assert impressions == []


def test_impression_pick_requires_one_exact_reference() -> None:
    assert parse_candidates('[{"impression_index":1}]', impression_count=2) == [ImpressionPick(1)]
    for raw in (
        '[{"impression_index":true}]', '[{"impression_index":-1}]', '[{"impression_index":2}]',
        '[{"impression_index":1,"slot":"likes","value":"校稿"}]', 'prefix [{"impression_index":1}]',
    ):
        assert not parse_candidates(raw, impression_count=2)
