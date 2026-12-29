"""The stored record and its evidence must both admit the destination window."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from ling.contracts.v1 import MemoryProposal, Origin, Visibility
from ling.domains.memory.recall import _EPISODE_LIMIT
from ling.domains.memory.service import MemoryService
from ling.infra.db import session_scope
from ling.infra.models import MemoryEpisode, MemoryRow, Message
from tests.integration.conftest import TestEnv
from tests.integration.test_audience_snapshot import _snapshot, _window
from tests.integration.test_episode_audience_budget import (
    ANSWER,
    OTHER,
    QUESTION,
    _dialogue,
    _recall,
)

pytestmark = pytest.mark.w0_web

LOCAL = "紫铜刻刀"
WINDOW = "window_private"
SUBJECT = "subject_private"


async def _write(
    db, subject, window, marker, *, model=MemoryEpisode, visibility=SUBJECT,
    source=SUBJECT, original=None, at=None, slot=None,
):
    service = MemoryService(db)
    text = "雪松码头的礼物是" + marker
    if model is MemoryEpisode:
        return await service.record_episode(
            subject_id=subject, window_id=window, summary=text, occurred_at=at,
            visibility=Visibility(visibility), source_visibility=source,
            source_message_id=original, source_event_ids=["event-" + marker],
        )
    key = await service.propose(
        MemoryProposal(
            proposal_id="proposal-" + marker, text=text, kind="assertion",
            origin=Origin.user_statement, visibility=Visibility(visibility),
            source_event_ids=["event-" + marker],
        ),
        subject_id=subject, source_window_id=window, source_visibility=source,
        source_message_id=original, occurred_at=at, slot=slot,
    )
    assert key is not None
    return key


@pytest.mark.parametrize("model", [MemoryEpisode, MemoryRow])
@pytest.mark.parametrize("visibility,source,shared", [
    (WINDOW, WINDOW, False), (WINDOW, SUBJECT, False),
    (SUBJECT, WINDOW, False), (SUBJECT, SUBJECT, True),
])
async def test_private_scope_in_store_recall_and_web(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, model, visibility, source, shared,
):
    env = logged_in
    left, right = await _window(env), await _window(env)
    async with session_scope() as db:
        first = await _write(db, env.subject_id, left, ANSWER, model=model, visibility=visibility, source=source)
        second = await _write(db, env.subject_id, right, LOCAL, model=model)

    async with session_scope() as db:
        stored = await db.get_one(model, first)
        assert (stored.visibility, stored.source_visibility) == (visibility, source)
        assert (stored.window_id if model is MemoryEpisode else stored.source_window_id) == left

    for window, allowed in ((left, True), (right, shared)):
        result = await _recall(await _snapshot(env, window))
        prompt = await _dialogue(env, window, monkeypatch, "scope-" + window)
        assert LOCAL in prompt and (ANSWER in prompt) is allowed
        expected = {first, second} if allowed else {second}
        assert {hit.memory_id for hit in result.hits} == expected
        counts = result.diagnostics
        assert (counts.episode_fetched if model is MemoryEpisode else counts.assertion_paths.recent) == len(expected)


@pytest.mark.parametrize("model", [MemoryEpisode, MemoryRow])
async def test_both_gates_require_location_for_either_window_limit(logged_in: TestEnv, model):
    env = logged_in
    here, there = await _window(env), await _window(env)
    audience = await _snapshot(env, here)
    async with session_scope() as db:
        own = await _write(db, env.subject_id, here, ANSWER, model=model, visibility=WINDOW)
        shared = await _write(db, env.subject_id, there, LOCAL, model=model)
        foreign = await _write(db, env.subject_id, there, OTHER, model=model, visibility=WINDOW)
        public = await _write(db, env.subject_id, there, "花灯", model=model, visibility=WINDOW, source="public")
        missing = None if model is MemoryRow else ""
        unlocated = await _write(db, env.subject_id, missing, "银针", model=model, visibility=WINDOW)
        unlocated_source = await _write(db, env.subject_id, missing, "蓝宝石", model=model, source=WINDOW)
        keys = {own, shared, foreign, public, unlocated, unlocated_source}

    async with session_scope() as db:
        # Load every record independently of the SQL gate to exercise the dynamic check.
        base = select(model).where(model.id.in_(keys))
        rows = (await db.scalars(base)).all()
        assert {row.id for row in rows} == keys
        if model is MemoryEpisode:
            gate, visible = audience.episode_predicate(), audience.episode_visible
        else:
            gate, visible = audience.memory_row_predicate(), audience.memory_row_visible
        assert {row.id for row in rows if visible(row)} == {own, shared}
        assert {row.id for row in await db.scalars(base.where(gate))} == {own, shared}

        # Two empty identifiers do not constitute a matching window.
        unknown = replace(audience, window_id="")
        if model is MemoryEpisode:
            gate, visible = unknown.episode_predicate(), unknown.episode_visible
        else:
            gate, visible = unknown.memory_row_predicate(), unknown.memory_row_visible
        assert {row.id for row in rows if visible(row)} == {shared}
        assert {row.id for row in await db.scalars(base.where(gate))} == {shared}


async def test_other_windows_cannot_exhaust_episode_pool_or_restore_a_retraction(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
):
    env = logged_in
    here, there = await _window(env), await _window(env)
    now = datetime.now(UTC)
    assert _EPISODE_LIMIT == 200
    async with session_scope() as db:
        db.add(Message(
            id="keepsake", window_id=here, role="user", sequence=1, state="completed",
            origin="user_statement", text="收到了礼物。",
        ))
        await db.flush()
        older = now - timedelta(hours=1)
        target = await _write(db, env.subject_id, here, ANSWER, visibility=WINDOW, original="keepsake", at=older)
        control = await _write(db, env.subject_id, here, LOCAL, at=older)
        for i in range(_EPISODE_LIMIT):
            await _write(db, env.subject_id, there, f"{OTHER}{i}", visibility=WINDOW, at=now)

    audience = await _snapshot(env, here)
    for stage, expected in (("initial", {target, control}), ("withdrawn", {control})):
        if stage == "withdrawn":
            async with session_scope() as db:
                await db.execute(update(Message).where(Message.id == "keepsake").values(retracted_at=now))
        result = await _recall(audience)
        prompt = await _dialogue(env, here, monkeypatch, stage)
        assert LOCAL in prompt and OTHER not in prompt and (ANSWER in prompt) is (target in expected)
        assert result.diagnostics.episode_fetched == len(expected)
        assert {hit.memory_id for hit in result.hits} == expected


@pytest.mark.parametrize("model", [MemoryEpisode, MemoryRow])
async def test_group_limited_record_with_public_source_stays_in_its_group(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, model,
):
    env = logged_in
    left = await _window(env, visibility="group_scope")
    right = await _window(env, visibility="group_scope")
    async with session_scope() as db:
        first = await _write(db, env.subject_id, left, ANSWER, model=model, visibility="group_scope", source="public")
        shared = await _write(db, env.subject_id, right, LOCAL, model=model, visibility="public", source="public")
    for group in (left, right):
        audience = await _snapshot(env, group)
        result = await _recall(audience)
        prompt = await _dialogue(env, group, monkeypatch, "group-" + group)
        assert LOCAL in prompt and (ANSWER in prompt) is (group == left)
        assert {hit.memory_id for hit in result.hits} == ({first, shared} if group == left else {shared})


@pytest.mark.parametrize("model,slot", [
    (MemoryEpisode, None), (MemoryRow, None), (MemoryRow, "works_at"),
])
async def test_window_limits_without_snapshot(logged_in: TestEnv, model, slot):
    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        shared = await _write(db, env.subject_id, window, LOCAL, model=model, slot=slot)
        await _write(db, env.subject_id, window, ANSWER, model=model, slot=slot, visibility=WINDOW)
        await _write(db, env.subject_id, window, OTHER, model=model, slot=slot, source=WINDOW)
    async with session_scope() as db:
        # Neither an audit window nor an extra permissive filter is an audience grant.
        async def preview():
            return await MemoryService(db).recall(
                subject_id=env.subject_id, query=QUESTION, visibility_allow={Visibility(SUBJECT), Visibility(WINDOW)},
                trace_window_id=window, source_filter=lambda row: True, fact_slot=slot, record_log=False,
            )

        result = await preview()
        assert [hit.memory_id for hit in result.hits] == [shared]
        if slot is None:
            counts = result.diagnostics
            assert (counts.episode_fetched if model is MemoryEpisode else counts.assertion_paths.recent) == 1

        # Previews do not autoflush. SQL still sees the shared version, so the
        # narrower in-session record must be rejected by the per-row check.
        row = await db.get_one(model, shared)
        for field in ("visibility", "source_visibility"):
            setattr(row, field, WINDOW)
            narrowed = await preview()
            assert not narrowed.hits
            if slot is None:
                counts = narrowed.diagnostics
                assert (counts.episode_fetched if model is MemoryEpisode else counts.assertion_paths.recent) == 1
            setattr(row, field, SUBJECT)


@pytest.mark.parametrize("model", [MemoryEpisode, MemoryRow])
async def test_owner_debug_without_snapshot_keeps_aggregate_scopes(logged_in: TestEnv, model):
    env = logged_in
    window = await _window(env)
    group = await _window(env, visibility="group_scope")
    async with session_scope() as db:
        private = await _write(db, env.subject_id, window, LOCAL, model=model)
        common = await _write(db, env.subject_id, window, "蓝布帽", model=model, visibility="public", source="public")
        grouped = await _write(
            db, env.subject_id, group, "银沙漏", model=model, visibility="group_scope", source="group_scope",
        )
        await _write(db, env.subject_id, window, ANSWER, model=model, visibility=WINDOW)
        await _write(db, env.subject_id, window, OTHER, model=model, source=WINDOW)

    for scope, expected in (("private", {private, common, grouped}), ("group", {common, grouped})):
        response = await env.client.post("/v1/memory/recall-debug", json={"query": QUESTION, "scope": scope})
        assert response.status_code == 200
        result = response.json()
        assert {hit["memory_id"] for hit in result["hits"]} == expected
        assert ANSWER not in response.text and OTHER not in response.text
        if scope == "private":
            counts = result["diagnostics"]
            fetched = counts["episode_fetched"] if model is MemoryEpisode else counts["assertion_paths"]["recent"]
            assert fetched == len(expected)


async def test_read_only_preview_preserves_local_limits_and_refreshes_other_candidates(logged_in: TestEnv):
    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        ids = [await _write(db, env.subject_id, window, name, model=MemoryRow)
               for name in (LOCAL, ANSWER, OTHER, "旧车票", "花名册", "口琴")]
    async with session_scope() as db:
        local, restricted, revoked, deleted, outdated, valid = [
            await db.get_one(MemoryRow, key) for key in ids
        ]
        async with session_scope() as writer:
            await writer.execute(update(MemoryRow).where(MemoryRow.id == outdated.id).values(retracted=True))
            await writer.execute(update(MemoryRow).where(MemoryRow.id == valid.id).values(text="雪松码头的礼物是口琴与花束"))
        local.source_visibility = WINDOW
        restricted.visibility = WINDOW
        revoked.retracted = True
        await db.delete(deleted)
        result = await MemoryService(db).recall(
            subject_id=env.subject_id, query=QUESTION,
            visibility_allow={Visibility(SUBJECT), Visibility(WINDOW)},
            trace_window_id=window, source_filter=lambda row: True, record_log=False,
        )
        assert (local.source_visibility, restricted.visibility, revoked.retracted) == (WINDOW, WINDOW, True)
        assert deleted in db.deleted
        assert [(hit.memory_id, hit.text) for hit in result.hits] == [(valid.id, "雪松码头的礼物是口琴与花束")]
        assert result.diagnostics.assertion_paths.recent == 5
        with db.no_autoflush:
            stored = await db.scalar(select(MemoryRow.visibility).where(MemoryRow.id == restricted.id))
            assert stored == SUBJECT
        await db.rollback()


@pytest.mark.parametrize("model,slot", [
    (MemoryRow, None), (MemoryEpisode, None), (MemoryRow, "works_at"),
])
async def test_preview_never_revives_pending_removals(logged_in: TestEnv, model, slot):
    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        mid = await _write(db, env.subject_id, window, LOCAL, model=model, slot=slot)
    async with session_scope() as db:
        row = await db.get_one(model, mid)

        async def preview():
            result = await MemoryService(db).recall(
                subject_id=env.subject_id, query=QUESTION, visibility_allow={Visibility(SUBJECT)},
                trace_window_id=window, fact_slot=slot, record_log=False,
            )
            return [hit.memory_id for hit in result.hits]

        assert await preview() == [mid]
        row.archived_at = datetime.now(UTC)
        assert not await preview()
        row.archived_at = None
        if isinstance(row, MemoryRow):
            row.retracted = True
            assert not await preview()
            row.retracted = False
        assert await preview() == [mid]
        await db.delete(row)
        assert not await preview()
        assert row in db.deleted
        await db.rollback()
