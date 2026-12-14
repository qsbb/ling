"""Real connector methods and a synthetic platform visibility authority over local IPC."""
import asyncio
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.qqbot.connector import QQBotConnector
from connectors.qqbot.settings import QQBotConfig
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message, SharedArrangementEvidence, Window, utcnow
from ling.kernel.audience import AudienceSnapshot
from ling.kernel.group_history import verified_history
from ling.kernel.memory_tools import recall_shared_arrangement
from ling.ports.config import MemoryPolicy
from ling.worker import drain_outbox
from tests.integration.test_message_recall import CFG, GROUP, QQ_USER, _bind, _FakeOneBot, _install
from tests.integration.test_shared_arrangements import _say


@asynccontextmanager
async def authority(monkeypatch, edit=lambda data: None):
    seen = []

    async def proof(reader, writer):
        request = json.loads(await reader.readline())
        seen.append(dict(request))
        result = dict(request=request, audience="all_current_members", visible_message_ids=["801", "802"])
        edit(result)
        writer.write(json.dumps(result).encode() + b"\n")
        await writer.drain()
        writer.close()

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        path = str(Path(tmp) / "v")
        monkeypatch.setenv("LING_GROUP_HISTORY_SOCKET", path)
        async with await asyncio.start_unix_server(proof, path):
            yield seen


@pytest.mark.parametrize("official", [True, False])
async def test_adapter_binds_current_audience_and_rejects_replay(monkeypatch, official):
    peer = (QQBotConnector(QQBotConfig(app_id="app-test", client_secret="fixture"))
            if official else OneBotV11Connector(CFG))
    ref = f"{peer.instance_id}:group:100200300"
    monkeypatch.delenv("LING_GROUP_HISTORY_SOCKET", raising=False)
    assert await peer.whole_group_history(ref) is None
    async with authority(monkeypatch) as calls:
        assert await peer.whole_group_history(ref) == frozenset({"801", "802"})
        assert await peer.whole_group_history(ref.replace("group", "private")) is None
        assert await peer.whole_group_history("other:group:100200300") is None
        first, = calls
        assert first["account"] == peer.configured_account_id and first["channel"] == peer.connector_id
    for field in ["nonce", "group", "account", "instance", "channel"]:
        async with authority(monkeypatch, lambda data, field=field: data["request"].update({field: "stale"})):
            assert await peer.whole_group_history(ref) is None
    async with authority(monkeypatch, lambda data: data.update(audience="bot")):
        assert await peer.whole_group_history(ref) is None


async def test_two_speakers_query_real_group_sources_and_lose_access_on_withdrawal(logged_in, monkeypatch):
    env = logged_in
    connector = _install(env, _FakeOneBot())
    await _bind(env)
    await _say(env, 801, "提议周六在星桥图书馆见面", user=int(QQ_USER))
    await _say(env, 802, "[CQ:reply,id=801]我确认", user=20004)
    assert await drain_outbox(only_topic="memory.shared_arrangement") == 2
    async with session_scope() as db:
        first, second = (await db.scalars(select(SharedArrangementEvidence)
                                         .order_by(SharedArrangementEvidence.sequence))).all()
        source = await db.get(Message, first.message_id)
        window = await db.get(Window, source.window_id)
        assert window.platform_reference == f"{CFG.instance_id}:group:{GROUP}"
        if window.trusted_instance_key:
            connector._ling_instance_key = window.trusted_instance_key

        async def check():
            return await verified_history(db, window=window, window_ref=window.platform_reference,
                                          connector=connector, policy=MemoryPolicy())

        async with authority(monkeypatch) as seen:
            result = await check()
            assert result.source_ids == {first.message_id, second.message_id}, (result, seen)
            audience = await AudienceSnapshot.freeze(
                db, subject_id=second.subject_id, window_id=window.id, window_visibility=window.visibility,
                whole_group_source_ids=result.source_ids,
            )
            account = window.platform_account_ref
            window.platform_account_ref = "100200301"
            assert not (await check()).source_ids
            window.platform_account_ref = account
            window.archived = True
            assert not (await check()).source_ids
            window.archived = False
            source.memory_hidden_at = utcnow()
            assert first.message_id not in (await check()).source_ids
            source.memory_hidden_at = None
    args = {"query": "几点见面？"}
    assert "星桥图书馆" in await recall_shared_arrangement(args, audience=audience)
    async with session_scope() as db:
        (await db.get(Message, first.message_id)).retracted_at = utcnow()
    assert "星桥图书馆" not in await recall_shared_arrangement(args, audience=audience)
