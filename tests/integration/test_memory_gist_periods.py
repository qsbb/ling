"""Bounded consolidation must neither resurrect prior versions nor stall at an edited period."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, OutboxEvent
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gists import Router, latest, proposal, start, submit

pytestmark = pytest.mark.w0_web


async def _two_batches(env: TestEnv, router: Router, monkeypatch: pytest.MonkeyPatch):
    window = await start(env)
    task = await latest()
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        await worker.handle_memory_gist(task)
    async with session_scope() as db:
        batch = await db.get_one(MemoryGistBatch, task["batch_id"])
        batch.last_at -= timedelta(days=7)
        (await db.scalars(select(MemoryGist))).one().mentioned_at = batch.last_at
    await submit(env, window, "现在不绕路看灯了，晚上常在天桥等末班车。")
    second = await latest()
    router.result = proposal("最近改到天桥等末班车。")
    router.result["events"][0]["title"]["text"] = "桥上的夜色"
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        await worker.handle_memory_gist(second)
    async with session_scope() as db:
        period = (await db.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.payload["period"].as_string().is_not(None),
        ))).one()
    return window, period


@pytest.mark.parametrize("edited", [False, True])
async def test_next_period_preserves_completed_merge(logged_in: TestEnv, monkeypatch, edited):
    router = Router()
    window, first = await _two_batches(logged_in, router, monkeypatch)
    router.result = {"memories": [{
        "kind": "update", "title": "晚上去的地方", "gist": "后来改去桥上等车了。", "refs": ["e0", "e1"],
    }]}
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        await worker.handle_memory_gist(first)
    client = logged_in.client
    earlier, = (await client.get(BASE)).json()["items"]
    assert earlier["relation"] == "update"
    if edited:
        check = await client.post(f"{BASE}/{earlier['id']}", json={
            "revision": earlier["revision"], "action": "correct", "title": "后来的夜路",
            "gist": "后来夜里都走天桥那条路了。",
        })
        assert check.status_code == 200, check.text
    for raw, gist in (
        ("前天在窗台放了结实的花盆，打算种薄荷。", "在窗台准备种点薄荷。"),
        ("薄荷好像抽芽了，早上换了一个透气的陶盆。", "小苗发芽后换了陶盆。"),
    ):
        async with session_scope() as db:
            (await db.scalars(select(MemoryGistBatch).where(
                MemoryGistBatch.kind == "live",
            ).order_by(MemoryGistBatch.last_sequence.desc()))).first().last_at -= timedelta(days=2)
        await submit(logged_in, window, raw)
        current = await latest()
        router.result = proposal(gist)
        router.result["events"][0]["title"]["text"] = "窗台的新绿"
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_MEMORY_ROUTER", router)
            await worker.handle_memory_gist(current)
    later = {"period": current["batch_id"], "version": current["version"]}
    router.result = {"memories": [{
        "kind": "impression", "title": "窗台上的小苗", "gist": "那阵子时不时会聊起养植物。", "refs": ["e0", "e1"],
    }]}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(later)
    assert [r["memory"] for r in router.calls[-1]["experiences"]] == ["在窗台准备种点薄荷。", "小苗发芽后换了陶盆。"]
    previous = len(router.calls)
    await worker.handle_memory_gist(first)
    await worker.handle_memory_gist(later)
    assert len(router.calls) == previous
    items = (await client.get(BASE)).json()["items"]
    assert len(items) == 4
    assert {i["relation"] for i in items if i["kind"] == "period"} == {"update", "impression"}
    assert earlier["id"] in {i["id"] for i in items}


async def test_two_workers_and_intervening_revision(logged_in, monkeypatch):
    started = asyncio.Event()
    resume = asyncio.Event()

    class Blocked(Router):
        async def stream(self, *args, **kwargs):
            started.set()
            await resume.wait()
            async for chunk in super().stream(*args, **kwargs):
                yield chunk

    _, task = await _two_batches(logged_in, Router(), monkeypatch)
    router = Blocked()
    router.result = {"memories": [{
        "kind": "merge", "title": "过去聊过的夜景", "gist": "曾聊起夜里回家的路。", "refs": ["e0", "e1"],
    }]}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    work = asyncio.create_task(worker.handle_memory_gist(task))
    await asyncio.wait_for(started.wait(), 10)
    items = (await logged_in.client.get(BASE)).json()["items"]
    key = items[0]
    try:
        assert (await logged_in.client.post(f"{BASE}/{key['id']}", json={
            "revision": key["revision"], "action": "mute",
        })).status_code == 200
    finally:
        resume.set()
        await work
    assert len(router.calls) == 1
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryGistBatch.id).where(MemoryGistBatch.kind == "period"))
