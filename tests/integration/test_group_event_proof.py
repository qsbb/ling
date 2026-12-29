"""The local platform authority is the only source of cross-account event keys."""

from __future__ import annotations

import asyncio
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import GroupArrival, Message
from ling.kernel.inbound_intake import process_inbound_payload
from tests.integration.test_group_directory import _pair
from tests.integration.test_group_routing import _bot, _in
from tests.integration.test_message_recall import _recall_body

pytestmark = pytest.mark.w0_web


@asynccontextmanager
async def _authority(monkeypatch, *, stale=False):
    requests = []

    async def proof(reader, writer):
        request = json.loads(await reader.readline())
        requests.append(dict(request))
        if stale:
            request["instance"] = "old"
        result = dict(request=request, event="opaque-group-event", scope="same_group_all_receivers")
        writer.write(json.dumps(result).encode() + b"\n")
        await writer.drain()
        writer.close()

    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        path = str(Path(temp) / "event")
        monkeypatch.setenv("LING_GROUP_EVENT_SOCKET", path)
        async with await asyncio.start_unix_server(proof, path):
            yield requests


async def _recall(env, bot, native):
    body = json.loads(_recall_body(user_id=23001, message_id=native, group_id=97888))
    body["self_id"] = int(bot.configured_account_id)
    result = await process_inbound_payload(env.app, bot, body, trusted_instance_key=bot._ling_instance_key)
    assert result["accepted"], result


async def test_attested_event_has_one_slot_two_originals_and_one_withdrawal(logged_in, monkeypatch):
    env = logged_in
    gid, a, b = await _pair(env)
    first, _ = _bot(False)
    second, _ = _bot(True)
    first._ling_instance_key, second._ling_instance_key = ("onebot", "default"), ("onebot", "other")
    async with _authority(monkeypatch) as seen:
        x, y = await asyncio.gather(_in(env, second, 981), _in(env, first, 161))
    assert {r["message_id"] for r in seen} == {"981", "161"}
    assert {r["account"] for r in seen} == {"100001", "100002"}
    assert all(r["group"] == "97888" and "在河边" not in str(r) for r in seen)
    assert (x["decision"], y["decision"]) == ("record_only", "deferred_attention")
    async with session_scope() as db:
        entries = list(await db.scalars(select(GroupArrival)))
        assert len(entries) == 2 and entries[0].event_key and entries[1].event_key == entries[0].event_key
        assert sum(r.admitted for r in entries) == 1
    group = next(r for r in (await env.client.get("/v1/sessions")).json()["sessions"] if r.get("group_id") == gid)
    assert group["message_count"] == group["unread_count"] == 1
    page = f"/v1/groups/{gid}/messages"
    assert [r["window_id"] for r in (await env.client.get(page)).json()["messages"]] == [a]
    assert [r["window_id"] for r in (await env.client.get(page, params={"source": b})).json()["messages"]] == [b]
    await _recall(env, second, 981)
    async with session_scope() as db:
        assert all(m.retracted_at for m in await db.scalars(select(Message).where(Message.window_id.in_([a, b]))))
        assert all(r.recalled_at for r in await db.scalars(select(GroupArrival)))
    async with _authority(monkeypatch):
        assert (await _in(env, first, 164))["decision"] == "record_only"
    assert "在河边" not in (await env.client.get(page)).text


async def test_bad_proof_cannot_merge_reused_numbers_or_text(logged_in, monkeypatch):
    env = logged_in
    gid, a, _ = await _pair(env)
    first, _ = _bot(False)
    second, _ = _bot(True)
    first._ling_instance_key, second._ling_instance_key = ("onebot", "default"), ("onebot", "other")
    async with _authority(monkeypatch, stale=True) as seen:
        await _in(env, first, 722)
        await _in(env, second, 722)
    assert len(seen) == 2
    await _recall(env, second, 722)
    async with session_scope() as db:
        assert not await db.scalar(select(GroupArrival.event_key).where(GroupArrival.event_key.is_not(None)))
        assert not (await db.scalar(select(Message).where(Message.window_id == a))).retracted_at
    page = (await env.client.get(f"/v1/groups/{gid}/messages")).json()
    assert len(page["messages"]) == 2
