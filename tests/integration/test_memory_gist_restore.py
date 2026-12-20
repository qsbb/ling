"""Replay only content-free decisions into a fabricated older database snapshot."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select

from ling import worker
from ling.domains.memory.gist_decisions import Decision
from ling.domains.memory.restore_privacy import ForgetState
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, MemoryGistDecision
from ling.kernel.restore_privacy import replay_forgetting
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gists import GIST, RAW, Router, latest, proposal, start

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("action", ["remove", "mute", "correct"])
async def test_previous_revision_stays_invalid_after_restore(logged_in: TestEnv, monkeypatch, action: str):
    client = logged_in.client
    await start(logged_in)
    router = Router()
    sibling = proposal("那天为看街灯下班绕了路。")["events"][0]
    sibling["title"]["text"] = "下班绕路"
    router.result["events"].append(sibling)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        old = (await db.scalars(select(MemoryGist).where(MemoryGist.gist == GIST))).one()
    path = f"{BASE}/{old.id}"
    data = {"revision": 1, "action": action}
    if action == "remove":
        data["ticket"] = (await client.post(path + "/impact", json=data)).json()["ticket"]
    if action == "correct":
        data.update(title="雨后的灯", gist="还记得书店街上的灯影。")
    assert (await client.post(path, json=data)).status_code == 200
    async with session_scope() as db:
        marker = Decision.model_validate(await db.get_one(MemoryGistDecision, old.id))
        state = ForgetState(decisions=[marker])
        assert RAW not in state.model_dump_json() and GIST not in state.model_dump_json()
        # Replaying over the new version leaves a legitimate user correction intact.
        await replay_forgetting(db, state)
        if action == "correct":
            assert (await db.get_one(MemoryGist, old.id)).gist == data["gist"]

    async with session_scope() as db:
        batch = await db.get_one(MemoryGistBatch, old.batch_id)
        batch.version = batch.processed = 1
        batch.sealed = False
        await db.execute(delete(MemoryGistDecision))
        await db.merge(old)
    assert (await client.get(path + "?revision=1")).json()["gist"] == GIST
    for _ in range(2):
        async with session_scope() as db:
            await replay_forgetting(db, ForgetState.model_validate_json(state.model_dump_json()))
            assert (await db.get_one(MemoryGistBatch, old.batch_id)).version == 2
            restored = await db.get(MemoryGist, old.id)
            if action == "mute":
                assert restored is not None and restored.muted
            else:
                assert restored is None
            assert await db.scalar(select(MemoryGist.id).where(MemoryGist.title == "下班绕路"))
    # Even if all derived tables are rebuilt, the original cannot recreate the withdrawn event.
    async with session_scope() as db:
        await db.execute(delete(MemoryGistBatch))
    assert (await client.get(BASE + "/history")).json()["eligible"] == 0
    assert (await client.post(BASE + "/refresh", json={"action": "history"})).json() == {"queued": 0}
    assert RAW in (await client.get("/v1/memory?view=library&records=true")).text
