"""向量预计算：把「检索时同步补」的积压挪到后台。

## 为什么

召回路径上的补向量是**一次外部 HTTP 调用一条**，而它发生在用户等回复的时候。
积压 500 条时，一次召回就是 500 次串行请求——这是本项目离得最近的性能悬崖。

两道防线：

1. **止血**：`_ensure_embeddings_for` 有一次最多补 8 条的硬上限，
   超出部分本次语义路不完整，但不拖死回复
2. **治本**：`embedding.backfill` 在后台预计算，让积压根本不存在

本文件盯住这两道都不退化成假的。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.domains.memory.service import MAX_LAZY_EMBEDS
from ling.infra.db import session_scope
from ling.infra.models import MemoryEmbeddingRow, MemoryRow
from ling.worker import handle_embedding_backfill
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web

ACTOR = "actor_ling"
MODEL_ID = "stub-embed-v1"


class _StubEmbedder:
    """固定维度的假 embedder，记录被要求嵌入多少条。"""

    model_id = MODEL_ID

    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.batches.append(list(texts))
        return [[0.1, 0.2, 0.3] for _ in texts]


async def _clean() -> None:
    from sqlalchemy import delete

    async with session_scope() as session:
        await session.execute(
            delete(MemoryEmbeddingRow).where(MemoryEmbeddingRow.model_id == MODEL_ID)
        )
        await session.execute(
            delete(MemoryRow).where(MemoryRow.id.like("mem_bf_%"))
        )


@pytest.fixture(autouse=True)
async def _reset(logged_in: TestEnv) -> None:  # noqa: ARG001
    await _clean()
    yield
    await _clean()


async def _seed_memories(n: int, *, prefix: str = "mem_bf") -> list[str]:
    ids: list[str] = []
    async with session_scope() as session:
        for i in range(n):
            mid = f"{prefix}_{i:03d}"
            session.add(
                MemoryRow(
                    id=mid,
                    subject_id="subj_embed_test",
                    kind="assertion",
                    text=f"第 {i} 条需要向量化的记忆",
                    origin="user_statement",
                    visibility="subject_private",
                )
            )
            ids.append(mid)
    return ids


def _install_stub(monkeypatch: pytest.MonkeyPatch) -> _StubEmbedder:
    import ling.domains.memory.providers as providers

    stub = _StubEmbedder()
    # 补算现在会带"已发布配置 + 密钥读取器"两个参数（绑定优先、env 兜底），
    # 桩必须接受它们，否则打的是桩的签名错、不是真实的装配路径。
    monkeypatch.setattr(providers, "build_embedding", lambda *a, **kw: stub)
    return stub


# ---------------------------------------------------------------- 治本


async def test_backfill_embeds_missing(logged_in: TestEnv, monkeypatch) -> None:  # noqa: ANN001, ARG001
    """后台把缺向量的记忆补上。"""
    ids = await _seed_memories(5)
    stub = _install_stub(monkeypatch)

    await handle_embedding_backfill({})

    assert stub.batches, "没有调用 embedder"
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(MemoryEmbeddingRow).where(
                    MemoryEmbeddingRow.model_id == MODEL_ID
                )
            )
        ).scalars().all()
    stored = {r.memory_id for r in rows}
    for mid in ids:
        assert mid in stored, f"{mid} 没有补上向量"


async def test_backfill_is_idempotent(logged_in: TestEnv, monkeypatch) -> None:  # noqa: ANN001, ARG001
    """重复跑不会重复写——已存在 (memory_id, model_id) 直接跳过。"""
    await _seed_memories(3)
    stub = _install_stub(monkeypatch)

    await handle_embedding_backfill({})
    first = len(stub.batches)
    assert first >= 1

    await handle_embedding_backfill({})
    # 第二次没有任何缺口，不该再调 embedder
    assert len(stub.batches) == first, "重复补算了"

    async with session_scope() as session:
        rows = (
            await session.execute(
                select(MemoryEmbeddingRow).where(
                    MemoryEmbeddingRow.model_id == MODEL_ID
                )
            )
        ).scalars().all()
    assert len(rows) == len({r.memory_id for r in rows}), "写重了"


async def test_backfill_skips_without_provider(logged_in: TestEnv, monkeypatch) -> None:  # noqa: ANN001, ARG001
    """没配 embedding 提供方时安静跳过，不报错、不写空向量。"""
    import ling.domains.memory.providers as providers

    monkeypatch.setattr(providers, "build_embedding", lambda *a, **kw: None)
    await _seed_memories(2)
    await handle_embedding_backfill({})

    async with session_scope() as session:
        rows = (
            await session.execute(
                select(MemoryEmbeddingRow).where(
                    MemoryEmbeddingRow.model_id == MODEL_ID
                )
            )
        ).scalars().all()
    assert rows == []


async def test_backfill_respects_batch_size(logged_in: TestEnv, monkeypatch) -> None:  # noqa: ANN001, ARG001
    """一次只补 batch 条，不能一口气打几百次 HTTP。"""
    await _seed_memories(20)
    stub = _install_stub(monkeypatch)

    await handle_embedding_backfill({"batch": 5})

    assert stub.batches
    assert len(stub.batches[0]) <= 5, f"一次嵌入 {len(stub.batches[0])} 条，超过 batch=5"


# ---------------------------------------------------------------- 止血


def test_lazy_embedding_has_a_hard_cap() -> None:
    """懒补齐必须有硬上限。

    没有上限时，积压多少就在召回路径上串行打多少次外部 HTTP——
    而用户正在等这一条回复。这个常量是那道止血阀。
    """
    assert MAX_LAZY_EMBEDS > 0
    assert MAX_LAZY_EMBEDS <= 20, "上限太松，挡不住积压"


async def test_recall_only_embeds_up_to_cap(logged_in: TestEnv, monkeypatch) -> None:  # noqa: ANN001, ARG001
    """积压超过上限时，一次召回最多同步补 MAX_LAZY_EMBEDS 条。"""
    from ling.domains.memory.service import MemoryService

    await _seed_memories(MAX_LAZY_EMBEDS + 12)
    stub = _install_stub(monkeypatch)

    async with session_scope() as session:
        service = MemoryService(session, embedder=stub, reranker=None)
        rows = (
            await session.execute(
                select(MemoryRow).where(MemoryRow.id.like("mem_bf_%"))
            )
        ).scalars().all()
        await service._ensure_embeddings_for(rows)  # noqa: SLF001

    assert stub.batches, "没有触发补向量"
    embedded = sum(len(b) for b in stub.batches)
    assert embedded <= MAX_LAZY_EMBEDS, f"同步补了 {embedded} 条，超过上限"


async def _both_pools(size: int, *, complete_prefix: int = 0):
    from ling.infra.models import MemoryEpisode

    async with session_scope() as session:
        for i in range(size):
            fields = dict(
                subject_id="subj_embed_test", origin="user_statement", visibility="subject_private",
            )
            session.add(MemoryRow(id=f"mem_bf_{i}", text=f"苹果 {i}", kind="assertion", **fields))
            session.add(MemoryEpisode(id=f"ep_bf_{i}", summary=f"梨 {i}", window_id="window", **fields))
            if i < complete_prefix:
                for mid in (f"mem_bf_{i}", f"ep_bf_{i}"):
                    session.add(MemoryEmbeddingRow(memory_id=mid, model_id=MODEL_ID, vector=[1.0], dim=1))


async def test_backfill_advances_beyond_both_windows_and_restarts_for_new_model(monkeypatch):
    stub = _install_stub(monkeypatch)
    await _both_pools(130, complete_prefix=128)
    await handle_embedding_backfill({"batch": 2})
    assert set(stub.batches[0]) == {"苹果 128", "梨 128"}
    await handle_embedding_backfill({})
    assert set(stub.batches[1]) == {"苹果 129", "梨 129"}
    await handle_embedding_backfill({})
    assert len(stub.batches) == 2
    stub.model_id = "new-embedding"
    await handle_embedding_backfill({"batch": 2})
    assert set(stub.batches[-1]) == {"苹果 0", "梨 0"}


async def test_backfill_filters_blank_text_before_limit_and_rechecks_after_embed(monkeypatch):
    from sqlalchemy import update

    stub = _install_stub(monkeypatch)
    ids = await _seed_memories(12)
    async with session_scope() as session:
        await session.execute(update(MemoryRow).where(MemoryRow.id.in_(ids[:-2])).values(text=" \n\t"))
    original = stub.embed

    async def retract(texts):
        async with session_scope() as session:
            await session.execute(update(MemoryRow).where(MemoryRow.id == ids[-1]).values(retracted=True))
        return await original(texts)

    monkeypatch.setattr(stub, "embed", retract)
    await handle_embedding_backfill({"batch": 2})
    assert len(stub.batches) == 1 and len(stub.batches[0]) == 2
    assert all(text.strip() for text in stub.batches[0])
    async with session_scope() as session:
        assert list(await session.scalars(select(MemoryEmbeddingRow.memory_id))) == [ids[-2]]


async def test_online_recall_shares_one_budget_and_query_with_episodes(monkeypatch):
    from ling.contracts.v1 import Visibility
    from ling.domains.memory.service import MemoryService

    await _both_pools(MAX_LAZY_EMBEDS + 2)
    stub = _install_stub(monkeypatch)
    query = "苹果和梨"
    async with session_scope() as session:
        service = MemoryService(session, embedder=stub)
        result = await service.recall(
            subject_id="subj_embed_test", query=query, visibility_allow={Visibility.subject_private},
        )
        assert result.hits
        assert stub.batches.count([query]) == 1
        filled = [text for batch in stub.batches if batch != [query] for text in batch]
        assert len(filled) == MAX_LAZY_EMBEDS
        assert {text.split()[0] for text in filled} == {"苹果", "梨"}
        stub.batches.clear()
        await service.recall(
            subject_id="subj_embed_test", query=query, visibility_allow={Visibility.subject_private},
            record_log=False,
        )
        assert stub.batches == [[query]]


@pytest.mark.parametrize("path", ["background", "online"])
async def test_embedding_checks_shorter_row_limit_and_latest_policy_at_both_ends(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, path: str,
):
    from datetime import UTC, datetime, timedelta

    from ling.domains.memory.service import MemoryService
    from tests.integration.test_memory_policy import _publish

    await _publish(logged_in, {"memory": {"max_retention_days": 60}})
    stub = _install_stub(monkeypatch)
    now = datetime.now(UTC)
    async with session_scope() as db:
        for label, age, lifetime in (
            ("old", 90, 365), ("short", 20, 10), ("expires", 50, 365), ("new", 2, 365),
        ):
            db.add(MemoryRow(
                id="mem_bf_" + label, subject_id=logged_in.subject_id,
                kind="assertion", origin="user_statement", visibility="subject_private",
                text=label, created_at=now - timedelta(days=age), retention_days=lifetime,
            ))
    original = stub.embed

    async def tighten(texts):
        await _publish(logged_in, {"memory": {"max_retention_days": 30}})
        return await original(texts)

    monkeypatch.setattr(stub, "embed", tighten)
    if path == "background":
        await handle_embedding_backfill({})
    else:
        async with session_scope() as db:
            rows = list(await db.scalars(select(MemoryRow)))
            await MemoryService(db, embedder=stub)._ensure_embeddings_for(rows)
    assert len(stub.batches) == 1 and set(stub.batches[0]) == {"expires", "new"}
    async with session_scope() as db:
        assert list(await db.scalars(select(MemoryEmbeddingRow.memory_id))) == ["mem_bf_new"]


@pytest.mark.parametrize("fault", ["first", "both_halves", "batch", "network", "withdrawn"])
async def test_rejected_embedding_batch_preserves_progress_and_rechecks_splits(monkeypatch, fault):
    from ling import worker
    from ling.ports.embedding import EmbeddingError, EmbeddingInputError

    ids = await _seed_memories(33)
    stub = _install_stub(monkeypatch)
    stub.model_id = "fixture-" + fault
    monkeypatch.setattr(worker, "_embedding_after", {})
    monkeypatch.setattr(worker, "_embedding_width", None)
    monkeypatch.setattr(worker, "_embedding_model", "")
    bad = {"第 0 条需要向量化的记忆"}
    if fault == "both_halves":
        bad.add("第 20 条需要向量化的记忆")

    async def embed(texts):
        stub.batches.append(texts)
        if fault == "network":
            raise EmbeddingError("network")
        if fault == "withdrawn" and len(stub.batches) == 1:
            async with session_scope() as db:
                (await db.get_one(MemoryRow, ids[1])).retracted = True
        if fault == "batch" or bad.intersection(texts):
            raise EmbeddingInputError("rejected")
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(stub, "embed", embed)
    await handle_embedding_backfill({})
    if fault == "network":
        assert len(stub.batches) == 1
        return
    if fault in ("batch", "both_halves"):
        assert [len(items) for items in stub.batches] == [32, 16, 16]
        if fault == "batch":
            return
    if fault == "withdrawn":
        assert all("第 1 条需要向量化的记忆" not in items for items in stub.batches[1:])
    await handle_embedding_backfill({})
    assert any("第 32 条需要向量化的记忆" in items for items in stub.batches)
    if fault == "both_halves":
        for _ in range(3):
            await handle_embedding_backfill({})
    async with session_scope() as db:
        pending = set(ids) - set(await db.scalars(select(MemoryEmbeddingRow.memory_id)))
        expected = {ids[0]}
        if fault == "both_halves":
            expected.add(ids[20])
        if fault == "withdrawn":
            expected.add(ids[1])
        assert pending == expected
        (await db.get_one(MemoryRow, ids[0])).text = "修正后的记忆"
    await handle_embedding_backfill({})
    async with session_scope() as db:
        assert ids[0] in set(await db.scalars(select(MemoryEmbeddingRow.memory_id)))
