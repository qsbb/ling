"""Acceptance tests for the source-grounded memory star-map projection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import select, update

from ling.domains.conversation.service import ConversationService
from ling.domains.memory.graph import (
    _event_groups,
    _Source,
    build_memory_graph,
    read_event,
    read_graph,
    read_theme,
)
from ling.infra.db import session_scope
from ling.infra.models import MemoryEpisode, MemoryGraphEventRow, MemoryRow
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.asyncio


async def test_event_grouping_follows_explicit_previous_message_link() -> None:
    moment = datetime(2026, 11, 12, 12, tzinfo=UTC)
    sources = [
        _Source(
            kind="episode", id="ep_previous", subject_id="subject", text="前一条消息的往事",
            visibility="subject_private", source_visibility="subject_private",
            source_window_id="window-a", occurred_at=moment, source_event_ids=(),
            source_message_id="message-a", previous_message_id=None, confidence=None,
            origin="user_statement",
        ),
        _Source(
            kind="episode", id="ep_following", subject_id="subject", text="接着发生的往事",
            visibility="subject_private", source_visibility="subject_private",
            source_window_id="window-a", occurred_at=moment + timedelta(minutes=2),
            source_event_ids=(), source_message_id="message-b", previous_message_id="message-a",
            confidence=None, origin="user_statement",
        ),
        _Source(
            kind="episode", id="ep_other_window", subject_id="subject", text="另一窗口的对话",
            visibility="subject_private", source_visibility="subject_private",
            source_window_id="window-b", occurred_at=moment + timedelta(minutes=3),
            source_event_ids=(), source_message_id="message-c", previous_message_id="message-a",
            confidence=None, origin="user_statement",
        ),
    ]

    groups = _event_groups(sources)

    assert sorted(sorted(source.id for source in group) for group in groups) == [
        ["ep_following", "ep_previous"],
        ["ep_other_window"],
    ]


async def _seed_sources(subject_id: str) -> tuple[str, str, str, str]:
    moment = datetime(2026, 11, 12, 12, tzinfo=UTC)
    async with session_scope() as session:
        # 两条复述共享同一个明确的 turn/message 来源，只能占一个事件节点。
        session.add_all([
            MemoryEpisode(
                id="ep_graph_same_1", subject_id=subject_id, window_id="window-private",
                turn_id="turn-graph-same-1", source_visibility="subject_private",
                summary="更新后预设加载失败，大家一起排查配置问题。", origin="user_statement",
                visibility="subject_private", source_event_ids=["turn:shared", "message:shared"],
                occurred_at=moment,
            ),
            MemoryEpisode(
                id="ep_graph_same_2", subject_id=subject_id, window_id="window-private",
                turn_id="turn-graph-same-2", source_visibility="subject_private",
                summary="换回旧预设后恢复。", origin="user_statement",
                visibility="subject_private", source_event_ids=["turn:shared", "message:shared"],
                occurred_at=moment + timedelta(minutes=4),
            ),
            # 这是另一件独立的事。它与上面的主题相近，应该形成主题但不能合成事件。
            MemoryEpisode(
                id="ep_graph_other", subject_id=subject_id, window_id="window-private",
                turn_id="turn-graph-other", source_visibility="subject_private",
                summary="后来又整理了预设配置备份方式。", origin="user_statement",
                visibility="subject_private", source_event_ids=["turn:other", "message:other"],
                occurred_at=moment + timedelta(days=2),
            ),
            # 没有共同主题的独立事件，作为星图中的单独分支。
            MemoryEpisode(
                id="ep_graph_unrelated", subject_id=subject_id, window_id="window-private",
                turn_id="turn-graph-unrelated", source_visibility="subject_private",
                summary="周末去公园散步。", origin="user_statement",
                visibility="subject_private", source_event_ids=["turn:unrelated"],
                occurred_at=moment + timedelta(days=3),
            ),
        ])
    return "ep_graph_same_1", "ep_graph_same_2", "ep_graph_other", "ep_graph_unrelated"


async def test_graph_keeps_event_boundaries_and_builds_period_theme(logged_in: TestEnv) -> None:
    first, _same, other, unrelated = await _seed_sources(logged_in.subject_id)

    async with session_scope() as session:
        result = await build_memory_graph(session, subject_id=logged_in.subject_id)
    assert result.events == 3
    assert result.sources == 4
    assert result.themes == 1

    async with session_scope() as session:
        graph = await read_graph(session, subject_id=logged_in.subject_id, limit=20)
        theme = next(item for item in graph["themes"])
        detail = await read_theme(session, subject_id=logged_in.subject_id, theme_id=theme["id"])

    assert len(graph["events"]) == 3
    same_event = next(item for item in graph["events"] if first in item["source_ids"])
    assert same_event["source_count"] == 2
    theme_events = (detail or {"events": []})["events"]
    assert any(other in item["source_ids"] for item in theme_events)
    assert all(unrelated not in item["source_ids"] for item in theme_events)
    assert len(theme["event_ids"]) == 2
    assert theme["summary_origin"] == "topic_compilation"


async def test_graph_rebuild_is_idempotent_and_revoked_sources_leave_no_node(
    logged_in: TestEnv,
) -> None:
    first, second_source, _other, _unrelated = await _seed_sources(logged_in.subject_id)
    async with session_scope() as session:
        first_result = await build_memory_graph(session, subject_id=logged_in.subject_id)
    async with session_scope() as session:
        second_result = await build_memory_graph(session, subject_id=logged_in.subject_id)
        rows = list(await session.scalars(select(MemoryGraphEventRow)))
    assert second_result.events == first_result.events
    assert second_result.themes == first_result.themes
    assert len(rows) == first_result.events

    async with session_scope() as session:
        await session.execute(update(MemoryEpisode).where(MemoryEpisode.id == first).values(archived_at=datetime.now(UTC)))

    async with session_scope() as session:
        graph = await read_graph(session, subject_id=logged_in.subject_id, limit=20)
        # The derived row may still exist until the nightly rebuild, but the read
        # path must re-check source availability immediately.
        assert all(first not in item["source_ids"] for item in graph["events"])
        same_event = next(item for item in graph["events"] if second_source in item["source_ids"])
        assert "更新后预设加载失败" not in same_event["summary"]
        assert "换回旧预设后恢复" in same_event["summary"]
        assert all(len(theme["event_ids"]) >= 2 for theme in graph["themes"])
        assert await read_event(session, subject_id=logged_in.subject_id, event_id="does-not-exist") is None


async def test_graph_excludes_expired_memory_sources(logged_in: TestEnv) -> None:
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    async with session_scope() as session:
        session.add(MemoryRow(
            id="memory_graph_expired",
            subject_id=logged_in.subject_id,
            kind="assertion",
            text="这条记忆已经超过保留期限。",
            origin="user_statement",
            visibility="subject_private",
            source_visibility="subject_private",
            source_window_id="window-private",
            source_event_ids=["turn:memory-graph-expired"],
            valid_from=now - timedelta(days=10),
            valid_until=now - timedelta(seconds=1),
        ))

    async with session_scope() as session:
        result = await build_memory_graph(session, subject_id=logged_in.subject_id, now=now)
        graph = await read_graph(session, subject_id=logged_in.subject_id, limit=20)

    assert result.sources == 0
    assert result.events == 0
    assert graph["events"] == []
    assert graph["total_events"] == 0


async def test_window_scoped_themes_stay_within_their_source_window(logged_in: TestEnv) -> None:
    moment = datetime(2026, 11, 12, 12, tzinfo=UTC)
    async with session_scope() as session:
        for window_id in ("window-a", "window-b"):
            for suffix, day in (("first", 1), ("second", 3)):
                session.add(MemoryEpisode(
                    id=f"ep_{window_id}_{suffix}",
                    subject_id=logged_in.subject_id,
                    window_id=window_id,
                    turn_id=f"turn_{window_id}_{suffix}",
                    source_visibility="window_private",
                    summary=f"预设配置备份记录了第 {day} 天的调整。",
                    origin="user_statement",
                    visibility="window_private",
                    source_event_ids=[f"turn:{window_id}:{suffix}"],
                    occurred_at=moment + timedelta(days=day),
                ))

    async with session_scope() as session:
        result = await build_memory_graph(session, subject_id=logged_in.subject_id)
        graph = await read_graph(session, subject_id=logged_in.subject_id, limit=1)

    assert result.themes == 2
    assert len(graph["events"]) == 1
    assert len(graph["themes"]) == 2
    assert {theme["source_window_id"] for theme in graph["themes"]} == {"window-a", "window-b"}
    assert all(len(theme["event_ids"]) == 2 for theme in graph["themes"])


async def test_forgetting_a_source_removes_its_graph_projection(logged_in: TestEnv) -> None:
    response = await logged_in.client.post("/v1/sessions", json={"title": "星图遗忘测试"})
    assert response.status_code == 201, response.text
    window_id = response.json()["session_id"]
    async with session_scope() as session:
        message = await ConversationService(session).add_message(
            window_id,
            role="user",
            text="这条往事随后会被明确遗忘。",
            turn_id="turn_graph_forget",
            sender_subject_id=logged_in.subject_id,
        )
        session.add(MemoryEpisode(
            id="ep_graph_forget",
            subject_id=logged_in.subject_id,
            window_id=window_id,
            turn_id="turn_graph_forget",
            source_visibility="subject_private",
            summary="这条往事随后会被明确遗忘。",
            origin="user_statement",
            visibility="subject_private",
            source_event_ids=[f"message:{message.message_id}"],
            source_message_id=message.message_id,
            occurred_at=datetime.now(UTC),
        ))

    async with session_scope() as session:
        result = await build_memory_graph(session, subject_id=logged_in.subject_id)
    assert result.events == 1

    forgotten = await logged_in.client.post("/v1/memory/ep_graph_forget/forget")
    assert forgotten.status_code == 200, forgotten.text
    assert forgotten.json()["forgotten"] is True

    async with session_scope() as session:
        graph = await read_graph(session, subject_id=logged_in.subject_id, limit=20)
        rows = list(await session.scalars(select(MemoryGraphEventRow)))
    assert graph["events"] == []
    assert rows == []


async def test_graph_api_rebuild_and_read(logged_in: TestEnv) -> None:
    await _seed_sources(logged_in.subject_id)
    rebuild = await logged_in.client.post("/v1/memory/graph/rebuild", json={})
    assert rebuild.status_code == 200, rebuild.text
    assert rebuild.json()["events"] == 3

    response = await logged_in.client.get("/v1/memory/graph", params={"limit": 20})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["graph_version"] == "memory-graph-v1"
    assert len(payload["events"]) == 3
    event_id = payload["events"][0]["id"]
    detail = await logged_in.client.get(f"/v1/memory/graph/events/{event_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["sources"]


async def test_split_graph_skips_unrequested_work_and_preserves_global_themes(logged_in: TestEnv) -> None:
    await _seed_sources(logged_in.subject_id)
    async with session_scope() as session:
        await build_memory_graph(session, subject_id=logged_in.subject_id)
        engine = (await session.connection()).engine.sync_engine

    queries: list[str] = []

    def capture(conn, cursor, statement, parameters, context, many):
        if "memory_graph_" in statement:
            queries.append(statement)

    async def fetch(**params):
        response = await logged_in.client.get("/v1/memory/graph", params=params)
        assert response.status_code == 200, response.text
        return response.json()

    sql_event.listen(engine, "before_cursor_execute", capture)
    try:
        full = await fetch(limit=1)
        assert "part" not in full and full["total_events"] == 3 and full["has_more"]
        assert full["total_themes"] == 1
        assert full["events"][0]["id"] not in full["themes"][0]["event_ids"]
        # The two sets together must account for all the original graph reads.
        all_reads = list(queries)
        queries.clear()
        page = await fetch(limit=1, part="events")
        page_reads = list(queries)
        queries.clear()
        themes = await fetch(part="themes", limit=1, offset=99)
        theme_reads = list(queries)
        assert page_reads and theme_reads and page_reads + theme_reads == all_reads
        assert all("memory_graph_theme" not in q for q in page_reads)
        assert all("memory_graph_theme" in q for q in theme_reads)
        assert page == {
            "part": "events",
            **{k: v for k, v in full.items() if k not in {"themes", "total_themes", "unclustered_event_ids"}},
        }
        assert themes == {"part": "themes", "state": "ready", "themes": full["themes"], "total_themes": 1}

        # No query per member. Both independent members and the shared event's
        # two live sources must still arrive in the same order as individual reads.
        theme = themes["themes"][0]
        single = [
            (await logged_in.client.get(f"/v1/memory/graph/events/{event_id}")).json()
            for event_id in theme["event_ids"]
        ]
        assert sorted(len(item["sources"]) for item in single) == [1, 2]
        queries.clear()
        detail = await logged_in.client.get("/v1/memory/graph/themes/" + theme["id"])
        assert detail.json() == {**theme, "events": single}
        assert sum("memory_graph_event_sources" in q for q in queries) == 1
        assert sum("memory_graph_events" in q for q in queries) == 1
    finally:
        sql_event.remove(engine, "before_cursor_execute", capture)

    for offset in (1, 2, 3, 4):
        complete = await fetch(limit=1, offset=offset)
        page = await fetch(limit=1, offset=offset, part="events")
        assert page["total_events"] == 3
        assert page["events"] == complete["events"]
        assert page["has_more"] == (offset + 1 < 3)
    for part in ("events", "themes"):
        empty = await fetch(part=part, to_at="2026-11-12T12:00:00Z")
        assert empty["part"] == part and empty["state"] == "ready"
        assert empty[part] == [] and empty[f"total_{part}"] == 0
        assert (await logged_in.client.get("/v1/memory/graph", params={
            "part": part, "from_at": "2026-11-12T12:00:00Z", "to_at": "2026-11-11T12:00:00Z",
        })).status_code == 422
    assert (await logged_in.client.get("/v1/memory/graph?part=unknown")).status_code == 422


async def test_split_graph_purge_between_reads_clears_both_parts_and_details(logged_in: TestEnv) -> None:
    from ling.domains.memory.purge import request_purge

    await _seed_sources(logged_in.subject_id)
    async with session_scope() as session:
        await build_memory_graph(session, subject_id=logged_in.subject_id)
    graph = "/v1/memory/graph"
    full = (await logged_in.client.get(graph)).json()
    assert (await logged_in.client.get(graph + "?part=events")).json()["events"] == full["events"]
    async with session_scope() as session:
        await request_purge(session, subject_id=logged_in.subject_id)
    for part in ("themes", "events"):
        body = (await logged_in.client.get(graph, params={"part": part})).json()
        assert body["part"] == part and body["state"] == "purging"
        assert body[part] == [] and body[f"total_{part}"] == 0
        assert ("themes" if part == "events" else "events") not in body
        assert "unclustered_event_ids" not in body
        detail = await logged_in.client.get(f"{graph}/{part}/{full[part][0]['id']}")
        assert detail.status_code == 404
    blocked = (await logged_in.client.get(graph)).json()
    assert "part" not in blocked and blocked["state"] == "purging"
    assert blocked["events"] == blocked["themes"] == blocked["unclustered_event_ids"] == []


async def test_graph_counts_each_visible_event_once_before_paging(logged_in: TestEnv) -> None:
    owner = logged_in.subject_id
    at = datetime(2026, 11, 12, 12, tzinfo=UTC)
    async with session_scope() as session:
        for key, ref in (("copy1", "shared"), ("copy2", "shared"), ("solo", "single"), ("moved", "lost")):
            session.add(MemoryRow(
                id=key, subject_id=owner, kind="assertion", text=key, origin="user_statement",
                visibility="subject_private", source_window_id="window", source_event_ids=[ref],
                valid_from=at,
            ))
        for key, ref in (("story", "shared"), ("archived", "lost")):
            session.add(MemoryEpisode(
                id=key, subject_id=owner, window_id="window", summary=key, origin="user_statement",
                visibility="subject_private", source_event_ids=[ref], occurred_at=at + timedelta(minutes=1),
            ))
    async with session_scope() as session:
        result = await build_memory_graph(session, subject_id=owner)
        assert result.events == 3 and result.sources == 6
        await session.execute(update(MemoryRow).where(MemoryRow.id == "moved").values(subject_id="other"))
        await session.execute(update(MemoryEpisode).where(MemoryEpisode.id == "archived").values(archived_at=at))

    async def page(offset: int = 0) -> dict:
        response = await logged_in.client.get("/v1/memory/graph", params={
            "part": "events", "limit": 1, "offset": offset, "from_at": at.isoformat(),
        })
        assert response.status_code == 200
        return response.json()

    first, second, beyond = await page(), await page(1), await page(2)
    assert [p["total_events"] for p in (first, second, beyond)] == [2, 2, 2]
    assert [p["has_more"] for p in (first, second, beyond)] == [True, False, False]
    assert beyond["events"] == []
    rows = [first["events"][0], second["events"][0]]
    assert rows[0]["id"] > rows[1]["id"]  # Both events start at the same time.
    assert sorted(sorted(e["source_ids"]) for e in rows) == [["copy1", "copy2", "story"], ["solo"]]

    # The episode alone keeps the shared event visible, but moving its last
    # source to a different subject must remove it from the exact count too.
    async with session_scope() as session:
        await session.execute(update(MemoryRow).where(MemoryRow.id.in_(["copy1", "copy2"])).values(retracted=True))
    first, second = await page(), await page(1)
    assert first["total_events"] == second["total_events"] == 2
    assert sorted(p["events"][0]["source_ids"] for p in (first, second)) == [["solo"], ["story"]]
    async with session_scope() as session:
        await session.execute(update(MemoryEpisode).where(MemoryEpisode.id == "story").values(subject_id="other"))
    last = await page()
    assert last["total_events"] == 1 and not last["has_more"] and last["events"][0]["source_ids"] == ["solo"]


async def test_graph_import_pairs_revalidated_for_page_count_and_off_page_themes(logged_in: TestEnv) -> None:
    from ling.infra.models import ActorAccount, MemoryImportForgetMarker, Subject, User

    owner = logged_in.subject_id
    at = datetime(2025, 1, 10, tzinfo=UTC)
    names = ("own", "alias", "revoked", "unproven", "notmerged", "login", "forgotten", "pair", "wrongqq")
    async with session_scope() as session:
        session.add_all([Subject(id=name, merged_into=owner) for name in ("alias", "notmerged", "login")])
        for key in names:
            account_subject = key if key in ("alias", "notmerged", "login") else owner
            session.add(ActorAccount(id=key, connector_instance="fake", external_account_id=key,
                                     subject_id=account_subject, proof="proven"))
            session.add(MemoryRow(
                id=key, subject_id=owner, kind="assertion", text=f"orchard {key}", origin="user_statement",
                visibility="subject_private", valid_from=at, import_key=key,
                import_source={"owner_qq": key}, source_account=f"fake:{key}",
            ))
    async with session_scope() as session:
        await build_memory_graph(session, subject_id=owner)

    async def page(offset: int, **kwargs: str) -> dict:
        response = await logged_in.client.get("/v1/memory/graph", params={"limit": 1, "offset": offset, **kwargs})
        assert response.status_code == 200
        return response.json()

    assert (await page(0))["total_events"] == len(names)
    assert (await page(0, part="events"))["total_events"] == len(names)
    async with session_scope() as session:
        await session.execute(update(ActorAccount).where(ActorAccount.id == "revoked").values(revoked_at=at))
        await session.execute(update(ActorAccount).where(ActorAccount.id == "unproven").values(proof="pending"))
        await session.execute(update(Subject).where(Subject.id == "notmerged").values(merged_into=None))
        session.add(User(id="login", username="login", password_hash="not-a-password", subject_id="login"))
        session.add(MemoryImportForgetMarker(source_key="forgotten", subject_id=owner, forgotten_at=at))
        # Both halves of the pair exist independently; they must not cross-match.
        await session.execute(update(MemoryRow).where(MemoryRow.id == "pair").values(source_account="fake:own"))
        await session.execute(update(MemoryRow).where(MemoryRow.id == "wrongqq").values(import_source={"owner_qq": "own"}))

    first, second, beyond = await page(0), await page(1), await page(2)
    assert [p["total_events"] for p in (first, second, beyond)] == [2, 2, 2]
    assert [p["has_more"] for p in (first, second, beyond)] == [True, False, False]
    events = [first["events"][0], second["events"][0]]
    assert {e["source_ids"][0] for e in events} == {"own", "alias"}
    index = await page(0, part="themes", atlas="true")
    assert index["points"] == [[e["id"], e["occurred_start"], e["summary"]] for e in events]
    assert events[0]["id"] > events[1]["id"]  # timestamps tie.
    assert beyond["events"] == [] and beyond["generated_at"] is None
    assert first["themes"] == second["themes"] == beyond["themes"]
    assert beyond["themes"][0]["event_ids"] == [events[1]["id"], events[0]["id"]]
    assert (await page(0, part="themes"))["themes"] == first["themes"]
    assert (await page(1, part="events"))["events"] == second["events"]
    detail = await logged_in.client.get("/v1/memory/graph/themes/" + first["themes"][0]["id"])
    assert {e["sources"][0]["source_id"] for e in detail.json()["events"]} == {"own", "alias"}
    assert (await page(0, from_at=at.isoformat()))["total_events"] == 2
    before = await page(0, to_at=at.isoformat())
    assert before["total_events"] == 0 and not before["themes"]


async def test_graph_hidden_or_expired_source_cannot_survive_in_global_topic(logged_in: TestEnv) -> None:
    from ling.infra.models import Message

    now = datetime.now(UTC)
    window = (await logged_in.client.post("/v1/sessions", json={"title": "合成星图"})).json()["session_id"]
    async with session_scope() as session:
        message = await ConversationService(session).add_message(
            window, role="user", text="synthetic", turn_id="graph-turn", sender_subject_id=logged_in.subject_id,
        )
        # The hidden episode and a live memory share one event. The expired
        # source is a second event and the live control is a third.
        for key, mark, text_value in (
            ("kept", "same", "orchard weekend"), ("expire", "expire", "secretorchid orchard"),
            ("control", "control", "orchard sunny"),
        ):
            session.add(MemoryRow(
                id=key, subject_id=logged_in.subject_id, kind="assertion", text=text_value,
                origin="user_statement", visibility="subject_private", source_window_id=window,
                source_event_ids=[mark], valid_from=now,
            ))
        session.add(MemoryEpisode(
            id="hideme", subject_id=logged_in.subject_id, window_id=window, summary="secretorchid orchard",
            origin="user_statement", visibility="subject_private", source_event_ids=["same"],
            source_message_id=message.message_id, occurred_at=now,
        ))
    async with session_scope() as session:
        result = await build_memory_graph(session, subject_id=logged_in.subject_id)
        assert result.events == 3
    start = (await logged_in.client.get("/v1/memory/graph", params={"offset": 100})).json()
    assert "secretorchid" in start["themes"][0]["topic_terms"]
    async with session_scope() as session:
        await session.execute(update(Message).where(Message.id == message.message_id).values(memory_hidden_at=now))
        await session.execute(update(MemoryRow).where(MemoryRow.id == "expire").values(valid_until=now))
    response = await logged_in.client.get("/v1/memory/graph", params={"offset": 100})
    body = response.json()
    assert body["events"] == [] and body["total_events"] == 2 and body["total_themes"] == 1
    assert "secretorchid" not in response.text
    assert len(body["themes"][0]["event_ids"]) == 2
    top = (await logged_in.client.get("/v1/memory/graph")).json()
    assert {tuple(e["source_ids"]) for e in top["events"]} == {("kept",), ("control",)}
    assert top["themes"] == body["themes"]
    detail_path = "/v1/memory/graph/themes/" + top["themes"][0]["id"]
    detail = await logged_in.client.get(detail_path)
    assert detail.status_code == 200 and "secretorchid" not in detail.text
    assert {s["source_id"] for e in detail.json()["events"] for s in e["sources"]} == {"kept", "control"}
    async with session_scope() as session:
        await session.execute(update(MemoryRow).where(MemoryRow.id == "kept").values(retracted=True))
    last = (await logged_in.client.get("/v1/memory/graph")).json()
    assert last["total_events"] == 1 and last["themes"] == []
    assert last["unclustered_event_ids"] == [last["events"][0]["id"]]
    assert (await logged_in.client.get(detail_path)).status_code == 404


async def test_date_window_filters_members_before_recomputing_theme(logged_in: TestEnv) -> None:
    await _seed_sources(logged_in.subject_id)
    async with session_scope() as session:
        await build_memory_graph(session, subject_id=logged_in.subject_id)
    params = {"from_at": "2026-11-14T12:00:00Z", "to_at": "2026-11-16T12:00:00Z"}
    body = (await logged_in.client.get("/v1/memory/graph", params=params)).json()
    assert body["total_events"] == 2
    assert body["themes"] == []
    assert body["unclustered_event_ids"] == [e["id"] for e in body["events"]]
    for part in ("themes", "events"):
        response = await logged_in.client.get("/v1/memory/graph", params={**params, "part": part})
        assert response.json()[part] == body[part]


async def test_theme_detail_keeps_only_the_requested_period_and_recomputes_terms(logged_in: TestEnv) -> None:
    start = datetime(2026, 11, 12, 12, tzinfo=UTC)
    async with session_scope() as session:
        for index, summary in enumerate(("orchard before", "orchard pear before", "orchard pear after", "orchard after")):
            session.add(MemoryRow(
                id=f"fruit_{index}", subject_id=logged_in.subject_id, kind="assertion", text=summary,
                origin="user_statement", visibility="subject_private", valid_from=start + timedelta(hours=index),
            ))
    async with session_scope() as session:
        await build_memory_graph(session, subject_id=logged_in.subject_id)
    graph = "/v1/memory/graph"
    original = (await logged_in.client.get(graph + "?part=themes")).json()["themes"][0]
    detail = f"{graph}/themes/{original['id']}"
    complete = (await logged_in.client.get(detail)).json()
    assert len(complete["events"]) == 4
    assert {"before", "after"} <= set(complete["topic_terms"])
    window = {"from_at": "2026-11-12T13:00:00Z", "to_at": "2026-11-12T15:00:00Z"}
    preview = (await logged_in.client.get(graph, params={"part": "themes", **window})).json()["themes"][0]
    subset = (await logged_in.client.get(detail, params=window)).json()
    assert subset == {**preview, "events": complete["events"][1:3]}
    assert "before" not in subset["topic_terms"] and "after" not in subset["topic_terms"]
    assert (await logged_in.client.get(detail, params={"from_at": window["to_at"]})).status_code == 404
    assert (await logged_in.client.get(detail, params={"to_at": window["from_at"]})).status_code == 404
    assert (await logged_in.client.get(detail, params={**window, "to_at": window["from_at"]})).status_code == 422


async def test_mixed_event_omits_blank_or_foreign_sources_after_build(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        for key in ("kept", "blank", "foreign"):
            session.add(MemoryRow(
                id=key, subject_id=logged_in.subject_id, kind="assertion", text=f"visible {key}",
                origin="user_statement", visibility="subject_private", source_event_ids=["shared"],
            ))
    async with session_scope() as session:
        await build_memory_graph(session, subject_id=logged_in.subject_id)
        await session.execute(update(MemoryRow).where(MemoryRow.id == "blank").values(
            text="", source_event_ids=["blank-reference"],
        ))
        await session.execute(update(MemoryRow).where(MemoryRow.id == "foreign").values(
            subject_id="someone-else", source_event_ids=["foreign-reference"],
        ))
    response = await logged_in.client.get("/v1/memory/graph")
    body = response.json()
    assert body["total_events"] == 1 and body["events"][0]["source_ids"] == ["kept"]
    details = await logged_in.client.get("/v1/memory/graph/events/" + body["events"][0]["id"])
    assert [row["source_id"] for row in details.json()["sources"]] == ["kept"]
    assert all("blank-reference" not in r.text and "foreign-reference" not in r.text for r in (response, details))


async def test_map_index_covers_independent_events_outside_page_and_honors_range(logged_in: TestEnv) -> None:
    await _seed_sources(logged_in.subject_id)
    async with session_scope() as session:
        await build_memory_graph(session, subject_id=logged_in.subject_id)
    client = logged_in.client
    path = "/v1/memory/graph"
    full = (await client.get(path)).json()
    atlas = await client.get(path, params={"part": "themes", "limit": 1, "atlas": True})
    assert "no-store" in atlas.headers["cache-control"]
    assert atlas.json()["points"] == [[e["id"], e["occurred_start"], e["summary"]] for e in full["events"]]
    assert len(atlas.json()["points"]) == 3
    assert atlas.json()["themes"] == full["themes"]
    assert "ep_graph_same" not in atlas.text
    detail = f"{path}/themes/{full['themes'][0]['id']}"
    overview = (await client.get(detail, params={"include_sources": False})).json()
    assert overview["events"] and all(e["sources"] == [] and e["source_count"] for e in overview["events"])
    assert all(e["sources"] for e in (await client.get(detail)).json()["events"])
    recent = await client.get(path, params={"part": "themes", "atlas": True, "from_at": "2026-11-15T00:00:00Z"})
    assert recent.json()["points"] == atlas.json()["points"][:1]
    assert not recent.json()["themes"]
