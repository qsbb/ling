"""Shared PostgreSQL fixtures for database behavior tests."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from ling.infra.db import Base
from ling.infra.orm_registry import import_all_models


@asynccontextmanager
async def isolated_schema(database_url: str, schema: str) -> AsyncIterator[None]:
    """只在本事务刚创建的空 schema 中省去逐表存在性查询。"""
    import_all_models()
    admin = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            await conn.run_sync(Base.metadata.create_all, checkfirst=False)
        try:
            yield
        finally:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    finally:
        await admin.dispose()


@pytest_asyncio.fixture
async def postgres_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Create an isolated schema on the local ling_test PostgreSQL database."""
    database_url = os.environ.get(
        "LING_TEST_DATABASE_URL",
        "postgresql+asyncpg://ling@127.0.0.1:55432/ling_test",
    )
    url = make_url(database_url)
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in {"127.0.0.1", "localhost", "::1"}
        or url.database != "ling_test"
    ):
        pytest.fail("数据库行为测试必须使用本机 ling_test PostgreSQL 测试库")

    schema = f"unit_{uuid.uuid4().hex[:12]}"
    async with isolated_schema(database_url, schema):
        engine = create_async_engine(
            database_url,
            connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            await engine.dispose()
