"""Read a manual correction before the nightly memory graph rebuild."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling.domains.memory import graph
from ling.domains.memory.core import CoreMemoryService
from ling.infra.db import session_scope
from ling.infra.models import CoreMemoryRow, MemoryGraphEventRow, MemoryRow
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


def record(subject_id: str, key: str, text: str, *, scope: str = "subject_private") -> MemoryRow:
    return MemoryRow(
        id=key, subject_id=subject_id, kind="assertion", text=text,
        origin="user_statement", visibility=scope, source_visibility=scope,
        source_event_ids=[f"event:{key}"], valid_from=datetime.now(UTC) - timedelta(days=45),
    )


@pytest.mark.parametrize("pin", ["active", "disabled", "never"])
async def test_correction_refreshes_only_affected_event_and_existing_pin(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, pin: str,
) -> None:
    sid = logged_in.subject_id
    async with session_scope() as session:
        session.add_all([
            record(sid, "old", "那家书店"),
            record(sid, "other", "周末的天气"),
        ])
        await session.flush()
        if pin != "never":
            assert await CoreMemoryService(session).set_pin(sid, "old", True)
            core_id = (await CoreMemoryService(session).list_active(sid))[0].core_id
            if pin == "disabled":
                assert await CoreMemoryService(session).deactivate(core_id, sid)
        await graph.build_memory_graph(session, subject_id=sid)
        first = await graph.read_graph(session, subject_id=sid, limit=100)
        event_id = next(item["id"] for item in first["events"] if item["source_ids"] == ["old"])
        other = next(item for item in first["events"] if item["source_ids"] == ["other"])

    def no_rebuild(*args, **kwargs):
        pytest.fail("纠正不应读取全库或重建整张图")

    monkeypatch.setattr(graph, "_source_rows", no_rebuild)
    response = await logged_in.client.post("/v1/memory/old/supersede", json={"text": "书店前的街道"})
    assert response.status_code == 200, response.text
    new_id = response.json()["memory_id"]
    async with session_scope() as session:
        after = await graph.read_graph(session, subject_id=sid, limit=100)
        assert after["total_events"] == 2
        assert other in after["events"]
        fresh = await graph.read_event(session, subject_id=sid, event_id=event_id)
        assert fresh and fresh["source_ids"] == [new_id] and fresh["summary"] == "书店前的街道"
        assert fresh["sources"][0]["text"] == "书店前的街道"
        current = await graph.read_graph(
            session, subject_id=sid, limit=100, from_at=datetime.now(UTC) - timedelta(days=1),
        )
        assert [item["id"] for item in current["events"]] == [event_id]
        core = CoreMemoryService(session)
        pins = await core.list_active(sid)
        if pin == "active":
            assert [(item.core_id, item.source_memory_id, item.text) for item in pins] == [
                (core_id, new_id, "书店前的街道"),
            ]
            assert not await core.render(subject_id=sid, is_group=True)
        else:
            assert pins == []
        assert not await session.scalar(select(CoreMemoryRow).where(
            CoreMemoryRow.subject_id == sid, CoreMemoryRow.source_memory_id == "old", CoreMemoryRow.active,
        ))


async def test_correction_before_first_graph_build_keeps_group_scope(logged_in: TestEnv) -> None:
    sid = logged_in.subject_id
    async with session_scope() as session:
        row = record(sid, "shared", "旧安排", scope="group_scope")
        row.source_window_id = "group-window"
        session.add(row)
    res = await logged_in.client.post("/v1/memory/shared/supersede", json={"text": "新安排"})
    assert res.status_code == 200
    async with session_scope() as session:
        page = await graph.read_graph(session, subject_id=sid, limit=100)
        assert page["total_events"] == 1
        item = page["events"][0]
        assert item["source_ids"] == [res.json()["memory_id"]]
        assert item["visibility"] == item["source_visibility"] == "group_scope"
        assert item["source_window_id"] == "group-window"
        assert not await CoreMemoryService(session).list_active(sid)
        assert await session.scalar(select(MemoryGraphEventRow.id).where(MemoryGraphEventRow.subject_id == sid))


async def test_shared_event_keeps_active_sources_without_reviving_archived_pin(logged_in: TestEnv) -> None:
    sid = logged_in.subject_id
    async with session_scope() as session:
        old = record(sid, "one", "旧偏好")
        sibling = record(sid, "two", "同行的人")
        sibling.source_event_ids = old.source_event_ids
        session.add_all([old, sibling])
        await session.flush()
        assert await CoreMemoryService(session).set_pin(sid, old.id, True)
        await graph.build_memory_graph(session, subject_id=sid)
        old.archived_at = datetime.now(UTC)
    res = await logged_in.client.post("/v1/memory/one/supersede", json={"text": "新偏好"})
    assert res.status_code == 200
    new_id = res.json()["memory_id"]
    async with session_scope() as session:
        page = await graph.read_graph(session, subject_id=sid, limit=100)
        assert page["total_events"] == 1
        item = page["events"][0]
        assert set(item["source_ids"]) == {"two", new_id}
        assert "新偏好" in item["summary"] and "旧偏好" not in item["summary"]
        assert not await CoreMemoryService(session).list_active(sid)


async def test_purge_blocks_correction_and_keeps_source_chain_untouched(logged_in: TestEnv) -> None:
    from ling.domains.memory.purge import request_purge

    sid = logged_in.subject_id
    async with session_scope() as session:
        session.add(record(sid, "purge-me", "不能复活"))
        await session.flush()
        await request_purge(session, subject_id=sid)
    res = await logged_in.client.post("/v1/memory/purge-me/supersede", json={"text": "重新写入"})
    assert res.status_code == 404
    async with session_scope() as session:
        assert not await session.scalar(select(MemoryRow.id).where(MemoryRow.supersedes == "purge-me"))
        assert not await session.scalar(select(MemoryGraphEventRow.id).where(MemoryGraphEventRow.subject_id == sid))
