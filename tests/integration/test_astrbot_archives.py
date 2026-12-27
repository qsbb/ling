"""Portable and selected exports, mixed files, missing attribution and source identity."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MemoryImportAlias, MemoryImportForgetMarker, MemoryRow, Message
from tests.integration.test_archive_gists import EARLY, _compile, _index, _job
from tests.integration.test_astrbot_memory_import import (
    BOT_QQ,
    HEADERS,
    OWNER_QQ,
    PREFIX,
    _bind,
    _native_archive,
    _native_entry,
)
from tests.integration.test_memory_gists import consolidate

pytestmark = pytest.mark.w0_web
SESSION = f"default:FriendMessage:{OWNER_QQ}"
PERSONA = "夜灯"
OTHER = "100200444"


def _lm_row(n=17, text=EARLY, **kw):
    stamp = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    return {
        "original_id": n, "content": text, "importance": 0.99, "session_id": SESSION,
        "persona_id": PERSONA, "metadata": {"status": "active", "create_time": stamp},
        "storage_created_at": stamp, "storage_updated_at": stamp, "source_messages": [], **kw,
    }


def _lm(*rows):
    return json.dumps({
        "memories": list(rows), "format": "livingmemory", "schema_version": 1, "memory_count": len(rows),
    }, ensure_ascii=False, indent=2).encode()


def _panel(*rows):
    return json.dumps({
        "schema": "memory_companion.memories_export.v1", "count": len(rows), "memories": list(rows),
    }, ensure_ascii=False).encode()


def _csv(row):
    stream = io.StringIO()
    fields = (
        "original_id", "content", "importance", "session_id", "persona_id", "memory_type",
        "status", "topics", "key_facts", "metadata", "source_messages",
    )
    writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerow({
        **row, "metadata": json.dumps(row["metadata"]), "source_messages": json.dumps(row["source_messages"]),
        "memory_type": "GENERAL", "status": "active", "topics": "[]", "key_facts": "[]",
    })
    return b"\xef\xbb\xbf" + stream.getvalue().encode()


def _bundle(*files):
    header = {"format": "ling-astrbot-files", "version": 1, "sizes": [len(f) for f in files]}
    return json.dumps(header, separators=(",", ":")).encode() + b"\n" + b"".join(files)


def _copy(key="mc-7", **kw):
    return _native_entry(key, content=EARLY, source_plugin="livingmemory", reality_level="imported_summary",
                         sayability="indirect", metadata={
                             "source_row_id": 17, "source_table": "documents", "owner_bot_id": BOT_QQ,
                             "persona_id": PERSONA, "livingmemory_original_session_id": SESSION,
                             **kw,
                         })


async def _preview(env, data, *, headers=None):
    response = await env.client.post(PREFIX + "/preview", content=data, headers={**HEADERS, **(headers or {})})
    assert response.status_code == 200, response.text
    return response.json()


async def _commit(env, data, p, *, headers=None, code=200):
    destination = p["destination"]
    response = await env.client.post(PREFIX + "/commit", content=data, headers={
        **HEADERS, "X-Ling-Import-Owner-QQ": destination["qq"],
        "X-Ling-Import-Bot-QQ": destination["bot_qq"], "X-Ling-Import-Persona": quote(p["source_persona"]),
        "X-Ling-Import-Library": quote(p["library"]), "X-Ling-Import-Token": p["confirmation_token"],
        **(headers or {}),
    })
    assert response.status_code == code, response.text
    return response.json()


async def test_livingmemory_native_json_does_not_convert_private_or_invalidated_material_to_facts(
    logged_in, monkeypatch,
):
    env = logged_in
    await _bind(env)
    w = await consolidate(env, monkeypatch)
    data = _lm(
        _lm_row(metadata={"status": "active", "update_history": [{"previous_content": "未公开旧版本"}]},
                source_messages=[
                    {"id": 123, "sender_id": OWNER_QQ, "session_id": SESSION, "role": "user",
                     "content": "原始聊天内容不能被再次转成摘要", "platform": "aiocqhttp"},
                ]),
        _lm_row(18, "未公开惊喜", metadata={"visibility": "private", "disclosed": False}),
        _lm_row(19, "旧的约定", metadata={"status": "active", "superseded_by": 20}),
        _lm_row(21, "归档的电影", metadata={"status": "archived"}),
        _lm_row(22, "别人的私聊", session_id="default:FriendMessage:" + OTHER),
        _lm_row(23, "全局内容", session_id="livingmemory:global"),
        _lm_row(24, "混入群聊", source_messages=[{"session_id": "default:GroupMessage:1234567"}]),
        _lm_row(25, "混入别人的话", source_messages=[{"sender_id": OTHER, "role": "user"}]),
        _lm_row(26, "来自其他平台", source_messages=[{"platform": "discord"}]),
        _lm_row(27, "旧说法", metadata={"status": "active"}),
        _lm_row(28, "后来澄清喜欢的是那排树。", metadata={"superseded_memory_ids": [27]}),
    )
    p = await _preview(env, data)
    assert p["accepted"] == 2 and p["experiences"] == 2, p
    assert p["destination"]["bot_qq"] == "" and p["source_persona"] == PERSONA
    assert p["skip_reasons"] == {"restricted": 1, "inactive": 3, "outside_private_pair": 5}
    assert "未公开" not in str(p) and "原始聊天" not in str(p)
    receipt = await _commit(env, data, p)
    assert receipt["imported"] == receipt["queued"] == 2
    items = (await env.client.get("/v1/memory?view=library&source=astrbot_livingmemory")).json()["memories"]
    assert len(items) == 2 and "未公开" not in str(items) and "原始聊天" not in str(items)
    assert all(r["kind"] == "episode" and r["origin"] == "model_inference" and r["confidence"] != 0.99 for r in items)
    assert {i["import_source"]["document_id"] for i in items} == {"17", "28"}
    await worker.handle_memory_gist(await _job())
    assert len(await _index(env)) == 3
    text, _ = await _compile(env, w)
    assert "画了一张街景" in text and "未公开" not in text and "原始聊天" not in text
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id).where(Message.text.contains("旧的约定")))


async def test_mixed_plugin_one_origin_across_order_reimport_changes_and_forget(logged_in):
    env = logged_in
    await _bind(env)
    living = _lm(_lm_row())
    copy = _native_archive(_copy())
    multi = _bundle(copy, living)
    p = await _preview(env, multi)
    assert p["accepted"] == p["duplicates"] == p["linked_sources"] == 1, p
    assert p["formats"] == {"portable": 1, "livingmemory": 1}
    await _commit(env, _bundle(living, copy), p, code=409)
    receipt = await _commit(env, multi, p)
    assert (receipt["imported"], receipt["duplicates"]) == (1, 1)
    for data in (living, copy, _bundle(living, copy)):
        again = await _preview(env, data)
        assert again["accepted"] == 0 and again["confirmation_token"] is None
    other_copy = _native_archive(_copy("mc-9"))
    match = await _preview(env, other_copy)
    assert (match["linked_sources"], match["duplicates"], match["accepted"]) == (1, 1, 0)
    await _commit(env, other_copy, match)
    change = await _preview(env, _lm(_lm_row(text="更改了来源正文。")))
    assert (change["accepted"], change["duplicates"], change["changed"]) == (0, 1, 1)
    async with session_scope() as db:
        original = (await db.scalars(select(MemoryRow))).one()
        assert original.text == EARLY
    assert (await env.client.post("/v1/memory/" + original.id + "/forget")).status_code == 200
    for data in (living, copy, other_copy, _native_archive(_copy("different-id"))):
        assert (await _preview(env, data))["skip_reasons"] == {"forgotten": 1}
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryImportAlias.alias_key))
        assert len((await db.scalars(select(MemoryImportForgetMarker))).all()) == 3


async def test_libraries_and_personas_are_explicit_and_bound_to_confirmation(logged_in):
    env = logged_in
    await _bind(env)
    a, b = _lm_row(), _lm_row(persona_id="晓月", text="晓月的历史")
    data = _lm(a, b)
    choices = await _preview(env, data)
    assert {v["persona_id"] for v in choices["sources"]} == {PERSONA, "晓月"}
    h = {"X-Ling-Import-Persona": quote(PERSONA), "X-Ling-Import-Owner-QQ": OWNER_QQ,
         "X-Ling-Import-Library": quote("旧库A")}
    p = await _preview(env, data, headers=h)
    assert p["accepted"] == 1 and "晓月的历史" not in str(p)
    await _commit(env, data, p, headers={"X-Ling-Import-Library": "B"}, code=409)
    await _commit(env, data, p, headers={"X-Ling-Import-Persona": quote("晓月")}, code=409)
    await _commit(env, data, p)
    assert (await _preview(env, _lm(a), headers=h))["duplicates"] == 1
    assert (await _preview(env, _lm(a), headers={**h, "X-Ling-Import-Library": "B"}))["accepted"] == 1
    assert (await _preview(env, _lm(b), headers={**h, "X-Ling-Import-Persona": quote("晓月")}))["accepted"] == 1


async def test_panel_csv_and_late_acl_policy(logged_in):
    env = logged_in
    await _bind(env)
    row = _native_entry("selected", content="旧书店外的鸢尾花")["data"]
    for name in ("metadata", "message_id", "platform"):
        row.pop(name)
    row.update(owner_bot_id=BOT_QQ, persona_id=PERSONA, sensitivity="private",
               validity_status="active", evidence_preview="不完整的旧原话")
    panel = _panel(row, {**row, "id": "expired", "valid_to": "2024-01-01T00:00:00Z"})
    p = await _preview(env, panel)
    assert p["accepted"] == 1 and p["skip_reasons"] == {"expired": 1}
    assert "不完整的旧原话" not in str(p)
    await _commit(env, panel, p)
    csv_data = _csv(_lm_row(42, "'=这是一条被转义的,多行\n摘要"))
    p = await _preview(env, csv_data)
    assert p["formats"] == {"csv": 1} and p["sample"][0]["text"] == "=这是一条被转义的,多行\n摘要"
    await _commit(env, csv_data, p)
    blocked = _native_archive(
        _native_entry("denied", content="这条内容不可展示"),
        {"record_type": "acl_policy", "data": {
            "window_scope": "private", "window_id": OWNER_QQ, "recall_enabled": 0,
        }},
    )
    p = await _preview(env, blocked)
    assert p["skip_reasons"] == {"restricted": 1} and "不可展示" not in str(p)
    assert p["confirmation_token"] is None
    incomplete = json.loads(_lm(_lm_row()))
    incomplete["memory_count"] = 9
    for bad in (_bundle(panel, csv_data)[:-1], json.dumps(incomplete).encode(), panel[:-18]):
        result = await env.client.post(PREFIX + "/preview", content=bad, headers=HEADERS)
        assert result.status_code == 422


async def test_later_file_replaces_an_earlier_document_and_old_backfill_cannot_restore_it(logged_in, monkeypatch):
    env = logged_in
    await _bind(env)
    w = await consolidate(env, monkeypatch)
    old = _lm(_lm_row())
    await _commit(env, old, await _preview(env, old))
    await worker.handle_memory_gist(await _job())
    assert "一张街景" in (await _compile(env, w))[0]
    successor = _lm(_lm_row(
        18, "后来更正说，在银杏树下用蓝色铅笔画的是一只山雀。",
        metadata={"superseded_memory_ids": [17, 19]},
    ))
    p = await _preview(env, successor)
    assert p["withdrawn"] == 1 and p["accepted"] == 1
    assert len(await _index(env)) == 2
    await _commit(env, successor, p)
    assert len(await _index(env)) == 1
    await worker.handle_memory_gist(await _job())
    text, _ = await _compile(env, w)
    assert "一只山雀" in text and "一张街景" not in text
    assert (await _preview(env, _lm(_lm_row(19))))["skip_reasons"] == {"inactive": 1}
    assert (await _preview(env, old))["accepted"] == 0
    # The old preview cannot withdraw a different set of rows.
    await _commit(env, successor, p, code=409)


async def test_hidden_copy_wins_over_a_permissive_export_and_earlier_record(logged_in):
    env = logged_in
    await _bind(env)
    hidden = _lm(_lm_row(metadata={"visibility": "private", "disclosed": "false"}))
    portable = _native_archive(_copy())
    for data in (_bundle(hidden, portable), _bundle(portable, hidden)):
        p = await _preview(env, data)
        assert p["accepted"] == 0 and p["skip_reasons"] == {"restricted": 2}
        assert "街景" not in str(p)
    await _commit(env, portable, await _preview(env, portable))
    restricted = await _preview(env, hidden)
    assert restricted["withdrawn"] == 1 and restricted["accepted"] == 0
    await _commit(env, hidden, restricted)
    listing = await env.client.get("/v1/memory?view=library&source=astrbot&include=all")
    assert "街景" not in listing.text and not listing.json()["total"]


async def test_user_scoped_documents_use_their_original_key_and_only_proven_private_sessions(logged_in):
    env = logged_in
    await _bind(env)
    scope = "livingmemory:user:aiocqhttp:" + OWNER_QQ
    proof = [{"session_id": SESSION, "sender_id": OWNER_QQ, "platform": "aiocqhttp"}]
    living = _lm(_lm_row(session_id=scope, source_messages=proof))
    migrated = _native_archive(_copy(livingmemory_original_session_id=scope))
    for bundle in (_bundle(migrated, living), _bundle(living, migrated)):
        p = await _preview(env, bundle)
        assert (p["accepted"], p["duplicates"]) == (1, 1), p
    hidden = _lm(_lm_row(session_id=scope, source_messages=proof,
                         metadata={"visibility": "private", "disclosed": False}))
    p = await _preview(env, _bundle(migrated, hidden))
    assert p["accepted"] == 0 and p["skip_reasons"] == {"restricted": 2}, p
    data = _lm(
        _lm_row(session_id=scope, source_messages=proof),
        _lm_row(18, "缺少实际会话", session_id=scope),
        _lm_row(19, "来源平台不一致", session_id=scope.replace("aiocqhttp", "discord"), source_messages=proof),
        _lm_row(20, "来源账号不一致", session_id=scope.replace(OWNER_QQ, OTHER), source_messages=proof),
        _lm_row(21, "聚合过群聊", session_id=scope, source_messages=proof,
                metadata={"source_windows": [{"session_id": "default:GroupMessage:100200400"}]}),
    )
    p = await _preview(env, data)
    assert p["accepted"] == 1 and p["skip_reasons"] == {"outside_private_pair": 4}, p
    await _commit(env, data, p)
    assert (await _preview(env, migrated))["duplicates"] == 1
    async with session_scope() as db:
        saved = (await db.scalars(select(MemoryRow))).one()
        assert saved.import_source["session_id"] == SESSION
        assert saved.import_source["original_session"] == scope


async def test_large_csv_source_and_invalid_control_character_are_handled_per_record(logged_in):
    env = logged_in
    await _bind(env)
    # A large thread in one CSV field must not reject an otherwise tiny summary.
    csv_data = _csv(_lm_row(source_messages=[{
        "id": 123, "session_id": SESSION, "sender_id": OWNER_QQ, "content": "x" * 160_000,
    }]))
    bad = _lm(_lm_row(18, "不应导入损坏的消息编号", source_messages=[{"id": "bad\x00id"}]))
    data = _bundle(csv_data, bad)
    p = await _preview(env, data)
    assert p["accepted"] == 1 and p["skip_reasons"] == {"invalid_record": 1}, p
    assert (await _commit(env, data, p))["imported"] == 1


async def test_livingmemory_lifetime_survives_a_companion_copy_and_missing_portable_dates(logged_in):
    env = logged_in
    await _bind(env)
    expired = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    p = await _preview(env, _native_archive(_copy(livingmemory_metadata={"expires_at": expired})))
    assert p["skip_reasons"] == {"expired": 1}
    later = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    copy = _native_archive(_copy())
    dated = _lm(_lm_row(metadata={"valid_from": later}))
    end = _lm(_lm_row(metadata={"expires_at": later}))
    for files in ((copy, dated), (dated, copy)):
        p = await _preview(env, _bundle(*files))
        assert p["accepted"] == 0 and p["skip_reasons"] == {"not_yet_valid": 2}, p
    for files in ((copy, end), (end, copy)):
        p = await _preview(env, _bundle(*files))
        assert p["accepted"] == 1 and p["sample"][0]["valid_until"] is not None, p
    data = _bundle(copy, end)
    await _commit(env, data, await _preview(env, data))
    async with session_scope() as db:
        assert (await db.scalars(select(MemoryRow))).one().valid_until == datetime.fromisoformat(later)


async def test_explicit_persona_selection_and_no_direct_links_between_distinct_libraries(logged_in, monkeypatch):
    env = logged_in
    await _bind(env)
    await consolidate(env, monkeypatch)
    data = _lm(_lm_row(), _lm_row(18, "没有人格的摘要", persona_id=""))
    owner = {"X-Ling-Import-Owner-QQ": OWNER_QQ}
    auto = await _preview(env, data, headers=owner)
    assert len(auto["sources"]) == 2
    for library in ("A", "B"):
        headers = {**owner, "X-Ling-Import-Persona": quote(PERSONA), "X-Ling-Import-Library": library}
        report = await _preview(env, data, headers=headers)
        assert report["accepted"] == 1 and "没有人格的摘要" not in str(report)
        await _commit(env, data, report)
        await worker.handle_memory_gist(await _job())
    graph = (await env.client.get("/v1/memory/graph")).json()
    assert graph["total_events"] == 3 and graph["total_themes"] == 2, graph
    for row in await _index(env):
        if row["kind"] == "archive":
            item = (await env.client.get(f"/v1/memory/gists/{row['id']}?revision=1")).json()
            assert len(item["related"]) == 1


async def test_two_plugins_share_the_confirmed_bot_scope_without_inventing_a_source_id(logged_in, monkeypatch):
    env, c = logged_in, logged_in.client
    await _bind(env)
    await consolidate(env, monkeypatch)
    first = "在八角亭对面的小桥，发现了一只小刺猬。"
    second = "小刺猬第二天回到了树丛里。"
    native = _native_entry("hedgehog", content=first, persona_id=PERSONA)
    data = _bundle(_lm(_lm_row(18, second)), _native_archive(native))
    p = await _preview(env, data)
    assert p["accepted"] == 2 and p["destination"]["bot_qq"] == BOT_QQ
    await _commit(env, data, p)
    await worker.handle_memory_gist(await _job())
    # Checks use the owner's confirmed scope. The export itself still
    # supplied no old bot identifier, so don't invent one in provenance.
    async with session_scope() as db:
        provenance = (await db.scalars(select(MemoryRow.import_source).where(MemoryRow.text == second))).one()
        assert provenance["bot_qq"] == ""
    old = [i for i in await _index(env) if i["kind"] == "archive"]
    assert len(old) == 2
    for item in old:
        url = f"/v1/memory/gists/{item['id']}"
        detail = (await c.get(url + "?revision=1")).json()
        [neighbor] = detail["related"]
        assert neighbor["via"] == "topic" and neighbor["label"] == "小刺猬"
        result = await c.get(url + "/review", params={"revision": 1, "q": "刺猬"})
        assert [i["gist"] for i in result.json()["items"]] == [second if detail["gist"] == first else first]
    blocked = _native_archive(native, {"record_type": "acl_policy", "data": {
        "window_scope": "private", "window_id": OWNER_QQ, "recall_enabled": 0,
    }})
    assert (await _preview(env, blocked, headers={"X-Ling-Import-Library": "other"}))["withdrawn"] == 0
    restricted = await _preview(env, blocked)
    assert restricted["withdrawn"] == 2
    await _commit(env, blocked, restricted)
    assert [i["kind"] for i in await _index(env)] == ["live"]


async def test_mixed_migration_manifest_and_unattributed_rows(logged_in):
    from tests.integration.test_astrbot_memory_import import _archive, _record

    env = logged_in
    await _bind(env)
    files = [
        _archive(_record()),
        _native_archive(_native_entry("no-bot", object={"kind": "user", "id": OWNER_QQ}, metadata={})),
        _lm(_lm_row(41, persona_id="", text="旧书店外，" * 1100)),
    ]
    manifest = json.dumps({"sizes": list(map(len, files)), "version": 1, "format": "ling-astrbot-files"})
    data = manifest.encode() + b"\n" + b"".join(files)
    p = await _preview(env, data)
    assert p["accepted"] == 2 and p["needs_model"] == 1 and p["skip_reasons"] == {"outside_private_pair": 1}
    assert p["formats"] == {"migration": 1, "livingmemory": 1, "portable": 1}
    await _commit(env, data, p)
    p = await _preview(env, files[1], headers={"X-Ling-Import-Owner-QQ": OWNER_QQ, "X-Ling-Import-Persona": ""})
    assert p["accepted"] == 0


@pytest.mark.parametrize("format_name", ["livingmemory", "companion"])
async def test_two_character_labels_need_literal_support_and_do_not_imply_identity(logged_in, monkeypatch, format_name):
    from tests.integration.test_archive_gists import GRAPH
    from tests.integration.test_memory_gists import GIST

    env, c = logged_in, logged_in.client
    await _bind(env)
    w = await consolidate(env, monkeypatch)
    async with session_scope() as db:
        await db.execute(update(Message).values(created_at=Message.created_at - timedelta(days=7)))
    old = "自己做了个路灯造型的摆件，涂了柠檬黄。"
    labels = ["路灯", "下班", "不在正文里的旧标签"]
    unmarked = "在下班前回了封信。"
    data = (_lm(_lm_row(text=old, metadata={"topics": labels}), _lm_row(18, text=unmarked))
            if format_name == "livingmemory" else _native_archive(
                _native_entry("toy", content=old, tags=labels), _native_entry("letter", content=unmarked),
            ))
    p = await _preview(env, data)
    assert p["accepted"] == 2
    await _commit(env, data, p)
    await worker.handle_memory_gist(await _job())
    [theme] = (await c.get(GRAPH)).json()["themes"]
    assert theme["summary_origin"] == "shared_topic" and theme["summary"] == "路灯"
    assert len(theme["event_ids"]) == 2
    archive_url = None
    for item in await _index(env):
        url = f"/v1/memory/gists/{item['id']}"
        detail = (await c.get(url + "?revision=1")).json()
        if detail["gist"] == unmarked:
            assert not detail.get("related")
            continue
        [link] = detail["related"]
        assert link["label"] == "路灯" and link["via"] == "topic"
        if detail["gist"] == old:
            archive_url = url
    text, _ = await _compile(env, w, "还记得那个柠檬黄的摆件吗？")
    assert old in text and GIST in text and unmarked not in text
    assert archive_url
    assert (await c.post(archive_url, json={
        "action": "correct", "revision": 1, "title": "黄色摆件", "gist": "那个柠檬黄的摆件其实是一座风车。",
    })).status_code == 200
    assert not (await c.get(GRAPH)).json()["themes"]
