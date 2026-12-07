"""Web snapshots and secret refresh must make progress when the request pool is full."""

from __future__ import annotations

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ling.api.routes import chat
from ling.domains.conversation.service import ConversationService
from ling.infra import db
from ling.settings import window_policy


async def test_web_turns_progress_when_request_connections_are_exhausted(logged_in, monkeypatch):
    created = await logged_in.client.post("/v1/sessions", json={"title": "pool test"})
    assert created.status_code == 201
    window_id = created.json()["session_id"]
    original_factory = db.get_session_factory()
    engine = create_async_engine(
        logged_in.settings.database_url,
        pool_size=2,
        max_overflow=0,
        pool_timeout=1.5,
        connect_args={"server_settings": {"search_path": logged_in.schema}},
    )
    monkeypatch.setattr(db, "_session_factory", async_sessionmaker(engine, expire_on_commit=False))
    original_refresh = chat._refresh_config_if_stale
    original_get = ConversationService.get_window
    original_stale = logged_in.app.state.revision_watcher.stale
    original_runtime_snapshot = window_policy.runtime_window_snapshot
    original_policy_snapshot = window_policy._runtime_snapshot_from_policy
    request_pids: list[int] = []
    refresh_pids: list[int] = []
    policy_pids: list[int] = []
    before_refresh = asyncio.Event()
    before_snapshot = asyncio.Event()
    after_refresh = asyncio.Event()
    after_runtime_snapshot = asyncio.Event()
    release_refresh = asyncio.Event()
    release_snapshot = asyncio.Event()
    release_generation = asyncio.Event()
    refresh_count = 0
    runtime_snapshot_count = 0

    async def observe_stale(session):  # noqa: ANN001, ANN202
        refresh_pids.append(await session.scalar(text("SELECT pg_backend_pid()")))
        if len(refresh_pids) == 2:
            after_refresh.set()
        return await original_stale(session)

    async def refresh_barrier(request):  # noqa: ANN001, ANN202
        nonlocal refresh_count
        refresh_count += 1
        if refresh_count == 2:
            before_refresh.set()
        await release_refresh.wait()
        return await original_refresh(request)

    async def snapshot_barrier(service, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        window = await original_get(service, *args, **kwargs)
        if len(request_pids) < 2:
            request_pids.append(await service.session.scalar(text("SELECT pg_backend_pid()")))
            if len(request_pids) == 2:
                before_snapshot.set()
            await release_snapshot.wait()
        return window

    async def observe_policy_snapshot(session, snapshot):  # noqa: ANN001, ANN202
        policy_pids.append(await session.scalar(text("SELECT pg_backend_pid()")))
        return await original_policy_snapshot(session, snapshot)

    async def runtime_snapshot_barrier(config, window_id):  # noqa: ANN001, ANN202
        nonlocal runtime_snapshot_count
        snapshot = await original_runtime_snapshot(config, window_id)
        runtime_snapshot_count += 1
        if runtime_snapshot_count == 2:
            after_runtime_snapshot.set()
        await release_generation.wait()
        return snapshot

    monkeypatch.setattr(window_policy, "_runtime_snapshot_from_policy", observe_policy_snapshot)
    monkeypatch.setattr(window_policy, "runtime_window_snapshot", runtime_snapshot_barrier)
    monkeypatch.setattr(logged_in.app.state.revision_watcher, "stale", observe_stale)
    monkeypatch.setattr(chat, "_refresh_config_if_stale", refresh_barrier)
    monkeypatch.setattr(ConversationService, "get_window", snapshot_barrier)
    tasks = [
        asyncio.create_task(
            logged_in.client.post(
                f"/v1/sessions/{window_id}/turns",
                json={"client_turn_id": f"pool-turn-{index}", "text": "你好"},
            )
        )
        for index in range(2)
    ]
    try:
        await asyncio.wait_for(before_snapshot.wait(), 8)
        assert engine.pool.checkedout() == 2
        assert len(set(request_pids)) == 2
        release_snapshot.set()
        await asyncio.wait_for(before_refresh.wait(), 8)
        assert engine.pool.checkedout() == 2
        release_refresh.set()
        await asyncio.wait_for(after_refresh.wait(), 8)
        assert len(refresh_pids) == 2
        assert set(refresh_pids).isdisjoint(request_pids)

        # Both real policy snapshots must finish even while the original request
        # transactions hold both connections. Restore the shared factory only after
        # the request steps under test; otherwise unrelated turn/ASR tasks would
        # inherit this artificially small pool too.
        await asyncio.wait_for(after_runtime_snapshot.wait(), 8)
        assert engine.pool.checkedout() == 2
        assert len(policy_pids) == 2
        assert set(policy_pids).isdisjoint(request_pids)
        monkeypatch.setattr(db, "_session_factory", original_factory)
        release_generation.set()

        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 12)
        assert all(getattr(result, "status_code", None) == 200 for result in results), results
        for result in results:
            assert "event: turn.completed" in result.text, result.text
            assert "event: turn.failed" not in result.text, result.text
    finally:
        monkeypatch.setattr(db, "_session_factory", original_factory)
        release_refresh.set()
        release_snapshot.set()
        release_generation.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.dispose()
