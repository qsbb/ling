"""Automatic recall must release both sessions and refuse stale provider input."""

from __future__ import annotations

import pytest

from ling.domains.memory import providers
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow
from ling.ports.model import ModelChunk
from tests.integration import test_embedding_backfill as vectors
from tests.integration.turn_transactions import observe_wait
from tests.regression.chat_fixture import ScriptedProvider, install_provider, new_window, publish

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("withdraw", [None, "fill", "query", "rank"])
async def test_chat_does_not_keep_connections_or_reuse_withdrawn_candidates(
    logged_in, monkeypatch, withdraw,
):
    await vectors._clean()
    try:
        await publish(logged_in, {"dialogue": {"private_may_stay_silent": False}})
        window = await new_window(logged_in)
        first, second = await vectors._seed_memories(2)
        secret = "木桥边的风车印有银杏叶"
        other = "河岸的风车转向东南"
        question = "还记得风车的样子吗"
        async with session_scope() as db:
            for key, marker in [(first, secret), (second, other)]:
                item = await db.get_one(MemoryRow, key)
                item.subject_id = logged_in.subject_id
                item.text = marker

        calls = []
        documents = []
        embedder = vectors._install_stub(monkeypatch)
        original = embedder.embed

        async def wait(stage):
            calls.append(stage)
            await capture(stage + "-enter")
            if stage == withdraw:
                async with session_scope() as db:
                    (await db.get_one(MemoryRow, first)).retracted = True
            await capture(stage + "-return")

        async def embed(texts):
            await wait("query" if texts == [question] else "fill")
            return await original(texts)

        class Reranker:
            async def rerank(self, query, texts, *, top_n):
                documents.extend(texts)
                await wait("rank")
                return [(i, 0.95) for i in range(top_n)]

        async def respond(_):
            yield ModelChunk(delta="我们说的是风车。")
            yield ModelChunk(done=True, finish_reason="stop")

        monkeypatch.setattr(embedder, "embed", embed)
        monkeypatch.setattr(providers, "build_reranker", lambda *a, **kw: Reranker())
        provider = ScriptedProvider(respond)
        install_provider(logged_in, provider)
        async with observe_wait(logged_in) as capture:
            response = await logged_in.client.post(
                f"/v1/sessions/{window}/turns",
                json={"client_turn_id": "windmill-query", "text": question},
            )

        assert response.status_code == 200
        assert calls == ["fill", "query", "rank"]
        assert (secret in str(documents)) is (withdraw in {None, "rank"})
        assert other in str(documents)
        prompt = str([request.messages for request in provider.requests])
        assert (secret in prompt) is (withdraw is None)
        assert other in prompt
    finally:
        await vectors._clean()
