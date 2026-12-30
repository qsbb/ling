"""W0 Web 用例通过 HTTP 客户端访问应用，共用本机的 PostgreSQL 测试库。

每个用例在独立的 ``t_<uuid>`` schema 中运行，退出时清理。
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url

from ling.app import create_app
from ling.config import Settings, require_database_url
from ling.infra.db import Base, dispose_engine, init_engine
from tests.conftest import isolated_schema

TEST_DB_URL = os.environ.get(
    "LING_TEST_DATABASE_URL", "postgresql+asyncpg://ling@127.0.0.1:55432/ling_test"
)

pytestmark_web = pytest.mark.w0_web
WEB_ORIGIN = "http://testserver"


@dataclass
class TestEnv:
    __test__ = False

    client: AsyncClient
    settings: Settings
    schema: str
    app: object = None
    subject_id: str = ""


def dialogue_config(tokens: int | None):
    from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, ProviderModel

    profile = "dialogue.fast"
    model = ProviderModel("m", context_window_tokens=tokens)
    return EffectiveConfig(
        revision=1, test_mode=True,
        providers={"p": ProviderConfig("p", "fake", models=(model,))},
        profiles={profile: ProfileBinding(profile, "p", "m")},
    )


def _local_test_database_url() -> str:
    try:
        database_url = require_database_url(TEST_DB_URL)
    except RuntimeError:
        pytest.fail("W0 测试必须使用本机 ling_test PostgreSQL 测试库", pytrace=False)
    url = make_url(database_url)
    if (
        url.host not in {"127.0.0.1", "localhost", "::1"}
        or url.database != "ling_test"
    ):
        pytest.fail("W0 测试必须使用本机 ling_test PostgreSQL 测试库", pytrace=False)
    return database_url


@pytest.fixture
def manual_onebot_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave each saved record for the test's explicit drain or subprocess."""
    from ling.kernel import onebot_recovery

    async def wait_for_shutdown(app) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(onebot_recovery, "worker_loop", wait_for_shutdown)


@asynccontextmanager
async def _test_database(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Settings]:
    from ling import worker

    # The worker can run inside this test process. Its provider state belongs
    # to the same isolated schema and event loop as the app, including failed
    # startup revisions that would otherwise trigger a reload in the next test.
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", None)
    monkeypatch.setattr(worker, "_SECRET_CACHE_REVISION", None)
    monkeypatch.setattr(worker, "_SECRET_CACHE", {})
    monkeypatch.setattr(worker, "_ROUTER_REFRESH_LOCK", asyncio.Lock())
    database_url = _local_test_database_url()

    schema = f"t_{uuid.uuid4().hex[:12]}"

    settings = Settings(
        env="test",
        database_url=database_url,
        db_search_path=schema,
        data_dir=__import__("pathlib").Path(f"/tmp/ling-test-{schema}"),
        bootstrap_admin_user="tester",
        bootstrap_admin_password="tester-password",
        root_key="test-root-key-" + schema,
        test_mode=True,
        cookie_secure=False,
        actor_id="actor_ling",
        persona_id="persona_ling",
        # **显式关掉出入许可**：测试不该依赖开发机 shell 里的
        # LING_ACCESS_MODE（那是给真实部署用的）。许可本身的测试
        # 会在用例里覆盖这一项。
        access_mode="off",
        access_list=frozenset(),
        # 同上：别让开发机 shell 里的 LING_LOG_ACCESS_DENIALS 漏进测试。
        log_access_denials=True,
        # **测试不绑真实端口**：WS 服务端会占用 6799，和开发机上跑着的
        # 服务冲突（实测 `address already in use` 让整组测试 setup 失败）。
        # 需要测服务端行为时直接构造 OneBotWsServer，不经过 app 生命周期。
        onebot_ws_port=None,
        onebot_ws_url=None,
        # QQ 官方机器人是 Webhook 模式，**不绑端口**，但路由是否注册取决于
        # 这个开关——测试里打开它，才能走真实的 /v1/qqbot/events 入口。
        # 同时把凭据显式清空：否则开发机 shell 里的 LING_QQBOT_*（dev_env.sh
        # 会导出）会漏进测试，让用例意外对着真实平台发起请求。
        qqbot_enabled=True,
        qqbot_app_id=None,
        qqbot_client_secret=None,
        qqbot_bot_secret=None,
        qqbot_webhook_public_key=None,
        qqbot_api_base=None,
        qqbot_token_url=None,
        qqbot_instance_id="qqbot-test",
        qqbot_sandbox=True,
        qqbot_proactive=False,
        qqbot_allow_unsigned_validation=False,
        # 私聊待看票据循环不在后台跑：入站用例默认走即时决策（旧行为），
        # 票据相关用例自己挂上运行态并手动驱动到期处理，避免后台循环抢跑。
        attention_tickets_enabled=False,
        # 测试绝不对外发请求：看 B 站视频的用例自己打开并换上离线替身。
        bili_watch_enabled=False,
    )

    await dispose_engine()
    async with isolated_schema(database_url, schema):
        try:
            init_engine(settings)
            yield settings
        finally:
            await dispose_engine()
            # SQLAlchemy 2.0 的 ORM 写入缓存属于映射器，关闭引擎后仍会引用
            # 各用例独有的方言对象。只清理本项目已产生的缓存，不触发新建。
            for mapper in Base.registry.mappers:
                cache = vars(mapper).get("_compiled_cache")
                if cache is not None:
                    cache.clear()


@pytest_asyncio.fixture
async def service_db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """只需要 session_scope 的服务测试使用独立数据库，无需启动 HTTP 应用。"""
    async with _test_database(monkeypatch):
        yield


@pytest_asyncio.fixture
async def web_env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[TestEnv]:
    async with _test_database(monkeypatch) as settings:
        app = create_app(settings)
        transport = ASGITransport(app=app)
        async with (
            # Simulate same-origin browser requests. Tests for non-browser or
            # rejected origins explicitly remove or replace this header.
            AsyncClient(
                transport=transport, base_url=WEB_ORIGIN, headers={"Origin": WEB_ORIGIN}
            ) as client,
            app.router.lifespan_context(app),
        ):
            yield TestEnv(client=client, settings=settings, schema=settings.db_search_path, app=app)


@pytest_asyncio.fixture
async def logged_in(web_env: TestEnv) -> TestEnv:
    response = await web_env.client.post(
        "/v1/auth/login", json={"username": "tester", "password": "tester-password"}
    )
    assert response.status_code == 200, response.text
    web_env.subject_id = response.json()["user"]["subject_id"]
    return web_env


async def publish_group_reply_delivery(env: TestEnv, *, enabled: bool) -> None:
    """发布配置：群聊回复是否真的发出去。

    走的是和设置页同一条路（草稿 → 发布）。直接在库里改修订行会让本用例
    绕开校验与 `_dialogue_to_dict`，测不到用户真正能改到的那个开关。
    """
    draft = await env.client.put(
        "/v1/settings/draft",
        json={"dialogue": {"group_reply_delivery_enabled": enabled}},
    )
    assert draft.status_code == 200, draft.text
    published = await env.client.post(
        "/v1/settings/publish", json={"revision": draft.json()["revision"]}
    )
    assert published.status_code == 200, published.text


@pytest_asyncio.fixture
async def enabled_group_replies(logged_in: TestEnv) -> None:
    """只有验证自动群回复的用例显式开启。其他用例沿用真实默认配置。"""
    await publish_group_reply_delivery(logged_in, enabled=True)


async def read_sse(response) -> list[tuple[str, dict]]:
    """把 SSE 响应解析成 (event, data) 列表。"""
    import json

    events: list[tuple[str, dict]] = []
    buffer = ""
    event_name = ""
    async for chunk in response.aiter_text():
        buffer += chunk
        while "\n\n" in buffer:
            raw, buffer = buffer.split("\n\n", 1)
            for line in raw.splitlines():
                if line.startswith("event: "):
                    event_name = line[7:].strip()
                elif line.startswith("data: "):
                    events.append((event_name, json.loads(line[6:])))
    return events


__all__ = ["TestEnv", "logged_in", "read_sse", "web_env"]
