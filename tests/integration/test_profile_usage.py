"""Daily per-role usage through real router streams and PostgreSQL transactions."""

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import ProviderTokenUsage
from ling.models.quota import TokenQuotaStore
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ChatMessageIn, ModelError, ToolDefinition
from tests.integration.test_migrations import _execute, _fetch, _run_alembic, _temporary_database

NO_CACHE = {"cache_input_tokens": 0, "cached_tokens": 0, "cache_hit_ratio": None}


def test_profile_usage_upgrade_keeps_old_totals_unattributed():
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "0128_merge_qq_persona")
        asyncio.run(
            _execute(
                url,
                """
            INSERT INTO provider_token_usage (id, provider_id, day, tokens, estimated)
            VALUES ('old', 'shared', current_date, 37, true)
        """,
            )
        )
        _run_alembic("upgrade", url, "0129_profile_usage")
        assert asyncio.run(
            _fetch(
                url,
                """
            SELECT tokens, estimated, profile_usage::text FROM provider_token_usage
        """,
            )
        ) == [(37, True, "{}")]
        _run_alembic("downgrade", url, "0128_merge_qq_persona")
        assert asyncio.run(
            _fetch(
                url,
                """
            SELECT tokens, estimated FROM provider_token_usage
        """,
            )
        ) == [(37, True)]


@pytest.mark.asyncio
async def test_shared_provider_atomic_totals_and_local_day(postgres_session_factory, monkeypatch):
    # Independent stores share only the database, as on the API and worker sides.
    stores = [TokenQuotaStore(postgres_session_factory) for _ in range(3)]
    first = stores[0]
    assert await first.usage_today() == ({}, [])
    assert await first.profile_usage_today() == []
    await asyncio.gather(
        *(
            store.record("shared", amount, profile=profile, estimated=estimated)
            for store in stores
            for profile, amount, estimated in (
                ("life.plan", 7, False),
                ("life.action", 11, True),
                ("life.action", 3, False),
            )
        )
    )
    await first.record("other", 13, profile="life.plan")
    await first.record("other", 5)  # Existing provider-only entry.
    fresh = TokenQuotaStore(postgres_session_factory)
    assert await fresh.profile_usage_today() == [
        {"profile": "life.action", "calls": 6, "tokens": 42, "estimated": True, **NO_CACHE},
        {"profile": "life.plan", "calls": 4, "tokens": 34, "estimated": False, **NO_CACHE},
    ]
    providers, profiles = await fresh.usage_today(["shared"])
    assert set(providers) == {"shared"}
    assert profiles == await fresh.profile_usage_today()
    day = fresh.today()
    assert await fresh.snapshot() == {
        "shared": {
            "day": day.isoformat(),
            "used_tokens": 63,
            "estimated": True,
            "calls": 9,
            **NO_CACHE,
        },
        "other": {
            "day": day.isoformat(),
            "used_tokens": 18,
            "estimated": False,
            "calls": 1,
            **NO_CACHE,
        },
    }
    await first.record("manual", 29)
    adjustment = (await fresh.snapshot())["manual"]
    assert adjustment["used_tokens"] == 29
    assert adjustment["calls"] is None and adjustment["cache_hit_ratio"] is None
    monkeypatch.setattr(fresh, "today", lambda: day + timedelta(days=1))
    assert await fresh.used("shared") == 0
    assert await fresh.profile_usage_today() == []


@pytest.mark.asyncio
async def test_cache_counts_survive_legacy_rows_and_concurrent_writers(
    postgres_session_factory, monkeypatch
):
    first, second = (TokenQuotaStore(postgres_session_factory) for _ in range(2))
    day = first.today()
    async with postgres_session_factory() as session:
        session.add(
            ProviderTokenUsage(
                id="old",
                provider_id="shared",
                day=day,
                tokens=200,
                profile_usage={"life.plan": {"calls": 2, "tokens": 200, "estimated": False}},
            )
        )
        await session.commit()
    assert (await first.snapshot())["shared"]["cache_hit_ratio"] is None
    await asyncio.gather(
        first.record("shared", 300, profile="life.plan", prompt_tokens=100, cached_tokens=80),
        second.record("shared", 1000, profile="life.plan", prompt_tokens=900, cached_tokens=0),
    )
    await first.record("shared", 5, profile="life.plan", estimated=True)
    await first.record("other", 1000, profile="life.plan", prompt_tokens=1000, cached_tokens=1000)
    await second.record("shared", 10, profile="life.action", prompt_tokens=8, cached_tokens=0)

    fresh = TokenQuotaStore(postgres_session_factory)
    providers, profiles = await fresh.usage_today(["shared"])
    assert providers == {
        "shared": {
            "day": day.isoformat(),
            "calls": 6,
            "used_tokens": 1515,
            "estimated": True,
            "cache_input_tokens": 1008,
            "cached_tokens": 80,
            "cache_hit_ratio": 80 / 1008,
        }
    }
    assert profiles == [
        {
            "profile": "life.action",
            "calls": 1,
            "tokens": 10,
            "estimated": False,
            "cache_input_tokens": 8,
            "cached_tokens": 0,
            "cache_hit_ratio": 0.0,
        },
        {
            "profile": "life.plan",
            "calls": 6,
            "tokens": 2505,
            "estimated": True,
            "cache_input_tokens": 2000,
            "cached_tokens": 1080,
            "cache_hit_ratio": 0.54,
        },
    ]
    monkeypatch.setattr(fresh, "today", lambda: day + timedelta(days=1))
    assert await fresh.usage_today() == ({}, [])


@pytest.mark.asyncio
async def test_snapshot_waits_for_inflight_commit(postgres_session_factory, monkeypatch):
    # Pause after PostgreSQL has committed but before the writer can clear its buffer.
    committed = asyncio.Event()
    release = asyncio.Event()
    commit = AsyncSession.commit

    async def delayed(session):
        await commit(session)
        committed.set()
        await release.wait()

    monkeypatch.setattr(AsyncSession, "commit", delayed)
    opens = []

    def factory():
        opens.append(True)
        return postgres_session_factory()

    store = TokenQuotaStore(factory)
    writer = asyncio.create_task(store.record("p", 13, profile="life.action"))
    try:
        await asyncio.wait_for(committed.wait(), 5)
        snapshot = asyncio.create_task(store.usage_today())
        await asyncio.sleep(0)
        assert len(opens) == 1  # No SELECT until the writer exits the critical section.
    finally:
        release.set()
        await writer
    providers, profiles = await snapshot
    assert len(opens) == 2
    assert providers["p"]["used_tokens"] == 13
    assert profiles == [
        {"profile": "life.action", "calls": 1, "tokens": 13, "estimated": False, **NO_CACHE}
    ]


@pytest.mark.asyncio
async def test_interrupted_writes_are_retried_once_and_unreadable_is_not_empty(
    postgres_session_factory,
):
    offline = True

    def factory():
        if offline:
            raise OSError("temporarily unavailable")
        return postgres_session_factory()

    store = TokenQuotaStore(factory)
    try:
        with pytest.raises(RuntimeError):
            await store.profile_usage_today()
        assert await store.record("p", 11, profile="life.plan", estimated=True) == 11
        assert (
            await store.record("p", 17, profile="life.action", prompt_tokens=12, cached_tokens=3)
            == 28
        )
        with pytest.raises(RuntimeError):
            await store.profile_usage_today()
        providers, profiles = await store.usage_today()
        assert providers["p"]["used_tokens"] == 28
        assert providers["p"]["calls"] == 2
        assert providers["p"]["cache_hit_ratio"] == 0.25
        assert profiles is None
        offline = False
        await asyncio.gather(store.used("p"), store.record("p", 8, profile="life.plan"))
    finally:
        await store.aclose()
    fresh = TokenQuotaStore(postgres_session_factory)
    assert await fresh.used("p") == 36
    assert await fresh.profile_usage_today() == [
        {
            "profile": "life.action",
            "calls": 1,
            "tokens": 17,
            "estimated": False,
            "cache_input_tokens": 12,
            "cached_tokens": 3,
            "cache_hit_ratio": 0.25,
        },
        {"profile": "life.plan", "calls": 2, "tokens": 19, "estimated": True, **NO_CACHE},
    ]


def _config():
    return EffectiveConfig(
        revision=1,
        providers={
            pid: ProviderConfig(pid, kind="openai_compatible", base_url=f"https://{pid}.invalid/v1")
            for pid in ("primary", "backup")
        },
        profiles={
            "dialogue.fast": ProfileBinding("dialogue.fast", "primary", "a", "backup", "b"),
            "memory.extract": ProfileBinding("memory.extract", "primary", "m"),
        },
    )


def _transport(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )


def _stream(*, tool=False, usage=None):
    delta = {"content": "result"}
    if tool:
        delta = {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "first",
                    "type": "function",
                    "function": {"name": "clock_now", "arguments": "{}"},
                }
            ]
        }
    frames = [{"choices": [{"delta": delta, "finish_reason": "tool_calls" if tool else "stop"}]}]
    if usage:
        frames.append({"choices": [], "usage": usage})  # Deliberately after the finish frame.
    text = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    return httpx.Response(200, text=text + "data: [DONE]\n\n")


@pytest.mark.w0_web
async def test_usage_endpoint_weights_reported_inputs_from_completed_streams(
    logged_in, monkeypatch
):
    # Different sizes distinguish token weighting from averaging request hit rates.
    receipts = iter(
        [
            {"prompt_tokens": 100, "completion_tokens": 200, "prompt_cache_hit_tokens": 80},
            {
                "prompt_tokens": 900,
                "completion_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 0},
                "prompt_cache_hit_tokens": 900,
            },
            {"prompt_tokens": 500, "completion_tokens": 20},
            {
                "prompt_tokens": 0,
                "completion_tokens": 10,
                "prompt_tokens_details": {"cached_tokens": 0},
            },
            {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 6},
            },
        ]
    )
    _transport(monkeypatch, lambda _: _stream(usage=next(receipts)))
    store = logged_in.app.state.quota
    router = ModelRouter(ProviderRegistry(lambda _: "fixture"), store)
    cfg = EffectiveConfig(
        revision=1,
        providers={
            "fake": ProviderConfig(
                "fake", kind="openai_compatible", base_url="https://test.invalid/v1"
            )
        },
        profiles={
            p: ProfileBinding(p, "fake", "a")
            for p in ("dialogue.fast", "life.plan", "memory.extract")
        },
    )
    for profile in ("dialogue.fast", "dialogue.fast", "life.plan", "life.plan", "memory.extract"):
        async for _ in router.stream(
            cfg, profile=profile, messages=[ChatMessageIn("user", "hello")]
        ):
            pass
    body = (await logged_in.client.get("/v1/settings/usage")).json()
    assert body["usage"]["fake"] == {
        "day": store.today().isoformat(),
        "calls": 5,
        "used_tokens": 1845,
        "estimated": False,
        "cache_input_tokens": 1010,
        "cached_tokens": 86,
        "cache_hit_ratio": 86 / 1010,
    }
    assert body["profile_usage"] == [
        {
            "profile": "dialogue.fast",
            "calls": 2,
            "tokens": 1300,
            "estimated": False,
            "cache_input_tokens": 1000,
            "cached_tokens": 80,
            "cache_hit_ratio": 0.08,
        },
        {"profile": "life.plan", "calls": 2, "tokens": 530, "estimated": False, **NO_CACHE},
        {
            "profile": "memory.extract",
            "calls": 1,
            "tokens": 15,
            "estimated": False,
            "cache_input_tokens": 10,
            "cached_tokens": 6,
            "cache_hit_ratio": 0.6,
        },
    ]


@pytest.mark.asyncio
async def test_inherited_fallback_tools_and_usage_tail_keep_actual_profile(
    postgres_session_factory, monkeypatch
):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if body["model"] == "a":
            return httpx.Response(503)
        if body["model"] == "b":
            return _stream(tool=True, usage={"total_tokens": 23})
        return _stream(usage={"prompt_tokens": 8, "completion_tokens": 4})

    _transport(monkeypatch, handler)
    store = TokenQuotaStore(postgres_session_factory)
    router = ModelRouter(ProviderRegistry(lambda _: "fixture"), store)
    config = _config()
    assert router.native_tools_support(config, "life.action")
    assert router.fallback_encodes_tools(config, "life.action")
    for profile in ("life.action", "life.plan", "memory.extract", "reflection"):
        tools = (ToolDefinition("clock.now"),) if profile == "life.action" else ()
        chunks = [
            pair
            async for pair in router.stream(
                config,
                profile=profile,
                messages=[ChatMessageIn("user", "private")],
                tools=tools,
            )
        ]
        _, outcome = chunks[-1]
        assert outcome.target.profile == profile
        if tools:
            assert outcome.fallback_used and outcome.target.provider_id == "backup"
            assert outcome.tool_call_proposed and not outcome.text
    assert [req["model"] for req in requests] == ["a", "b", "m", "m", "m"]
    assert all(req["stream_options"] == {"include_usage": True} for req in requests)
    assert requests[0]["tools"] == requests[1]["tools"]
    assert await store.used("primary") == 36
    assert await store.used("backup") == 23
    assert await store.profile_usage_today() == [
        {"profile": "life.action", "calls": 1, "tokens": 23, "estimated": False, **NO_CACHE},
        {"profile": "life.plan", "calls": 1, "tokens": 12, "estimated": False, **NO_CACHE},
        {"profile": "memory.extract", "calls": 1, "tokens": 12, "estimated": False, **NO_CACHE},
        {"profile": "reflection", "calls": 1, "tokens": 12, "estimated": False, **NO_CACHE},
    ]
    async with postgres_session_factory() as session:
        assert await session.scalar(
            select(ProviderTokenUsage.profile_usage).where(
                ProviderTokenUsage.provider_id == "backup"
            )
        ) == {
            "life.action": {
                "calls": 1,
                "tokens": 23,
                "estimated": False,
                "cache_input_tokens": 0,
                "cached_tokens": 0,
            }
        }


@pytest.mark.asyncio
async def test_rejected_usage_does_not_replay_and_tool_only_is_estimated(
    postgres_session_factory, monkeypatch
):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if "stream_options" in body:
            return httpx.Response(
                400, json={"error": {"param": "stream_options", "code": "unsupported_parameter"}}
            )
        return _stream(tool=True)

    _transport(monkeypatch, handler)
    store = TokenQuotaStore(postgres_session_factory)
    router = ModelRouter(ProviderRegistry(lambda _: "fixture"), store)

    async def action():
        async for _ in router.stream(
            _config(),
            profile="life.action",
            messages=[],
            allow_fallback=False,
            tools=(ToolDefinition("clock.now"),),
        ):
            pass

    with pytest.raises(ModelError):
        await action()
    assert len(requests) == 1
    assert await store.profile_usage_today() == []
    await action()
    assert len(requests) == 2 and "stream_options" not in requests[1]
    tokens = await store.used("primary")
    assert tokens > 0
    assert await store.profile_usage_today() == [
        {"profile": "life.action", "calls": 1, "tokens": tokens, "estimated": True, **NO_CACHE},
    ]


@pytest.mark.w0_web
async def test_usage_today_empty_missing_and_failed_read_are_distinct(logged_in, monkeypatch):
    client = logged_in.client
    url = "/v1/settings/usage"
    assert (await client.get(url)).json()["profile_usage"] == []
    state = logged_in.app.state
    available = {"fake": {"used_tokens": 9, "estimated": True}}
    monkeypatch.setattr(state.quota, "usage_today", AsyncMock(return_value=(available, None)))
    failed_read = (await client.get(url)).json()
    assert failed_read["usage"] == available and failed_read["profile_usage"] is None
    monkeypatch.setattr(state, "quota", None)
    assert (await client.get(url)).json() == {"day": None, "usage": {}, "profile_usage": None}
