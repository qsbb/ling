"""Phase 1 recall contracts, exercised through the service and HTTP entry points."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import func, select, text

from ling.api import deps
from ling.api.error_handlers import register_error_handlers
from ling.api.routes import manage
from ling.contracts.v1 import Origin, Visibility
from ling.domains.identity.service import IdentityService
from ling.domains.memory import evidence, recall, service
from ling.infra.models import (
    EntityRow,
    MemoryEmbeddingRow,
    MemoryEntityRow,
    MemoryEpisode,
    MemoryPurgeTombstone,
    MemoryRetrievalLog,
    MemoryRow,
    Subject,
)
from ling.ports.config import EffectiveConfig

OWNER = "owner"
PRIVATE = Visibility.subject_private
NOW = datetime(2026, 10, 2, tzinfo=UTC)


def _row(key, content, *, owner=OWNER, visibility=PRIVATE, at=NOW, **fields):
    return MemoryRow(
        id=key, subject_id=owner, kind="assertion", text=content, origin="user_statement",
        visibility=visibility.value, source_visibility=visibility.value, confidence=0.9,
        source_event_ids=[f"source-{key}"], created_at=at, updated_at=at, **fields,
    )


def _episode(key, summary, sources=(), *, at=NOW, visibility=PRIVATE):
    return MemoryEpisode(
        id=key, subject_id=OWNER, window_id="window", summary=summary,
        visibility=visibility.value, source_visibility=visibility.value, origin="user_statement",
        source_event_ids=list(sources), occurred_at=at,
    )


@pytest.fixture(autouse=True)
def _local_providers(monkeypatch):
    monkeypatch.delenv("LING_EMBEDDING_API_KEY", raising=False)
    monkeypatch.delenv("LING_RERANK_API_KEY", raising=False)


def test_split_preserves_imports_and_construction():
    for name in ("classify_usage", "HISTORY_QUERY_MARKERS", "wants_history", "_is_historical",
                 "render_evidence", "overlapping_evidence"):
        assert getattr(service, name) is getattr(evidence, name)
    for name in ("RecallPathCounts", "RecallDiagnostics", "RawSignals", "MemoryHit", "RecallResult"):
        assert getattr(service, name) is getattr(recall, name)
        assert getattr(recall, name).__module__ == recall.__name__
    assert service.render_evidence.__module__ == evidence.__name__
    hit = service.MemoryHit("id", "assertion", "text", Origin.user_statement, PRIVATE, 1, [], 1, None)
    assert hit.raw_signals is None
    assert service.RecallResult([hit], 3, "legacy").filtered_out == 3
    assert service.RecallResult().diagnostics is not service.RecallResult().diagnostics


class Embedder:
    model_id = "unit-vectors"

    async def embed(self, docs):
        return [[1.0, 0.0] for _ in docs]


async def test_four_paths_rescue_distinct_old_rows_and_only_read_cached_vectors(postgres_session_factory):
    async with postgres_session_factory() as session:
        yesterday = NOW - timedelta(days=1)
        session.add_all([_row(f"noise-{i:03}", "packing crates") for i in range(501)])
        session.add_all([
            _row("new", "cobalt metallic", at=NOW + timedelta(seconds=1), access_count=1),
            _row("hot", "古老的蓝色矿物", at=yesterday, access_count=90),
            _row("keyword", "cobalt alloy", at=yesterday),
            _row("entity", "岩石标本", at=yesterday),
            EntityRow(id="mineral", subject_id=OWNER, name="cobalt"),
            MemoryEntityRow(entity_id="mineral", memory_id="entity", record_type="memory"),
            MemoryEmbeddingRow(memory_id="hot", model_id=Embedder.model_id, dim=2, vector=[1, 0]),
        ])
        await session.commit()
        await session.execute(text("SET TRANSACTION READ ONLY"))
        pending = Subject(id="must-not-autoflush")
        session.add(pending)
        engine = service.MemoryService(session, embedder=Embedder())
        result = await engine.recall(
            subject_id=OWNER, query="cobalt", visibility_allow={PRIVATE}, now=NOW,
            trace_window_id="window", record_log=False,
        )
        assert pending in session.new
        assert asdict(result.diagnostics.assertion_paths) == {
            "recent": 200, "hot": 2, "keyword": 2, "entity": 1, "union_total": 203,
        }
        by_id = {hit.memory_id: hit.raw_signals for hit in result.hits}
        assert set(by_id) == {"new", "hot", "keyword", "entity"}
        assert by_id["hot"] == {"bm25": 0.0, "cosine": 1.0, "rerank": None, "entity_hit": False}
        assert by_id["entity"]["entity_hit"] and by_id["entity"]["bm25"] == 0.0
        assert by_id["keyword"]["bm25"] > 0 and by_id["keyword"]["cosine"] is None
        assert result.diagnostics.absolute_gate_rejected == 199
        session.expunge(pending)
        assert await session.scalar(select(func.count()).select_from(MemoryRetrievalLog)) == 0
        assert await session.scalar(select(func.count()).select_from(MemoryEmbeddingRow)) == 1


async def test_all_four_limits_apply_before_union(postgres_session_factory):
    async with postgres_session_factory() as session:
        session.add(EntityRow(id="mineral", subject_id=OWNER, name="cobalt"))
        for i in range(205):
            key = f"doc-{i:03}"
            session.add(_row(key, "cobalt", access_count=1))
            session.add(MemoryEntityRow(entity_id="mineral", memory_id=key, record_type="memory"))
        await session.flush()
        result = await service.MemoryService(session).recall(
            subject_id=OWNER, query="cobalt", visibility_allow={PRIVATE}, now=NOW,
        )
        assert asdict(result.diagnostics.assertion_paths) == {
            "recent": 200, "hot": 150, "keyword": 150, "entity": 100, "union_total": 200,
        }


async def test_episode_limit_and_transitive_dedup(postgres_session_factory):
    async with postgres_session_factory() as session:
        # A/B have the same normalized summary; B/C have the same nonempty source set.
        # The earliest matching episode is the third row tied at the fetch boundary.
        session.add_all([
            _episode("new", "Cobalt   flakes", ["a"], at=NOW + timedelta(minutes=3)),
            _episode("bridge", "cobalt flakes", ["c", "b"], at=NOW + timedelta(minutes=2)),
            _episode("linked", "cobalt particles", ["b", "c"], at=NOW + timedelta(minutes=1)),
            _episode("public", "cobalt flakes", visibility=Visibility.public),
            _episode("empty", "cobalt powder"),
        ])
        session.add_all([_episode(f"noise-{i:03}", "rainfall") for i in range(193)])
        for key in ("a", "b", "c"):
            session.add(_episode(key, f"cobalt boundary {key}", at=NOW - timedelta(days=1)))
        await session.flush()
        result = await service.MemoryService(session).recall(
            subject_id=OWNER, query="cobalt", visibility_allow={PRIVATE, Visibility.public}, now=NOW,
        )
        assert {h.memory_id for h in result.hits} == {"new", "public", "empty", "a", "b"}
        assert result.diagnostics.episode_fetched == 200
        assert result.diagnostics.episode_deduped == 2


class Reranker:
    def __init__(self, scores):
        self.scores = scores

    async def rerank(self, query, docs, *, top_n):
        return [(i, self.scores[doc]) for i, doc in enumerate(docs)]


async def test_strongest_relative_rank_alone_cannot_admit_a_hit(postgres_session_factory):
    async with postgres_session_factory() as session:
        session.add(_row("only", "quartz"))
        await session.flush()
        args = dict(subject_id=OWNER, visibility_allow={PRIVATE}, now=NOW, query="cobalt")
        plain = service.MemoryService(session)
        result = await plain.recall(**args)
        assert result.hits == [] and result.diagnostics.absolute_gate_rejected == 1
        weak = await service.MemoryService(session, reranker=Reranker({"quartz": 0.1})).recall(**args)
        assert weak.hits == [] and weak.diagnostics.absolute_gate_rejected == 1
        strong = await service.MemoryService(session, reranker=Reranker({"quartz": 0.9})).recall(**args)
        assert [h.memory_id for h in strong.hits] == ["only"]
        assert strong.hits[0].raw_signals == {"bm25": 0.0, "cosine": None, "entity_hit": False, "rerank": 0.9}
        lexical = await plain.recall(**{**args, "query": "quartz"}, trace_window_id="window")
        assert [h.memory_id for h in lexical.hits] == ["only"]
        assert (await session.scalars(select(MemoryRetrievalLog))).one().hit_ids == ["only"]


async def test_diagnostics_separate_floor_budget_and_hard_filter(postgres_session_factory):
    async with postgres_session_factory() as session:
        scores = {"cobalt ore": 0.9, "cobalt blue": 0.8, "cobalt steel": 0.01}
        for i, content in enumerate(scores):
            session.add(_row(str(i), content))
        session.add(_row("expired", "cobalt mine", valid_until=NOW))
        await session.flush()
        result = await service.MemoryService(session, reranker=Reranker(scores)).recall(
            subject_id=OWNER, query="cobalt", visibility_allow={PRIVATE}, now=NOW, limit=1,
        )
        assert [h.memory_id for h in result.hits] == ["0"]
        diag = result.diagnostics
        assert (diag.filtered_out, diag.absolute_gate_rejected, diag.relative_floor_rejected, diag.budget_truncated) == (1, 0, 1, 1)


@pytest.mark.parametrize("fields", [
    {"query": ""}, {"query": "x" * 501}, {"scope": "public"}, {"limit": 0}, {"limit": 21},
    {"subject_id": "another"},
])
def test_invalid_debug_request(fields):
    with pytest.raises(ValidationError):
        manage.MemoryRecallDebugRequest.model_validate({"query": "x", **fields})


def test_debug_request_boundaries_and_defaults():
    request = manage.MemoryRecallDebugRequest(query="x")
    assert (request.scope, request.limit, request.include_history) == ("private", 8, False)
    for limit in (1, 20):
        assert manage.MemoryRecallDebugRequest(query="x" * 500, scope="group", limit=limit).limit == limit


async def test_http_debug_scope_history_response_and_purge(postgres_session_factory, monkeypatch):
    async with postgres_session_factory() as session:
        now = datetime.now(UTC)
        session.add_all([
            Subject(id=OWNER), Subject(id="alias", merged_into=OWNER),
            _row("private", "cobalt hillside", at=now),
            _row("group", "cobalt quarry", visibility=Visibility.group_scope, at=now),
            _row("public", "cobalt pebbles", visibility=Visibility.public, at=now),
            _row("alias-row", "cobalt magnet", owner="alias", at=now),
            _row("stranger", "cobalt stranger", owner="another", at=now),
            _row("old", "cobalt history", at=now, valid_until=now - timedelta(hours=1)),
        ])
        await session.commit()
        await session.execute(text("SET TRANSACTION READ ONLY"))
        app = FastAPI()
        app.include_router(manage.router, prefix="/v1")
        register_error_handlers(app)
        app.state.settings = SimpleNamespace(cookie_name="auth")
        app.dependency_overrides[deps.get_session] = lambda: session
        config = SimpleNamespace(effective=AsyncMock(return_value=EffectiveConfig(revision=1)))
        app.dependency_overrides[deps.config_service] = lambda: config
        monkeypatch.setattr(IdentityService, "resolve_token", AsyncMock(return_value=SimpleNamespace(
            subject_id=OWNER, must_change_password=False,
        )))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = "/v1/memory/recall-debug"
            assert (await client.post(path, json={"query": "cobalt"})).status_code == 401
            client.headers["Authorization"] = "Bearer test-only"

            async def debug(query="cobalt", **fields):
                response = await client.post(path, json={"query": query, **fields})
                assert response.status_code == 200, response.text
                return response.json()

            private = await debug()
            assert set(private) == {
                "query", "scope", "strategy", "skipped_reason", "history_mode", "diagnostics", "hits", "rendered_evidence",
            }
            assert private["diagnostics"].keys() == asdict(recall.RecallDiagnostics()).keys()
            assert {h["memory_id"] for h in private["hits"]} == {"private", "group", "public"}
            for hit in private["hits"]:
                assert set(hit) == {
                    "memory_id", "kind", "usage", "text", "origin", "visibility", "confidence",
                    "score", "raw_signals", "valid_until", "source_event_ids",
                }
                assert hit["usage"] == "mention" and hit["text"] in private["rendered_evidence"]
                assert hit["raw_signals"]["bm25"] > 0
            group = await debug(scope="group")
            assert {h["memory_id"] for h in group["hits"]} == {"group", "public"}
            history = await debug(include_history=True)
            assert history["history_mode"] and "old" in {h["memory_id"] for h in history["hits"]}
            greeting = await debug("你好")
            assert greeting["skipped_reason"] == "low_information_greeting"
            assert greeting["diagnostics"]["absolute_gate_rejected"] > 0
            assert await session.scalar(select(func.count()).select_from(MemoryRetrievalLog)) == 0
            for row in await session.scalars(select(MemoryRow)):
                assert (row.access_count, row.last_recalled_at, row.last_injected_at) == (0, None, None)
            await session.rollback()
            session.add(MemoryPurgeTombstone(id="purge", subject_id=OWNER, generation=1, state="pending"))
            await session.commit()
            blocked = await debug()
            assert blocked["strategy"] == "purge_pending" and blocked["hits"] == []
            assert blocked["rendered_evidence"] == ""
            assert blocked["diagnostics"] == asdict(recall.RecallDiagnostics())
