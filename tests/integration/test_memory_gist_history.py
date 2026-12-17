"""History admission must match the queue before pagination and expose no hidden counts."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from ling import worker
from ling.domains.memory import gist_history
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, MemoryEpisode, MemoryGistBatch, Message, utcnow
from tests.integration.test_independent_activity import _base
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gists import RAW, start, submit
from tests.integration.test_memory_policy import _publish

pytestmark = pytest.mark.w0_web


async def test_preview_and_scan_admit_only_readable_originals(logged_in, monkeypatch):
    client = logged_in.client
    window = await start(logged_in, mode="off")
    for m in ("同一个人再说起过去的事。", "由工具复述的旧事。", "没有完整索引的发言。", RAW):
        await submit(logged_in, window, m)
    async with session_scope() as db:
        messages = (await db.scalars(select(Message).where(
            Message.window_id == window, Message.role == "user",
        ).order_by(Message.sequence))).all()
        messages[1].context_sources = [f"message:{messages[0].id}"]
        messages[2].origin = "model_inference"
        await db.execute(delete(MemoryEpisode).where(MemoryEpisode.source_message_id == messages[3].id))
        expected = [messages[0].id, messages[4].id]
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    path = BASE + "/history"
    result = await client.get(path)
    assert RAW not in result.text and result.json()["eligible"] == 2
    assert result.json()["excluded"] == {"indirect": 2, "no_index": 1}
    monkeypatch.setattr(gist_history, "PAGE", 1)
    job = (await client.post(path, json={"action": "start"})).json()
    await worker.handle_memory_gist({"sweep": job["run"], "step": 0})
    # A live append does not change this scan's inclusive upper limit.
    await submit(logged_in, window, "这是新说的另一件事。")
    await worker.handle_memory_gist({"sweep": job["run"], "step": 1})
    final = (await client.get(path)).json()
    assert final["state"] == "complete" and final["queued"] == 2 and final["eligible"] == 0
    assert final["skipped"] == 0 and final["excluded"] == result.json()["excluded"]
    async with session_scope() as db:
        batches = (await db.scalars(select(MemoryGistBatch))).all()
        history, = [b for b in batches if b.kind == "history"]
        assert history.message_ids == expected
        assert any(b.kind == "live" for b in batches)
    assert (await client.post(BASE + "/refresh", json={"action": "history"})).json()["queued"] == 0


async def test_revoking_the_inbox_binding_hides_even_preview_counts(logged_in, monkeypatch):
    _, window = await _base(logged_in, monkeypatch)
    client = logged_in.client
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    path = BASE + "/history"
    visible = (await client.get(path)).json()
    assert visible["eligible"] == 1
    job = (await client.post(path, json={"action": "start"})).json()
    async with session_scope() as db:
        accounts = list(await db.scalars(select(ActorAccount).where(
            ActorAccount.subject_id == logged_in.subject_id,
        )))
        assert accounts
        for account in accounts:
            account.revoked_at = utcnow() - timedelta(seconds=1)
    preview = (await client.get(path)).json()
    assert preview["eligible"] == 0 and not preview["excluded"]
    await worker.handle_memory_gist({"sweep": job["run"], "step": 0})
    final = (await client.get(path)).json()
    assert final["queued"] == final["skipped"] == 0 and final["state"] == "complete"
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryGistBatch.id).where(MemoryGistBatch.window_id == window))
