"""Both dashboard layouts cover the same facts and retain per-viewer isolation."""
from __future__ import annotations

import asyncio

from ling.api.routes import dashboard
from ling.infra.db import session_scope
from ling.infra.models import ConfigRevision
from ling.kernel import sleep_context
from ling.settings.service import ConfigService
from tests.integration.test_dashboard_first_paint import CORE, DETAILS
from tests.integration.test_dashboard_readonly import _rows, measured
from tests.integration.test_life_timeline import _create_member, _login, _member_client

OVERVIEW = {"activity", "affect", "presence", "media", "proactive", "timeline"}


async def test_overview_spends_only_on_the_first_screen(logged_in, monkeypatch):
    client = logged_in.client
    before = await _rows()
    policy_reader = ConfigService.life_snapshot
    policy_reads = 0

    async def read_policy(config):
        nonlocal policy_reads
        policy_reads += 1
        return await policy_reader(config)

    monkeypatch.setattr(ConfigService, "life_snapshot", read_policy)
    for _ in range(2):
        policy_reads = 0
        summary, first = await measured(client, scope="core", layout="overview")
        assert policy_reads == 1
        background, second = await measured(client, scope="details", layout="overview")
        original, full = await measured(client)
        assert policy_reads == 1  # The full read reuses its effective configuration.
        standard, core_sql = await measured(client, scope="core")
        details, detail_sql = await measured(client, scope="details")
        assert policy_reads == 2
        assert summary["scope"] == "core" and background["scope"] == "details"
        assert summary.get("layout") == background.get("layout") == "overview"
        assert "layout" not in standard and "layout" not in details
        assert "scope" not in original and "layout" not in original
        assert set(standard["sections"]) == CORE and set(details["sections"]) == DETAILS
        assert set(summary["sections"]) == OVERVIEW
        assert set(background["sections"]) == (CORE | DETAILS) - OVERVIEW
        merged = summary["sections"] | background["sections"]
        assert merged.keys() == original["sections"].keys()
        for key, section in merged.items():
            assert section["status"] == original["sections"][key]["status"] != "unavailable"
        assert len(first) < len(core_sql)
        for table in ("agenda_plans", "schedule_segments", "memories", "relationship_states", "connector_instances"):
            assert not any(f"FROM {table} " in s for s in first)
            assert any(f"FROM {table} " in s for s in second)
        assert not any(s.startswith(("UPDATE ", "INSERT ", "DELETE ")) for s in first + second)
        # Source visibility predicates embed configuration subqueries. They must
        # remain in the protected read, but are not separate configuration fetches.
        for statements in (first, second, full, core_sql, detail_sql):
            config_reads = [s for s in statements if s.startswith("SELECT config_revisions.")]
            assert len(config_reads) == 1
        print("full configuration references", [
            s.partition(" FROM ")[2].split()[0] for s in full if "FROM config_revisions " in s
        ])
    assert await _rows() == before


async def test_sleep_uses_the_published_global_persona_only_for_the_owner(logged_in, monkeypatch):
    reads = []

    async def sessions(db, actor, persona, now, zone, *, detail):
        reads.append(persona)
        return []

    monkeypatch.setattr(sleep_context, "sessions", sessions)
    for revision, payload in enumerate(({}, {"persona_id": "global-night"}, {"persona_id": ""}), start=100):
        async with session_scope() as db:
            db.add(ConfigRevision(
                id=f"life-{revision}", revision=revision, state="published", payload=payload,
            ))
        for params in ({"scope": "core", "layout": "overview"}, {"scope": "core"}, {}):
            data, sql = await measured(logged_in.client, **params)
            assert data["sections"]["presence"]["status"] == "ok"
            assert sum(s.startswith("SELECT config_revisions.") for s in sql) == 1
        assert reads == [payload.get("persona_id", logged_in.settings.persona_id)] * 3
        reads.clear()

    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        data, _ = await measured(member, scope="core", layout="overview")
        assert data["sections"]["presence"]["data"]["sleep_summary"] is None
        assert not reads


async def test_owner_preferences_are_shared_only_for_the_same_subject(logged_in):
    saved = await logged_in.client.put("/v1/settings/preferences", json={"timezone": "Asia/Tokyo"})
    assert saved.status_code == 200
    data, sql = await measured(logged_in.client, scope="core")
    assert data["timezone"] == data["sections"]["today_outline"]["data"]["actor_timezone"] == "Asia/Tokyo"
    assert sum("FROM user_preferences " in s for s in sql) == 1
    assert sum("FROM users " in s and "users.role =" in s for s in sql) == 1
    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        result = await member.put("/v1/settings/preferences", json={"timezone": "America/Toronto"})
        assert result.status_code == 200
        data, sql = await measured(member, scope="details", layout="overview")
        outline = data["sections"]["today_outline"]["data"]
        assert data["timezone"] == outline["display_timezone"] == "America/Toronto"
        assert outline["actor_timezone"] == "Asia/Tokyo"
        assert sum("FROM user_preferences " in s for s in sql) == 2
        assert sum("FROM users " in s and "users.role =" in s for s in sql) == 1


async def test_overview_does_not_wait_for_schedule_or_connectivity(logged_in, monkeypatch):
    from ling.capabilities import channels

    async def blocked(*args, **kwargs):
        called.append(True)
        await asyncio.Event().wait()

    called = []
    monkeypatch.setattr(dashboard, "load_actor_day", blocked)
    monkeypatch.setattr(channels, "channel_connectivity", blocked)
    body, _ = await measured(logged_in.client, scope="core", layout="overview")
    assert not called
    assert set(body["sections"]) == OVERVIEW
    assert body["sections"]["presence"]["status"] == "ok"
