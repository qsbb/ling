"""Exercise the actual offline CLI against the same isolated schema as the online operation."""

import asyncio
import sys
from pathlib import Path

import pytest

from ling.domains.memory.restore_privacy import ForgetState
from ling.infra import models as m
from ling.infra.db import session_scope
from tests.integration.test_source_forget_scope import (
    ARCHIVE,
    SOURCE,
    _check_rows,
    _expected,
    _fact,
    _seed,
    _snapshot,
)

pytestmark = pytest.mark.w0_web


async def _run(env, module="ling.kernel.restore_privacy", **markers):
    assert env.schema and env.schema == env.settings.db_search_path
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", module,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={
            "LING_DATABASE_URL": env.settings.database_url,
            "LING_DB_SEARCH_PATH": env.schema,
            "LING_TEST_MODE": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )
    _, errors = await process.communicate(ForgetState.model_validate(markers).model_dump_json().encode())
    return process.returncode, errors.decode()


async def test_restore_checks_identity_and_replays_in_one_transaction(web_env):
    before = await _seed()
    # The second marker belongs to the wrong window. Even the fully applied first one must roll back.
    bad = dict(SOURCE, message_id="elsewhere", turn_id="t3", subject_id="other")
    status, error = await _run(web_env, sources=[SOURCE, bad])
    assert status != 0 and "restored_memory_source_identity_mismatch" in error
    assert await _snapshot() == before

    status, error = await _run(web_env, sources=[SOURCE])
    assert status == 0, error
    final = await _snapshot()
    _check_rows(final, _expected(before, imported=False), auto_updated={
        ("IntentRow", "direct"), ("IntentRow", "closed"), ("IntentRow", "followup"), ("WorkRow", "hit"),
    })
    status, error = await _run(web_env, sources=[SOURCE])
    assert status == 0, error
    assert await _snapshot() == final


async def test_import_marker_also_clears_a_restored_copy_after_an_account_split(web_env):
    before = await _seed()
    status, error = await _run(web_env, imports=[ARCHIVE])
    assert status == 0, error
    expected = _expected(before, imported=True)
    assert await _snapshot() == expected

    # The marker is keyed by archive provenance. Identical text from a different key must survive.
    async with session_scope() as db:
        db.add(_fact("restored", "other", import_key=ARCHIVE["source_key"]))
        db.add(m.WindowContext(id="new", window_id="home", summary="独立材料"))
    copied = await _snapshot()
    status, error = await _run(web_env, imports=[ARCHIVE])
    assert status == 0, error
    for table in (m.WindowContext, m.PromptSnapshot, m.MemoryRetrievalLog, m.HandoffCapsuleRow):
        del expected[table.__name__, "away"]
    expected["WindowContext", "new"] = copied["WindowContext", "new"]
    assert await _snapshot() == expected


async def test_stale_restore_command_cannot_report_a_false_success(web_env):
    before = await _seed()
    status, error = await _run(web_env, "ling.domains.memory.restore_privacy", sources=[SOURCE])
    assert status != 0 and "遗忘恢复入口已更新" in error
    assert await _snapshot() == before
