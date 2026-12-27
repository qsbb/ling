"""Phase 3 单元测试：主动思考工具泛化（全 13 槽位 + 通用补查）与通用 OpenAI 兼容 Embedding/Rerank。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from ling.contracts.v1 import Origin, Visibility
from ling.domains.awareness.service import IsolationMode
from ling.domains.memory.extract import ALLOWED_SLOTS
from ling.domains.memory.providers import (
    SOURCE_BINDING,
    build_embedding,
    build_reranker,
    embedding_source,
    rerank_source,
)
from ling.domains.memory.recall import MemoryHit, RecallResult
from ling.domains.memory.recall_query import current_fact_slot
from ling.kernel import memory_tools
from ling.kernel.audience import AudienceSnapshot
from ling.models.openai_embedding import OpenAICompatibleEmbedding, OpenAICompatibleRerank
from ling.models.registry import ProviderRegistry, UnknownProviderError
from ling.ports.config import EffectiveConfig, MemoryPolicy, ProfileBinding, ProviderConfig
from ling.ports.embedding import EmbeddingError
from ling.ports.model import (
    PROVIDER_CAPABILITIES,
    ModelCapability,
    ProviderKind,
    kind_supports_profile,
)
from ling.settings.service import _provider_shape_issues


def _make_audience(
    *,
    subject_id: str = "subj_1",
    window_id: str = "win_1",
    window_visibility: str = "subject_private",
    long_term_enabled: bool = True,
) -> AudienceSnapshot:
    return AudienceSnapshot(
        subject_id=subject_id,
        window_id=window_id,
        window_visibility=window_visibility,
        mode=IsolationMode.continuous if long_term_enabled else IsolationMode.sealed,
        revision=1,
        cross_device_granted=True,
    )


def _fake_window(
    *,
    window_id: str = "win_1",
    subject_id: str = "subj_1",
    visibility: str = "subject_private",
    archived: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=window_id,
        subject_id=subject_id,
        visibility=visibility,
        archived=archived,
    )


# ---------------------------------------------------------------- P3-C1: 全 13 槽位校验与问句识别


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", sorted(ALLOWED_SLOTS))
async def test_p3_c1_recall_current_fact_accepts_all_13_slots(
    monkeypatch: pytest.MonkeyPatch, slot: str
) -> None:
    """recall_current_fact 接受全部 13 个 ALLOWED_SLOTS。"""
    audience = _make_audience()
    window = _fake_window()
    recorded: dict[str, Any] = {}

    class FakeSession:
        async def get(self, model: object, key: str) -> SimpleNamespace:
            return window

    @asynccontextmanager
    async def fake_scope():
        yield FakeSession()

    async def fake_freeze(cls, session, **kwargs):  # noqa: ANN001
        return audience

    async def fake_policy(session):  # noqa: ANN001
        return MemoryPolicy()

    class FakeMemoryService:
        def __init__(self, session, *, policy=None):  # noqa: ANN001
            self.policy = policy

        async def _finish_recall(self, result, query, window_id):
            assert query == slot and window_id == window.id
            return result

        async def recall(self, **kwargs):  # noqa: ANN003
            recorded.update(kwargs)
            return RecallResult(
                hits=[
                    MemoryHit(
                        memory_id="mem_1",
                        kind="assertion",
                        text=f"slot={slot}",
                        origin=Origin.user_statement,
                        visibility=Visibility.subject_private,
                        confidence=0.9,
                        source_event_ids=["message:msg_1"],
                        score=0.9,
                        valid_until=None,
                        fact_slot=slot,
                    )
                ],
                strategy="current_fact",
            )

    monkeypatch.setattr(memory_tools, "session_scope", fake_scope)
    monkeypatch.setattr(AudienceSnapshot, "freeze", classmethod(fake_freeze))
    monkeypatch.setattr(memory_tools, "published_memory_policy", fake_policy)
    monkeypatch.setattr(memory_tools, "MemoryService", FakeMemoryService)

    sources: set[str] = set()
    out = await memory_tools.recall_current_fact(
        {"slot": slot}, audience=audience, context_sources=sources
    )
    assert recorded["fact_slot"] == slot
    assert recorded["limit"] == (MemoryPolicy().max_injected_memories if slot in {"has_pet", "ongoing_project"} else 1)
    assert f"slot={slot}" in out
    assert sources == {"message:msg_1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_slot", ["unknown_slot", "", None, 123])
async def test_p3_c1_recall_current_fact_rejects_invalid_slot(bad_slot: Any) -> None:
    """非法槽位必须抛 ValueError。"""
    with pytest.raises(ValueError):
        await memory_tools.recall_current_fact({"slot": bad_slot}, audience=_make_audience())


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", ["birthday", "has_pet", "boundary", "ongoing_project"])
async def test_p3_c1_recall_experience_accepts_extended_slots(
    monkeypatch: pytest.MonkeyPatch, slot: str
) -> None:
    """recall_experience(mode=current|past) 支持全部 ALLOWED_SLOTS。"""
    from ling.domains.memory import experience as exp_mod

    audience = _make_audience()
    window = _fake_window()
    called_slots: list[str] = []

    class FakeSession:
        async def get(self, model: object, key: str) -> SimpleNamespace:
            return window

    @asynccontextmanager
    async def fake_scope():
        yield FakeSession()

    async def fake_freeze(cls, session, **kwargs):  # noqa: ANN001
        return audience

    async def fake_policy(session):  # noqa: ANN001
        return MemoryPolicy()

    async def fake_search_facts(session, **kwargs):  # noqa: ANN001
        called_slots.append(kwargs["slot"])
        return exp_mod.OriginalSearch("no_match", [])

    monkeypatch.setattr(memory_tools, "session_scope", fake_scope)
    monkeypatch.setattr(AudienceSnapshot, "freeze", classmethod(fake_freeze))
    monkeypatch.setattr(memory_tools, "published_memory_policy", fake_policy)
    monkeypatch.setattr(exp_mod, "search_facts", fake_search_facts)

    await memory_tools.recall_experience(
        {"query": "查一下", "mode": "current", "slot": slot}, audience=audience
    )
    await memory_tools.recall_experience(
        {"query": "查一下", "mode": "past", "slot": slot}, audience=audience
    )
    assert called_slots == [slot, slot]


@pytest.mark.asyncio
async def test_p3_c1_recall_experience_rejects_invalid_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audience = _make_audience()
    window = _fake_window()

    class FakeSession:
        async def get(self, model: object, key: str) -> SimpleNamespace:
            return window

    @asynccontextmanager
    async def fake_scope():
        yield FakeSession()

    async def fake_freeze(cls, session, **kwargs):  # noqa: ANN001
        return audience

    async def fake_policy(session):  # noqa: ANN001
        return MemoryPolicy()

    monkeypatch.setattr(memory_tools, "session_scope", fake_scope)
    monkeypatch.setattr(AudienceSnapshot, "freeze", classmethod(fake_freeze))
    monkeypatch.setattr(memory_tools, "published_memory_policy", fake_policy)

    with pytest.raises(ValueError):
        await memory_tools.recall_experience(
            {"query": "查一下", "mode": "current", "slot": "unknown_slot"},
            audience=audience,
        )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("我现在住哪？", "lives_in"),
        ("你还记得我目前住在哪个城市吗", "lives_in"),
        ("我现在在哪家公司上班？", "works_at"),
        ("我叫什么名字？", "name"),
        ("我的名字是什么", "name"),
        ("你还记得我叫什么名字吗？", "name"),
        ("我生日是哪天？", "birthday"),
        ("我生日是什么时候", "birthday"),
        ("我的生日是几号？", "birthday"),
        ("我养了什么宠物？", "has_pet"),
        ("你还记得我养了什么宠物吗", "has_pet"),
        ("你好", None),
        ("在吗", None),
        ("你叫什么名字", None),
        ("今天天气真好", None),
    ],
)
def test_p3_c1_current_fact_slot_recognition(text: str, expected: str | None) -> None:
    assert current_fact_slot(text) == expected


# ---------------------------------------------------------------- P3-C2: recall_memory_lookup 校验与权限硬门


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {},
        {"query": ""},
        {"query": "   "},
        {"query": "a" * 201},
        {"query": 123},
        {"query": "宠物", "limit": 0},
        {"query": "宠物", "limit": 7},
        {"query": "宠物", "limit": True},
        {"query": "宠物", "limit": "4"},
    ],
)
async def test_p3_c2_recall_memory_lookup_validation(args: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        await memory_tools.recall_memory_lookup(args, audience=_make_audience())


@pytest.mark.asyncio
async def test_p3_c2_recall_memory_lookup_zero_db_when_ltm_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """allows_long_term_memory()==False 时直接返回空文案且零 DB 查询。"""
    db_called = False

    @asynccontextmanager
    async def forbidden_scope():
        nonlocal db_called
        db_called = True
        yield None

    monkeypatch.setattr(memory_tools, "session_scope", forbidden_scope)
    out = await memory_tools.recall_memory_lookup(
        {"query": "我养了什么宠物"},
        audience=_make_audience(long_term_enabled=False),
    )
    assert out == "没有查到可用的相关记忆。"
    assert db_called is False


@pytest.mark.asyncio
async def test_p3_c2_recall_memory_lookup_calls_service_and_collects_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audience = _make_audience()
    window = _fake_window()
    recorded: dict[str, Any] = {}

    class FakeSession:
        async def get(self, model: object, key: str) -> SimpleNamespace:
            return window

    @asynccontextmanager
    async def fake_scope():
        yield FakeSession()

    async def fake_freeze(cls, session, **kwargs):  # noqa: ANN001
        return audience

    async def fake_policy(session):  # noqa: ANN001
        return MemoryPolicy()

    class FakeMemoryService:
        def __init__(self, session, *, policy=None):  # noqa: ANN001
            pass

        async def recall(self, **kwargs):  # noqa: ANN003
            recorded.update(kwargs)
            return RecallResult(
                hits=[
                    MemoryHit(
                        memory_id="mem_2",
                        kind="assertion",
                        text="用户养了一只橘猫叫团子",
                        origin=Origin.user_statement,
                        visibility=Visibility.subject_private,
                        confidence=0.95,
                        source_event_ids=["message:msg_9", "turn:t_9"],
                        score=0.88,
                        valid_until=None,
                    )
                ]
            )

    monkeypatch.setattr(memory_tools, "session_scope", fake_scope)
    monkeypatch.setattr(AudienceSnapshot, "freeze", classmethod(fake_freeze))
    monkeypatch.setattr(memory_tools, "published_memory_policy", fake_policy)
    monkeypatch.setattr(memory_tools, "MemoryService", FakeMemoryService)

    sources: set[str] = set()
    out = await memory_tools.recall_memory_lookup(
        {"query": "橘猫", "include_history": True, "limit": 5},
        audience=audience,
        context_sources=sources,
    )
    assert recorded["query"] == "橘猫"
    assert recorded["include_history"] is True
    assert recorded["limit"] == 5
    assert recorded["record_log"] is False
    assert "橘猫" in out
    assert sources == {"message:msg_9"}


# ---------------------------------------------------------------- P3-C3: 单能力 fail-closed 契约


def test_p3_c3_single_capability_fail_closed() -> None:
    assert PROVIDER_CAPABILITIES[ProviderKind.openai_embedding] == frozenset(
        {ModelCapability.embed}
    )
    assert PROVIDER_CAPABILITIES[ProviderKind.openai_rerank] == frozenset(
        {ModelCapability.rerank}
    )
    assert kind_supports_profile("openai_embedding", "memory.embed")
    assert not kind_supports_profile("openai_embedding", "memory.rerank")
    assert not kind_supports_profile("openai_embedding", "dialogue.fast")

    assert kind_supports_profile("openai_rerank", "memory.rerank")
    assert not kind_supports_profile("openai_rerank", "memory.embed")
    assert not kind_supports_profile("openai_rerank", "dialogue.fast")


def test_p3_c3_registry_rejects_embedding_and_rerank_as_chat() -> None:
    registry = ProviderRegistry(secret_reader=lambda _: "secret")
    for kind in (ProviderKind.openai_embedding.value, ProviderKind.openai_rerank.value):
        cfg = ProviderConfig(
            provider_id="p1",
            kind=kind,
            base_url="https://api.example.com/v1",
            has_secret=True,
        )
        with pytest.raises(UnknownProviderError, match="不是对话供应商"):
            registry.get(cfg)


def test_p3_c3_provider_shape_issues_for_openai_embed_and_rerank() -> None:
    # openai_embedding 缺 base_url 报 error
    issues = _provider_shape_issues(
        "oai_emb",
        {"kind": "openai_embedding", "base_url": "", "has_secret": True},
    )
    assert any(i.field == "providers.oai_emb.base_url" and i.severity == "error" for i in issues)

    # openai_embedding 有合法 base_url 且无 account_id 不报 error
    issues_ok = _provider_shape_issues(
        "oai_emb",
        {
            "kind": "openai_embedding",
            "base_url": "https://api.example.com/v1",
            "has_secret": True,
        },
    )
    assert not [i for i in issues_ok if i.severity == "error"]

    # openai_rerank 缺 base_url 报 error
    issues_rr = _provider_shape_issues(
        "oai_rr",
        {"kind": "openai_rerank", "base_url": "", "has_secret": True},
    )
    assert any(i.field == "providers.oai_rr.base_url" and i.severity == "error" for i in issues_rr)


# ---------------------------------------------------------------- P3-C4: OpenAI 兼容适配器与装配


@pytest.mark.asyncio
async def test_p3_c4_openai_embedding_sorts_by_index() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.3, 0.4]},
                    {"index": 0, "embedding": [0.1, 0.2]},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        emb = OpenAICompatibleEmbedding(
            api_key="test-key",
            base_url="https://api.example.com/v1/",
            model="text-embedding-3-small",
            http=client,
        )
        vecs = await emb.embed(["first", "second"])

    assert captured["url"] == "https://api.example.com/v1/embeddings"
    assert captured["auth"] == "Bearer test-key"
    assert vecs == [[0.1, 0.2], [0.3, 0.4]]
    assert emb.dim == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="server error"),
        httpx.Response(200, json={"data": []}),
        httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1]}]}),
    ],
)
async def test_p3_c4_openai_embedding_errors(response: httpx.Response) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        emb = OpenAICompatibleEmbedding(
            api_key="test-key",
            base_url="https://api.example.com/v1",
            model="text-embedding-3-small",
            http=client,
        )
        with pytest.raises(EmbeddingError):
            await emb.embed(["a", "b"])


@pytest.mark.asyncio
async def test_p3_c4_openai_rerank_parses_and_sorts() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": 0.15},
                    {"index": 1, "relevance_score": 0.92},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rr = OpenAICompatibleRerank(
            api_key="test-key",
            base_url="https://api.example.com/v1/",
            model="bge-reranker-v2-m3",
            http=client,
        )
        pairs = await rr.rerank("橘猫", ["无关文档", "我养了一只橘猫"], top_n=2)

    assert captured["url"] == "https://api.example.com/v1/rerank"
    assert pairs == [(1, 0.92), (0, 0.15)]


@pytest.mark.asyncio
async def test_p3_c4_openai_rerank_rejects_invalid_score_and_index() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"results": [{"index": 5, "relevance_score": 0.8}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rr = OpenAICompatibleRerank(
            api_key="test-key",
            base_url="https://api.example.com/v1",
            model="bge-reranker-v2-m3",
            http=client,
        )
        with pytest.raises(EmbeddingError):
            await rr.rerank("q", ["only-one"])


def test_p3_c4_providers_build_openai_embedding_and_rerank_no_env_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LING_EMBEDDING_API_KEY", "env-key")
    monkeypatch.setenv("LING_EMBEDDING_ACCOUNT_ID", "env-acct")
    monkeypatch.setenv("LING_RERANK_API_KEY", "env-rr-key")

    cfg_ok = EffectiveConfig(
        revision=1,
        providers={
            "oai_e": ProviderConfig(
                provider_id="oai_e",
                kind=ProviderKind.openai_embedding.value,
                base_url="https://api.example.com/v1",
                has_secret=True,
                timeout_seconds=15.0,
            ),
            "oai_r": ProviderConfig(
                provider_id="oai_r",
                kind=ProviderKind.openai_rerank.value,
                base_url="https://api.example.com/v1",
                has_secret=True,
                timeout_seconds=18.0,
            ),
        },
        profiles={
            "memory.embed": ProfileBinding(
                profile="memory.embed", provider_id="oai_e", model_id="text-embedding-3-small"
            ),
            "memory.rerank": ProfileBinding(
                profile="memory.rerank", provider_id="oai_r", model_id="bge-reranker-v2-m3"
            ),
        },
    )

    emb = build_embedding(cfg_ok, secret_reader=lambda pid: f"sec-{pid}")
    assert isinstance(emb, OpenAICompatibleEmbedding)
    assert emb.model_id == "text-embedding-3-small"
    assert embedding_source(cfg_ok) == SOURCE_BINDING

    rr = build_reranker(cfg_ok, secret_reader=lambda pid: f"sec-{pid}")
    assert isinstance(rr, OpenAICompatibleRerank)
    assert rr.model_id == "bge-reranker-v2-m3"
    assert rerank_source(cfg_ok) == SOURCE_BINDING

    # 缺 base_url 时必须返回 None，绝不回退 env
    cfg_no_base = EffectiveConfig(
        revision=2,
        providers={
            "oai_e": ProviderConfig(
                provider_id="oai_e",
                kind=ProviderKind.openai_embedding.value,
                base_url=None,
                has_secret=True,
            ),
            "oai_r": ProviderConfig(
                provider_id="oai_r",
                kind=ProviderKind.openai_rerank.value,
                base_url="",
                has_secret=True,
            ),
        },
        profiles=cfg_ok.profiles,
    )
    assert build_embedding(cfg_no_base, secret_reader=lambda pid: f"sec-{pid}") is None
    assert embedding_source(cfg_no_base) is None
    assert build_reranker(cfg_no_base, secret_reader=lambda pid: f"sec-{pid}") is None
    assert rerank_source(cfg_no_base) is None

    # 缺密钥时必须返回 None，绝不回退 env
    assert build_embedding(cfg_ok, secret_reader=lambda _: None) is None
    assert build_reranker(cfg_ok, secret_reader=lambda _: None) is None
