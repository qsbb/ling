"""Observe what reaches the model after a wait and what reaches diagnostics after a commit."""

from __future__ import annotations

import json
import logging

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, Message, utcnow
from ling.models.router import StreamOutcome
from ling.ops.event_archive import ArchiveHandler
from ling.ports.model import ModelChunk, Usage
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_periods import _two_batches
from tests.integration.test_memory_gists import GIST, RAW, TITLE, Router, latest, proposal, start

pytestmark = pytest.mark.w0_web


@pytest.fixture
def attempts():
    handler = ArchiveHandler("worker")
    logger = logging.getLogger("ling.diagnostics")
    logger.addHandler(handler)
    try:
        yield lambda: [item["payload"] for item in handler.queue if item["payload"].get("action") == "gist_consolidate"]
        assert not handler.lost
        for content in (RAW, TITLE, GIST):
            assert content not in repr(handler.queue)
    finally:
        logger.removeHandler(handler)


@pytest.mark.parametrize("stage", ["live", "compact", "period"])
@pytest.mark.parametrize("withdraw", [False, True])
async def test_recheck_before_model_after_wait(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, attempts, stage: str, withdraw: bool,
) -> None:
    if stage == "period":
        _, task = await _two_batches(logged_in, Router(), monkeypatch)
    else:
        await start(logged_in)
        task = await latest()
    sent = []

    class WaitingRouter:
        async def stream(self, config, *, profile, messages, **kwargs):
            payload = json.loads(messages[1].content)
            kind = "compact" if "draft" in payload else "period" if "experiences" in payload else "live"
            if kind == stage and withdraw:
                async with session_scope() as db:
                    row = await db.execute(update(Message).where(Message.text == RAW).values(retracted_at=utcnow()))
                    assert row.rowcount == 1
            if check := kwargs.get("recheck_authorization"):
                await check()
            sent.append(kind)
            if kind == "period":
                result = {"memories": [{"kind": "impression", "title": "夜里走过的街道",
                                       "gist": "那阵子常提起夜路。", "refs": ["e0", "e1"]}]}
            elif kind == "compact":
                result = {"回忆": GIST, "依据": ["a"]}
            elif stage == "compact":
                result = proposal("花了二十分钟去看路灯。")
            else:
                result = proposal()
            yield ModelChunk(delta=json.dumps(result, ensure_ascii=False)), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", WaitingRouter())
    await worker.handle_memory_gist(task)
    assert sent == (["live"] if stage == "compact" else []) + ([] if withdraw else [stage])
    async with session_scope() as db:
        statement = select(MemoryGist.id).join(MemoryGistBatch, MemoryGist.batch_id == MemoryGistBatch.id)
        if stage == "period":
            statement = statement.where(MemoryGistBatch.kind == "period")
        assert bool(await db.scalar(statement)) is not withdraw
    observed = attempts()[-1]
    assert observed["outcome"] == ("denied" if withdraw else "succeeded")
    assert observed["stage"] == ("period" if stage == "period" else "live")
    assert observed["model_requests"] == (2 if stage == "compact" else 1)
    assert observed["usage_reports"] == 0 and "prompt_tokens" not in observed
    assert observed["owner_only"] is True


async def test_attempt_distinguishes_invalid_empty_and_stale(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, attempts,
) -> None:
    await start(logged_in, "shadow")
    task = await latest()

    class MeasuredRouter(Router):
        async def stream(self, *args, **kwargs):
            async for chunk, outcome in super().stream(*args, **kwargs):
                outcome.usage = Usage(prompt_tokens=137, completion_tokens=11, total_tokens=148)
                yield chunk, outcome

    router = MeasuredRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    router.result = proposal()
    router.result["events"][0]["title"]["refs"] = ["missing"]
    with pytest.raises(RuntimeError, match="校验"):
        await worker.handle_memory_gist(task)
    router.result = {"events": [], "recent": None}
    await worker.handle_memory_gist(task)
    await worker.handle_memory_gist(task)
    rejected, empty, stale = attempts()
    assert (rejected["outcome"], rejected["code"]) == ("failed", "invalid_output")
    assert (empty["outcome"], empty["code"], empty["count"]) == ("succeeded", "empty", 0)
    assert (stale["outcome"], stale["code"], stale["model_requests"]) == ("skipped", "stale", 0)
    for event in (rejected, empty):
        assert event["model_requests"] == event["usage_reports"] == 1
        assert (event["prompt_tokens"], event["completion_tokens"]) == (137, 11)


async def test_live_turn_preserves_actual_selection_counts(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    from ling.infra.models import PromptSnapshot
    from tests.integration.test_memory_gists import submit

    window = await start(logged_in)
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", Router())
        await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    handler = ArchiveHandler("worker")
    logger = logging.getLogger("ling.diagnostics")
    logger.addHandler(handler)
    try:
        question = "还记得旧书店外的路灯吗？"
        await submit(logged_in, window, question)
        async with session_scope() as db:
            turn = await db.scalar(select(Message.turn_id).where(Message.text == question))
            snapshot = (await db.scalars(select(PromptSnapshot).where(PromptSnapshot.turn_id == turn))).one()
        counts = snapshot.payload["context"]
        assert GIST in str(snapshot.payload["messages"]) and RAW not in str(snapshot.payload["messages"])
        assert counts["gist_candidates"] == counts["gist_shortlist"] == counts["gist_selected"] == 1
        assert counts["recent_candidates"] == counts["recent_shortlist"] == counts["recent_selected"] == 0
        record, = [
            item["payload"] for item in handler.queue
            if item["payload"].get("action") == "recall" and item["payload"].get("stage") == "gist"
        ]
        assert record["owner_only"] and GIST not in str(record) and question not in str(record)
        assert record["gist_candidates"] == record["gist_selected"] == 1 and record["recent_selected"] == 0
        assert record["context_chars"] == counts["context_chars"] > len(GIST)
        assert record["history_chars"] == counts["history_chars"] == 0
        assert record["record_chars"] == counts["record_chars"] == 0
    finally:
        logger.removeHandler(handler)
