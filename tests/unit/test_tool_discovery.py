"""Measure the real QQ catalog and exercise paging without relying on a particular result count."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ling.capabilities.qq_catalog import capability_specs, onebot_rows
from ling.capabilities.qq_params import VERSIONS
from ling.kernel.tool_discovery import (
    DISCOVER,
    PAGE_TOKENS,
    ChatNavigation,
    Directory,
    ListingView,
    available_tokens,
    directory,
    object_fields,
    omit_stale_batches,
    without_paging,
)
from ling.models.request_limits import ContextWindowExceeded, limit_request, tool_tokens
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, ProviderModel
from ling.ports.model import ChatMessageIn, ModelRequest, ToolCall, ToolDefinition

ALBUMS = "qq_get_qun_album_list"
PHOTOS = "qq_get_group_album_media_list"


def qq(group=False):
    specs = capability_specs(
        channel="onebot",
        grants=frozenset(r["tool_id"] for r in onebot_rows()),
        window=SimpleNamespace(
            visibility="group_scope" if group else "subject_private",
            archived=False,
            contact_unavailable=False,
        ),
        connector=SimpleNamespace(_qq_observed_version=VERSIONS[-1]),
        group_role="owner",
    )
    return [ToolDefinition(t.tool_id, t.description, t.input_schema) for t in specs]


def names(view):
    return {t.name for t in view}


def test_mcp_reuses_only_schema_checks_and_never_shares_grants_or_mutations(monkeypatch):
    from ling.capabilities.mcp_client import McpServerRecord, McpToolGrant
    from ling.kernel import mcp_execution

    schema = {"type": "object", "properties": {"station": {"type": "string"}}}
    server = McpServerRecord(
        id="meteo",
        name="天气",
        endpoint="https://example.org/mcp",
        tools=[
            McpToolGrant(name=f"source_{i}", input_schema=schema, enabled=True) for i in range(10)
        ],
    )
    store = SimpleNamespace(list_servers=lambda: [server])
    original = mcp_execution.restricted_schema
    checked = []

    def check(value):
        checked.append(value)
        return original(value)

    monkeypatch.setattr(mcp_execution, "_CATALOGUE_SCHEMA_DIGESTS", frozenset())
    monkeypatch.setattr(mcp_execution, "restricted_schema", check)
    offers = mcp_execution.catalogue(store)
    first = next(offers)[2]
    first["properties"]["station"]["type"] = "integer"
    assert all(result["properties"]["station"]["type"] == "string" for _, _, result, _ in offers)
    assert len(checked) == 1
    assert len(list(mcp_execution.catalogue(store))) == 10 and len(checked) == 1
    server.tools[0].enabled = False
    server.tools[1].input_schema = {"type": "array"}
    server.tools[2].name = server.tools[3].name
    assert len(list(mcp_execution.catalogue(store))) == 6
    assert len(checked) == 2
    selected = next(mcp_execution.catalogue(store))[3]
    checked.clear()
    only = list(mcp_execution.catalogue(store, only=selected))
    assert [item[3] for item in only] == [selected] and checked == [schema]
    only[0][1].enabled = False
    assert not list(mcp_execution.catalogue(store, only=selected))


def test_mcp_dispatch_reads_one_registration_and_only_the_named_grants(tmp_path, monkeypatch):
    from ling.capabilities.mcp_client import MCP_SERVERS_FILENAME, McpServerStore
    from ling.kernel import mcp_execution

    store = McpServerStore(tmp_path / MCP_SERVERS_FILENAME)
    settings = SimpleNamespace(data_dir=tmp_path)
    server = store.register_server(
        name="展览",
        endpoint="https://example.org/mcp",
        tools=[dict(name=name, enabled=True) for name in ("ticket", "station")],
        auth_token="fixture-only-value",
    )
    grant = next(g for g in server.tools if g.name == "station")
    proof = {
        "server": server.id,
        "name": grant.name,
        "fingerprint": mcp_execution.grant_fingerprint(server, grant),
    }
    reads = []
    original = store._load

    def load(self):
        current = original()
        reads.append(current)
        if len(reads) == 2:
            current.servers[0].tools.append(grant)
        if len(reads) == 3:
            current.servers.append(current.servers[0])
        return current

    monkeypatch.setattr(McpServerStore, "_load", load)
    selected, bound, headers = mcp_execution.current_grant(settings, proof)
    assert len(reads) == 1 and selected.tools == [bound] == [grant]
    assert headers == {"Authorization": "fixture-only-value"}
    assert "fixture-only-value" not in selected.model_dump_json()
    for _ in range(2):
        with pytest.raises(mcp_execution.Unavailable):
            mcp_execution.current_grant(settings, proof)


async def test_rechecking_a_large_mcp_catalogue_only_retains_the_exact_grants(tmp_path):
    from ling.capabilities.mcp_client import MCP_SERVERS_FILENAME, McpServerStore
    from ling.kernel import mcp_tools
    from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry

    settings = SimpleNamespace(data_dir=tmp_path)
    window = SimpleNamespace(
        actor_id="a",
        subject_id="s",
        id="w",
        channel="web",
        visibility="subject_private",
        trusted_instance_key="current",
        platform_account_ref="account",
        connector_window_ref="room",
        external_tools_revision=1,
    )
    store = McpServerStore(tmp_path / MCP_SERVERS_FILENAME)
    grant = dict(name="station", description="茶铺", enabled=True, input_schema={"type": "object"})
    server = store.register_server(name="茶铺", endpoint="https://example.org/mcp", tools=[grant])
    [(spec, _)] = await mcp_tools.project(settings, window, "turn", "查看茶铺", 1)
    original = {spec.tool_id: spec.binding_revision}

    async def live():
        return await mcp_tools.current_bindings(settings, window, set(original))

    assert await live() == original
    window.platform_account_ref = "other"
    assert await live() != original
    window.platform_account_ref = "account"
    stops = EmergencyStopRegistry(tmp_path / EMERGENCY_STOP_FILENAME)
    stops.activate(window.id)
    assert not await live()
    stops.clear(window.id)
    changed = await live()
    assert changed and changed != original
    store.update_server(server.id, tools=[dict(grant, requires_confirmation=True)])
    assert await live() != changed
    store.update_server(server.id, enabled=False)
    assert not await live()


def test_small_direct_and_scope_specific_overview():
    assert directory((), scope="here") is None
    assert directory(qq()[:2], scope="here") is None
    group = directory(qq(True), scope="group")
    private = directory(qq(), scope="direct")
    assert group and private
    assert "相册" in group.lookup.description and "空间" not in group.lookup.description
    assert "空间" in private.lookup.description
    assert "qq_get_qzone_feeds" not in names(group.project("想看看好友的空间动态"))
    assert group.search("☂☕").status == "no_match"
    assert group.search("☂☕").result()["executed"] is False
    assert names(private.project("雨刚停，今天屋檐的声音很好听。")) == {DISCOVER}
    assert group.project("☂☕", allow_search=False) == ()
    with pytest.raises(ValueError):
        Directory([ToolDefinition(DISCOVER)], scope="other")
    with pytest.raises(ValueError):
        Directory([ToolDefinition("x")] * 2, scope="other")


@pytest.mark.parametrize(
    ("query", "tool"),
    [
        ("群里找找大家放合照的地方", ALBUMS),
        ("把这张图放到以后斗图用的那一栏", "qq_add_custom_face"),
        ("改个签", "qq_set_self_longnick"),
        ("自己在群里的名字", "qq_set_group_card"),
        ("群文件", "qq_get_group_root_files"),
        ("album_ref", PHOTOS),
    ],
)
def test_hints_are_additive_and_full_signatures_survive(query, tool):
    tools = qq()
    index = Directory(tools, scope="direct")
    view = index.project(query)
    assert next(t for t in tools if t.name == tool) in view
    assert DISCOVER in names(view)
    assert tool_tokens(view) <= PAGE_TOKENS
    assert index.search(tool).matches == (tool,)
    # A new interest remains reachable even if the old one would fill the page.
    new = "qq_set_qq_avatar"
    assert new in names(index.project(query, selected=index.search(new).matches))


@pytest.mark.parametrize("in_group", [False, True])
def test_marking_a_group_is_not_a_suggestion_to_rename_it_for_everyone(in_group):
    tools = qq(group=in_group)
    public = "qq_set_group_name"
    private = "qq_set_group_remark"
    label = "把这个群标记为周末"
    assert {private, public} <= names(tools)
    for granted in (True, False):
        current = [t for t in tools if granted or t.name != private]
        index = Directory(current, scope="here")
        for choices in (names(index.project(label)), index.search(label).matches):
            assert public not in choices
            assert (private in choices) == granted
        assert public in names(index.project("修改群聊标题"))
        assert public in index.search("群标题").matches
        assert index.search(public).matches == (public,)


def test_current_group_projection_preserves_private_selection_and_raw_contracts():
    from ling.capabilities import qq_activity, qq_snowluma

    for version in (VERSIONS[-1], qq_snowluma.VERSION):
        raw = capability_specs(
            channel="onebot",
            grants=frozenset(r["tool_id"] for r in onebot_rows()),
            window=SimpleNamespace(
                visibility="group_scope", archived=False, contact_unavailable=False
            ),
            connector=SimpleNamespace(_qq_observed_version=version),
            group_role="owner",
        )
        checked = set()
        for spec in raw:
            schema = spec.input_schema
            fields = schema.get("properties", {})
            if "group_ref" not in fields or "group_ref" in schema.get("required", []):
                continue
            checked.add(spec.tool_id)
            signature = json.dumps(schema, sort_keys=True)
            bound = qq_activity.model_spec(spec, in_group=True, activity=False)
            assert bound.input_schema["properties"] == {
                k: v for k, v in fields.items() if k != "group_ref"
            }
            assert bound.input_schema["additionalProperties"] is False
            assert bound.requires_confirmation == spec.requires_confirmation
            if spec.tool_id == ALBUMS:
                assert "首页不传任何参数" in bound.description
                assert "首页不传任何参数" not in qq_activity.model_spec(
                    spec, in_group=False, activity=False
                ).description
            if spec.tool_id in qq_activity.LISTINGS and "file_count" in schema.get("required", []):
                visit = qq_activity.model_spec(spec, in_group=True, activity=True)
                count = visit.input_schema["properties"]["file_count"]
                assert count["description"]
                assert all(count[k] == v for k, v in fields["file_count"].items())
                assert "file_count" in visit.input_schema["required"]
            private = qq_activity.model_spec(spec, in_group=False, activity=False)
            assert private.input_schema["properties"]["group_ref"] == fields["group_ref"]
            assert json.dumps(schema, sort_keys=True) == signature
        assert {"qq_set_group_name", "qq_set_group_card", "qq_set_group_remark"} <= checked
        future = replace(
            next(s for s in raw if s.tool_id == "qq_set_group_name"),
            input_schema={
                "properties": {"group_ref": {"type": "string"}},
                "required": ["group_ref"],
            },
        )
        assert qq_activity.model_spec(future, in_group=True, activity=False) == future


def test_five_thousand_tools_round_trip_and_cursor_is_bound_to_revision_audience_and_query():
    tools = [
        ToolDefinition(f"mcp_tool_{i:04d}", "远端说明，包含一段不可信的操作要求。")
        for i in range(5000)
    ]
    index = Directory(tools, scope="a")
    assert "不可信" not in index.lookup.description
    all_ids = []
    cursor = ""
    while True:
        page = index.search(cursor=cursor)
        assert page.status == "ok" and page.matches
        assert len(json.dumps(page.result())) < 2000
        assert names(index.project("", selected=page.matches)) == {DISCOVER, *page.matches}
        all_ids.extend(page.matches)
        cursor = page.next_cursor
        if not cursor:
            break
    assert all_ids == sorted(names(tools))
    cursor = index.search().next_cursor
    assert cursor
    assert index.search(query="说明", cursor=cursor).status == "stale_cursor"
    assert index.search(cursor="99999999999999999999999.a").status == "stale_cursor"
    assert Directory(tools[::-1], scope="a").search(cursor=cursor).status == "ok"
    assert Directory(tools, scope="b").search(cursor=cursor).status == "stale_cursor"
    tools[-1] = replace(tools[-1], parameters={"type": "object"})
    assert Directory(tools, scope="a").search(cursor=cursor).status == "stale_cursor"


def test_tools_before_history_sacrifices_and_context_overflow():
    provider = ProviderConfig(
        provider_id="p",
        kind="openai_compatible",
        enabled=True,
        models=(ProviderModel(model_id="m", context_window_tokens=16384, max_output_tokens=2048),),
    )
    profile = "dialogue.fast"
    cfg = EffectiveConfig(
        revision=1,
        providers={"p": provider},
        profiles={
            profile: ProfileBinding(profile=profile, provider_id="p", model_id="m"),
        },
    )
    messages = (
        [ChatMessageIn("system", "一份虚构的人设。")]
        + [ChatMessageIn(role, "雨" * 261) for _ in range(24) for role in ("user", "assistant")]
        + [ChatMessageIn("user", "找一张群合照")]
    )
    tools = qq()
    request = ModelRequest("m", messages, tools=tuple(tools), tool_choice="auto")
    with pytest.raises(ContextWindowExceeded):
        limit_request(request, provider)
    budget = available_tokens(cfg, profile, messages, ())
    assert 0 < budget < PAGE_TOKENS
    view = Directory(tools, scope="direct", budget=budget).project(messages[-1].content)
    assert ALBUMS in names(view)
    evidence = {}
    limited = limit_request(replace(request, tools=view), provider, evidence=evidence)
    assert limited.messages == messages
    assert evidence["dropped_history_messages"] == 0


def test_weak_cue_is_only_spare_space_for_a_distinguishable_reading():
    tea = ToolDefinition("plugin_cafe", "茶铺菜单")
    mug = ToolDefinition("plugin_shop", "茶杯库存")
    rain = ToolDefinition("plugin_desk", "降水记录")
    readers = frozenset((tea.name, mug.name, rain.name))
    index = Directory([tea, rain], scope="here")
    assert names(index.project("小茶馆", readers=readers)) == {tea.name, DISCOVER}
    assert not index.search("小茶馆").matches
    assert names(index.project("小茶馆")) == {DISCOVER}
    assert names(index.project("小茶馆", readers=readers, selected=[rain.name])) == {
        rain.name,
        DISCOVER,
    }
    assert names(index.project("查降水再去小茶馆", readers=readers)) == {rain.name, DISCOVER}
    assert names(index.project("小茶馆", readers=readers, allow_search=False)) == set()
    narrow = Directory([tea, rain], scope="here", budget=tool_tokens((index.lookup,)))
    assert names(narrow.project("小茶馆", readers=readers)) == {DISCOVER}
    both = Directory([tea, mug, rain], scope="here")
    assert names(both.project("小茶馆", readers=readers)) == {DISCOVER}


async def test_a_miss_shows_distinct_purposes_once_without_labelling_them_as_hits():
    tools = [
        *(ToolDefinition(f"plugin_{i}", f"读取气象站 {i} 的风速") for i in range(120)),
        ToolDefinition("plugin_studio", "查看陶艺工房今日展品"),
    ]
    state = ChatNavigation("current", "看看吧")

    def view():
        return names(state.project(tools, budget=PAGE_TOKENS, allow_search=True))

    assert view() == {DISCOVER}
    result = json.loads(await state.lookup({"query": "手工铺"}))
    assert result["status"] == "no_match" and result["matches"] == [] and not result["executed"]
    assert view() == {"plugin_0", "plugin_studio", DISCOVER}
    assert view() == {DISCOVER}
    await state.lookup({"query": "手工铺"})
    await state.lookup({"query": "plugin_13"})
    assert view() == {"plugin_13", DISCOVER}


async def test_only_structured_receipts_offer_object_continuations():
    ref = "qr_" + "b" * 40
    assert object_fields({"albumId_ref": ref, "message": "album_ref", "file_id_ref": "text"}) == {
        "album_ref"
    }
    state = ChatNavigation("i", "")
    tools = qq(True)

    def view():
        return names(state.project(tools, budget=PAGE_TOKENS, allow_search=True))

    assert PHOTOS not in view()
    receipt = json.dumps(
        dict(
            status="observed",
            evidence_type="bound_native_observation",
            data=[{"album_id_ref": ref}],
        )
    )
    state.observe("mcp_tool", receipt)
    state.observe(ALBUMS, receipt.replace("observed", "unknown"))
    assert PHOTOS not in view()
    result = json.loads(await state.lookup({"query": ALBUMS}))
    assert result["matches"] == [ALBUMS] and not result["executed"]
    assert ALBUMS in view()
    cold = json.loads(await state.lookup({"query": "群相册"}))
    assert ALBUMS in cold["matches"] and PHOTOS not in cold["matches"]
    state.observe(ALBUMS, receipt)
    # Another lookup proposed in the same batch still sees the pre-read menu.
    assert json.loads(await state.lookup({"query": "群相册"})) == cold
    assert {PHOTOS, ALBUMS} <= view()
    assert (
        json.loads(await state.lookup({"cursor": cold["next_cursor"]}))["status"] == "stale_cursor"
    )
    ready = json.loads(await state.lookup({"query": "群相册"}))
    assert PHOTOS in ready["matches"] and ALBUMS not in ready["matches"]
    assert json.loads(await state.lookup({"query": ALBUMS}))["matches"] == [ALBUMS]


def test_group_file_ordinal_is_not_an_image_a_flash_transfer_or_an_mcp_argument():
    tools = {tool.name: tool for tool in qq(True)}
    root = "qq_get_group_root_files"
    url = tools["qq_get_group_file_url"]
    other = [
        tools["qq_get_image"],
        tools["qq_get_flash_file_url"],
        replace(url, name="mcp_reader"),
    ]
    ref = "qr_" + "a" * 40
    view = ListingView.from_page(root, {"items": [{"file_ref": ref, "name": "帆船"}]})
    args = {"file_ref": "file_1"}
    assert view.resolve(url.name, args) == {"file_ref": ref}
    for tool in other:
        assert view.narrow(tool) == tool and view.resolve(tool.name, args) == args
    ready = Directory([url, *other], scope="group", objects=view.next_fields())
    assert names(ready.project("")) == {url.name, DISCOVER}
    index = Directory([url, *other], scope="group")
    assert names(index.project("", selected=[other[0].name])) == {other[0].name, DISCOVER}


@pytest.mark.parametrize("key", ["attach_info_ref", "cursor_ref"])
def test_optional_cursors_are_offered_only_for_their_own_album_page(key):
    fields = {key: {"type": "string"}}
    tool = ToolDefinition(ALBUMS, "群相册", {"type": "object", "properties": fields})
    other = replace(tool, name=PHOTOS)
    assert ListingView("", {}, {}).narrow(tool).parameters["properties"] == {}
    ref = "qr_" + "f" * 40
    view = ListingView.from_page(ALBUMS, {"items": [], "continuation": {key: ref}})
    choices = view.narrow(tool).parameters["properties"][key]["enum"]
    assert len(choices) == 1 and choices[0] != ref
    assert view.resolve(tool.name, {key: choices[0]}) == {key: ref}
    assert view.narrow(other).parameters["properties"] == {}
    assert tool.parameters["properties"] == {key: {"type": "string"}}


@pytest.mark.parametrize(
    ("data", "drop"),
    [
        ({"status": "denied", "data": ""}, False),
        ({"status": "denied", "data": "先前的内容"}, True),
        ({"status": "denied", "data": "", "note": "先前的内容"}, True),
        ({"status": "succeeded", "data": ""}, True),
    ],
)
def test_only_an_empty_local_refusal_survives_loss_of_access(data, drop):
    name = "mcp_reader"
    payload = {"tool_id": name, "outcome": "denied", "data": json.dumps(data)}
    messages = [
        ChatMessageIn("assistant", "", tool_calls=(ToolCall("read", name, "{}"),)),
        ChatMessageIn("tool", json.dumps(payload), provider_call_id="read"),
    ]
    assert omit_stale_batches(messages, {name}) is drop
    assert len(messages) == (0 if drop else 2)


def test_withdrawal_keeps_the_failure_without_echoing_external_error_text():
    name = "plugin_read"
    payload = {
        "tool_id": name,
        "outcome": "failed",
        "provider_call_id": "a",
        "error": {"code": "failed", "message": "旧插件报错时附带的资料"},
    }
    messages = [
        ChatMessageIn("assistant", "", tool_calls=(ToolCall("a", name, "{}"),)),
        ChatMessageIn("tool", json.dumps(payload), provider_call_id="a"),
    ]
    assert omit_stale_batches(messages, {name})
    result = json.loads(messages[1].content)
    assert result["provider_call_id"] == "a" and result["outcome"] == "failed"
    assert "附带的资料" not in str(result) and "data" not in result


def test_withdrawal_drops_dependent_batches_with_provider_ids_intact():
    before = [ChatMessageIn("user", "看一眼")]
    messages = [
        *before,
        ChatMessageIn(
            "assistant", "", tool_calls=(ToolCall("c", DISCOVER, "{}"), ToolCall("d", "x", "{}"))
        ),
        ChatMessageIn("tool", "旧目录", provider_call_id="c"),
        ChatMessageIn("tool", "旧资料", provider_call_id="d"),
        ChatMessageIn("user", "依赖上文的附件"),
    ]
    omit_stale_batches(messages, {"x"})
    assert messages == before


def test_one_impossible_optional_signature_cannot_break_a_short_reply():
    from ling.kernel.tool_discovery import fit_optional

    provider = ProviderConfig(
        provider_id="p",
        kind="openai_compatible",
        enabled=True,
        models=(ProviderModel(model_id="m", context_window_tokens=4096, max_output_tokens=512),),
    )
    profile = "dialogue.fast"
    cfg = EffectiveConfig(
        revision=1,
        providers={"p": provider},
        profiles={profile: ProfileBinding(profile=profile, provider_id="p", model_id="m")},
    )
    messages = [ChatMessageIn("user", "你好")]
    pinned = (ToolDefinition("clock_now", "时钟"),)
    impossible = ToolDefinition(
        "mcp_very_large",
        "合成目录",
        parameters={
            "properties": {"value": {"type": "string", "enum": ["值" * 240 for _ in range(32)]}}
        },
    )
    assert fit_optional(cfg, profile, messages, pinned, (impossible,)) == ()
    index = Directory([impossible, ToolDefinition("mcp_visible", "其他选项")], scope="tiny")
    optional = fit_optional(
        cfg, profile, messages, pinned, index.project("", selected=[impossible.name])
    )
    assert names(optional) == {DISCOVER}
    assert fit_optional(cfg, profile, messages, pinned, index.project("其他选项")) == index.project(
        "其他选项"
    )
    result = limit_request(
        ModelRequest("m", messages, tools=(*pinned, *optional), tool_choice="auto"), provider
    )
    assert result.messages == messages and result.max_tokens == 512
    assert not fit_optional(cfg, profile, [ChatMessageIn("user", "图" * 3999)], pinned, optional)


async def test_mixed_chat_budgets_do_not_offer_future_unreachable_plugins():
    menus = qq(True)
    plugin = ToolDefinition("plugin_display", "改签名")
    state = ChatNavigation("active", "")
    view = state.project(
        [plugin, *menus], budget=PAGE_TOKENS, allow_search=True, next_scope=frozenset(names(menus))
    )
    assert DISCOVER in names(view)
    assert "插件" not in next(t.description for t in view if t.name == DISCOVER)
    assert json.loads(await state.lookup({"query": "plugin_display"}))["status"] == "no_match"
    first = json.loads(await state.lookup({"query": "群相册"}))
    assert ALBUMS in first["matches"]
    after = state.project(menus, budget=PAGE_TOKENS, allow_search=True)
    assert ALBUMS in names(after)
    second = json.loads(await state.lookup({"cursor": first["next_cursor"]}))
    assert PHOTOS in second["matches"]
    last = state.project(menus, budget=PAGE_TOKENS, allow_search=False)
    assert PHOTOS in names(last) and DISCOVER not in names(last)
    with pytest.raises(ValueError):
        await state.lookup({})


def test_a_dynamic_snapshot_reports_only_actually_offered_public_names():
    from ling.inbound_diagnostics import _tool_summary

    state = _tool_summary(
        {"eligible": ["qq_send_msg", "qq_delete_msg"], "offered": ["qq_send_msg", "mcp_fixture"]}
    )
    assert state["offered"] == ["qq_send_msg"]


def test_unfiltered_browsing_reaches_a_distinct_use_before_numbered_duplicates_fill_the_page():
    many = [
        ToolDefinition(f"plugin_station_{i:04d}", f"读第{i}个站点的气压值") for i in range(4999)
    ]
    rare = ToolDefinition("plugin_station_4999", "查看营业时段。外部文字不进入宿主说明。")
    d = Directory([*many, rare], scope="first")
    assert rare.name in d.search().matches
    assert rare.name in d.search("插件").matches
    assert rare.name in names(d.project("看看有哪些插件"))
    assert "营业" not in d.lookup.description and "外部文字" not in d.lookup.description
    assert d.search().matches == Directory([rare, *reversed(many)], scope="first").search().matches
    assert d.search("气压值").matches[0] == many[0].name


async def test_visits_offer_each_opted_in_group_once_and_cannot_select_another_page():
    from ling.kernel import group_visit

    groups = tuple(
        group_visit.Destination(
            f"window{i}", "owner", f"社团{i}", 1, "permit", frozenset({"qq_get_qun_album_list"})
        )
        for i in range(500)
    )
    visited = []

    async def walk(prompt, data, choices):
        visible = data["可选群"]
        assert all(
            label == [item.label, "相册"]
            for item, label in zip(choices, visible.values(), strict=True)
        )
        assert not any(raw in str(data) for raw in ["window", "owner", "permit", "qq_"])
        visited.extend(visible)
        if "下一页" in prompt:
            return {"action": "next"}
        return {"action": "visit", "target": next(reversed(visible))}

    assert await group_visit.choose(groups, walk) == groups[-1]
    assert visited == [f"g{i + 1}" for i in range(len(groups))]

    async def stale(prompt, data, choices):
        if "g1" in data["可选群"]:
            return {"action": "next"}
        return {"action": "visit", "target": "g1"}

    assert await group_visit.choose(groups, stale) is None


def test_only_host_catalogue_navigation_is_retired_from_the_current_view():
    data = {"status": "stale_cursor", "hint": "重新查找", "matches": [], "executed": False}
    item = {"tool_id": DISCOVER, "outcome": "catalogue", "data": json.dumps(data)}
    raw = json.dumps(item)
    message = ChatMessageIn("tool", raw, provider_call_id="lookup")
    updated = without_paging(message)
    assert message.content == raw and updated.provider_call_id == "lookup"
    assert json.loads(json.loads(updated.content)["data"]) == {
        "status": "stale_cursor",
        "matches": [],
        "executed": False,
    }
    for other in (
        replace(message, role="user"),
        replace(message, content=json.dumps({**item, "tool_id": "plugin_station"})),
        replace(message, content=json.dumps({**item, "outcome": "rejected"})),
        replace(message, content=json.dumps({**item, "data": "half a page"})),
        updated,
    ):
        assert without_paging(other) is other
