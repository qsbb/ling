"""Automatic recall must release both sessions and refuse stale provider input."""

from __future__ import annotations

import asyncio

import pytest

from ling.domains.memory import providers
from ling.domains.memory.service import MemoryService
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow
from ling.kernel.context import ContextCompiler
from ling.ports.model import ModelChunk
from tests.integration import test_embedding_backfill as vectors
from tests.integration.conftest import read_sse
from tests.integration.turn_transactions import observe_wait
from tests.regression.chat_fixture import ScriptedProvider, install_provider, new_window, publish

pytestmark = pytest.mark.w0_web


async def test_web_deadline_cancels_unfinished_recall(logged_in, monkeypatch):
    # Exercise the default deadline without adding any database inspection to it.
    monkeypatch.delenv("LING_RECALL_TIMEOUT_SECONDS", raising=False)
    await publish(logged_in, {"dialogue": {"private_may_stay_silent": False}})
    window = await new_window(logged_in)
    started, cancelled = asyncio.Event(), asyncio.Event()
    compiled = []
    compile_context = ContextCompiler.compile

    async def blocked(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def inspect(self, *args, **kwargs):
        result = await compile_context(self, *args, **kwargs)
        compiled.append(result)
        return result

    async def respond(_):
        yield ModelChunk(delta="我没想起来。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(MemoryService, "recall", blocked)
    monkeypatch.setattr(ContextCompiler, "compile", inspect)
    provider = ScriptedProvider(respond)
    install_provider(logged_in, provider)
    async with asyncio.timeout(15):
        response = await logged_in.client.post(
            f"/v1/sessions/{window}/turns",
            json={"client_turn_id": "deadline", "text": "还记得风车的样子吗"},
        )
        assert response.status_code == 200 and started.is_set()
        await cancelled.wait()
    view, = compiled
    assert view.meta.get("recall_budget_tripped") is True and not view.memory_ids
    events = await read_sse(response)
    assert events[-1][0] == "turn.completed" and events[-1][1]["message"]["text"] == "我没想起来。"
    assert provider.requests


@pytest.mark.parametrize("withdraw", [None, "fill", "query", "rank"])
async def test_chat_does_not_keep_connections_or_reuse_withdrawn_candidates(
    logged_in, monkeypatch, withdraw,
):
    # Six independent database probes and a concurrent withdrawal are test
    # instrumentation. Use the recall fixture budget for this path only.
    monkeypatch.setenv("LING_RECALL_TIMEOUT_SECONDS", "30")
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
        phases = ["fill-enter", "fill-return", "query-enter", "query-return", "rank-enter", "rank-return"]
        async with observe_wait(logged_in, expected_phases=phases) as capture:
            response = await logged_in.client.post(
                f"/v1/sessions/{window}/turns",
                json={"client_turn_id": "windmill-query", "text": question},
            )

        assert response.status_code == 200
        assert (await read_sse(response))[-1][0] == "turn.completed"
        assert calls == ["fill", "query", "rank"]
        assert (secret in str(documents)) is (withdraw in {None, "rank"})
        assert other in str(documents)
        prompt = str([request.messages for request in provider.requests])
        assert (secret in prompt) is (withdraw is None)
        assert other in prompt
    finally:
        await vectors._clean()
