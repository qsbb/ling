"""Progress and continuations must describe only the current authorized projection."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.memory import gist_retries
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, SessionPolicyRow, Subject, Window, utcnow
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gists import Router, consolidate, latest, start, submit
from tests.integration.test_memory_policy import _new_session

pytestmark = pytest.mark.w0_web


async def test_wait_time_only_includes_unfinished_visible_revisions(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hidden = await start(logged_in)
    here = await _new_session(logged_in)
    await submit(logged_in, here)
    payload = await latest()
    now = utcnow()
    monkeypatch.setattr(gist_retries, "utcnow", lambda: now)
    async with session_scope() as db:
        earlier = (await db.scalars(select(MemoryGistBatch).where(MemoryGistBatch.window_id == hidden))).one()
        earlier.updated_at = now - timedelta(hours=3)
        waiting = await db.get_one(MemoryGistBatch, payload["batch_id"])
        assert waiting.window_id == here
        waiting.updated_at = now - timedelta(minutes=7)

    async def status(count: int, age: int | None) -> None:
        for url in (BASE, "/v1/memory/graph?part=events"):
            reply = await logged_in.client.get(url)
            assert reply.status_code == 200
            assert reply.json()["pending"] == count and reply.json()["oldest_pending_seconds"] == age
            assert "updated_at" not in reply.text

    await status(2, 3 * 3600)
    async with session_scope() as db:
        (await db.get_one(Window, hidden)).archived = True
    await status(1, 7 * 60)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())
    await worker.handle_memory_gist(payload)
    await status(0, None)


async def first_page(env: TestEnv, monkeypatch: pytest.MonkeyPatch) -> str:
    await consolidate(env, monkeypatch)
    async with session_scope() as db:
        event = (await db.scalars(select(MemoryGist))).one()
        db.add(MemoryGist(
            id="last", batch_id=event.batch_id, title="之前的小事", gist="聊过最后一班车。",
            mentioned_at=event.mentioned_at - timedelta(days=2), evidence=event.evidence,
        ))
    data = (await env.client.get(BASE, params={"limit": 1})).json()
    assert data["total"] == 2 and data["next_cursor"] and data["items"][0]["id"] != "last"
    return data["next_cursor"]


async def test_backdated_addition_waits_for_a_new_listing(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    cursor = await first_page(logged_in, monkeypatch)
    async with session_scope() as db:
        last = await db.get_one(MemoryGist, "last")
        db.add(MemoryGist(
            id="backfill", batch_id=last.batch_id, title="刚刚整理", gist="之前也去过那条街。",
            mentioned_at=last.mentioned_at + timedelta(days=1), evidence=last.evidence,
        ))
    next_page = (await logged_in.client.get(BASE, params={"cursor": cursor})).json()
    assert next_page["total"] == 2 and [row["id"] for row in next_page["items"]] == ["last"]
    fresh = (await logged_in.client.get(BASE)).json()
    assert fresh["total"] == 3 and fresh["items"][1]["id"] == "backfill"


@pytest.mark.parametrize("change", ["revision", "forget"])
async def test_stale_authorization_restarts_paging(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    cursor = await first_page(logged_in, monkeypatch)
    assert (await logged_in.client.get(BASE, params={"cursor": cursor})).status_code == 200
    async with session_scope() as db:
        if change == "forget":
            (await db.get_one(Subject, logged_in.subject_id)).forget_generation += 1
        else:
            row = await db.get(SessionPolicyRow, logged_in.subject_id)
            if row:
                row.revision += 1
            else:
                db.add(SessionPolicyRow(subject_id=logged_in.subject_id, mode="per_window", revision=2))
    stale = await logged_in.client.get(BASE, params={"cursor": cursor})
    assert stale.status_code == 422 and "last" not in stale.text and "最后一班车" not in stale.text
    assert (await logged_in.client.get(BASE, params={"limit": 1})).json()["next_cursor"] != cursor
