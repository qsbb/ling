"""Unit tests for dashboard and memory graph performance optimizations."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from ling.api.routes import dashboard as dashboard_module
from ling.api.routes.life_timeline import ActorDayView
from ling.contracts.v1 import TimelineState
from ling.domains.memory import graph as graph_module
from ling.domains.presence.service import PresenceService, SceneView
from ling.infra.models import (
    MemoryEpisode,
    MemoryGraphEventRow,
    MemoryGraphEventSourceRow,
    MemoryGraphThemeRow,
    MemoryRow,
)
from ling.kernel import sleep_context
from ling.settings.user_preferences import TimezoneSource

pytestmark = pytest.mark.asyncio


class _FakeSession:
    def __init__(self) -> None:
        self.rollbacks = 0
        self.appointment_reads = 0

    async def scalars(self, stmt: Any) -> list[Any]:
        assert "agenda_plans" in str(stmt)
        self.appointment_reads += 1
        return []

    async def execute(self, stmt: Any) -> None:
        assert str(stmt) == "SET LOCAL jit = off"

    async def rollback(self) -> None:
        self.rollbacks += 1


class _FakeConfig:
    def __init__(self, roles: dict[str, str | None]) -> None:
        self._profiles = {
            name: SimpleNamespace(provider_id=provider_id)
            for name, provider_id in roles.items()
        }

    async def effective(self) -> Any:
        from ling.ports.config import LifePolicy

        return SimpleNamespace(profiles=self._profiles, life=LifePolicy(), persona_id="global-night")


def _patch_dashboard_services(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tz_calls: list[str],
    day_calls: list[int],
    day_delay: float = 0.0,
    channel_fn: Any = None,
) -> None:
    """Stub out DB-backed services so get_dashboard() runs as a pure unit test."""
    from unittest.mock import AsyncMock

    from ling.capabilities import channels as channels_module
    from ling.domains.media import slot as slot_module
    from ling.kernel import attention_state
    from ling.settings import user_preferences

    async def fake_load_user_timezone(session, *, subject_id, env):  # noqa: ANN001, ANN202
        tz_calls.append(subject_id)
        return "Asia/Shanghai", TimezoneSource.default

    async def fake_load_actor_day(session, *, actor_id, now, actor_timezone):  # noqa: ANN001, ANN202
        day_calls.append(1)
        if day_delay > 0:
            await asyncio.sleep(day_delay)
        return ActorDayView(
            plan_day=now.date(),
            state=TimelineState.empty,
            segments=(),
        )

    async def fake_owner_subject_id(session):  # noqa: ANN001, ANN202
        return "subject-owner"

    async def fake_has_open_purge(session, *, subject_id):  # noqa: ANN001, ANN202
        return False

    class _StubActivityService:
        def __init__(self, session, *, actor_id):  # noqa: ANN001
            pass

        async def current(self, *, visibility=None):  # noqa: ANN001, ANN202
            return None

    class _StubAffectService:
        def __init__(self, session, *, actor_id):  # noqa: ANN001
            pass

        async def current(self):  # noqa: ANN202
            return SimpleNamespace(
                emotion="calm",
                intensity=0.2,
                cause="",
                updated_at=None,
                tone_hint=lambda: "",
            )

    class _StubProactivityService:
        def __init__(self, session, *, actor_id):  # noqa: ANN001
            pass

        async def pending(self, subject_id, *, source_visible=None, operator=False):  # noqa: ANN001, ANN202
            assert operator and callable(source_visible)
            return []

    class _StubMemoryService:
        def __init__(self, session):  # noqa: ANN001
            pass

        async def list_memories(self, subject_id, *, limit=3):  # noqa: ANN001, ANN202
            return []

    class _StubRelationshipService:
        def __init__(self, session, *, actor_id):  # noqa: ANN001
            pass

        async def current(self, subject_id):  # noqa: ANN001, ANN202
            return SimpleNamespace(
                familiarity=0.5,
                trust=0.5,
                boundaries=[],
                last_interaction_at=None,
            )

    async def fake_life_policy(session):
        from ling.ports.config import LifePolicy

        return LifePolicy()

    monkeypatch.setattr(dashboard_module, "published_life_policy", fake_life_policy)
    monkeypatch.setattr(sleep_context, "sleep_note", AsyncMock(return_value="昨晚睡到天亮。"))

    class _StubPresenceService(PresenceService):
        async def snapshot(self):  # noqa: ANN202
            return SimpleNamespace(
                availability="available",
                social_load=10,
                describe=lambda: "",
            )

        async def scene(self) -> SceneView:
            return SceneView("unknown", None, None, "unknown", None, expired=False)

    class _StubAgendaService:
        def __init__(self, session, *, actor_id):  # noqa: ANN001
            pass

        async def upcoming(self, *, limit=5, on_date=None, timezone=None):  # noqa: ANN001, ANN202
            return []

    class _StubGoalsService:
        def __init__(self, session, *, actor_id):  # noqa: ANN001
            pass

        async def list_commitments(self, subject_id):  # noqa: ANN001, ANN202
            return []

        async def list_goals(self, *, state="active"):  # noqa: ANN001, ANN202
            return []

    class _StubIntentService:
        def __init__(self, session, *, actor_id):  # noqa: ANN001
            pass

        async def list_active(self, *, start_day, end_day, limit=None):  # noqa: ANN001, ANN202
            return []

    class _StubSelfTimelineService:
        def __init__(self, session, *, actor_id):  # noqa: ANN001
            pass

        async def library_records(self, *, allow_actor_private, since, limit=None):  # noqa: ANN001, ANN202
            return []

    class _StubPhoneService:
        def __init__(self, session, *, actor_id):  # noqa: ANN001
            pass

        async def current(self):  # noqa: ANN202
            return SimpleNamespace(
                last_looked_at=None,
                next_look_at=None,
                watching_since=None,
            )

        def interval_from_schedule(self, dep):  # noqa: ANN001, ANN202
            used = dep.state.value != "ready"
            notice = {
                "used": used,
                "source": "domain_default" if used else "upstream",
                "upstream": "schedule",
                "state": dep.state.value,
                "reason": "当前读不到日程，暂按默认节奏" if used else None,
            }
            return SimpleNamespace(minutes=10, notice=lambda: notice)

    async def fake_current_holder(session):  # noqa: ANN001, ANN202
        return None

    async def default_channels(session, *, settings, app):  # noqa: ANN001, ANN202
        return [
            {
                "channel": "qqbot",
                "configured": True,
                "reason": "",
                "proactive_ready": False,
                "proactive_reason": "当前没有可主动推送的启用实例",
            },
            {
                "channel": "onebot",
                "configured": False,
                "reason": "尚未配置接入凭据",
                "proactive_ready": False,
                "proactive_reason": "当前没有可主动推送的启用实例",
            },
        ]

    monkeypatch.setattr(user_preferences, "load_user_timezone", fake_load_user_timezone)
    monkeypatch.setattr(attention_state, "current_attention", AsyncMock(return_value=attention_state.AttentionNow()))
    monkeypatch.setattr(dashboard_module, "load_actor_day", fake_load_actor_day)
    monkeypatch.setattr(dashboard_module, "owner_subject_id", fake_owner_subject_id)
    monkeypatch.setattr(dashboard_module, "has_open_purge", fake_has_open_purge)
    monkeypatch.setattr(dashboard_module, "ActivityService", _StubActivityService)
    monkeypatch.setattr(dashboard_module, "AffectService", _StubAffectService)
    monkeypatch.setattr(dashboard_module, "ProactivityService", _StubProactivityService)
    monkeypatch.setattr(dashboard_module, "MemoryService", _StubMemoryService)
    monkeypatch.setattr(dashboard_module, "RelationshipService", _StubRelationshipService)
    monkeypatch.setattr(dashboard_module, "PresenceService", _StubPresenceService)
    monkeypatch.setattr(dashboard_module, "AgendaService", _StubAgendaService)
    monkeypatch.setattr(dashboard_module, "GoalsService", _StubGoalsService)
    monkeypatch.setattr(dashboard_module, "IntentService", _StubIntentService)
    monkeypatch.setattr(dashboard_module, "SelfTimelineService", _StubSelfTimelineService)
    monkeypatch.setattr(dashboard_module, "PhoneService", _StubPhoneService)
    monkeypatch.setattr(slot_module, "current_holder", fake_current_holder)
    monkeypatch.setattr(
        channels_module,
        "proactive_connector_status",
        lambda app=None: (None, "当前没有可主动推送的启用实例"),
    )
    monkeypatch.setattr(
        channels_module,
        "channel_connectivity",
        channel_fn or default_channels,
    )


def _dashboard_args() -> tuple[Any, Any, _FakeSession, Any, _FakeConfig]:
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    auth = SimpleNamespace(user=SimpleNamespace(subject_id="subject-owner", role="owner"))
    session = _FakeSession()
    settings = SimpleNamespace(actor_id="ling", user_timezone="Asia/Shanghai")
    config = _FakeConfig({"chat": "provider-1", "vision": None})
    return request, auth, session, settings, config


async def test_dashboard_deduplicates_actor_timezone_and_actor_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The viewer is the owner. Read their preference and day exactly once."""
    tz_calls: list[str] = []
    day_calls: list[int] = []
    _patch_dashboard_services(monkeypatch, tz_calls=tz_calls, day_calls=day_calls)
    request, auth, session, settings, config = _dashboard_args()

    body = await dashboard_module.get_dashboard(
        request=request,
        auth=auth,
        session=session,
        settings=settings,
        config=config,
    )

    assert tz_calls == ["subject-owner"]
    presence = body["sections"]["presence"]["data"]
    assert presence["social_load"] == 10 and "energy" not in presence
    assert presence["sleep_summary"] == "昨晚睡到天亮。"
    assert sleep_context.sleep_note.await_args.kwargs["global_persona_id"] == "global-night"
    assert body["sections"]["presence"]["data"]["scene"]["state"] == "unknown"
    assert body["sections"]["proactive"]["status"] == "empty"
    assert session.rollbacks == 0
    assert len(day_calls) == 1, f"expected 1 load_actor_day call, got {len(day_calls)}"
    assert body["schema_version"] == "v1"
    assert body["timezone"] == "Asia/Shanghai"
    assert session.appointment_reads == 1
    assert body["sections"]["relationship"]["data"]["trust"] == 0.5
    assert body["sections"]["agenda"]["status"] == "empty"
    assert body["sections"]["today_outline"]["status"] == "empty"
    assert body["sections"]["intent_teaser"]["status"] == "empty"
    assert body["sections"]["phone"]["status"] == "empty"
    assert body["sections"]["connectivity"]["status"] == "ok"
    assert "degraded" not in body["sections"]["connectivity"]["data"]
    assert body["sections"]["connectivity"]["data"]["bound_model_roles"] == ["chat"]


async def test_dashboard_degrades_connectivity_on_slow_probe_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow channel_connectivity exceeds tight timeout and degrades cleanly without failing."""
    tz_calls: list[str] = []
    day_calls: list[int] = []

    async def slow_channels(session, *, settings, app):  # noqa: ANN001, ANN202
        await asyncio.sleep(0.5)
        return []

    _patch_dashboard_services(
        monkeypatch,
        tz_calls=tz_calls,
        day_calls=day_calls,
        channel_fn=slow_channels,
    )
    monkeypatch.setattr(dashboard_module, "CONNECTIVITY_PROBE_TIMEOUT_SECONDS", 0.02)
    request, auth, session, settings, config = _dashboard_args()

    started = asyncio.get_running_loop().time()
    body = await dashboard_module.get_dashboard(
        request=request,
        auth=auth,
        session=session,
        settings=settings,
        config=config,
    )
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 0.3, f"dashboard stalled despite connectivity timeout: {elapsed:.3f}s"
    conn = body["sections"]["connectivity"]
    assert conn["status"] == "ok"
    assert conn["data"]["degraded"] is True
    assert body["sections"]["presence"]["data"]["sleep_summary"] == "昨晚睡到天亮。"
    assert sleep_context.sleep_note.await_args.kwargs["global_persona_id"] == "global-night"
    assert conn["data"]["bound_model_roles"] == ["chat"]
    assert [ch["channel"] for ch in conn["data"]["channels"]] == ["qqbot", "onebot"]
    for ch in conn["data"]["channels"]:
        assert ch["configured"] is False
        assert ch["proactive_ready"] is False
        assert "超时" in ch["reason"]
    assert session.rollbacks >= 1
    assert body["sections"]["affect"]["status"] == "ok"


async def test_dashboard_cached_actor_day_still_honors_schedule_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When load_actor_day exceeds SCHEDULE_READ_BUDGET_SECONDS, phone still falls back."""
    tz_calls: list[str] = []
    day_calls: list[int] = []
    _patch_dashboard_services(
        monkeypatch,
        tz_calls=tz_calls,
        day_calls=day_calls,
        day_delay=0.03,
    )
    monkeypatch.setattr(dashboard_module, "SCHEDULE_READ_BUDGET_SECONDS", 0.005)
    request, auth, session, settings, config = _dashboard_args()

    body = await dashboard_module.get_dashboard(
        request=request,
        auth=auth,
        session=session,
        settings=settings,
        config=config,
    )

    assert len(day_calls) == 1
    fallback = body["sections"]["phone"]["data"]["fallback"]
    assert fallback["used"] is True
    assert fallback["state"] == "unavailable"


class _GraphFakeSession:
    """Records every SQL statement passed to session.scalars() and serves fixture rows."""

    def __init__(self, responses: list[list[Any]]) -> None:
        self.statements: list[Any] = []
        self._responses = list(responses)

    async def scalars(self, stmt: Any) -> list[Any]:
        self.statements.append(stmt)
        assert self._responses, f"Unexpected extra scalars() call #{len(self.statements)}: {stmt}"
        return self._responses.pop(0)


    async def execute(self, stmt: Any) -> Any:
        class Rows(list):
            def all(self):  # noqa: ANN202
                return self

        return Rows(await self.scalars(stmt))


async def test_read_graph_purging_short_circuits(monkeypatch: pytest.MonkeyPatch) -> None:
    """read_graph() returns purging payload immediately when a purge is open."""
    async def fake_purge(session, *, subject_id):  # noqa: ANN001, ANN202
        return True

    monkeypatch.setattr(graph_module, "has_open_purge", fake_purge)
    session = _GraphFakeSession([])

    result = await graph_module.read_graph(session, subject_id="sub-1", limit=10, offset=5)

    assert result == {
        "graph_version": graph_module.GRAPH_VERSION,
        "generated_at": None,
        "events": [],
        "themes": [],
        "unclustered_event_ids": [],
        "total_events": 0,
        "total_themes": 0,
        "limit": 10,
        "offset": 5,
        "has_more": False,
        "state": "purging",
    }
    assert session.statements == []


async def test_read_graph_hydrates_only_page_events_and_keeps_off_page_themes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Large global themes need live summaries, not full event/source ORM objects."""
    async def fake_purge(session, *, subject_id):  # noqa: ANN001, ANN202
        return False

    monkeypatch.setattr(graph_module, "has_open_purge", fake_purge)

    source_map_calls: list[list[tuple[str, str]]] = []
    t0 = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)

    ev_newest = MemoryGraphEventRow(
        id="ev_3",
        subject_id="sub-1",
        summary="周末去公园散步。",
        summary_origin="source_compilation",
        visibility="subject_private",
        source_visibility="subject_private",
        source_window_id="win-1",
        occurred_start=t0 + timedelta(days=3),
        occurred_end=t0 + timedelta(days=3),
        source_event_ids=["turn:3"],
        confidence=None,
        dedupe_key="d3",
        state="active",
        updated_at=t0 + timedelta(days=3),
    )
    ev_mid = MemoryGraphEventRow(
        id="ev_2",
        subject_id="sub-1",
        summary="后来又整理了预设配置备份方式。",
        summary_origin="source_compilation",
        visibility="subject_private",
        source_visibility="subject_private",
        source_window_id="win-1",
        occurred_start=t0 + timedelta(days=2),
        occurred_end=t0 + timedelta(days=2),
        source_event_ids=["turn:2"],
        confidence=None,
        dedupe_key="d2",
        state="active",
        updated_at=t0 + timedelta(days=2),
    )
    ep3 = MemoryEpisode(
        id="ep_3",
        subject_id="sub-1",
        window_id="win-1",
        source_visibility="subject_private",
        summary="周末去公园散步。",
        origin="user_statement",
        visibility="subject_private",
        source_event_ids=["turn:3"],
        occurred_at=t0 + timedelta(days=3),
    )
    ep2 = MemoryEpisode(
        id="ep_2",
        subject_id="sub-1",
        window_id="win-1",
        source_visibility="subject_private",
        summary="后来又整理了预设配置备份方式。",
        origin="user_statement",
        visibility="subject_private",
        source_event_ids=["turn:2"],
        occurred_at=t0 + timedelta(days=2),
    )
    ep1 = MemoryEpisode(
        id="ep_1",
        subject_id="sub-1",
        window_id="win-1",
        source_visibility="subject_private",
        summary="更新后预设加载失败，一起排查配置问题。",
        origin="user_statement",
        visibility="subject_private",
        source_event_ids=["turn:1"],
        occurred_at=t0,
    )

    theme = MemoryGraphThemeRow(
        id="th_1",
        subject_id="sub-1",
        summary="主题占位",
        summary_origin="topic_compilation",
        visibility="subject_private",
        source_visibility="subject_private",
        source_window_id=None,
        period_start=datetime(2026, 11, 1, tzinfo=UTC),
        period_end=datetime(2026, 12, 1, tzinfo=UTC),
        topic_terms=["预设", "配置"],
        confidence=0.3,
        dedupe_key="td1",
        state="active",
    )

    source_links = [
        MemoryGraphEventSourceRow(event_id="ev_3", source_kind="episode", source_id="ep_3", position=0),
        MemoryGraphEventSourceRow(event_id="ev_2", source_kind="episode", source_id="ep_2", position=0),
    ]

    async def spy_active_source_map(session, *, subject_id, links, now, existing=None):  # noqa: ANN001, ANN202
        source_map_calls.append([(link.source_kind, link.source_id) for link in links])
        return {("episode", "ep_3"): ep3, ("episode", "ep_2"): ep2}

    monkeypatch.setattr(graph_module, "_active_source_map", spy_active_source_map)

    # Page 1 has limit=2, offset=0 -> page_ids = ["ev_3", "ev_2"];
    # theme th_1 also needs off-page member "ev_1".
    session = _GraphFakeSession([
        [SimpleNamespace(total=3, id="ev_3"), SimpleNamespace(total=3, id="ev_2")],
        [ev_mid, ev_newest],  # Intentionally unordered hydration.
        source_links,
        [theme],
        [("th_1", "ev_2", 1, "episode", ep2.id, ep2.summary, ep2.occurred_at),
         ("th_1", "ev_1", 0, "episode", ep1.id, ep1.summary, ep1.occurred_at)],
    ])

    result = await graph_module.read_graph(session, subject_id="sub-1", limit=2, offset=0)

    # Verify exact pagination, ordering, theme members, and unclustered events
    assert result["state"] == "ready"
    assert result["total_events"] == 3
    assert result["limit"] == 2
    assert result["offset"] == 0
    assert result["has_more"] is True
    assert [ev["id"] for ev in result["events"]] == ["ev_3", "ev_2"]
    assert result["total_themes"] == 1
    assert result["themes"][0]["id"] == "th_1"
    assert result["themes"][0]["event_ids"] == ["ev_1", "ev_2"]
    assert result["unclustered_event_ids"] == ["ev_3"]
    assert result["generated_at"] == (t0 + timedelta(days=3)).isoformat()

    assert source_map_calls == [[("episode", "ep_3"), ("episode", "ep_2")]]
    assert len(session.statements) == 5
    page_sql = str(session.statements[0])
    assert "COUNT(" in page_sql.upper() and "LIMIT " in page_sql and "OFFSET " in page_sql
    # Both source types must be checked in the paged query. PostgreSQL
    # coverage checks that shared sources count only once before pagination.
    assert "memories.id" in page_sql and "memory_episodes.id" in page_sql
    assert list(session.statements[0].selected_columns.keys()) == ["total", "id"]


async def test_active_source_map_deduplicates_and_uses_load_only() -> None:
    """_active_source_map skips cached/duplicate IDs and applies load_only column projection."""
    t0 = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
    mem_row = MemoryRow(
        id="mem_1",
        subject_id="sub-1",
        kind="assertion",
        text="喜欢喝拿铁",
        origin="user_statement",
        visibility="subject_private",
        source_visibility="subject_private",
        confidence=0.8,
        source_event_ids=[],
        valid_from=t0,
        created_at=t0,
    )
    ep_cached = MemoryEpisode(
        id="ep_cached",
        subject_id="sub-1",
        window_id="win-1",
        source_visibility="subject_private",
        summary="已缓存的情节",
        origin="user_statement",
        visibility="subject_private",
        source_event_ids=[],
        occurred_at=t0,
    )

    session = _GraphFakeSession([[mem_row]])
    links = [
        MemoryGraphEventSourceRow(event_id="ev_1", source_kind="memory", source_id="mem_1", position=0),
        MemoryGraphEventSourceRow(event_id="ev_2", source_kind="memory", source_id="mem_1", position=1),
        MemoryGraphEventSourceRow(event_id="ev_2", source_kind="episode", source_id="ep_cached", position=2),
    ]

    records = await graph_module._active_source_map(
        session,
        subject_id="sub-1",
        links=links,
        now=t0,
        existing={("episode", "ep_cached"): ep_cached},
    )

    assert ("memory", "mem_1") in records
    assert ("episode", "ep_cached") in records
    # Only 1 DB query (for mem_1); ep_cached was already in existing so episodes table wasn't queried.
    assert len(session.statements) == 1
    select_clause = str(session.statements[0]).split("FROM", 1)[0]
    assert "memories.import_source" not in select_clause
    assert "memories.retract_reason" not in select_clause
    assert "memories.text" in select_clause
