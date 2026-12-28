"""The only network peer in these tests is an ephemeral loopback service."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from ling.capabilities.mcp_client import MCP_PROTOCOL_VERSION
from ling.capabilities.tool_plugins import MANIFEST_NAME
from ling.infra.models import utcnow
from ling.kernel.work import calls, remote_tools
from tests.integration.test_tool_activity import _change, _window
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_tools import invoke

SCHEMA = {"type": "object", "properties": {"keyword": {"type": "string"}}, "required": ["keyword"]}


@pytest.fixture
async def peer():
    service = SimpleNamespace(
        accepted=[],
        methods=[],
        sessions=[],
        mode="normal",
        schema=SCHEMA,
        hold=asyncio.Event(),
        received=asyncio.Event(),
        response="资料回执·蓝站牌",
    )

    async def handle(reader, writer):
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
            fields = {
                key.lower(): value.strip()
                for line in header.split("\r\n")[1:]
                if line
                for key, value in [line.split(":", 1)]
            }
            body = json.loads(await reader.readexactly(int(fields["content-length"])))
            method = body.get("method", "plugin")
            service.methods.append(method)
            if method != "plugin":
                service.sessions.append(fields.get("mcp-session-id"))
            if method == "initialize":
                result = {"protocolVersion": MCP_PROTOCOL_VERSION, "serverInfo": {"name": "local", "version": "1.0"}}
                if service.mode == "unsupported":
                    result["protocolVersion"] = "2099-01-01"
            elif method == "notifications/initialized":
                result = {}
            elif method == "tools/list":
                if service.mode == "wait_list":
                    service.received.set()
                    await asyncio.wait_for(service.hold.wait(), 5)
                station = {"name": "station", "inputSchema": service.schema}
                sibling = {"name": "map", "inputSchema": {"type": "object"}}
                result = {"tools": [station]}
                if service.mode == "missing":
                    result = {"tools": [sibling]}
                if service.mode in {"second_page", "bad_other"}:
                    if body["params"] == {}:
                        first = station if service.mode == "bad_other" else sibling
                        result = {"tools": [first], "nextCursor": "next:2/+"}
                    else:
                        assert body["params"] == {"cursor": "next:2/+"}
                        if service.mode == "bad_other":
                            sibling["inputSchema"]["required"] = "subject"
                            result = {"tools": [sibling]}
                        else:
                            result = {"tools": [station]}
            else:
                service.accepted.append(body if method == "plugin" else body["params"])
                service.received.set()
                if service.mode == "wait":
                    await asyncio.wait_for(service.hold.wait(), 5)
                if service.mode == "lost":
                    return
                result = {
                    "isError": service.mode == "error",
                    "content": [{"type": "text", "text": service.response}],
                }
            response = (
                {"schema_version": "v1", "result": service.response}
                if method == "plugin"
                else {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": result,
                }
            )
            encoded = json.dumps(response, ensure_ascii=False).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nMcp-Session-Id: station-test\r\nConnection: close\r\n"
                + f"Content-Length: {len(encoded)}\r\n\r\n".encode()
                + encoded
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        service.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        try:
            yield service
        finally:
            service.hold.set()


def plugin(e, peer, *, enabled=True, model=True, path="/read"):
    data = dict(
        schema_version="v1",
        plugins=[
            dict(
                id="station",
                name="站牌资料",
                enabled=enabled,
                model_callable=model,
                endpoint=peer.url + path,
            )
        ],
    )
    (e.settings.data_dir / MANIFEST_NAME).write_text(json.dumps(data))


async def install(e, peer, kind):
    if kind == "http":
        plugin(e, peer)
    else:
        r = await e.client.post(
            "/v1/mcp/servers",
            json={
                "name": "演示资料",
                "endpoint": peer.url + "/rpc",
                "auth_header_name": "X-Test",
                "auth_token": "synthetic-auth-marker",
                "tools": [
                    {
                        "name": "station",
                        "description": "站牌资料",
                        "enabled": True,
                        "requires_confirmation": True,
                        "input_schema": peer.schema,
                    }
                ],
            },
        )
        assert r.is_success, r.text
        # Registration checks the live catalogue, without invoking a tool.
        # Track proposal and approved execution separately below.
        assert peer.methods == ["initialize", "notifications/initialized", "tools/list"]
        assert peer.sessions == [None, "station-test", "station-test"]
        assert not peer.accepted
        peer.methods.clear()
        peer.sessions.clear()


async def new(e, peer, kind):
    win = await _window(e)
    await install(e, peer, kind)
    await configure(e, background_tools=[kind])
    wid = (await post(e, dict(objective="核对车站", material="海棠路站", window_id=win)))["id"]
    name = "plugin_station"
    if kind == "mcp":
        view = await decide(e, "write", text="草稿")
        name = next(x["id"] for x in view["可用工具"] if x.get("kind") == "mcp")
    args = {"keyword" if kind == "mcp" else "text": "海棠路站"}
    return wid, win, name, args


async def propose(e, peer, kind):
    wid, win, name, args = await new(e, peer, kind)
    model = Model(invoke(name, **args))
    assert await advance(e.settings, model)
    assert not peer.methods
    offered = next(i for i in model.inputs[0]["可用工具"] if i["id"] == name)
    assert offered["approval"] and offered["kind"] == kind
    item = await get(e, wid)
    call = next(a for a in item["attempts"] if a["runner"] == "tool")
    proposal = call["tool_proposal"]
    assert proposal["args"] == args and proposal["destination"] == peer.url
    assert proposal["kind"] == kind and call["state"] == "approval"
    assert "synthetic-auth-marker" not in str([model.inputs, item])
    assert not await advance(e.settings, Model())
    assert not peer.methods and (await get(e, wid))["spent"] == item["spent"]
    return wid, win, name, args, call["id"]


@pytest.mark.parametrize("kind", ["http", "mcp"])
async def test_real_approved_tool_roundtrip(logged_in, peer, kind):
    e = logged_in
    wid, _, name, args, aid = await propose(e, peer, kind)
    peer.response += "资料" * 2500
    grant = await command(e, wid, "approve_tool", target=aid)
    assert grant["state"] == "tool"
    await asyncio.gather(calls.dispatch(e.settings), calls.dispatch(e.settings))
    view = await decide(e, "write", text="依照资料起草")
    receipt = view["上一步观察"]
    assert not view["委派"] and not view["可用助手"]
    assert receipt["call"] == aid and receipt["tool"] == name
    assert receipt["args"] == args and all("args" not in r for r in view["调用记录"])
    assert receipt["outcome"] == "succeeded" and receipt["data"].startswith("资料回执·蓝站牌")
    assert receipt["truncated"] and receipt["untrusted"]
    assert "synthetic-auth-marker" not in str(view)
    if kind == "mcp":
        assert peer.methods == [
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/call",
        ]
        assert peer.sessions == [None, "station-test", "station-test", "station-test"]
        assert peer.accepted == [{"name": "station", "arguments": args}]
    else:
        assert peer.accepted == [{"schema_version": "v1", **args}]
    assert (
        len(
            [
                r
                for r in await get(e, wid, "/events")
                if r["kind"] == "tool_result" and r["activity"]
            ]
        )
        == 1
    )
    assert not await calls.dispatch(e.settings)
    await command(e, wid, "withdraw")
    assert "蓝站牌" not in str(await get(e, wid))


@pytest.mark.parametrize("case", ["disabled", "command", "no_window", "scope", "available"])
async def test_background_requires_distinct_opt_in(logged_in, peer, case):
    e = logged_in
    win = await _window(e)
    plugin(e, peer, model=case != "command")
    if case != "disabled":
        await configure(e, background_tools=["http"])
    if case == "scope":
        assert (await _change(e, win, 0, True)).is_success
    await post(e, dict(objective="核对", window_id=win if case != "no_window" else None))
    view = await decide(e, "write", text="原文")
    names = {x["id"] for x in view["可用工具"]}
    assert ("plugin_station" in names) is (case == "available")
    assert "clock.now" in names and not peer.methods


@pytest.mark.parametrize("kind", ["http", "mcp"])
async def test_proposals_only_take_parameters_from_the_request(logged_in, peer, kind):
    e = logged_in
    wid, _, name, args = await new(e, peer, kind)
    await decide(e, "write", text="旅行册里的一句话")
    assert await advance(e.settings, Model(invoke(name, **{next(iter(args)): "旅行册里的一句话"})))
    assert all(a["runner"] != "tool" for a in (await get(e, wid))["attempts"])
    assert await advance(e.settings, Model(invoke(name, **args)))
    assert any(a["state"] == "approval" for a in (await get(e, wid))["attempts"])
    assert not peer.methods


@pytest.mark.parametrize(
    "case", ["configuration", "withdraw", "stop", "pause_window", "pause_work", "expire", "revise"]
)
async def test_authorization_is_for_the_bound_invocation(logged_in, peer, case):
    e = logged_in
    wid, win, _, _, aid = await propose(e, peer, "http")
    await command(e, wid, "approve_tool", target=aid)
    now = utcnow()
    if case == "configuration":
        plugin(e, peer, path="/new")
    elif case == "withdraw":
        await command(e, wid, "withdraw")
    elif case == "stop":
        await command(e, wid, "stop_tool", target=aid)
    elif case == "pause_window":
        assert (await _change(e, win, 0, True)).is_success
        assert (await _change(e, win, 1, False)).is_success
    elif case == "pause_work":
        await command(e, wid, "pause")
    elif case == "expire":
        now += timedelta(days=1)
    elif case == "revise":
        await command(e, wid, "revise", text="只保留本地")
    await calls.dispatch(e.settings, clock=lambda: now)
    assert not peer.methods
    assert (await get(e, wid))["state"] == ("paused" if case == "pause_work" else "ready")


@pytest.mark.parametrize("mode", ["lost", "error", "changed", "wait_list", "wait"])
async def test_mcp_pending_and_observed_outcomes(logged_in, peer, mode):
    e = logged_in
    wid, win, name, args, aid = await propose(e, peer, "mcp")
    await command(e, wid, "approve_tool", target=aid)
    peer.mode = mode
    if mode == "changed":
        peer.schema = {**SCHEMA, "required": []}
    if mode.startswith("wait"):
        task = asyncio.create_task(calls.dispatch(e.settings))
        await asyncio.wait_for(peer.received.wait(), 5)
        assert (await _change(e, win, 0, True)).is_success
        peer.hold.set()
        await task
    else:
        await calls.dispatch(e.settings)
    after = await get(e, wid)
    assert after["state"] == "ready" and "蓝站牌" not in str(after)
    attempt = next(x for x in after["attempts"] if x["id"] == aid)
    assert len(peer.accepted) == int(mode not in ("changed", "wait_list"))
    if mode == "lost":
        assert attempt["state"] == "unknown"
        m = Model(invoke(name, **args))
        assert await advance(e.settings, m)
        assert m.inputs[0]["上一步观察"]["outcome"] == "unknown"
        assert not await calls.dispatch(e.settings)
        assert len([x for x in (await get(e, wid))["attempts"] if x["runner"] == "tool"]) == 1
    else:
        assert attempt["state"] in {"failed", "denied", "discarded"}
    assert not any(
        r["kind"] == "tool_result" and r["activity"] for r in await get(e, wid, "/events")
    )


@pytest.mark.parametrize("kind", ["http", "mcp"])
async def test_reopen_an_observation_without_resubmission(logged_in, peer, kind):
    e = logged_in
    wid, _, _, _, aid = await propose(e, peer, kind)
    await command(e, wid, "approve_tool", target=aid)
    assert await calls.dispatch(e.settings)
    await decide(e, "write", text="第一稿")
    before = await decide(e, "read_tool", target=aid)
    assert "read_tool" in before["动作"]
    assert any(row["id"] == aid and row["readable"] for row in before["调用记录"])
    view = await decide(e, "write", text="第二稿")
    assert view["上一步观察"]["data"] == peer.response
    assert len(peer.accepted) == 1
    await command(e, wid, "withdraw")
    before = await decide(e, "read_tool", target=aid)
    assert "read_tool" not in before["动作"] and peer.response not in str(before)
    assert (
        len(
            [
                r
                for r in await get(e, wid, "/events")
                if r["kind"] == "tool_result" and r["activity"]
            ]
        )
        == 1
    )


@pytest.mark.parametrize("sent", [True, False])
async def test_restart_only_marks_unsettled_dispatch_as_unknown(logged_in, peer, sent):
    e = logged_in
    wid, _, name, args, aid = await propose(e, peer, "mcp")
    await command(e, wid, "approve_tool", target=aid)
    peer.mode = "wait" if sent else "wait_list"
    job = asyncio.create_task(calls.dispatch(e.settings))
    await asyncio.wait_for(peer.received.wait(), 5)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    peer.hold.set()
    assert len(peer.accepted) == int(sent)
    assert await calls.dispatch(e.settings, clock=lambda: utcnow() + timedelta(hours=1))
    model = Model(invoke(name, **args))
    assert await advance(e.settings, model, clock=lambda: utcnow() + timedelta(hours=1))
    assert model.inputs[0]["上一步观察"]["outcome"] == ("unknown" if sent else "failed")
    jobs = [x for x in (await get(e, wid))["attempts"] if x["runner"] == "tool"]
    assert len(jobs) == (1 if sent else 2)
    if not sent:
        assert jobs[-1]["state"] == "approval"
        assert not await calls.dispatch(e.settings)
    assert len(peer.accepted) == int(sent)


async def test_awaiting_approval_expires_and_stale_confirmation_does_not_run(logged_in, peer):
    e = logged_in
    wid, win, _, _, aid = await propose(e, peer, "http")
    assert (await _change(e, win, 0, True)).is_success
    item = await get(e, wid)
    assert not any(a.get("tool_proposal") for a in item["attempts"])
    await post(
        e,
        dict(action="approve_tool", expected=item["version"], target=aid),
        path=f"/{wid}/commands",
        key="no-longer",
        code=409,
    )
    await calls.dispatch(e.settings, clock=lambda: utcnow() + timedelta(hours=1))
    assert (await get(e, wid))["state"] == "ready"
    assert not peer.methods


@pytest.mark.parametrize("change", ["closed", "order", "boolean"])
async def test_approved_work_rechecks_the_original_schema(logged_in, peer, change):
    peer.schema = {**SCHEMA, "examples": [{"keyword": "海棠路站", "extra": [0]}]}
    wid, _, _, args, aid = await propose(logged_in, peer, "mcp")
    await command(logged_in, wid, "approve_tool", target=aid)
    peer.schema = {
        "order": dict(reversed(peer.schema.items())),
        "closed": {**peer.schema, "additionalProperties": False},
        "boolean": {**peer.schema, "examples": [{"keyword": "海棠路站", "extra": [False]}]},
    }[change]
    assert await calls.dispatch(logged_in.settings)
    item = await get(logged_in, wid)
    attempt, = [a for a in item["attempts"] if a["id"] == aid]
    sent = change == "order"
    assert peer.methods == ["initialize", "notifications/initialized", "tools/list"] + (
        ["tools/call"] if sent else []
    )
    assert peer.accepted == ([{"name": "station", "arguments": args}] if sent else [])
    assert attempt["state"] == ("succeeded" if sent else "denied")


@pytest.mark.parametrize(("mode", "status", "pages", "sent"), [
    ("unsupported", "failed", 0, False), ("missing", "denied", 1, False),
    ("bad_other", "failed", 2, False), ("second_page", "succeeded", 2, True),
    ("error", "failed", 1, True), ("lost", "unknown", 1, True),
    ("after_check", "discarded", 1, False),
])
async def test_mcp_work_observes_the_final_permission_and_protocol(
    logged_in, peer, monkeypatch, mode, status, pages, sent,
):
    wid, _, _, args, aid = await propose(logged_in, peer, "mcp")
    await command(logged_in, wid, "approve_tool", target=aid)
    peer.mode = mode
    checked = []
    real = remote_tools.execute

    async def observe(settings, call, offer, mark):
        async def authorized():
            result = await mark()
            checked.append(result)
            if mode == "after_check":
                response = await logged_in.client.patch(
                    "/v1/mcp/servers/" + offer.server["server"], json={"enabled": False},
                )
                assert response.is_success
            return result

        return await real(settings, call, offer, authorized)

    monkeypatch.setattr(remote_tools, "execute", observe)
    assert await calls.dispatch(logged_in.settings)
    item = await get(logged_in, wid)
    attempt, = [a for a in item["attempts"] if a["id"] == aid]
    expected = ["initialize"]
    if pages:
        expected += ["notifications/initialized"] + ["tools/list"] * pages
    assert checked == ([True] if sent or mode == "after_check" else [])
    assert peer.methods == expected + (["tools/call"] if sent else [])
    assert peer.sessions == [None] + ["station-test"] * (len(peer.methods) - 1)
    assert peer.accepted == ([{"name": "station", "arguments": args}] if sent else [])
    assert attempt["state"] == status
    assert "synthetic-auth-marker" not in str(item)
