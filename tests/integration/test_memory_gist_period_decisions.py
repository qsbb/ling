"""A decision about an aggregate cannot depend on the survival of the aggregate."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from ling import worker
from ling.domains.memory.gist_decisions import Decision
from ling.domains.memory.gist_store import projections_current
from ling.domains.memory.restore_privacy import ForgetState
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, MemoryGistDecision
from ling.kernel.continuity_sharing import _recollection
from ling.kernel.restore_privacy import replay_forgetting
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gist_periods import _two_batches
from tests.integration.test_memory_gists import GIST, RAW, Router, latest, proposal, submit

pytestmark = pytest.mark.w0_web


async def _three_batches(env, monkeypatch, kind):
    router = Router()
    window, earlier = await _two_batches(env, router, monkeypatch)
    async with session_scope() as db:
        second = await db.get_one(MemoryGistBatch, earlier["period"])
        second.last_at -= timedelta(days=2)
        (await db.scalars(select(MemoryGist).where(MemoryGist.batch_id == second.id))).one().mentioned_at = second.last_at
        old = set(await db.scalars(select(MemoryGist.id)))
    await submit(env, window, "我给薄荷换了个浅绿色的陶盆。")
    task = await latest()
    router.result = proposal("薄荷换了新花盆。")
    router.result["events"][0]["title"]["text"] = "窗台上的薄荷"
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        await worker.handle_memory_gist(task)
        router.result = {"memories": [{
            "kind": kind, "title": "夜路", "gist": "晚归时常会聊起街灯或天桥。", "refs": ["e0", "e1"],
        }]}
        await worker.handle_memory_gist({"period": task["batch_id"], "version": task["version"]})
    observations = router.calls[-1]["experiences"]
    assert len(observations) == 3 and observations[-1]["memory"] == "薄荷换了新花盆。"
    rows = (await env.client.get(BASE)).json()["items"]
    period, = [r for r in rows if r["kind"] == "period"]
    independent, = [r for r in rows if r["title"] == "窗台上的薄荷"]
    assert period["source_count"] == 2
    assert old.issubset({r["id"] for r in rows}) == (kind == "impression")
    return window, old, period, independent, earlier


async def _decide(client, item, action):
    url = f"{BASE}/{item['id']}"
    data = {"action": action, "revision": item["revision"]}
    if action == "remove":
        data["ticket"] = (await client.post(url + "/impact", json=data)).json()["ticket"]
    elif action == "correct":
        if item["kind"] == "period":
            data.update(title="回家那条路", gist="后来晚归改在桥边等车了。")
        else:
            data.update(title="新的花盆", gist="给薄荷换了陶盆。")
    result = await client.post(url, json=data)
    assert result.status_code == 200, result.text
    return result.json()["revision"]


@pytest.mark.parametrize(("kind", "action"), [
    ("merge", "remove"), ("update", "correct"), ("impression", "mute"),
])
async def test_period_decision_survives_unrelated_input_change(logged_in, monkeypatch, kind, action):
    client = logged_in.client
    window, old, period, independent, _ = await _three_batches(logged_in, monkeypatch, kind)
    revision = await _decide(client, period, action)
    if action == "correct":
        detail = (await client.get(f"{BASE}/{period['id']}?revision={revision}")).json()
        assert {r["id"] for r in detail["related"]} == old
    fresh = await _decide(client, independent, "correct")
    assert (await client.get(f"{BASE}/{period['id']}?revision={revision}")).status_code == 404
    expected = {independent["id"]} | (old if kind == "impression" else set())
    rows = (await client.get(BASE)).json()["items"]
    assert {row["id"] for row in rows} == expected
    async with session_scope() as db:
        assert set(await db.scalars(_recollection(3650))) == expected
        batch_id = (await db.get_one(MemoryGist, independent["id"])).batch_id
    # Replaying the new job must not show the previously disavowed combination to the model.
    router = Router()
    router.result = {"memories": []}
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        await worker.handle_memory_gist({"period": batch_id, "version": fresh})
    assert not router.calls
    # The decision cannot be a text blacklist.
    await submit(logged_in, window, RAW)
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", Router())
        await worker.handle_memory_gist(await latest())
    current = (await client.get(BASE)).json()["items"]
    assert len(current) == len(expected) + 1
    assert expected.issubset({row["id"] for row in current})


async def test_restore_before_the_aggregate_existed(logged_in, monkeypatch):
    client = logged_in.client
    window, old, period, independent, earlier = await _three_batches(logged_in, monkeypatch, "merge")
    await _decide(client, period, "remove")
    async with session_scope() as db:
        state = ForgetState(decisions=[
            Decision.model_validate(row) for row in await db.scalars(select(MemoryGistDecision))
        ])
        data = state.model_dump_json()
        assert GIST not in data and RAW not in data
        await db.execute(delete(MemoryGistDecision))
        await db.execute(delete(MemoryGistBatch).where(MemoryGistBatch.kind == "period"))
        for batch in await db.scalars(select(MemoryGistBatch)):
            batch.version = batch.processed = 1
            batch.sealed = False
    assert {i["id"] for i in (await client.get(BASE)).json()["items"]} == old | {independent["id"]}
    args = dict(subject_id=logged_in.subject_id, window_id=window, sources={f"gist:{earlier['period']}:1"})
    async with session_scope() as db:
        assert await projections_current(db, **args)
    for _ in range(2):
        async with session_scope() as db:
            await replay_forgetting(db, ForgetState.model_validate_json(data))
            assert not await projections_current(db, **args)
        assert [i["id"] for i in (await client.get(BASE)).json()["items"]] == [independent["id"]]
    async with session_scope() as db:
        await db.execute(delete(MemoryGistBatch))
    assert (await client.get(BASE + "/history")).json()["eligible"] == 1
