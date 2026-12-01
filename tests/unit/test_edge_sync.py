"""Edge 节点角色、/v1/version 契约字段与 /v1/sync/* 同步端点的单元测试。"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

_TEST_DB_URL = "postgresql+asyncpg://ling:secret@localhost:5432/ling_test"
os.environ.setdefault("LING_DATABASE_URL", _TEST_DB_URL)

from ling.api.deps import AuthContext, current_auth, get_session, persona_service  # noqa: E402
from ling.api.routes import sync as sync_routes  # noqa: E402
from ling.api.routes import version as version_routes  # noqa: E402
from ling.app import create_app, should_start_external_connectors  # noqa: E402
from ling.config import Settings, reset_settings_cache  # noqa: E402
from ling.domains.identity.service import UserView  # noqa: E402
from ling.domains.persona.self_canon import (  # noqa: E402
    SELF_CANON_FILENAME,
    SelfCanonEntry,
    SelfCanonStore,
)
from ling.domains.persona.service import PersonaView  # noqa: E402


def _make_settings(tmp_path: Path, *, node_role: str = "hub") -> Settings:
    return Settings(
        database_url=_TEST_DB_URL,
        data_dir=tmp_path,
        node_role=node_role,  # type: ignore[arg-type]
    )


def _auth_context(*, role: str = "owner", source: str = "bearer") -> AuthContext:
    user = UserView(
        id="user_1",
        username="owner",
        role=role,
        subject_id="subj_owner",
        display_name="Owner",
        must_change_password=False,
    )
    return AuthContext(user=user, token="tok_test", source=source)  # type: ignore[arg-type]


class _FakePersonaService:
    def __init__(self, view: PersonaView | None) -> None:
        self._view = view

    async def get_or_none(self) -> PersonaView | None:
        return self._view


# ------------------------------------------------------------------ node_role 配置


def test_settings_node_role_defaults_to_hub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LING_NODE_ROLE", raising=False)
    monkeypatch.setenv("LING_DATABASE_URL", _TEST_DB_URL)
    reset_settings_cache()
    try:
        settings = Settings()
        assert settings.node_role == "hub"
    finally:
        reset_settings_cache()


def test_settings_node_role_loads_edge_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LING_NODE_ROLE", " EDGE ")
    monkeypatch.setenv("LING_DATABASE_URL", _TEST_DB_URL)
    reset_settings_cache()
    try:
        settings = Settings()
        assert settings.node_role == "edge"
    finally:
        reset_settings_cache()


def test_settings_node_role_rejects_invalid_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LING_NODE_ROLE", "worker")
    monkeypatch.setenv("LING_DATABASE_URL", _TEST_DB_URL)
    reset_settings_cache()
    try:
        with pytest.raises(ValueError, match="LING_NODE_ROLE"):
            Settings()
    finally:
        reset_settings_cache()


def test_should_start_external_connectors(tmp_path: Path) -> None:
    assert should_start_external_connectors(_make_settings(tmp_path, node_role="hub")) is True
    assert should_start_external_connectors(_make_settings(tmp_path, node_role="edge")) is False


async def test_edge_lifespan_skips_external_bot_connectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """node_role=edge 启动时跳过外部机器人接入器并输出清晰 info 日志。"""
    import ling.app as app_module
    from ling.kernel.connector_runtime import ConnectorRuntime
    from ling.settings import connector_overrides as ov_module
    from ling.settings import refresh as refresh_module
    from ling.settings import user_preferences as pref_module
    from ling.settings.service import ConfigService

    applied_scopes: list[str] = []

    async def fake_apply(
        self: ConnectorRuntime,
        scope: str,
        *,
        instance_id: str = "default",
        values: dict[str, Any],
        operation_id: str,
    ) -> Any:
        applied_scopes.append(f"{scope}:{instance_id}")
        return SimpleNamespace(ok=True, error_code=None)

    class _DummySession:
        pass

    @asynccontextmanager
    async def fake_session_scope():
        yield _DummySession()

    async def fake_noop(*_args: Any, **_kwargs: Any) -> Any:
        return None

    async def fake_effective(self: ConfigService) -> Any:
        return SimpleNamespace(providers={})

    async def fake_access_snapshot(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(mode="off", allow_list=frozenset(), allow_groups=frozenset())

    async def fake_tz(*_args: Any, **_kwargs: Any) -> str:
        return "Asia/Shanghai"

    async def fake_revision(*_args: Any, **_kwargs: Any) -> int:
        return 1

    async def fake_worker_loop(_app: FastAPI) -> None:
        return None

    async def fake_stop_worker(_task: Any) -> None:
        return None

    monkeypatch.setattr(app_module, "init_engine", lambda _s: object())
    monkeypatch.setattr(app_module, "create_all_for_dev", fake_noop)
    monkeypatch.setattr(app_module, "dispose_engine", fake_noop)
    monkeypatch.setattr(app_module, "session_scope", fake_session_scope)
    monkeypatch.setattr(app_module, "_recover_dangling_turns", fake_noop)
    monkeypatch.setattr(app_module, "_bootstrap", fake_noop)
    monkeypatch.setattr(ConfigService, "effective", fake_effective)
    monkeypatch.setattr(ov_module, "current_access_snapshot", fake_access_snapshot)
    monkeypatch.setattr(pref_module, "owner_subject_id", fake_noop)
    monkeypatch.setattr(pref_module, "effective_user_timezone", fake_tz)
    monkeypatch.setattr(refresh_module, "current_revision", fake_revision)
    monkeypatch.setattr(ConnectorRuntime, "apply", fake_apply)

    import ling.domains.speech.asr_runtime as asr_runtime
    import ling.infra.db as db_module

    monkeypatch.setattr(db_module, "get_session_factory", lambda: None)
    monkeypatch.setattr(asr_runtime, "worker_loop", fake_worker_loop)
    monkeypatch.setattr(asr_runtime, "stop_worker", fake_stop_worker)

    settings = Settings(
        database_url=_TEST_DB_URL,
        data_dir=tmp_path,
        node_role="edge",
        attention_tickets_enabled=False,
    )
    app = create_app(settings)

    with caplog.at_level(logging.INFO, logger="ling.app"):
        async with app.router.lifespan_context(app):
            assert app.state.external_connectors_enabled is False
            assert applied_scopes == []

    assert any(
        "node_role=edge" in record.getMessage() and "OneBot" in record.getMessage()
        for record in caplog.records
    )


# ------------------------------------------------------------------ /v1/version 加法字段


async def test_version_endpoint_exposes_api_contract_and_node_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LING_COMMIT", "abc1234")
    for role in ("hub", "edge"):
        app = create_app(_make_settings(tmp_path, node_role=role))
        app.dependency_overrides[current_auth] = lambda: _auth_context(role="user")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/v1/version")
        assert resp.status_code == 200
        body = resp.json()
        assert body["schema_version"] == "v1"
        assert body["api_contract"] == version_routes.API_CONTRACT_VERSION == "1.0"
        assert body["node_role"] == role
        assert body["current"]
        assert body["commit"] == "abc1234"
        assert "web_manifest_sha256" in body
        assert resp.headers["cache-control"] == "no-store"


# ------------------------------------------------------------------ GET /v1/sync/snapshot


async def test_sync_snapshot_requires_owner_auth(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    app.dependency_overrides[current_auth] = lambda: _auth_context(role="user")
    app.dependency_overrides[persona_service] = lambda: _FakePersonaService(None)
    app.dependency_overrides[get_session] = lambda: object()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/sync/snapshot")
    assert resp.status_code == 403


async def test_sync_snapshot_returns_persona_public_canon_tombstones_and_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path, node_role="hub")
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

    # 写入 1 条 actor_public 与 1 条 subject_private：快照只能暴露 actor_public
    store = SelfCanonStore(tmp_path / SELF_CANON_FILENAME)
    store.add_entry(
        SelfCanonEntry(
            entry_id="canon_pub_1",
            actor_id=settings.actor_id,
            category="preference",
            statement="我喜欢乌龙茶",
            source="reply",
            visibility="actor_public",
            subject_id=None,
            created_at=now,
        )
    )
    store.add_entry(
        SelfCanonEntry(
            entry_id="canon_priv_1",
            actor_id=settings.actor_id,
            category="experience",
            statement="我私下跟你说的秘密",
            source="reply",
            visibility="subject_private",
            subject_id="subj_owner",
            created_at=now,
        )
    )

    persona_view = PersonaView(
        persona_id="persona_ling",
        revision=5,
        name="ling",
        display_name="灵",
        system_prompt="你是灵",
        traits={"tone": "warm"},
        boundaries=["不编造事实"],
    )

    fake_tombstones = [
        sync_routes.DeletionTombstoneOut(
            tombstone_id="tomb_1",
            subject_id="subj_1",
            generation=2,
            state="done",
            requested_at="2026-12-01T09:00:00+00:00",
            completed_at="2026-12-01T09:01:00+00:00",
        )
    ]

    async def fake_fetch_tombstones(_session: Any, **_kwargs: Any):
        return len(fake_tombstones), fake_tombstones

    monkeypatch.setattr(sync_routes, "_fetch_tombstones", fake_fetch_tombstones)

    app = create_app(settings)
    app.dependency_overrides[current_auth] = lambda: _auth_context(role="owner")
    app.dependency_overrides[persona_service] = lambda: _FakePersonaService(persona_view)
    app.dependency_overrides[get_session] = lambda: object()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/sync/snapshot")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"

    body = resp.json()
    assert body["node_role"] == "hub"
    assert body["actor_id"] == settings.actor_id
    assert body["persona"]["exists"] is True
    assert body["persona"]["persona_id"] == "persona_ling"
    assert body["persona"]["revision"] == 5
    assert body["persona"]["display_name"] == "灵"
    assert body["persona"]["boundaries"] == ["不编造事实"]

    # 严格只包含 actor_public
    assert len(body["self_canon"]) == 1
    assert body["self_canon"][0]["entry_id"] == "canon_pub_1"
    assert body["self_canon"][0]["visibility"] == "actor_public"

    assert body["tombstones_count"] == 1
    assert len(body["tombstones"]) == 1
    assert body["tombstones"][0]["tombstone_id"] == "tomb_1"
    assert body["tombstones"][0]["generation"] == 2

    # server_time 为合法 ISO 时间，cursor 非空
    parsed_time = datetime.fromisoformat(body["server_time"])
    assert parsed_time.tzinfo is not None
    assert body["cursor"].startswith("v1:")

    # 人格 revision 变化时 cursor 应随之变化
    updated_view = PersonaView(
        persona_id="persona_ling",
        revision=6,
        name="ling",
        display_name="灵",
        system_prompt="你是灵",
        traits={"tone": "warm"},
        boundaries=["不编造事实"],
    )
    app.dependency_overrides[persona_service] = lambda: _FakePersonaService(updated_view)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp2 = await client.get("/v1/sync/snapshot")
    assert resp2.status_code == 200
    assert resp2.json()["cursor"] != body["cursor"]


async def test_sync_snapshot_handles_missing_persona(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_fetch_tombstones(_session: Any, **_kwargs: Any):
        return 0, []

    monkeypatch.setattr(sync_routes, "_fetch_tombstones", fake_fetch_tombstones)

    settings = _make_settings(tmp_path, node_role="edge")
    app = create_app(settings)
    app.dependency_overrides[current_auth] = lambda: _auth_context(role="owner")
    app.dependency_overrides[persona_service] = lambda: _FakePersonaService(None)
    app.dependency_overrides[get_session] = lambda: object()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/sync/snapshot")
    assert resp.status_code == 200
    body = resp.json()
    assert body["persona"]["exists"] is False
    assert body["persona"]["revision"] == 0
    assert body["self_canon"] == []
    assert body["tombstones_count"] == 0
    assert body["tombstones"] == []


# ------------------------------------------------------------------ POST /v1/sync/turns


async def test_sync_turns_requires_owner_write_and_json(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    app.dependency_overrides[current_auth] = lambda: _auth_context(role="user")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/sync/turns",
            json={"device_id": "edge-laptop", "turns": []},
        )
    assert resp.status_code == 403

    app.dependency_overrides[current_auth] = lambda: _auth_context(role="owner")
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp_bad_ct = await client.post(
            "/v1/sync/turns",
            content=b'{"device_id": "edge-laptop", "turns": []}',
            headers={"content-type": "text/plain"},
        )
    assert resp_bad_ct.status_code == 422


async def test_sync_turns_validates_non_empty_device_and_client_turn_id(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    app.dependency_overrides[current_auth] = lambda: _auth_context(role="owner")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post(
            "/v1/sync/turns",
            json={"device_id": "   ", "turns": []},
        )
        assert r1.status_code == 422

        r2 = await client.post(
            "/v1/sync/turns",
            json={
                "device_id": "edge-1",
                "turns": [
                    {
                        "client_turn_id": "  ",
                        "session_id": "s1",
                        "user_text": "hi",
                        "actor_text": "hello",
                        "created_at": "2026-12-01T10:00:00Z",
                    }
                ],
            },
        )
        assert r2.status_code == 422


async def test_sync_turns_idempotent_dedup_per_device_and_turn_id(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    app.dependency_overrides[current_auth] = lambda: _auth_context(role="owner")
    transport = httpx.ASGITransport(app=app)

    batch_1 = {
        "device_id": "edge-macbook",
        "turns": [
            {
                "client_turn_id": "t-001",
                "session_id": "sess-1",
                "user_text": "早安",
                "actor_text": "早安呀",
                "created_at": "2026-12-01T08:00:00Z",
            },
            {
                "client_turn_id": "t-002",
                "session_id": "sess-1",
                "user_text": "今天天气怎么样",
                "actor_text": "挺晴朗的",
                "created_at": "2026-12-01T08:01:00Z",
            },
        ],
    }

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 首次提交：全部接收
        r1 = await client.post("/v1/sync/turns", json=batch_1)
        assert r1.status_code == 200
        assert r1.headers["cache-control"] == "no-store"
        assert r1.json() == {"accepted": 2, "duplicate": 0, "total_received": 2}

        # 重复提交同一批次：全部去重
        r2 = await client.post("/v1/sync/turns", json=batch_1)
        assert r2.status_code == 200
        assert r2.json() == {"accepted": 0, "duplicate": 2, "total_received": 2}

        # 混合批次：1 条历史重复 + 1 条新轮次 + 1 条同批重复
        r3 = await client.post(
            "/v1/sync/turns",
            json={
                "device_id": "edge-macbook",
                "turns": [
                    {
                        "client_turn_id": "t-001",
                        "session_id": "sess-1",
                        "user_text": "早安",
                        "actor_text": "早安呀",
                        "created_at": "2026-12-01T08:00:00Z",
                    },
                    {
                        "client_turn_id": "t-003",
                        "session_id": "sess-1",
                        "user_text": "中午吃什么",
                        "actor_text": "拉面不错",
                        "created_at": "2026-12-01T12:00:00Z",
                    },
                    {
                        "client_turn_id": "t-003",
                        "session_id": "sess-1",
                        "user_text": "中午吃什么",
                        "actor_text": "拉面不错",
                        "created_at": "2026-12-01T12:00:00Z",
                    },
                ],
            },
        )
        assert r3.status_code == 200
        assert r3.json() == {"accepted": 1, "duplicate": 2, "total_received": 3}

        # 不同 device_id 使用相同的 client_turn_id：独立去重域，应接收
        r4 = await client.post(
            "/v1/sync/turns",
            json={
                "device_id": "edge-iphone",
                "turns": [
                    {
                        "client_turn_id": "t-001",
                        "session_id": "sess-mobile",
                        "user_text": "手机端早安",
                        "actor_text": "手机端也早安",
                        "created_at": "2026-12-01T08:05:00Z",
                    }
                ],
            },
        )
        assert r4.status_code == 200
        assert r4.json() == {"accepted": 1, "duplicate": 0, "total_received": 1}
