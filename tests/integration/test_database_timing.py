"""连接复用时，获取连接和执行语句各有自己的成功样本。"""

import pytest
from sqlalchemy import literal, select
from sqlalchemy.exc import DBAPIError

from ling.infra.db import build_engine
from ling.infra.db_timing import DatabaseTiming
from tests.integration.conftest import TestEnv


async def test_one_checkout_can_run_multiple_statements(logged_in: TestEnv) -> None:
    engine = build_engine(logged_in.settings, pool_size=1, max_overflow=0)
    timings = DatabaseTiming()
    try:
        async with engine.connect() as connection:
            await connection.scalar(select(1))
        timings.observe(engine)
        async with engine.connect() as connection:
            assert await connection.scalar(select(1)) == 1
            assert await connection.scalar(select(2)) == 2
            with pytest.raises(DBAPIError):
                await connection.scalar(select(literal(1) / literal(0)))
        assert timings.summary()["query"]["count"] == 2
        assert timings.summary()["acquire"]["count"] == 1
        async with engine.connect() as connection:
            assert await connection.scalar(select(3)) == 3
        assert timings.summary()["query"]["count"] == 3
        assert timings.summary()["acquire"]["count"] == 2
    finally:
        await engine.dispose()
