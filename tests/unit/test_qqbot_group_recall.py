"""Official API mock: a recent same-process sent id is required before DELETE."""

from __future__ import annotations

import httpx
import pytest
from connectors.qqbot.connector import QQBotConnector
from connectors.qqbot.settings import QQBotConfig

from ling.contracts.v1 import OutboundRecallState
from ling.ports.channel import OutboundMessage, RecallRequest

GROUP_WINDOW = "qqbot-test:group:group-1"
OWN = "own-id"


@pytest.mark.parametrize(
    ("case", "expected", "delete_count"),
    [
        ("ok", OutboundRecallState.recalled, 1),
        ("off", OutboundRecallState.unsupported, 0),
        ("not_own", OutboundRecallState.unsupported, 0),
        ("other_group", OutboundRecallState.unsupported, 0),
        ("other_instance", OutboundRecallState.unsupported, 0),
        ("private", OutboundRecallState.unsupported, 0),
        ("injection", OutboundRecallState.unsupported, 0),
        ("expired", OutboundRecallState.expired, 0),
        ("restart", OutboundRecallState.unsupported, 0),
        ("remote_expired", OutboundRecallState.expired, 1),
        ("already_absent", OutboundRecallState.not_found, 1),
        ("denied", OutboundRecallState.unsupported, 1),
        ("redirect", OutboundRecallState.uncertain, 1),
        ("noncanonical_body", OutboundRecallState.uncertain, 1),
        ("timeout", OutboundRecallState.uncertain, 1),
    ],
)
async def test_official_recall_stays_scoped(
    case: str,
    expected: OutboundRecallState,
    delete_count: int,
) -> None:
    deletes = 0
    moment = 100.0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal deletes
        if request.url.host == "token.invalid":
            return httpx.Response(200, json={"access_token": "fake", "expires_in": 7200})
        assert request.url.host == "qq.invalid" and request.headers["authorization"] == "QQBot fake"
        if request.method == "POST":
            assert str(request.url.path) == "/v2/groups/group-1/messages"
            return httpx.Response(200, json={"id": OWN})
        assert (
            request.method == "DELETE" and request.url.path == "/v2/groups/group-1/messages/own-id"
        )
        deletes += 1
        if case == "timeout":
            raise httpx.ReadTimeout("deliberately unknown", request=request)
        if case == "noncanonical_body":
            return httpx.Response(200, json={"ok": True})
        if case == "redirect":
            return httpx.Response(302, headers={"location": "https://malformed.invalid/elsewhere"})
        if case == "remote_expired":
            return httpx.Response(400, json={"err_code": 40064004})
        if case == "already_absent":
            return httpx.Response(400, json={"code": 40064009})
        if case == "denied":
            return httpx.Response(403, json={"err_code": 40062003})
        return httpx.Response(200)

    cfg = QQBotConfig(
        app_id="test",
        client_secret="not-real",
        api_base="https://qq.invalid",
        token_url="https://token.invalid/token",
        instance_id="qqbot-test",
        supports_proactive=True,
        own_group_recall=case != "off",
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle),
        follow_redirects=True,
    ) as http:
        bot = QQBotConnector(cfg, http=http, now=lambda: moment)
        bot.normalize_inbound({"op": 0, "t": "GROUP_AT_MESSAGE_CREATE",
                               "d": {"id": "source", "group_openid": "group-1",
                                     "author": {"member_openid": "tester"}, "content": "hello"}})
        receipt = await bot.send(OutboundMessage("op", GROUP_WINDOW, "已发送", is_group=True))
        assert receipt.platform_message_id == OWN
        assert bot.capabilities().supports_recall and bot.supports_recall_in(is_group=False)
        assert bot.supports_recall_in(is_group=True) is (case != "off")
        target = {
            "other_group": "qqbot-test:group:group-2",
            "other_instance": "second:group:group-1",
            "private": "qqbot-test:private:user-1",
        }.get(case, GROUP_WINDOW)
        msg = {"not_own": "user-id", "injection": "own-id/other"}.get(case, OWN)
        if case == "expired":
            moment += 120.0
        if case == "restart":
            bot = QQBotConnector(cfg, http=http, now=lambda: moment)
        request = RecallRequest(msg, target, is_group=case != "private")
        can_offer = case not in {"other_group", "other_instance", "private", "not_own", "injection", "expired", "restart", "off"}
        assert bot.can_recall_group_send(target, msg) is can_offer
        assert (await bot.recall(request)).state == expected
        assert not bot.can_recall_group_send(target, msg)
        await bot.recall(request)
        assert deletes == delete_count


async def test_parallel_recall_claims_own_receipt_before_platform_await() -> None:
    import asyncio

    started = asyncio.Event()
    allow_response = asyncio.Event()
    call_count = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        if request.url.host == "token.invalid":
            return httpx.Response(200, json={"access_token": "fake", "expires_in": 7200})
        if request.method == "POST":
            return httpx.Response(200, json={"id": OWN})
        call_count += 1
        started.set()
        await allow_response.wait()
        return httpx.Response(200)

    cfg = QQBotConfig(
        app_id="test",
        client_secret="fake",
        api_base="https://qq.invalid",
        token_url="https://token.invalid/token",
        instance_id="qqbot-test",
        supports_proactive=True,
        own_group_recall=True,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        bot = QQBotConnector(cfg, http=http)
        bot.normalize_inbound({"op": 0, "t": "GROUP_AT_MESSAGE_CREATE",
                               "d": {"id": "source", "group_openid": "group-1",
                                     "author": {"member_openid": "tester"}, "content": "hello"}})
        await bot.send(OutboundMessage("op", GROUP_WINDOW, "已发送", is_group=True))
        request = RecallRequest(OWN, GROUP_WINDOW, is_group=True)
        first = asyncio.create_task(bot.recall(request))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert (
                await asyncio.wait_for(bot.recall(request), timeout=1)
            ).state == OutboundRecallState.uncertain
        finally:
            allow_response.set()
            assert (await first).state == OutboundRecallState.recalled
        assert call_count == 1


def test_official_c2c_defaults_are_not_grants_to_another_app_or_group() -> None:
    from ling.settings.connector_overrides import build_qqbot_config_from, defaults_only

    implicit = defaults_only("qqbot")
    for values, allowed in (
        ({}, True),
        (implicit, True),
        ({"LING_QQBOT_OFFICIAL_SCOPES": None}, True),
        ({"LING_QQBOT_OFFICIAL_SCOPES": []}, False),
        ({"LING_QQBOT_OFFICIAL_SCOPES": ["group_admin"]}, False),
        ({"LING_QQBOT_OFFICIAL_SCOPES": ["c2c_recall"]}, True),
    ):
        bot = QQBotConnector(build_qqbot_config_from(values))
        assert bot.supports_recall_in(is_group=False) is allowed
        assert not bot.supports_recall_in(is_group=True)
        assert not bot.config.supports_proactive
