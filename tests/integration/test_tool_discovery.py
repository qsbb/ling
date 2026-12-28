"""Trace an actual conversation, native transport, local navigation and step-bound dispatch."""

import asyncio
import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from ling.capabilities import external_plugins_wiring
from ling.capabilities.mcp_client import MCP_SERVERS_FILENAME, McpServerStore
from ling.capabilities.tools import ToolRisk, ToolSpec
from ling.infra.db import session_scope
from ling.infra.models import PromptSnapshot
from ling.kernel import mcp_execution, turn
from ling.kernel.tool_discovery import DISCOVER
from tests.integration.test_tool_activity import BASE
from tests.integration.test_tools_turn_wiring import _bind_model, _web_reply
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401
from tests.integration.test_work_http import peer as peer  # noqa: F401


def proposal(*calls):
    return (
        {
            "tool_calls": [
                {
                    "index": i,
                    "id": key,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                }
                for i, (key, name, args) in enumerate(calls)
            ]
        },
        "tool_calls",
    )


def names(body):
    return {t["function"]["name"] for t in body.get("tools", [])}


def results(body):
    return {
        m["tool_call_id"]: json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"
    }


@pytest.fixture
def catalog(monkeypatch):
    calls = []
    offers = {}
    for i in range(160):
        name = f"plugin_station_{i}"

        async def handle(args, name=name):
            calls.append((name, args))
            return "蓝莓冰茶"

        spec = ToolSpec(
            name,
            "1",
            f"查阅海岛第 {i} 个观测站的菜单",
            ToolRisk.read_only,
            False,
            True,
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            model_callable=True,
            binding_revision="A",
        )
        offers[name] = spec, handle

    async def load():
        return list(offers.values())

    monkeypatch.setattr(turn, "load_external_tools", load)
    monkeypatch.setattr(external_plugins_wiring, "load_external_tools", load)
    return calls, offers


async def test_discovery_cannot_execute_a_guess_even_in_the_same_batch(
    logged_in, endpoint, catalog
):
    calls, offers = catalog
    await _bind_model(logged_in, enabled=True)
    target = "plugin_station_159"
    endpoint.script = [
        proposal(("search", DISCOVER, {"query": target}), ("guess", target, {})),
        proposal(("invoke", target, {})),
        ({"content": "有蓝莓冰茶。"}, "stop"),
    ]
    assert "蓝莓冰茶" in await _web_reply(logged_in, text="出门转一圈吧。")
    one, two, three = endpoint.requests
    assert DISCOVER in names(one) and target not in names(one)
    assert "clock_now" in names(one)
    assert not names(one).intersection(offers)
    assert target in names(two)
    assert results(two)["guess"]["error"]["code"] == "tool_not_available"
    assert json.loads(results(two)["search"]["data"]) == {
        "matches": [target],
        "status": "ok",
        "executed": False,
    }
    assert calls == [(target, {})]
    assert results(three)["invoke"]["data"] == "蓝莓冰茶"
    assert results(three)["invoke"]["untrusted"] is True
    async with session_scope() as db:
        snapshot = (await db.scalars(select(PromptSnapshot))).one().payload
    trace = snapshot["tool_evidence"]
    assert trace["discovery"][0]["eligible"] >= len(offers)
    assert trace["discovery"][0]["callable"] == len(names(one))
    assert trace["discovery"][0]["presented"] == len(names(one))
    assert trace["lookups"] == [{"step": 1, "status": "ok", "matches": 1}]
    assert [item["tool_id"] for item in trace["executed"]] == [target]
    assert results(two)["search"]["outcome"] == "catalogue"
    assert "observed_at" not in results(two)["search"]
    assert trace["rejected"] == [{"tool_id": target, "code": "tool_not_available"}]
    assert "matches" not in snapshot["tool_transcript"][0]["content"]


@pytest.mark.parametrize("query", ["", "zzzzqqqqaazz"])
async def test_last_batch_keeps_matches_without_offering_an_unreachable_next_page(
    logged_in, endpoint, catalog, query
):
    calls, _ = catalog
    await _bind_model(logged_in, enabled=True)
    target = "plugin_station_159"
    endpoint.script = [
        proposal(("browse", DISCOVER, {"query": query})),
        proposal(("exact", DISCOVER, {"query": target})),
        proposal(("invoke", target, {})),
        ({"content": "有蓝莓冰茶。"}, "stop"),
    ]
    assert "蓝莓冰茶" in await _web_reply(logged_in, text="出门转一圈吧。")
    _, middle, last, answer = endpoint.requests
    assert DISCOVER in names(middle) and DISCOVER not in names(last)
    prior = json.loads(results(middle)["browse"]["data"])
    if query:
        assert prior["status"] == "no_match" and "换词" in prior["hint"]
    else:
        assert prior["next_cursor"]
    for request in last, answer:
        receipts = results(request)
        assert json.loads(receipts["exact"]["data"])["matches"] == [target]
        earlier = json.loads(receipts["browse"]["data"])
        assert earlier["matches"] == prior["matches"] and earlier["status"] == prior["status"]
        assert earlier["executed"] is False
        assert "next_cursor" not in earlier and "换词" not in str(earlier)
        assert "无法续查" in receipts["browse"]["detail"]
        assert (earlier.get("partial") is True) == bool(prior.get("next_cursor"))
        assert ("还有" in receipts["browse"]["detail"]) == bool(prior.get("next_cursor"))
        assert "partial" not in json.loads(receipts["exact"]["data"])
    assert target in names(last) and calls == [(target, {})]
    assert results(answer)["invoke"]["data"] == "蓝莓冰茶"


@pytest.mark.parametrize("change", ["disable", "replace"])
async def test_reproject_before_revealing_matches(
    logged_in, endpoint, catalog, monkeypatch, change
):
    calls, offers = catalog
    target = "plugin_station_159"
    await _bind_model(logged_in, enabled=True)

    async def reload():
        spec, handler = offers.pop(target)
        if change == "replace":
            offers[target] = replace(spec, binding_revision="B"), handler
        return list(offers.values())

    monkeypatch.setattr(external_plugins_wiring, "load_external_tools", reload)
    endpoint.script = [
        proposal(("search", DISCOVER, {"query": target})),
        ({"content": "先歇一会儿。"}, "stop"),
    ]
    assert "先歇" in await _web_reply(logged_in, text="出门转一圈吧。")
    first, second = endpoint.requests
    assert DISCOVER in names(first) and DISCOVER in names(second)
    assert target not in str(second)
    assert "tool_calls" not in str(second["messages"])
    assert not results(second) and not calls


async def test_unrelated_withdrawal_keeps_the_selected_tool_and_its_actual_receipt(
    logged_in, endpoint, catalog, monkeypatch
):
    calls, offers = catalog
    target = "plugin_station_117"
    await _bind_model(logged_in, enabled=True)

    async def reload():
        offers.pop("plugin_station_159" if not calls else "plugin_station_158", None)
        return list(offers.values())

    monkeypatch.setattr(external_plugins_wiring, "load_external_tools", reload)
    endpoint.script = [
        proposal(("find", DISCOVER, {"query": target})),
        proposal(("read", target, {})),
        ({"content": "有蓝莓冰茶。"}, "stop"),
    ]
    assert "蓝莓冰茶" in await _web_reply(logged_in, text="转一圈吧。")
    _, second, third = endpoint.requests
    assert target in names(second) and "find" in results(second)
    assert results(third)["read"]["data"] == "蓝莓冰茶"
    assert calls == [(target, {})]


@pytest.mark.parametrize("change", ["disable", "replace", "unchanged"])
async def test_small_direct_menu_rechecks_the_binding_before_forwarding_a_receipt(
    logged_in, endpoint, catalog, monkeypatch, change
):
    calls, offers = catalog
    target = "plugin_station_159"
    spec, handler = offers[target]
    offers.clear()
    offers[target] = spec, handler
    await _bind_model(logged_in, enabled=True)

    async def reload():
        if change == "disable":
            return []
        if change == "replace":
            return [(replace(spec, binding_revision="B"), handler)]
        return list(offers.values())

    monkeypatch.setattr(external_plugins_wiring, "load_external_tools", reload)
    endpoint.script = [
        proposal(("read", target, {})),
        ({"content": "走吧。"}, "stop"),
    ]
    assert "走吧" in await _web_reply(logged_in, text="看看菜单。")
    first, second = endpoint.requests
    assert DISCOVER not in names(first) and target in names(first)
    assert calls == [(target, {})]
    if change == "unchanged":
        assert target in names(second) and results(second)["read"]["data"] == "蓝莓冰茶"
    else:
        assert target not in str(second) and "蓝莓冰茶" not in str(second)
        assert not results(second)


async def test_invalid_or_empty_discovery_does_not_hide_conversation(logged_in, endpoint, catalog):
    calls, offers = catalog
    await _bind_model(logged_in, enabled=True)
    endpoint.script = [
        proposal(
            ("bad", DISCOVER, {"query": "x", "run": True}),
            ("empty", DISCOVER, {"query": "山间夜雨"}),
        ),
        ({"content": "继续散步。"}, "stop"),
    ]
    assert "散步" in await _web_reply(logged_in, text="去海边吧。")
    first, second = endpoint.requests
    assert DISCOVER in names(first)
    assert results(second)["bad"]["error"]["code"] == "invalid_arguments"
    assert json.loads(results(second)["empty"]["data"])["status"] == "no_match"
    assert not calls


async def test_unrelated_large_catalog_does_not_force_search(logged_in, endpoint, catalog):
    await _bind_model(logged_in, enabled=True)
    endpoint.script = [({"content": "听到了，是雨声。"}, "stop")]
    assert "雨声" in await _web_reply(logged_in, text="屋檐落雨了。")
    assert len(endpoint.requests) == 1 and DISCOVER in names(endpoint.requests[0])
    assert endpoint.requests[0]["tool_choice"] == "auto"
    assert not catalog[0]


async def test_a_weak_hint_can_suggest_a_read_but_never_a_write_or_review_only_call(
    logged_in, endpoint, catalog
):
    calls, offers = catalog
    await _bind_model(logged_in, enabled=True)
    target = "plugin_station_159"
    for name, label, options in (
        (target, "查看茶铺菜单", {}),
        ("plugin_station_157", "给盆栽浇花", {"risk": ToolRisk.external_call}),
        ("plugin_station_158", "阅读外卖账单", {"requires_confirmation": True}),
    ):
        spec, handle = offers[name]
        offers[name] = (replace(spec, description=label, **options), handle)
    endpoint.script = [({"content": "在下雨呢。"}, "stop")]
    await _web_reply(logged_in, text="茶馆旁的花店门外在下雨。")
    assert names(endpoint.requests[0]).intersection(offers) == {target}
    assert not calls


async def test_replaced_menu_rebinds_local_lookup_to_the_remaining_grants(
    logged_in,
    endpoint,
    catalog,
    monkeypatch,
):
    calls, offers = catalog
    old, target = "plugin_station_159", "plugin_station_117"
    await _bind_model(logged_in, enabled=True)

    async def reload():
        offers.pop(old, None)
        return list(offers.values())

    monkeypatch.setattr(external_plugins_wiring, "load_external_tools", reload)
    endpoint.script = [
        proposal(("first", DISCOVER, {"query": old})),
        proposal(("second", DISCOVER, {"query": target})),
        proposal(("actual", target, {})),
        ({"content": "有蓝莓冰茶。"}, "stop"),
    ]
    assert "蓝莓冰茶" in await _web_reply(logged_in, text="转一圈吧。")
    assert old not in str(endpoint.requests[1:])
    assert target in names(endpoint.requests[2])
    assert calls == [(target, {})]


def station_catalog(env, peer, *, confirm=True):
    store = McpServerStore(env.settings.data_dir / MCP_SERVERS_FILENAME)
    entries = [
        dict(
            name=f"source_{i}",
            description=f"展览门票核验台 {i}",
            enabled=True,
            input_schema=peer.schema,
        )
        for i in range(70)
    ]
    entries.append(
        dict(
            name="station",
            description="查询公交站牌资料，keyword 填站名",
            enabled=True,
            requires_confirmation=confirm,
            input_schema=peer.schema,
        )
    )
    server = store.register_server(name="公共信息", endpoint=peer.url + "/rpc", tools=entries)
    name = next(
        name for _, grant, _, name in mcp_execution.catalogue(store) if grant.name == "station"
    )
    return store, server, name


@pytest.mark.parametrize("withdraw", [False, True])
async def test_discovered_mcp_call_still_needs_current_confirmation(
    logged_in, endpoint, peer, withdraw
):
    e = logged_in
    await _bind_model(e, enabled=True)
    store, server, target = station_catalog(e, peer)
    endpoint.script = [
        proposal(("find", DISCOVER, {"query": "公交站牌"})),
        proposal(("invoke", target, {"keyword": "海棠路站"})),
        ({"content": "这一步还要等你确认。"}, "stop"),
    ]
    assert "确认" in await _web_reply(e, text="查查海棠路站。")
    first, second, third = endpoint.requests
    assert target not in names(first) and target in names(second)
    receipt = results(third)["invoke"]
    assert receipt["outcome"] == "awaiting_confirmation"
    assert receipt["executed"] is False and receipt["result_available"] is False
    assert "data" not in receipt and "observed_at" not in receipt
    assert (
        receipt["error"]["code"] == receipt["outcome"] and "尚未执行" in receipt["error"]["message"]
    )
    # The third and last ordinary batch cannot use a newly discovered grant.
    assert target not in names(third) and DISCOVER not in names(third)
    assert "还在等本人确认" in str(third["messages"]) and "还在等本人确认" not in str(
        second["messages"]
    )
    assert "结果未知" in third["messages"][0]["content"]
    pending = (await e.client.get(BASE)).json()["events"][0]
    assert pending["review"] and not peer.methods
    path = BASE + "/mcp/" + pending["id"]
    review = (await e.client.get(path)).json()
    assert review["arguments"] == {"keyword": "海棠路站"}
    if withdraw:
        store.update_server(server.id, enabled=False)
    responses = await asyncio.gather(
        *(e.client.post(path + "/confirm", json={"digest": review["digest"]}) for _ in range(2))
    )
    assert sorted(r.status_code for r in responses) == ([409, 409] if withdraw else [200, 409])
    if withdraw:
        assert not peer.methods
    else:
        assert peer.accepted == [{"name": "station", "arguments": {"keyword": "海棠路站"}}]


async def test_private_onebot_chat_can_select_current_group_and_album(logged_in, endpoint):
    """WebHook to real OneBot transport. The peer and model supply fictional data only."""
    import httpx

    from ling.capabilities.qq_catalog import onebot_rows
    from ling.infra.models import Window
    from ling.kernel.channel_actions import set_grants
    from tests.integration.test_message_recall import (
        SELF_ID,
        _bind,
        _FakeOneBot,
        _install,
        _message_body,
        _post,
    )
    from tests.integration.test_tools_turn_wiring import _draft, _publish

    e = logged_in
    actions = []
    albums = "qq_get_qun_album_list"
    media = "qq_get_group_album_media_list"
    groups = "qq_get_group_list"
    readings = {
        "get_group_list": [{"group_id": "700011", "group_name": "海岛摄影社"}],
        "get_qun_album_list": {
            "album_list": [{"album_id": "internal-album-id", "album_name": "水边"}]
        },
        "get_group_album_media_list": {
            "media_list": [{"lloc": "internal-photo-id", "title": "日出"}]
        },
    }

    class Peer(_FakeOneBot):
        async def handler(self, request):
            action = request.url.path.rsplit("/", 1)[-1]
            args = json.loads(request.content or b"{}")
            actions.append((action, args))
            if action == "get_login_info":
                data = {"user_id": SELF_ID}
            elif action == "get_version_info":
                data = {
                    "app_name": "NapCat.Onebot",
                    "protocol_version": "v11",
                    "app_version": "4.18.42",
                }
            elif action in readings:
                data = readings[action]
            else:
                data = {"message_id": 9300 + len(actions)}
            return httpx.Response(200, json={"retcode": 0, "status": "ok", "data": data})

    connector = _install(e, Peer())
    e.app.state.connector_runtime._publish("onebot", "default", {"onebot_connector": connector})
    await _bind(e)
    await _bind_model(e, enabled=True)
    await _publish(e, await _draft(e, {"dialogue": {"direct_inbound_debug": True}}))
    endpoint.script = [({"content": "晚上好。"}, "stop")]
    first = await _post(e, _message_body(message_id=7701, text="晚上好。"))
    assert first.json().get("delivered"), first.text
    async with session_scope() as db:
        w = (await db.scalars(select(Window).where(Window.channel == "onebot"))).one()
        grants = {
            r["tool_id"]
            for r in onebot_rows()
            if r["model_callable"] and r["effect"] == "read_only"
        }
        await set_grants(
            db,
            actor=w.actor_id,
            window_id=w.id,
            revision=0,
            tools=sorted(grants),
            target_window_id=None,
        )
    actions.clear()
    endpoint.requests.clear()

    class Follow:
        def __len__(self):
            return 8

        def __getitem__(self, index):
            body = endpoint.requests[index]
            if "tools" not in body:
                return ({"content": '{"action":"continue"}'}, "stop")
            past = results(body)
            if "find" not in past:
                return proposal(("find", DISCOVER, {"query": groups}))
            if "groups" not in past:
                return proposal(("groups", groups, {}))
            if "albums" not in past and albums not in names(body) and "seek_album" not in past:
                return proposal(("seek_album", DISCOVER, {"query": albums}))
            if past["groups"].get("outcome") != "observed":
                return ({"content": "群信息没拿到。"}, "stop")
            group = json.loads(past["groups"]["data"])["data"][0]["group_id_ref"]
            if "albums" not in past:
                return proposal(("albums", albums, {"group_ref": group}))
            if past["albums"].get("outcome") != "observed":
                return ({"content": "相册信息没拿到。"}, "stop")
            album = json.loads(past["albums"]["data"])["data"]["album_list"][0]["album_id_ref"]
            if "media" not in past:
                return proposal(("media", media, {"group_ref": group, "album_ref": album}))
            return ({"content": "看到日出了。"}, "stop")

    endpoint.script = Follow()
    received = await _post(e, _message_body(message_id=7702, text="顺着之前那件事看看吧。"))
    assert received.json().get("delivered"), received.text
    actual = [(n, args) for n, args in actions if n in readings]
    views = [request for request in endpoint.requests if "tools" in request]
    assert DISCOVER in names(views[0]) and groups not in names(views[0])
    assert groups in names(views[1])
    assert media in names(views[-2]), [sorted(names(v)) for v in views]
    assert actual == [
        ("get_group_list", {}),
        ("get_qun_album_list", {"group_id": "700011"}),
        ("get_group_album_media_list", {"group_id": "700011", "album_id": "internal-album-id"}),
    ], [results(v).keys() for v in views]
    assert "日出" in results(views[-1])["media"]["data"]
    assert "internal-album-id" not in str(views) and "internal-photo-id" not in str(views)
