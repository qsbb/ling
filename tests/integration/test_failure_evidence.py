"""A known reason must survive the API, the ledger and a later read without upstream text."""

from types import SimpleNamespace

import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig

from ling.application.action_tests import run
from ling.application.action_tests.channel_status import preflight
from ling.capabilities.channel_status import delivery_problem
from ling.capabilities.delivery import DeliveryService
from ling.contracts.v1 import DeliveryState
from ling.infra.db import session_scope
from ling.infra.models import ConnectorInstance, Operation
from ling.ports.channel import ChannelError, ChannelErrorKind
from ling.ports.model import ModelError, ModelErrorKind
from tests.integration.test_delivery import FakeConnector, _msg

pytestmark = pytest.mark.w0_web


async def test_bound_onebot_and_delivery_agree_without_a_probe(logged_in):
    connector = OneBotV11Connector(
        OneBotConfig(
            transport="reverse_ws",
            self_id="100200300",
            instance_id="onebot-a",
            supports_proactive=True,
        )
    )
    other = FakeConnector(supports_proactive=True)
    window = SimpleNamespace(
        channel="onebot",
        trusted_instance_key=("onebot", "a"),
        platform_reference="onebot-a:private:300200100",
        platform_account_ref="100200300",
    )
    runtime = SimpleNamespace(connector=lambda protocol, key: connector if key == "a" else other)
    app = SimpleNamespace(state=SimpleNamespace(connector_runtime=runtime))
    async with session_scope() as db:
        row = ConnectorInstance(
            scope="onebot", instance_id="a", display_name="test-a", enabled=True
        )
        db.add(row)
        await db.flush()
        for phase, reason, expected, label in [
            ("disconnected", "connection_lost", "connection_lost", "连接已断开"),
            ("blocked", "account_offline", "account_offline", "账号已离线"),
            ("blocked", "login_failed", "login_failed", "核验失败"),
            ("blocked", "account_mismatch", "account_mismatch", "账号不符"),
            ("verifying", None, "connection_pending", "正在核对"),
            ("awaiting_owner", None, "account_pending", "先在接入设置中确认"),
        ]:
            state = {"phase": phase, "reason": reason}
            connector.bind_ws(SimpleNamespace(ready=False, status=lambda s=state: s))
            chosen, text = await preflight(app, window, db)
            assert chosen is None and label in text and "不支持" not in text
            outcome = await DeliveryService(db).deliver(
                connector=connector,
                message=_msg(),
                actor_id=logged_in.settings.actor_id,
                subject_id=None,
                require_proactive=True,
            )
            assert outcome.reason_code == expected
            assert outcome.receipt.state == DeliveryState.failed and label in outcome.detail
            assert (await db.get(Operation, outcome.operation_id)).error_code == expected
        connector.bind_ws(SimpleNamespace(ready=True))
        assert await preflight(app, window, db) == (connector, None)
        window.platform_account_ref = "300200100"
        assert "不匹配" in (await preflight(app, window, db))[1]
        row.enabled = False
        await db.flush()
        assert "停用" in (await preflight(app, window, db))[1]
        assert await preflight(app, SimpleNamespace(channel="web"), db) == (None, None)


def test_proactive_disabled_is_distinct_from_unsupported():
    bot = OneBotV11Connector(OneBotConfig(api_base="http://onebot.test", supports_proactive=False))
    assert delivery_problem(bot) is None
    assert delivery_problem(bot, proactive=True).code == "push_disabled"
    assert delivery_problem(FakeConnector(), proactive=True).code == "unsupported_capability"
    assert delivery_problem(FakeConnector(supports_proactive=True), proactive=True) is None


async def test_uncertain_operation_never_advertises_retry(logged_in):
    channel = FakeConnector(
        raise_error=ChannelError(ChannelErrorKind.uncertain, "回执待核对", retriable=True)
    )
    async with session_scope() as db:
        result = await DeliveryService(db).deliver(
            connector=channel,
            message=_msg(),
            actor_id=logged_in.settings.actor_id,
            subject_id=None,
        )
        assert result.reason_code == "delivery_uncertain"
        row = await db.get(Operation, result.operation_id)
        assert row.error_code == "delivery_uncertain" and row.payload["retryable"] is False


@pytest.mark.parametrize(
    ("kind", "word"),
    [
        ("blocked", "未配置"),
        ("missed", "没有选择"),
        ("failed", "限流"),
        ("unknown", "避免重复"),
    ],
)
async def test_safe_summary_survives_replay_and_history(logged_in, monkeypatch, kind, word):
    calls = []

    async def perform(app, settings, config, item):
        calls.append(item.id)
        item.show("原始输出", "private body")
        if kind in {"failed", "unknown"}:
            item.called = True
            item.dispatching = kind == "unknown"
            raise ModelError(ModelErrorKind.error, "private body", http_status=429)
        return item.result(kind, word)

    monkeypatch.setattr(run, "perform", perform)
    args = (logged_in.app, logged_in.settings, None, "tts", "abc", None)
    initial = await run.execute(*args)
    check = await run.outcome(logged_in.settings.actor_id, "abc")
    duplicate = await run.execute(*args)
    failures = await run.failures(logged_in.settings.actor_id)
    assert initial["status"] == check["status"] == duplicate["status"] == kind
    assert initial["summary"] == check["summary"] == duplicate["summary"]
    assert word in check["summary"] and len(calls) == 1
    assert "private body" not in str([check, duplicate, failures])
    assert len(failures.get("tts", [])) == int(kind == "failed")
    if kind == "failed":
        assert failures["tts"][0]["reason"] == check["summary"]
