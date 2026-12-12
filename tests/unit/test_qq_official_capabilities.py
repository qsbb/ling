from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from connectors.qqbot.connector import QQBotConnector
from connectors.qqbot.multipart import stage
from connectors.qqbot.settings import QQBotConfig
from connectors.qqbot.surfaces import Target, gateway_intents

from ling.capabilities import qq_official as qq
from ling.ports.channel import ChannelError

CFG = QQBotConfig(
    app_id="app",
    client_secret="synthetic",
    instance_id="qq",
    token_url="https://fake.invalid/token",
    api_base="https://fake.invalid",
)


def connector(handler, scopes=()):
    def respond(req):
        if req.url.path == "/token":
            return httpx.Response(200, json={"access_token": "synthetic", "expires_in": 7200})
        return handler(req)

    return QQBotConnector(
        replace(CFG, official_scopes=frozenset(scopes)),
        http=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )


def window(ref):
    return SimpleNamespace(
        channel="qqbot",
        trusted_instance_key=("qqbot", "stable"),
        actor_id="actor",
        subject_id="person",
        archived=False,
        contact_unavailable=False,
        id="w",
        visibility="group_scope" if ":group:" in ref else "subject_private",
        platform_account_ref=CFG.app_id,
        connector_window_ref=ref,
    )


async def run(c, ref, op, args):
    return await qq.execute(
        connector=c,
        window=window(ref),
        receiver=CFG.app_id,
        capability="qqbot_" + op,
        args=args,
        operation_id="o",
        subject_id="person",
    )


@pytest.mark.parametrize(
    "typ,path,ref,act",
    [
        ("AT_MESSAGE_CREATE", "/channels/12/messages", "qq:group:guild.11.12", "guild_reply"),
        ("DIRECT_MESSAGE_CREATE", "/dms/11/messages", "qq:private:guilddm.11", "guild_dm_reply"),
    ],
)
async def test_separate_guild_and_dm_scopes_and_wire(typ, path, ref, act):
    seen = []

    def handler(req):
        seen.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={"id": "sent"})

    c = connector(handler, {"guild_channel", "guild_dm", "guild_audio"})
    event = {
        "op": 0,
        "t": typ,
        "d": {
            "id": "m1",
            "guild_id": "11",
            "channel_id": "12",
            "author": {"id": "55"},
            "content": "hello",
        },
    }
    env = c.normalize_inbound(event)
    assert env.window_ref == ref and env.account_ref == "guilduser.55"
    assert c.platform_message_id_for_event(env.external_event_id) == "m1"
    offered = qq.specs(
        channel="qqbot",
        grants=frozenset({"qqbot_" + act, "qqbot_c2c_reply", "qqbot_group_reply"}),
        window=window(ref),
        connector=c,
    )
    assert [x.tool_id for x in offered] == ["qqbot_" + act]
    assert (await run(c, ref, act, {"text": "reply"}))["evidence_ref"] == "sent"
    assert (await run(c, "qq:private:11", act, {"text": "wrong-path"}))["status"] == "unsupported"
    assert seen == [(path, {"content": "reply", "msg_id": "m1"})]
    assert gateway_intents(c.config.official_scopes) == ((1 << 25) | (1 << 30) | (1 << 12))


@pytest.mark.parametrize("alter", ["none", "final_mismatch", "second_500", "extra_parameter"])
async def test_stream_uses_first_native_id_and_only_finishes_after_last_ack(alter):
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        if len(calls) == 2 and alter == "second_500":
            return httpx.Response(500, json={})
        return httpx.Response(
            200,
            json={
                "id": "different"
                if len(calls) == 2 and alter == "final_mismatch"
                else "stream-original"
            },
        )

    c = connector(handler, {"stream"})
    c.normalize_inbound(
        {
            "op": 0,
            "t": "C2C_MESSAGE_CREATE",
            "d": {"id": "msg", "author": {"user_openid": "peer"}, "content": "hi"},
        }
    )
    args = {"opening": "正在处理", "text": "回复完成"}
    if alter == "extra_parameter":
        args["target"] = "another"
    res = await run(c, "qq:private:peer", "stream", args)
    if alter == "extra_parameter":
        assert res["status"] == "denied" and not calls
    else:
        assert [x["input_state"] for x in calls] == [1, 10]
        assert (
            calls[1]["stream_msg_id"] == "stream-original"
            and calls[0]["msg_seq"] == calls[1]["msg_seq"]
        )
        assert res["status"] == ("succeeded" if alter == "none" else "unknown")


@pytest.mark.parametrize(
    "bad", ["none", "redirect", "unexpected_host", "missing_part", "failed_finish"]
)
async def test_multipart_staging_has_no_delivery_or_credential_reuse(bad):
    seen = []
    uploaded = []
    blob = b"%PDF-test"

    def transport(req):
        path = req.url.path
        body = json.loads(req.content)
        seen.append((path, body))
        if path.endswith("/upload_prepare"):
            url = (
                "https://storage.myqcloud.com/signed-test"
                if bad != "unexpected_host"
                else "http://localhost/unsafe"
            )
            parts = [{"index": n, "block_size": "3", "presigned_url": url} for n in range(3)]
            if bad == "missing_part":
                parts.pop()
            return httpx.Response(
                200, json={"upload_id": "task", "block_size": "3", "parts": parts}
            )
        if path.endswith("/upload_part_finish"):
            return httpx.Response(200, json={"code": 1} if bad == "failed_finish" else {})
        assert path.endswith("/files") and body["srv_send_msg"] is False
        return httpx.Response(200, json={"file_info": "staged-not-delivered"})

    c = connector(transport, {"multipart", "rich_file"})

    def storage(req):
        assert not set(req.headers) & {"cookie", "authorization", "x-union-appid"}
        uploaded.append(req.content)
        return (
            httpx.Response(307, headers={"location": "https://example.org/"})
            if bad == "redirect"
            else httpx.Response(200)
        )

    c._official_storage_transport = httpx.MockTransport(storage)
    if bad == "none":
        assert (
            await stage(c, Target("group", "G"), blob, "application/pdf") == "staged-not-delivered"
        )
        assert b"".join(uploaded) == blob and [
            x[1]["part_index"] for x in seen if x[0].endswith("/upload_part_finish")
        ] == [0, 1, 2]
    else:
        with pytest.raises(ChannelError):
            await stage(c, Target("group", "G"), blob, "application/pdf")
        assert not any(x[0].endswith("/files") for x in seen)
        if bad in {"unexpected_host", "missing_part"}:
            assert not uploaded
    assert not any(x[0].endswith("/messages") for x in seen)


def test_no_account_grant_from_contract_or_other_platform():
    c = connector(lambda _: pytest.fail("network"))
    all_tools = frozenset(r["tool_id"] for r in qq.catalog())
    tools = {
        s.tool_id
        for s in qq.specs(
            channel="qqbot", grants=all_tools, window=window("qq:group:G"), connector=c
        )
    }
    assert (
        "qqbot_group_review" not in tools
        and "qqbot_guild_pin" not in tools
        and "qqbot_gateway" not in tools
    )
    assert "qqbot_membership_apply" not in tools and "qqbot_group_reply" in tools
    assert not qq.specs(
        channel="onebot", grants=all_tools, window=window("qq:group:G"), connector=c
    )
    assert not qq.specs(
        channel="qqbot", grants=frozenset(), window=window("qq:group:G"), connector=c
    )


async def test_unconnected_gateway_cannot_mint_verified_transport(monkeypatch):
    from connectors.qqbot.ws_gateway import QQBotGateway

    from ling.kernel import inbound_intake

    flags = []

    async def receive(
        app, connector, payload, *, trusted_instance_key, recovery_transport_verified
    ):
        flags.append(recovery_transport_verified)
        return {"accepted": False}

    monkeypatch.setattr(inbound_intake, "process_inbound_payload", receive)
    c = connector(lambda _: pytest.fail("network"))
    gw = QQBotGateway(connector=c, app=object(), trusted_instance_key=("qqbot", "stable"))
    await gw.handle_frame(
        json.dumps({"op": 0, "s": 1, "t": "READY", "d": {"session_id": "copied"}})
    )
    await gw.handle_frame(json.dumps({"op": 0, "s": 2, "t": "GROUP_JOIN_REQUEST", "d": {}}))
    assert flags == [False]


def test_official_directory_lock_and_drift_do_not_add_an_unverified_tool():
    from connectors.qqbot.inventory import BASE, compare, snapshot

    locked = snapshot()
    api = [k for k in locked if k.startswith("autogen/api/")]
    events = [k for k in locked if k.startswith("autogen/event/")]
    assert len(api) == 48 and len(events) == 22
    changed = set(locked) - {events[0]} | {"autogen/event/NEW.html"}
    sample = (
        "<urlset>" + "".join(f"<url><loc>{BASE + url}</loc></url>" for url in changed) + "</urlset>"
    ).encode()
    assert compare(sample) == {"added": ["autogen/event/NEW.html"], "removed": [events[0]]}
    assert not any(
        r["model_callable"] for r in qq.catalog() if r["tool_id"].startswith("qqbot_contract_")
    )


async def test_guild_dm_recall_is_self_and_original_window_only():
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(200, json={"id": "mine"})
        assert req.url.params["hidetip"] == "false"
        return httpx.Response(200, json={})

    c = connector(handler, {"guild_dm", "guild_recall"})
    ref = "qq:private:guilddm.11"
    c.normalize_inbound(
        {
            "op": 0,
            "t": "DIRECT_MESSAGE_CREATE",
            "d": {
                "id": "incoming",
                "guild_id": "11",
                "channel_id": "12",
                "author": {"id": "55"},
                "content": "hi",
            },
        }
    )
    assert (await run(c, ref, "guild_dm_reply", {"text": "hi"}))["evidence_ref"] == "mine"
    assert (await run(c, "qq:private:guilddm.12", "guild_dm_recall_own", {"message": "mine"}))[
        "status"
    ] == "denied"
    assert (await run(c, ref, "guild_dm_recall_own", {"message": "incoming"}))["status"] == "denied"
    assert (await run(c, ref, "guild_dm_recall_own", {"message": "mine"}))["status"] == "succeeded"
    assert (await run(c, ref, "guild_dm_recall_own", {"message": "mine"}))["status"] == "denied"
    assert calls == [("POST", "/dms/11/messages"), ("DELETE", "/dms/11/messages/mine")]


def test_every_enabled_guild_business_still_requires_role_grant():
    from connectors.qqbot.guild_catalog import GUILD
    from connectors.qqbot.inventory import snapshot

    rows = {r["tool_id"]: r for r in qq.catalog()}
    ref = "qq:group:guild.11.22"
    w = window(ref)
    c = connector(
        lambda req: pytest.fail("projection cannot contact QQ"),
        {g.scope for g in GUILD.values()} | {"guild_channel"},
    )
    for n, g in GUILD.items():
        key = "qqbot_" + n
        assert snapshot()[g.doc] in {"scoped_official_adapter", "scoped_guild_adapter"}
        assert rows[key]["requires_confirmation"] == g.write and not rows[key]["live_verified"]
        assert not qq.specs(channel="qqbot", grants=frozenset(), window=w, connector=c)
        assert [
            s.tool_id
            for s in qq.specs(channel="qqbot", grants=frozenset({key}), window=w, connector=c)
        ] == [key]
        if n != "share_link":
            assert not qq.specs(
                channel="qqbot", grants=frozenset({key}), window=window("qq:group:11"), connector=c
            )
