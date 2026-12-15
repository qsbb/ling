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
        {"profile": "life.action", "calls": 6, "tokens": 42, "estimated": True},
        {"profile": "life.plan", "calls": 4, "tokens": 34, "estimated": False},
    ]
    providers, profiles = await fresh.usage_today(["shared"])
    assert set(providers) == {"shared"}
    assert profiles == await fresh.profile_usage_today()
    day = fresh.today()
    assert await fresh.snapshot() == {
        "shared": {"day": day.isoformat(), "used_tokens": 63, "estimated": True},
        "other": {"day": day.isoformat(), "used_tokens": 18, "estimated": False},
    }
    monkeypatch.setattr(fresh, "today", lambda: day + timedelta(days=1))
    assert await fresh.used("shared") == 0
    assert await fresh.profile_usage_today() == []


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
    assert profiles == [{"profile": "life.action", "calls": 1, "tokens": 13, "estimated": False}]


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
        assert await store.record("p", 17, profile="life.action") == 28
        with pytest.raises(RuntimeError):
            await store.profile_usage_today()
        providers, profiles = await store.usage_today()
        assert providers["p"]["used_tokens"] == 28
        assert profiles is None
        offline = False
        await asyncio.gather(store.used("p"), store.record("p", 8, profile="life.plan"))
    finally:
        await store.aclose()
    fresh = TokenQuotaStore(postgres_session_factory)
    assert await fresh.used("p") == 36
    assert await fresh.profile_usage_today() == [
        {"profile": "life.action", "calls": 1, "tokens": 17, "estimated": False},
        {"profile": "life.plan", "calls": 2, "tokens": 19, "estimated": True},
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
        {"profile": "life.action", "calls": 1, "tokens": 23, "estimated": False},
        {"profile": "life.plan", "calls": 1, "tokens": 12, "estimated": False},
        {"profile": "memory.extract", "calls": 1, "tokens": 12, "estimated": False},
        {"profile": "reflection", "calls": 1, "tokens": 12, "estimated": False},
    ]
    async with postgres_session_factory() as session:
        assert await session.scalar(
            select(ProviderTokenUsage.profile_usage).where(
                ProviderTokenUsage.provider_id == "backup"
            )
        ) == {"life.action": {"calls": 1, "tokens": 23, "estimated": False}}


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
        {"profile": "life.action", "calls": 1, "tokens": tokens, "estimated": True},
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
