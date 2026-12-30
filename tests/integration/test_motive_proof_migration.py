"""Upgrade existing private wishes unchanged and protect retained proofs on rollback."""
import asyncio

import pytest

from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)


def test_motive_proof_upgrade_and_data_bearing_rollback() -> None:
    with _temporary_database() as url:
        previous, new = "0196_group_transfer", "0197_motive_proofs"
        _run_alembic("upgrade", url, previous)
        asyncio.run(_execute(url, """
            INSERT INTO life_motives
                (id, actor_id, persona_id, state, text, revision, privacy_revision, sources, created_at, updated_at)
            VALUES ('motive_sample', 'a', 'p', 'active', '想再试一次', 2, 1, '{"gap":"v1"}', now(), now())
        """))
        _run_alembic("upgrade", url, new)
        check = "SELECT text, revision, sources->>'gap', prior_sources IS NULL FROM life_motives"
        assert asyncio.run(_fetch(url, check)) == [("想再试一次", 2, "v1", True)]
        _run_alembic("downgrade", url, previous)
        _run_alembic("upgrade", url, new)
        asyncio.run(_execute(url, """UPDATE life_motives SET prior_sources='{"past":{"gap":"v0"}}'"""))
        with pytest.raises(RuntimeError, match="旧牵挂"):
            _run_alembic("downgrade", url, previous)
        assert _current_version(url) == new
        assert asyncio.run(_fetch(url, check)) == [("想再试一次", 2, "v1", False)]
        assert asyncio.run(_fetch(url, "SELECT prior_sources->'past'->>'gap' FROM life_motives")) == [("v0",)]
