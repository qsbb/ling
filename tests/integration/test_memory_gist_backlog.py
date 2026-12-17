"""A history page only releases its final batch versions into the worker queue."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.memory import gist_history
from ling.domains.memory.gist_store import MAX_MESSAGES, TOPIC
from ling.infra.db import session_scope
from ling.infra.models import MemoryEpisode, MemoryGistBatch, Message, OutboxEvent, utcnow
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web


async def history_rows(env: TestEnv, count: int) -> dict[str, str]:
    windows = [await _new_session(env), await _new_session(env)]
    await _publish(env, {"memory": {"gist_mode": "active"}})
    start = utcnow() - timedelta(days=7)
    rows = {}
    async with session_scope() as db:
        for sequence in range(1, count + 1):
            # Adjacent messages have equal timestamps, in two different windows.
            window = windows[sequence % len(windows)]
            mid, tid = f"old_{sequence:06d}", f"then_{sequence:06d}"
            moment = start + timedelta(seconds=sequence // 4)
            rows[mid] = window
            db.add(Message(
                id=mid, role="user", sequence=sequence, window_id=window, turn_id=tid,
                text=f"今天在窗边又画了一次街角。第{sequence}幅。", created_at=moment,
            ))
            db.add(MemoryEpisode(
                id="ep_" + mid, subject_id=env.subject_id, window_id=window, turn_id=tid,
                source_message_id=mid, summary="画街角", source_visibility="subject_private",
                visibility="subject_private", origin="user_statement", occurred_at=moment,
            ))
    return rows


@pytest.mark.parametrize("action", ["history", "start"])
async def test_one_job_per_completed_slice_even_when_workers_overlap(logged_in: TestEnv, action: str) -> None:
    client = logged_in.client
    one_shot = action == "history"
    count = gist_history.PAGE if one_shot else gist_history.PAGE * 2 + 1
    originals = await history_rows(logged_in, count)
    if one_shot:
        page = await client.post(BASE + "/refresh", json={"action": "history"})
        assert page.status_code == 200 and page.json()["queued"] == count
    else:
        scan = (await client.post(BASE + "/history", json={"action": "start"})).json()
        for step in range((count + gist_history.PAGE - 1) // gist_history.PAGE):
            payload = {"sweep": scan["run"], "step": step}
            await asyncio.gather(worker.handle_memory_gist(payload), worker.handle_memory_gist(payload))
        state = (await client.get(BASE + "/history")).json()
        assert state["state"] == "complete" and state["queued"] == count and not state["skipped"]

    async with session_scope() as db:
        batches = list(await db.scalars(select(MemoryGistBatch)))
        assert sum(len(batch.message_ids) for batch in batches) == count
        assert all(0 < len(batch.message_ids) <= MAX_MESSAGES for batch in batches)
        assert {mid: batch.window_id for batch in batches for mid in batch.message_ids} == originals
        jobs = list(await db.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.topic == TOPIC, OutboxEvent.payload["batch_id"].as_string().is_not(None),
        )))
        assert sorted((job["batch_id"], job["version"]) for job in jobs) == sorted(
            (batch.id, batch.version) for batch in batches
        )
