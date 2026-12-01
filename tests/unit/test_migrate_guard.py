"""migrate.py 生产保护与 PostgreSQL 咨询锁单元测试。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling import migrate


class _FakeResult:
    def __init__(self, value: object = "PostgreSQL 16.4") -> None:
        self._value = value

    def scalar_one(self) -> object:
        return self._value


class _FakeConn:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def execute(self, statement: object, params: dict | None = None) -> _FakeResult:
        sql = str(statement)
        if "pg_advisory_lock" in sql:
            assert params == {"key": migrate.MIGRATE_ADVISORY_LOCK_KEY}
            self.events.append("lock")
            return _FakeResult(None)
        if "pg_advisory_unlock" in sql:
            assert params == {"key": migrate.MIGRATE_ADVISORY_LOCK_KEY}
            self.events.append("unlock")
            return _FakeResult(None)
        if "SELECT version()" in sql:
            self.events.append("version")
            return _FakeResult("PostgreSQL 16.4, compiled by gcc")
        self.events.append(f"sql:{sql}")
        return _FakeResult(None)

    async def commit(self) -> None:
        self.events.append("commit")


class _FakeEngine:
    def __init__(self, dialect_name: str, events: list[str]) -> None:
        self.dialect = SimpleNamespace(name=dialect_name)
        self._events = events

    @asynccontextmanager
    async def connect(self):
        yield _FakeConn(self._events)


@pytest.mark.asyncio
async def test_upgrade_production_refuses_create_all_fallback(monkeypatch) -> None:
    events: list[str] = []
    fake_engine = _FakeEngine("postgresql", events)
    create_all = AsyncMock()
    dispose = AsyncMock()

    monkeypatch.setattr(
        migrate,
        "get_settings",
        lambda: SimpleNamespace(
            env="production",
            database_url="postgresql+asyncpg://ling:pw@db:5432/ling",
        ),
    )
    monkeypatch.setattr(migrate, "init_engine", lambda _s: fake_engine)
    monkeypatch.setattr(migrate, "dispose_engine", dispose)
    monkeypatch.setattr(migrate, "create_all_for_dev", create_all)
    monkeypatch.setattr(migrate, "_alembic_available", AsyncMock(return_value=False))

    with pytest.raises(RuntimeError, match="production"):
        await migrate.upgrade()

    create_all.assert_not_awaited()
    dispose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", ["dev", "test"])
async def test_upgrade_dev_or_test_allows_create_all_fallback(
    monkeypatch, env_name: str
) -> None:
    events: list[str] = []
    fake_engine = _FakeEngine("postgresql", events)
    create_all = AsyncMock()
    dispose = AsyncMock()

    monkeypatch.setattr(
        migrate,
        "get_settings",
        lambda: SimpleNamespace(
            env=env_name,
            database_url="postgresql+asyncpg://ling:pw@db:5432/ling",
        ),
    )
    monkeypatch.setattr(migrate, "init_engine", lambda _s: fake_engine)
    monkeypatch.setattr(migrate, "dispose_engine", dispose)
    monkeypatch.setattr(migrate, "create_all_for_dev", create_all)
    monkeypatch.setattr(migrate, "_alembic_available", AsyncMock(return_value=False))

    rc = await migrate.upgrade()

    assert rc == 0
    create_all.assert_awaited_once_with(fake_engine)
    dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_upgrade_acquires_and_releases_pg_advisory_lock_around_alembic(
    monkeypatch,
) -> None:
    events: list[str] = []
    fake_engine = _FakeEngine("postgresql", events)
    dispose = AsyncMock()

    class _FakeCfg:
        def set_main_option(self, key: str, value: str) -> None:
            events.append(f"opt:{key}")

    def _fake_alembic_upgrade(cfg: object, revision: str) -> None:
        events.append(f"alembic:{revision}")

    monkeypatch.setattr(
        migrate,
        "get_settings",
        lambda: SimpleNamespace(
            env="production",
            database_url="postgresql+asyncpg://ling:pw@db:5432/ling",
        ),
    )
    monkeypatch.setattr(migrate, "init_engine", lambda _s: fake_engine)
    monkeypatch.setattr(migrate, "dispose_engine", dispose)
    monkeypatch.setattr(migrate, "_alembic_available", AsyncMock(return_value=True))
    monkeypatch.setattr(migrate, "_alembic_config", lambda: _FakeCfg())

    import alembic.command

    monkeypatch.setattr(alembic.command, "upgrade", _fake_alembic_upgrade)

    rc = await migrate.upgrade()

    assert rc == 0
    assert events.index("lock") < events.index("alembic:head") < events.index("unlock")
    assert events.index("unlock") < events.index("version")
    dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_upgrade_releases_pg_advisory_lock_on_alembic_failure(
    monkeypatch,
) -> None:
    events: list[str] = []
    fake_engine = _FakeEngine("postgresql", events)
    dispose = AsyncMock()

    class _FakeCfg:
        def set_main_option(self, key: str, value: str) -> None:
            pass

    def _failing_alembic_upgrade(cfg: object, revision: str) -> None:
        events.append("alembic:boom")
        raise RuntimeError("migration failed")

    monkeypatch.setattr(
        migrate,
        "get_settings",
        lambda: SimpleNamespace(
            env="production",
            database_url="postgresql+asyncpg://ling:pw@db:5432/ling",
        ),
    )
    monkeypatch.setattr(migrate, "init_engine", lambda _s: fake_engine)
    monkeypatch.setattr(migrate, "dispose_engine", dispose)
    monkeypatch.setattr(migrate, "_alembic_available", AsyncMock(return_value=True))
    monkeypatch.setattr(migrate, "_alembic_config", lambda: _FakeCfg())

    import alembic.command

    monkeypatch.setattr(alembic.command, "upgrade", _failing_alembic_upgrade)

    with pytest.raises(RuntimeError, match="migration failed"):
        await migrate.upgrade()

    assert events.index("lock") < events.index("alembic:boom") < events.index("unlock")
    dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_pg_advisory_lock_is_noop_on_non_postgresql() -> None:
    events: list[str] = []
    fake_engine = _FakeEngine("sqlite", events)

    async with migrate._pg_advisory_lock(
        fake_engine, database_url="sqlite+aiosqlite:///:memory:"
    ) as acquired:
        assert acquired is False

    assert events == []
