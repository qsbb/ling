"""An old Companion import predates the plugin, persona and document fields."""

from urllib.parse import quote

import pytest
from sqlalchemy import select

from ling.domains.memory import astrbot_import
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow
from tests.integration.test_astrbot_archives import (
    BOT_QQ,
    EARLY,
    OWNER_QQ,
    _bind,
    _bundle,
    _commit,
    _copy,
    _lm,
    _lm_row,
    _native_archive,
    _native_entry,
    _preview,
)

pytestmark = pytest.mark.w0_web


async def _legacy(env) -> str:
    await _bind(env)
    data = _native_archive(_native_entry("mc-7", content=EARLY))
    await _commit(env, data, await _preview(env, data))
    async with session_scope() as db:
        original = (await db.scalars(select(MemoryRow))).one()
        added = {"library", "persona_id", "source_plugin", "document_id", "export_format", "replaces",
                 "original_session", "target_actor", "target_persona", "target_window", "sayability"}
        original.import_source = {k: v for k, v in original.import_source.items() if k not in added}
        return original.id


async def test_joint_export_bridges_pre_upgrade_row_before_batched_dedup(logged_in, monkeypatch):
    env = logged_in
    key = await _legacy(env)
    living, copy = _lm(_lm_row()), _native_archive(_copy())
    monkeypatch.setattr(astrbot_import, "RECORD_BATCH_SIZE", 1)
    for data in (_bundle(living, copy), _bundle(copy, living)):
        p = await _preview(env, data)
        assert (p["accepted"], p["duplicates"], p["linked_sources"]) == (0, 2, 2)
    p = await _preview(env, _bundle(living, copy))
    receipt = await _commit(env, _bundle(living, copy), p)
    assert receipt["imported"] == 0 and receipt["duplicates"] == 2
    for data in (living, copy):
        assert (await _preview(env, data))["duplicates"] == 1
    async with session_scope() as db:
        assert (await db.scalars(select(MemoryRow.id))).all() == [key]
    assert (await env.client.post(f"/v1/memory/{key}/forget")).status_code == 200
    assert (await _preview(env, living))["skip_reasons"] == {"forgotten": 1}


async def test_legacy_forget_covers_a_proven_copy_but_not_an_unrelated_library(logged_in):
    env = logged_in
    key = await _legacy(env)
    assert (await env.client.post(f"/v1/memory/{key}/forget")).status_code == 200
    living, copy = _lm(_lm_row()), _native_archive(_copy())
    for data in (_bundle(living, copy), _bundle(copy, living)):
        p = await _preview(env, data)
        assert p["accepted"] == 0 and p["skip_reasons"] == {"forgotten": 2}
        assert EARLY not in str(p)
    other = await _preview(env, data, headers={"X-Ling-Import-Library": "separate"})
    assert (other["accepted"], other["duplicates"]) == (1, 1)


async def test_restricted_living_copy_retires_the_pre_upgrade_companion_row(logged_in):
    env = logged_in
    await _legacy(env)
    hidden = _lm(_lm_row(metadata={"visibility": "private", "disclosed": False}))
    data = _bundle(hidden, _native_archive(_copy()))
    p = await _preview(env, data)
    assert (p["accepted"], p["withdrawn"], p["skip_reasons"]) == (0, 1, {"restricted": 2})
    await _commit(env, data, p)
    async with session_scope() as db:
        assert (await db.scalars(select(MemoryRow))).one().archive_reason == "source_restricted"


async def test_current_unattributed_record_and_other_personas_keep_their_own_ids(logged_in):
    env = logged_in
    await _bind(env)
    blank = _native_archive(_native_entry("mc-7", content=EARLY))
    await _commit(env, blank, await _preview(env, blank))
    copy = _native_archive(_copy())
    first = _bundle(_lm(_lm_row()), copy)
    p = await _preview(env, first)
    assert (p["accepted"], p["duplicates"]) == (1, 1)
    await _commit(env, first, p)
    second = _bundle(_lm(_lm_row(persona_id="晓月")), copy)
    other = await _preview(env, second, headers={
        "X-Ling-Import-Persona": quote("晓月"), "X-Ling-Import-Owner-QQ": OWNER_QQ, "X-Ling-Import-Bot-QQ": BOT_QQ,
    })
    assert (other["accepted"], other["linked_sources"], other["skipped"]) == (1, 0, 1)
    assert (await _preview(env, blank))["duplicates"] == 1
