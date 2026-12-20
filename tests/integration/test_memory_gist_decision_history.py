"""Changing visibility must not undo a correction when recovering an older database."""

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

UPDATED = "还记得书店街上的灯影。"


async def snapshot() -> tuple[MemoryGistBatch, list[MemoryGist]]:
    async with session_scope() as db:
        return (await db.scalars(select(MemoryGistBatch))).one(), list(await db.scalars(select(MemoryGist)))


async def decisions() -> ForgetState:
    async with session_scope() as db:
        state = ForgetState(decisions=[
            Decision.model_validate(row) for row in await db.scalars(select(MemoryGistDecision))
        ])
        encoded = state.model_dump_json()
        assert all(value not in encoded for value in (GIST, RAW, UPDATED))
        return ForgetState.model_validate_json(encoded)


@pytest.mark.parametrize(("revision", "resume"), [(1, False), (1, True), (2, False), (2, True), (4, True)])
async def test_replay_combines_correction_with_latest_visibility(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, revision: int, resume: bool,
) -> None:
    client = logged_in.client
    await start(logged_in)
    router = Router()
    sibling = proposal("那天为看街灯下班绕了路。")["events"][0]
    sibling["title"]["text"] = "下班绕路"
    router.result["events"].append(sibling)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    snapshots = {1: await snapshot()}
    old, other = sorted(snapshots[1][1], key=lambda item: item.gist != GIST)
    assert old.gist == GIST and other.title == "下班绕路"

    async def act(rev: int, key: str, name: str, **changes: str) -> None:
        response = await client.post(f"{BASE}/{key}", json={"revision": rev, "action": name, **changes})
        assert response.status_code == 200 and response.json()["revision"] == rev + 1

    await act(1, old.id, "correct", title="雨后的灯", gist=UPDATED)
    snapshots[2] = await snapshot()
    await act(2, other.id, "mute")
    await act(3, old.id, "mute")
    snapshots[4] = await snapshot()
    muted = await decisions()
    if resume:
        await act(4, old.id, "resume")
    state = await decisions()
    current = 5 if resume else 4
    url = f"{BASE}/{old.id}"
    live = (await client.get(url, params={"revision": current})).json()
    assert live["gist"] == UPDATED and live["muted"] is not resume

    batch, entries = snapshots[revision]
    assert batch.version == revision
    async with session_scope() as db:
        await db.execute(delete(MemoryGistDecision))
        await db.merge(batch)
        for entry in entries:
            await db.merge(entry)
    original = (await client.get(url, params={"revision": revision})).json()
    assert original["gist"] == (GIST if revision == 1 else UPDATED)
    assert original["muted"] is (revision == 4)
    for replay in (state, state, muted):
        async with session_scope() as db:
            await replay_forgetting(db, replay)
            assert (await db.get_one(MemoryGistBatch, batch.id)).version == current
            assert (await db.get_one(MemoryGist, other.id)).muted
        visible = await client.get(url, params={"revision": current})
        if revision == 1:
            assert visible.status_code == 404 and GIST not in visible.text
        else:
            assert visible.status_code == 200
            assert visible.json()["gist"] == UPDATED and visible.json()["muted"] is not resume
