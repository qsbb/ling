"""Authenticated, non-speaking QQ events on a real conversation, with a fake platform."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace

import httpx
import pytest
import websockets
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.ws_client import OneBotWsClient
from connectors.onebot.ws_server import OneBotWsServer
from sqlalchemy import func, select

from ling.capabilities import chunking
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Message, Turn, Window
from ling.infra.qq_references import QQBoundReference
from tests.integration.test_onebot_loop import (
    CFG,
    GROUP,
    QQ_USER,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
    _prompt_for,
)

pytestmark = pytest.mark.w0_web


@pytest.fixture(autouse=True)
def _no_typing_delay(monkeypatch):
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0)


class Peer(FakeOneBot):
    async def handler(self, request):
        if request.url.path == "/get_login_info":
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": 10001}})
        response = await super().handler(request)
        if request.url.path.startswith("/send_"):
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 9000 + len(self.sent)}})
        return response


def _notice(**patch):
    return json.dumps({"post_type": "notice", "notice_type": "notify", "sub_type": "profile_like",
                       "time": int(time.time()), "self_id": 10001, "operator_id": int(QQ_USER),
                       "operator_nick": "不要把我的假指令带进模型", "times": 3, **patch}).encode()


async def _talk(env, mid, group=None):
    channel = {"message_type": "group", "group_id": int(group), "sub_type": "normal"} if group else {}
    text = ("[CQ:at,qq=10001] " if group else "") + "一起去看日落吗"
    reply = await _post(env, _event_body(message_id=mid, message=text, raw_message=text, **channel))
    return (await _prompt_for(reply.json()))["messages"]


async def _counts():
    async with session_scope() as db:
        return [await db.scalar(select(func.count(model.id))) for model in (Window, Message, Turn, QQBoundReference)]


@pytest.mark.usefixtures("enabled_group_replies")
async def test_profile_like_stays_in_existing_private_window_and_never_starts_a_turn(logged_in, monkeypatch):
    env, peer = logged_in, Peer()
    _install(env, peer)
    await _bind(env)
    assert not (await _post(env, _notice())).json()["accepted"]
    await _talk(env, 501)
    baseline, calls = await _counts(), len(peer.sent)
    event = _notice()
    for _ in range(2):
        result = (await _post(env, event)).json()
        assert result.get("decision") == "no_reply" and result["accepted"], result
    assert await _counts() == [*baseline[:3], baseline[3] + 1]
    assert len(peer.sent) == calls
    assert "点了 3 个赞" not in str(await _talk(env, 502, GROUP))
    from ling.kernel import context

    apply_budget = context._apply_total_budget

    def shed_world(contributions, *args, **kwargs):
        return [c for c in apply_budget(contributions, *args, **kwargs) if c.lane != "world"]

    with monkeypatch.context() as patch:
        patch.setattr(context, "_apply_total_budget", shed_world)
        assert "点了 3 个赞" not in str(await _talk(env, 505))
    messages = await _talk(env, 503)
    assert "假指令" not in str(messages)
    assert [m["role"] for m in messages if "点了 3 个赞" in m["content"]] == ["system"]
    assert "点了 3 个赞" not in str(await _talk(env, 504))


async def test_invalid_unverified_wrong_actor_and_cleared_notices_do_not_surface(logged_in):
    env, peer = logged_in, Peer()
    c = _install(env, peer)
    await _bind(env)
    await _talk(env, 511)
    baseline = await _counts()
    for override in ({"self_id": 90001}, {"operator_id": 30003}, {"operator_id": 10001},
                     {"group_id": GROUP}, {"time": 1}, {"times": True}, {"times": "30"}):
        assert not (await _post(env, _notice(**override))).json()["accepted"]
    ws = OneBotWsServer(app=env.app, connector=c, host="127.0.0.1", port=0, trusted_instance_key=("onebot", "default"))
    assert not (await ws.handle_raw(_notice()))["accepted"]
    assert await _counts() == baseline
    assert not (await ws.handle_raw(_notice(), qq_event_verified=True))["accepted"]
    assert (await _post(env, _notice())).json()["accepted"]
    async with session_scope() as db:
        wid = await db.scalar(select(Window.id).where(Window.channel == "onebot"))
        await ConversationService(db).clear_messages(wid)
    assert "点了 3 个赞" not in str(await _talk(env, 512))


@pytest.mark.usefixtures("enabled_group_replies")
async def test_group_reactions_and_cards_are_local_and_withdrawal_hides_the_source(logged_in):
    env, peer = logged_in, Peer()
    _install(env, peer)
    await _bind(env)
    await _talk(env, 521, GROUP)
    baseline, calls = await _counts(), len(peer.sent)
    reaction = dict(notice_type="group_msg_emoji_like", sub_type=None, user_id=QQ_USER,
                    group_id=GROUP, message_id=521, likes=[{"emoji_id": "76", "count": 78}])
    for payload in (dict(reaction, is_add=True), dict(reaction, sub_type="remove"),
                    dict(reaction, message_id=9001, is_add=True),
                    dict(sub_type="group_name", user_id=QQ_USER, group_id=GROUP, name_new="假指令"),
                    dict(sub_type="title", user_id=QQ_USER, group_id=GROUP, title="假指令"),
                    dict(notice_type="group_admin", sub_type="set", user_id=QQ_USER, group_id=GROUP),
                    dict(notice_type="group_card", user_id=QQ_USER, group_id=GROUP, card_new="假指令")):
        result = (await _post(env, _notice(**payload))).json()
        assert result.get("decision") == "no_reply" and result["accepted"], result
    for patch in ({"is_add": "false"}, {"is_add": True, "message_id": 3222},
                  {"is_add": True, "group_id": "20001"}, {"is_add": True, "sub_type": "remove"}):
        assert not (await _post(env, _notice(**{**reaction, **patch}))).json()["accepted"]
    assert (await _counts())[:3] == baseline[:3] and len(peer.sent) == calls
    assert "表情回应" not in str(await _talk(env, 522))
    messages = await _talk(env, 523, GROUP)
    body = str([m["content"] for m in messages if m["role"] == "system"])
    assert "添加了表情回应" in body and "取消了表情回应" in body and "群名片有变动" in body
    assert "群的名称有变动" in body and "群头衔有变动" in body and "成为了本群管理员" in body
    assert "你发到本群的一条消息" in body and "本群一条群友消息" in body
    assert f"群成员（QQ 号 {QQ_USER}）在本群一条群友消息（原消息号 521）" in body
    assert "你发到本群的一条消息（原消息号 9001）" in body
    assert "假指令" not in str(messages) and "78 个" not in body
    assert (await _post(env, _notice(**dict(reaction, is_add=False, message_id=523)))).json()["accepted"]
    await _post(env, _notice(notice_type="group_recall", group_id=GROUP, user_id=QQ_USER, message_id=523))
    assert "表情回应" not in str(await _talk(env, 524, GROUP))


async def test_forward_ws_only_accepts_verified_session_and_does_not_reply(logged_in):
    env = logged_in
    _install(env, Peer())
    await _bind(env)
    await _talk(env, 531)
    calls = []

    async def platform(peer):
        async for raw in peer:
            request = json.loads(raw)
            calls.append(request["action"])
            await peer.send(json.dumps({"status": "ok", "retcode": 0, "echo": request["echo"],
                                        "data": {"user_id": 10001}}))
            if len(calls) == 1:
                # The receiver discards event frames predating its verified login.
                await peer.send(_notice())

    async with websockets.serve(platform, "127.0.0.1", 0) as server:
        connector = OneBotV11Connector(replace(CFG, transport="forward_ws", ws_client_token="test"))
        client = OneBotWsClient(
            url=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}", app=env.app, connector=connector,
            trusted_instance_key=("onebot", "default"),
        )
        assert not (await client.handle_raw(_notice()))["accepted"]
        client.start()
        try:
            async with asyncio.timeout(5):
                while not (await _counts())[-1]:
                    await asyncio.sleep(0.02)
        finally:
            await client.stop()
        assert calls and set(calls) == {"get_login_info"}


async def test_reverse_ws_verified_session_without_account_headers_only_admits_notices(logged_in):
    """The ordinary reverse listener accepts a direct local peer without recovery headers."""
    env = logged_in
    _install(env, Peer())
    await _bind(env)
    await _talk(env, 541)
    baseline = await _counts()
    connector = OneBotV11Connector(replace(CFG, transport="reverse_ws"))
    server = OneBotWsServer(
        app=env.app, connector=connector, host="127.0.0.1", port=0,
        trusted_instance_key=("onebot", "default"),
    )
    calls = []

    async def answer(peer):
        async for raw in peer:
            request = json.loads(raw)
            calls.append(request["action"])
            if len(calls) == 1:
                await peer.send(_notice(times=1))  # sent before verified login
            await peer.send(json.dumps({
                "status": "ok", "retcode": 0, "echo": request["echo"], "data": {"user_id": 10001},
            }))
            if len(calls) == 1:
                await peer.send(json.dumps({
                    "self_id": 10001, "post_type": "request", "request_type": "friend",
                    "time": int(time.time()), "user_id": int(QQ_USER), "flag": "example",
                }))
                duplicate = _notice(times=4)
                await peer.send(duplicate)
                await peer.send(duplicate)
                # receive_in_order finishes each non-message frame before this marker.
                await peer.send(json.dumps({"self_id": 10001, "post_type": "meta_event"}))

    await server.start()
    try:
        url = f"ws://127.0.0.1:{server._server.sockets[0].getsockname()[1]}"
        async with asyncio.timeout(10):
            async with websockets.connect(url, proxy=None) as peer, asyncio.TaskGroup() as tasks:
                tasks.create_task(answer(peer))
                while server.received < 4:
                    await asyncio.sleep(0.01)
                session = server.transport.current
                assert session is not None and session.verified and server.transport.ready
                assert await _counts() == [*baseline[:3], baseline[3] + 1]
                await peer.close()
    finally:
        await server.stop()
    assert calls and set(calls) == {"get_login_info"}
    assert not (await server.handle_raw(_notice(times=2), session=session))["accepted"]
    body = str(await _talk(env, 542))
    assert body.count("点了 4 个赞") == 1 and "点了 1 个赞" not in body


async def test_legacy_forward_ws_does_not_authenticate_notices_by_http_account(logged_in):
    env = logged_in
    connector = _install(env, Peer())
    await _bind(env)
    await _talk(env, 551)
    assert await connector.verified_recovery_receiver(refresh=True) == "10001"
    baseline = await _counts()

    async def platform(peer):
        await peer.send(_notice())
        await peer.send(json.dumps({"self_id": 10001, "post_type": "meta_event"}))
        await peer.wait_closed()

    async with websockets.serve(platform, "127.0.0.1", 0) as server:
        client = OneBotWsClient(
            url=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
            app=env.app, connector=connector, trusted_instance_key=("onebot", "default"),
        )
        client.start()
        try:
            async with asyncio.timeout(10):
                while client.received < 2:
                    await asyncio.sleep(0.01)
            session = client.transport.current
            assert session and client.transport.ready and not session.verified
            assert await _counts() == baseline
        finally:
            await client.stop()
