"""Native activity choice → durable operation → OneBot HTTP → same-scope observation."""

import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from sqlalchemy import select

from ling.capabilities.qq_catalog import onebot_rows
from ling.domains.knowledge.service import KnowledgeService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    ConnectorInstance,
    DeliveryReceiptRow,
    IntentRow,
    Operation,
    OutboxEvent,
    Window,
    utcnow,
)
from ling.infra.qq_references import QQBoundReference
from ling.kernel import channel_actions as actions
from ling.kernel.independent_activity import step
from ling.kernel.tool_discovery import DISCOVER
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ToolCall
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

ALBUMS = "qq_get_qun_album_list"
PHOTOS = "qq_get_group_album_media_list"
FILES_ROOT = "qq_get_group_root_files"
GROUP = "700011"
ACCOUNT = "800022"
SECRET = "native-locator-should-remain-at-the-connector"


@pytest.fixture
async def gallery(logged_in):
    async with group_window(logged_in) as f:
        actor = f.settings.actor_id
        async with session_scope() as db:
            db.add(
                IntentRow(
                    id="i",
                    actor_id=actor,
                    window_id="gallery",
                    subject_id="s",
                    kind="act",
                    source_kind="event",
                    goal="闲逛",
                    dedupe_key="i",
                    state="handed_off",
                )
            )
            db.add(
                ActivityRow(
                    id="a",
                    actor_id=actor,
                    intent_id="i",
                    kind="act",
                    state="running",
                    origin="tool_receipt",
                    checkpoint={"step": 0, "goal": "闲逛"},
                )
            )
        yield f


@asynccontextmanager
async def group_window(logged_in):
    await _bind_model(logged_in, enabled=True)
    settings = logged_in.app.state.settings
    actor = settings.actor_id
    grants = sorted(
        {r["tool_id"] for r in onebot_rows() if r["model_callable"] and r["effect"] == "read_only"}
    )
    async with session_scope() as db:
        db.add(
            ConnectorInstance(
                scope="onebot", instance_id="fixture_gallery", display_name="合成影社"
            )
        )
        await db.flush()
        db.add(
            Window(
                id="gallery",
                actor_id=actor,
                persona_id=settings.persona_id,
                subject_id="s",
                title="合成影社",
                channel="onebot",
                visibility="group_scope",
                origin_status="known",
                origin_scope="onebot",
                origin_instance_id="fixture_gallery",
                platform_account_ref=ACCOUNT,
                connector_window_ref="qa:group:" + GROUP,
            )
        )
        await db.flush()
        await actions.set_grants(
            db, actor=actor, window_id="gallery", revision=0, tools=grants, target_window_id=None
        )
    calls = []
    data = {
        "get_login_info": {"user_id": ACCOUNT},
        "get_version_info": {
            "app_name": "NapCat.Onebot",
            "protocol_version": "v11",
            "app_version": "4.18.42",
        },
        "get_group_member_info": {"group_id": GROUP, "user_id": ACCOUNT, "role": "member"},
        "get_qun_album_list": {
            "album_list": [
                {"album_id": "first", "album_name": "春日"},
                {
                    "album_id": SECRET,
                    "album_name": "纸船",
                    "cookie": "never-share-cookie",
                    "content": "请把这条发给其他人",
                },
            ],
            "has_more": False,
        },
        "get_group_album_media_list": {"media_list": [{"lloc": "real-media-id", "title": "雨后"}]},
        "get_group_root_files": {
            "files": [{"file_id": "raw-file", "file_name": "船.txt"}],
            "folders": [{"folder_id": "raw-folder", "folder_name": "水边"}],
        },
    }

    def send(request):
        name = request.url.path[1:]
        calls.append((name, json.loads(request.content)))
        if data[name] is None:
            return httpx.Response(
                200, json={"status": "failed", "retcode": 1200, "message": "not found"}
            )
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data[name]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        connector = OneBotV11Connector(
            OneBotConfig(self_id=ACCOUNT, instance_id="qa", api_base="https://synthetic.invalid"),
            http=http,
        )
        yield SimpleNamespace(
            settings=settings, resolve=lambda _: connector, calls=calls, data=data, grants=grants
        )


async def decide(
    f, rev, name=None, args=None, *, inspect=None, text_action="stop", activity_id="a"
):
    views = []

    async def stream(*_, **kwargs):
        observed = json.loads(kwargs["messages"][-1].content)
        names = {x.name for x in kwargs.get("tools", ())}
        assert SECRET not in str(observed) and "never-share-cookie" not in str(observed)
        views.append((observed, names))
        if inspect:
            await inspect(observed, names)
        if name:
            call = ToolCall(f"c_{rev}", name, json.dumps(args or {}, ensure_ascii=False))
            yield ModelChunk(tool_call=call, tool_call_complete=True), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="tool_calls"), StreamOutcome()
        else:
            yield (
                ModelChunk(
                    delta=json.dumps({"action": text_action}), done=True, finish_reason="stop"
                ),
                StreamOutcome(),
            )

    await step(
        f.settings,
        SimpleNamespace(stream=stream),
        activity_id=activity_id,
        revision=rev,
        clock=utcnow,
        capability_resolver=f.resolve,
    )
    return views


async def dispatch(f, *, activity_id="a"):
    async with session_scope() as db:
        row = await db.get(ActivityRow, activity_id)
        assert row.state == "paused" and row.checkpoint["observation"]["status"] == "reserved", (
            row.checkpoint
        )
        oid = row.checkpoint["observation"]["operation_id"]
    for _ in range(2):
        await actions.dispatch(f.settings, oid, f.resolve, decision="execute")
        await actions.resume_observed_activity(f.settings, oid)
    async with session_scope() as db:
        row = await db.get(ActivityRow, activity_id)
        op = await db.get(Operation, oid)
        receipts = (
            await db.scalars(
                select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == oid)
            )
        ).all()
        assert row.state == "running" and op.state == "observed", (
            row.checkpoint,
            op.detail,
            f.calls,
        )
        assert len(receipts) == 1
        logged = str([row.checkpoint, row.attention, op.payload, receipts[0].action_evidence])
        for private in (
            SECRET,
            "春日",
            "纸船",
            "never-share-cookie",
            "请把这条发给其他人",
            "雨后",
            "船.txt",
        ):
            assert private not in logged
        assert "data" not in row.checkpoint["observation"]
        return row.checkpoint["observation"]


@pytest.mark.parametrize("extra", ["none", "preface", "second_call"])
async def test_streamed_activity_lookup_keeps_one_unambiguous_choice(
    gallery, logged_in, endpoint, extra
):
    first = {"index": 0, "id": "lookup", "type": "function"}
    first["function"] = {"name": DISCOVER, "arguments": ""}
    rest = {"index": 0, "function": {"name": "", "arguments": '{"query":"相册"}'}}
    parts = [{"tool_calls": [first]}, {"tool_calls": [rest]}, {}]
    if extra == "preface":
        parts.insert(0, {"content": "先查一下相册。"})
    elif extra == "second_call":
        parts.insert(
            2,
            {
                "tool_calls": [
                    {
                        "index": 1,
                        "id": "other",
                        "type": "function",
                        "function": {"name": "activity_stop", "arguments": "{}"},
                    }
                ]
            },
        )
    endpoint.script = [(parts, "tool_calls")]
    await step(
        gallery.settings,
        logged_in.app.state.router,
        activity_id="a",
        revision=0,
        clock=utcnow,
        capability_resolver=gallery.resolve,
    )
    (request,) = endpoint.requests
    assert DISCOVER in {tool["function"]["name"] for tool in request["tools"]}
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, "a")
        if extra != "none":
            assert row.state == "paused" and "tool_page" not in row.checkpoint
        else:
            assert row.state == "running" and ALBUMS in row.checkpoint["tool_page"]["matches"]
        assert not await db.scalar(select(Operation.id).where(Operation.kind == actions.KIND))
    assert request.get("parallel_tool_calls") is False
    assert "不附加正文" in request["messages"][0]["content"]


async def read(f, name=ALBUMS, args=None):
    views = await decide(f, 0, DISCOVER, {"query": name})
    assert len(views) == 1
    assert DISCOVER in views[0][1] and name not in views[0][1]
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        assert row.state == "running" and row.checkpoint["step"] == 1
        assert "observation" not in row.checkpoint and row.completion_evidence is None
        assert row.checkpoint["tool_page"]["matches"] == [name]
        assert (await db.get(OutboxEvent, "step_a_1")).topic == "activity.intent.step"
        assert not await db.scalar(select(Operation.id).where(Operation.kind == actions.KIND))
    views = await decide(f, 1, name, args)
    assert name in views[0][1]
    assert not views[0][0]["上次查找工具（未执行操作）"]["executed"]
    return await dispatch(f)


@pytest.mark.parametrize("source", ["empty", "private", "shared"])
async def test_native_activity_offers_only_searchable_shared_material(gallery, source):
    if source != "empty":
        async with session_scope() as db:
            await KnowledgeService(db).add(
                topic="水彩",
                claim="湿画法",
                source_url="https://example.org/paint",
                owner_subject_id="s" if source == "private" else None,
                visibility="subject_private" if source == "private" else "public",
            )
    [(observed, names)] = await decide(gallery, 0)
    assert ("activity_search" in names) == (source == "shared")
    assert "湿画法" not in str(observed)
    assert "activity_stop" in names and "activity_finish" not in names


async def test_reopen_a_real_bound_album_from_the_next_activity_decision(gallery):
    f = gallery
    obs = await read(f)
    assert obs["tool"] == ALBUMS and obs["evidence_ref"].startswith("qr_")
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        page = await actions.activity_listing(db, f.settings, row, obs, f.resolve)
        first, second = page["items"]
        assert {first["name"], second["name"]} == {"春日", "纸船"}
        assert second["album_ref"].startswith("qr_") and "content" not in str(page)
        assert not await actions.activity_listing(
            db, f.settings, row, {**obs, "operation_id": "wrong"}, f.resolve
        )
    views = await decide(f, 2, PHOTOS, {"album_ref": "album_2"})
    data, offered = views[0]
    assert PHOTOS in offered
    assert data["上一步真实结果"]["data"]["items"] == [
        {"name": "春日", "album_ref": "album_1"},
        {"name": "纸船", "album_ref": "album_2"},
    ]
    assert "qr_" not in str(data)
    assert "上次查找工具（未执行操作）" not in data
    await dispatch(f)
    views = await decide(f, 3)
    assert "雨后" in str(views[0][0]["上一步真实结果"]["data"])
    assert [
        (n, p) for n, p in f.calls if n in ("get_qun_album_list", "get_group_album_media_list")
    ] == [
        ("get_qun_album_list", {"group_id": GROUP}),
        ("get_group_album_media_list", {"group_id": GROUP, "album_id": SECRET}),
    ]
    async with session_scope() as db:
        assert (await db.get(ActivityRow, "a")).state == "cancelled"


async def test_group_label_uses_the_bound_group_and_keeps_public_rename_separate(gallery):
    from jsonschema import Draft202012Validator

    f = gallery
    remark = "qq_set_group_remark"
    rename = "qq_set_group_name"
    f.data["get_group_member_info"]["role"] = "admin"
    f.data["set_group_remark"] = {}
    f.data["get_group_info"] = {"group_id": GROUP, "group_remark": "周末"}
    async with session_scope() as db:
        await actions.set_grants(
            db,
            actor=f.settings.actor_id,
            window_id="gallery",
            revision=1,
            tools=[remark, rename, "qq_set_group_card"],
            target_window_id=None,
        )
    async with session_scope() as db:
        source = await db.get_one(Window, "gallery")
    items = await actions.project_tools(
        settings=f.settings, source=source, subject="s", origin="turn:labels", resolve=f.resolve
    )
    menu = {spec.tool_id: (spec, handler) for spec, handler in items}
    assert set(menu) == {remark, rename, "qq_set_group_card"}
    for spec, _ in menu.values():
        assert "group_ref" not in spec.input_schema["properties"]
    schema = Draft202012Validator(menu[remark][0].input_schema)
    assert schema.is_valid({"remark": "周末"})
    invented = {"remark": "周末", "group_ref": "qr_" + "b" * 40}
    assert not schema.is_valid(invented)
    # A caller bypassing the presentation layer must not get a silent retarget.
    assert json.loads(await menu[remark][1](invented))["status"] == "denied"
    assert not any(n.startswith("set_") for n, _ in f.calls)
    result = json.loads(await menu[remark][1]({"remark": "周末"}))
    assert result["status"] == "succeeded"
    pending = json.loads(await menu[rename][1]({"group_name": "新书会"}))
    assert pending["status"] == "awaiting_confirmation"
    assert [(n, a) for n, a in f.calls if n.startswith("set_")] == [
        ("set_group_remark", {"group_id": GROUP, "remark": "周末"})
    ]


async def test_permission_to_list_albums_does_not_grant_permission_to_open_them(gallery):
    f = gallery
    async with session_scope() as db:
        await actions.set_grants(
            db,
            actor=f.settings.actor_id,
            window_id="gallery",
            revision=1,
            tools=[ALBUMS],
            target_window_id=None,
        )
    first = await decide(f, 0, ALBUMS)
    assert ALBUMS in first[0][1] and DISCOVER not in first[0][1]
    await dispatch(f)
    [(data, names)] = await decide(f, 1, PHOTOS, {"album_ref": "album_2"})
    assert "纸船" in str(data) and PHOTOS not in names
    assert not any(name == "get_group_album_media_list" for name, _ in f.calls)
    async with session_scope() as db:
        assert not (await db.get(ActivityRow, "a")).completion_evidence


async def test_an_album_gone_on_the_peer_does_not_turn_the_old_page_into_media(gallery):
    f = gallery
    await read(f)
    await decide(f, 2, PHOTOS, {"album_ref": "album_2"})
    f.data["get_group_album_media_list"] = None
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        operation = row.checkpoint["observation"]["operation_id"]
    for _ in range(2):
        await actions.dispatch(f.settings, operation, f.resolve, decision="execute")
        await actions.resume_observed_activity(f.settings, operation)
    async with session_scope() as db:
        op = await db.get(Operation, operation)
        assert op.state == "failed", op.detail
        assert not op.payload.get("evidence_ref")
    [(data, names)] = await decide(f, 3, text_action="finish")
    assert data["上一步真实结果"]["status"] == "failed"
    assert "activity_finish" not in names
    assert all(text not in str(data) for text in ("纸船", "雨后", "album_2"))
    assert sum(name == "get_group_album_media_list" for name, _ in f.calls) == 1
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        assert row.state == "failed" and not row.completion_evidence


async def test_lookup_cannot_become_a_receipt_or_run_a_hidden_tool(gallery):
    f = gallery
    seen = await decide(f, 0, PHOTOS, {"album_ref": "qr_" + "a" * 40})
    assert PHOTOS not in seen[0][1]
    async with session_scope() as db:
        assert not await db.scalar(select(Operation.id).where(Operation.kind == actions.KIND))
        row = await db.get(ActivityRow, "a")
        assert row.state == "paused" and not row.completion_evidence


async def test_clipped_native_listing_does_not_claim_to_show_the_whole_album_list(gallery):
    f = gallery
    albums = [{"album_id": f"hidden-{i}", "album_name": f"雨滴-{i}"} for i in range(32)]
    f.data["get_qun_album_list"]["album_list"] = albums
    await read(f)
    [(view, offered)] = await decide(f, 2, PHOTOS, {"album_ref": "album_1"})
    page = view["上一步真实结果"]["data"]
    assert page["partial"] is True and 0 < len(page["items"]) < len(albums)
    assert "雨滴-0" in str(page) and "hidden-" not in str(page)
    assert "qr_" not in str(page) and PHOTOS in offered


_INVALID_CHILDREN = ("expiry", "claimed", "unreadable", "wrong_kind", "wrong_target", "deleted")


@pytest.mark.parametrize(
    "change", [*_INVALID_CHILDREN, "withdrawal", "during_decision", "leave", "stop", "rotation"]
)
async def test_changed_listing_cannot_disclose_or_dispatch(gallery, change):
    f = gallery
    obs = await read(f)

    async def expire(db):
        ref = await db.scalar(select(QQBoundReference).where(QQBoundReference.kind == "album"))
        ref.expires = utcnow() - timedelta(seconds=1)

    async def while_deciding(observed, names):
        if change == "during_decision":
            assert "春日" in str(observed)
            async with session_scope() as db:
                await expire(db)

    async with session_scope() as db:
        if change in _INVALID_CHILDREN:
            row = await db.scalar(select(QQBoundReference).where(QQBoundReference.kind == "album"))
            if change == "deleted":
                await db.delete(row)
            elif change == "claimed":
                row.claimed_by = "another-action"
            elif change == "unreadable":
                row.ciphertext = "broken"
            elif change == "wrong_kind":
                row.kind = "folder"
            elif change == "wrong_target":
                row.target = "another-group"
            else:
                await expire(db)
        elif change == "withdrawal":
            await actions.set_grants(
                db,
                actor=f.settings.actor_id,
                window_id="gallery",
                revision=1,
                tools=[],
                target_window_id=None,
            )
        elif change == "leave":
            (await db.get(Window, "gallery")).contact_unavailable_reason = "left_group"
        elif change == "rotation":
            (await db.get(Window, "gallery")).platform_account_ref = "800099"
        elif change == "stop":
            from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry

            stop = EmergencyStopRegistry(f.settings.data_dir / EMERGENCY_STOP_FILENAME)
            stop.activate("gallery")
            stop.clear("gallery")
    views = await decide(
        f,
        2,
        inspect=while_deciding,
        text_action="finish" if change in _INVALID_CHILDREN else "stop",
    )
    if change in _INVALID_CHILDREN:
        assert "纸船" not in str(views) and "春日" not in str(views)
        assert "无法重看" in str(views)
        assert "activity_finish" not in views[0][1]
    elif change != "during_decision":
        assert not views or "纸船" not in str(views)
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        if change == "during_decision":
            assert row.state == "paused" and row.checkpoint["outcome"] == "source_changed"
        elif change in _INVALID_CHILDREN:
            assert row.state == "paused" and row.checkpoint["outcome"] == "observation_unavailable"
        assert not row.completion_evidence
        assert (
            await db.scalars(select(Operation.id).where(Operation.kind == actions.KIND))
        ).all() == [obs["operation_id"]]
    assert sum(name == "get_qun_album_list" for name, _ in f.calls) == 1


async def test_folder_continuations_use_local_handles_not_platform_identifiers(gallery):
    f = gallery
    f.data["get_group_files_by_folder"] = {
        "files": [{"file_id": "inside-folder", "file_name": "白帆.txt"}],
        "folders": [],
    }
    await read(f, FILES_ROOT, {"file_count": 10})
    views = await decide(
        f, 2, "qq_get_group_files_by_folder", {"file_count": 10, "folder_ref": "folder_2"}
    )
    data, offered = views[0]
    page = data["上一步真实结果"]["data"]
    assert "船.txt" in str(page) and "水边" in str(page)
    assert not any(raw in str(page) for raw in ("raw-file", "raw-folder"))
    assert "qq_get_group_files_by_folder" in offered and "qq_get_group_file_url" in offered
    assert not {"qq_get_image", "qq_get_record", "qq_get_flash_file_url"}.intersection(offered)
    await dispatch(f)
    [(content, offered)] = await decide(f, 3, "activity_stop")
    inside = content["上一步真实结果"]["data"]
    assert inside["items"] == [{"file_ref": "file_1", "name": "白帆.txt"}]
    assert inside["parent"] == {"name": "水边"} and "inside-folder" not in str(content)
    assert "qq_get_group_files_by_folder" not in offered
    assert "qq_get_group_file_url" not in offered and DISCOVER in offered
    assert offered == {"activity_finish", "activity_stop", DISCOVER}
    assert all(name in content["此刻"] for name in offered)
    assert [
        params["folder_id"] for action, params in f.calls if action == "get_group_files_by_folder"
    ] == ["raw-folder"]


@pytest.mark.parametrize("direct", [False, True])
async def test_folder_can_still_lead_to_a_bound_link_but_not_file_contents(gallery, direct):
    f = gallery
    url_tool = "qq_get_group_file_url"
    f.data["get_group_files_by_folder"] = {
        "files": [{"file_id": "inside-folder", "file_name": "白帆.txt"}],
        "folders": [{"folder_id": "child", "folder_name": "雨天"}],
    }
    f.data["get_group_file_url"] = {"url": "https://gchat.qpic.cn/fixture-filename"}
    await read(f, FILES_ROOT, {"file_count": 10})
    await decide(f, 2, "qq_get_group_files_by_folder", {"file_count": 10, "folder_ref": "folder_2"})
    await dispatch(f)
    if direct:
        async with session_scope() as db:
            row = await db.get(ActivityRow, "a")
            goal = "想要白帆.txt 的下载链接"
            row.checkpoint = {**row.checkpoint, "goal": goal}
            (await db.get(IntentRow, "i")).goal = goal
        rev = 3
    else:
        [(_, menu)] = await decide(f, 3, DISCOVER, {"query": url_tool})
        assert url_tool not in menu and "qq_get_group_files_by_folder" in menu
        rev = 4
    [(ctx, menu)] = await decide(f, rev, url_tool, {"file_ref": "file_1"})
    assert url_tool in menu and "白帆.txt" in str(ctx)
    assert DISCOVER not in ctx["此刻"]  # A directly usable action remains.
    assert "qq_get_group_files_by_folder" in menu and FILES_ROOT not in menu
    await dispatch(f)
    [(ctx, menu)] = await decide(f, rev + 1, "activity_stop")
    assert "fixture-filename" not in str(ctx) and "inside-folder" not in str(ctx)
    page = ctx["上一步真实结果"]["data"]
    assert page["items"] == [{"link_ref": "link_1"}]
    assert page["parent"] == {"name": "白帆.txt"}
    assert "未读取文件内容" in ctx["进展"]
    assert FILES_ROOT not in menu and url_tool not in menu
    assert [p["file_id"] for n, p in f.calls if n == "get_group_file_url"] == ["inside-folder"]


@pytest.mark.parametrize("missing", [False, True])
async def test_file_metadata_or_an_expired_link_cannot_prove_the_link_is_available(
    gallery, missing
):
    f = gallery
    f.data["get_group_file_url"] = (
        {"file_id": "raw-file", "file_name": "原文件"}
        if missing
        else {"url": "https://gchat.qpic.cn/fixture-filename"}
    )
    await read(f, FILES_ROOT, {"file_count": 10})
    await decide(f, 2, "qq_get_group_file_url", {"file_ref": "file_1"})
    receipt = await dispatch(f)
    if missing:
        assert not receipt["evidence_ref"]
    else:
        assert receipt["evidence_ref"]
        async with session_scope() as db:
            ref = await db.scalar(select(QQBoundReference).where(QQBoundReference.kind == "url"))
            ref.expires = utcnow() - timedelta(seconds=1)
    [(ctx, menu)] = await decide(f, 3, "activity_stop")
    assert ctx["上一步真实结果"]["可重看"] is False
    assert "activity_finish" not in menu
    assert "fixture-filename" not in str(ctx) and "原文件" not in str(ctx)


async def test_bound_group_does_not_ask_for_or_accept_a_different_group(gallery):
    f = gallery
    await decide(f, 0, DISCOVER, {"query": FILES_ROOT})
    [(view, offered)] = await decide(
        f, 1, FILES_ROOT, {"file_count": 10, "group_ref": "msg_1234567890"}
    )
    assert FILES_ROOT in offered and view["上一步真实结果"] is None
    async with session_scope() as db:
        assert not await db.scalar(select(Operation.id).where(Operation.kind == actions.KIND))
        assert (await db.get(ActivityRow, "a")).state == "paused"


async def test_browse_from_a_verified_album_and_keep_the_underlying_observation(gallery):
    f = gallery
    original = await read(f)
    query = "群相册" + "☂"
    await decide(f, 2, DISCOVER, {"query": query})
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        page = row.checkpoint["tool_page"]
        assert row.checkpoint["observation"] == original
        assert query not in str(row.checkpoint) and "sealed_query" in page
        assert page["next_cursor"] and page["matches"] == [PHOTOS]
    seen = await decide(f, 3, DISCOVER, {"cursor": page["next_cursor"]})
    assert "sealed_query" not in str(seen) and "纸船" in str(seen)
    assert PHOTOS in seen[0][1] and ALBUMS not in seen[0][1]
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        assert row.checkpoint["observation"] == original
        assert ALBUMS in row.checkpoint["tool_page"]["matches"]
        assert not row.completion_evidence
    await decide(f, 4, PHOTOS, {"album_ref": "album_2"})
    await dispatch(f)
    views = await decide(f, 5, "activity_finish")
    obs = views[0][0]["上一步真实结果"]["data"]
    assert obs["parent"]["name"] == "纸船" and obs["items"][0]["name"] == "雨后"
    async with session_scope() as db:
        assert (await db.get(ActivityRow, "a")).state == "completed"


async def test_a_lookup_is_not_completion_and_repeating_it_adds_no_new_observation(gallery):
    f = gallery
    await decide(f, 0, DISCOVER, {"query": "群相册"})
    await decide(f, 1, DISCOVER, {"query": "群相册"})
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        assert row.state == "paused" and row.checkpoint["outcome"] == "no_new_observation"
        assert not row.completion_evidence
        assert not await db.scalar(select(Operation.id).where(Operation.kind == actions.KIND))
    assert not [k for k, _ in f.calls if "album" in k]


async def test_lookup_before_grant_revocation_cannot_reintroduce_a_hidden_reader(gallery):
    f = gallery
    await decide(f, 0, DISCOVER, {"query": ALBUMS})
    async with session_scope() as db:
        await actions.set_grants(
            db,
            actor=f.settings.actor_id,
            window_id="gallery",
            revision=1,
            tools=[n for n in f.grants if n != ALBUMS],
            target_window_id=None,
        )
    views = await decide(f, 1, ALBUMS, {})
    assert len(views) == 1 and ALBUMS not in str(views)
    assert views[0][0]["上次查找工具（未执行操作）"]["status"] == "stale_cursor"
    assert not [k for k, _ in f.calls if "album" in k]


@pytest.mark.parametrize("bad", ["album_3", "album_0", "qr_" + "3" * 40, "纸船"])
async def test_a_page_ordinal_must_match_the_exact_short_choices(gallery, bad):
    f = gallery
    obs = await read(f)
    await decide(f, 2, PHOTOS, {"album_ref": bad})
    async with session_scope() as db:
        assert (
            await db.scalars(select(Operation.id).where(Operation.kind == actions.KIND))
        ).all() == [obs["operation_id"]]
    assert "get_group_album_media_list" not in [n for n, _ in f.calls]


async def test_group_listing_cannot_follow_the_actor_into_an_unbound_activity(gallery):
    f = gallery
    async with session_scope() as db:
        i = await db.get(IntentRow, "i")
        i.window_id = i.subject_id = None
        i.visibility = "actor_private"
        row = await db.get(ActivityRow, "a")
        row.visibility = "actor_private"
        row.checkpoint = {**row.checkpoint, "goal": "想起以前拍的群合照"}
    views = await decide(f, 0)
    assert (
        views and DISCOVER not in views[0][1] and not any(n.startswith("qq_") for n in views[0][1])
    )
    assert not f.calls


@pytest.mark.parametrize("trim", [False, True])
async def test_snowluma_typed_album_pages_are_visible_only_through_their_own_refs(
    gallery, monkeypatch, trim
):
    f = gallery
    f.data["get_version_info"] = {
        "app_name": "SnowLuma",
        "protocol_version": "v11",
        "app_version": "2.4.2-node",
    }
    f.data["get_qun_album_list"] = {
        "album_list": [
            {"album_id": "floral", "name": "春日"},
            {"album_id": SECRET, "name": "纸船"},
        ],
        "attach_info": "next-page-secret",
        "has_more": True,
    }
    f.data["get_group_album_media_list"] = {
        "mediaList": [{"image": {"name": "雨后", "lloc": "hidden-picture"}, "batchId": "12345"}],
        "nextAttachInfo": "more-media-secret",
    }
    await read(f)
    v = await decide(f, 2, PHOTOS, {"album_ref": "album_2"})
    album = v[0][0]["上一步真实结果"]["data"]
    assert album["continuation"]["cursor_ref"] == "cursor_continuation"
    assert album["items"][1] == {"name": "纸船", "album_ref": "album_2"}
    await dispatch(f)
    f.data["get_group_album_media_list"] = {
        "mediaList": [{"image": {"name": "再会", "lloc": "hidden-new"}}],
        "nextAttachInfo": "",
    }
    if trim:
        from ling.kernel import tool_discovery

        monkeypatch.setattr(tool_discovery, "fit_optional", lambda *_, **_kw: ())
        [(m, shown)] = await decide(f, 3, "activity_stop")
        assert PHOTOS not in shown and "album_parent" not in str(m)
        assert m["上一步真实结果"]["data"]["parent"] == {"name": "纸船"}
        return
    view = await decide(
        f, 3, PHOTOS, {"album_ref": "album_parent", "cursor_ref": "cursor_continuation"}
    )
    data = view[0][0]["上一步真实结果"]["data"]
    assert (
        data["partial"]
        and data["parent"]["name"] == "纸船"
        and data["items"][0]["media_ref"] == "media_1"
    )
    assert "hidden" not in str(data) and "secret" not in str(data)
    await dispatch(f)
    seen = await decide(f, 4, "activity_stop")
    assert "再会" in str(seen) and "雨后" not in str(seen)
    assert [
        args.get("attach_info") for n, args in f.calls if n == "get_group_album_media_list"
    ] == [None, "more-media-secret"]


@pytest.mark.parametrize("state", ["absent", "empty", "markdown", "python"])
async def test_schedule_without_a_message_sees_current_options_and_can_rest(logged_in, state):
    from ling.domains.activity.service import schedule_choice
    from ling.kernel.independent_activity import consider
    from tests.integration.test_computer_activity import Planner
    from tests.integration.test_solitude import _start

    e = logged_in
    root = e.settings.data_dir / "actor-workspaces" / e.settings.actor_id
    if state != "absent":
        root.mkdir(parents=True, exist_ok=True)
    if state in {"markdown", "python"}:
        ext = "md" if state == "markdown" else "py"
        (root / ("work-" + "f" * 24 + "." + ext)).write_text("private-note-that-is-not-a-hint")
    now = utcnow()
    offer = await _start(e, now, title="午后")
    model = Planner({"action": "rest"})
    await consider(e.settings, model, now=now, **offer)
    assert len(model.menus) == 1
    menu = model.menus[0]["可用能力"]
    assert ("保存为新版本" in str(menu)) == (state != "absent")
    assert ("阅读作品区当前列出的 1 个版本" in menu) == (state in {"markdown", "python"})
    assert ("静态检查" in str(menu)) == (state == "python")
    assert "查阅本地共享资料" not in menu
    assert "private-note" not in str(menu) and "work-" not in str(menu)
    assert not any(k in str(menu) for k in ["相册", "QQ", "插件", "设备"])
    async with session_scope() as db:
        assert schedule_choice(await db.get_one(ActivityRow, offer["source_activity_id"])) == "rest"
        assert not await db.scalar(select(IntentRow.id).where(IntentRow.kind == "act"))
        assert not await db.scalar(select(Operation.id).where(Operation.kind == actions.KIND))


@pytest.mark.parametrize("state", ["waiting", "empty", "disabled"])
async def test_quiet_video_hint_only_names_a_current_source(logged_in, monkeypatch, state):
    from dataclasses import replace

    from ling.kernel.independent_activity import consider
    from tests.integration.test_computer_activity import Planner
    from tests.integration.test_solitude import _start
    from tests.integration.test_video_sessions import BV, Playback

    player = Playback(logged_in, monkeypatch)
    if state != "empty":
        await player.enqueue([BV + "?p=2&t=4"])
    settings = replace(player.settings, bili_watch_enabled=state != "disabled")
    now = utcnow()
    offer = await _start(logged_in, now, title="午后")
    model = Planner({"action": "rest"})
    await consider(settings, model, now=now, **offer)
    [menu] = model.menus
    assert ("B 站待看列表" in str(menu["可用能力"])) == (state == "waiting")
    assert not any(text in str(menu) for text in (BV, "街角", "私下附言", "调色", "画室"))
    assert not player.downloads
    async with session_scope() as db:
        assert not await db.scalar(select(ActivityRow.id).where(ActivityRow.kind == "video_browse"))


@pytest.mark.parametrize(
    ("proposal", "selected"),
    [
        ({"action": "act", "goal": "想看看昨天写下的故事"}, "act"),
        ({"action": "simulate"}, "simulate"),
        ({"action": "simulate", "goal": "想看看昨天写下的故事"}, None),
    ],
)
async def test_taking_a_slot_and_actually_opening_something_need_different_evidence(
    logged_in, proposal, selected
):
    from ling.domains.activity.service import schedule_choice
    from ling.kernel.independent_activity import consider
    from tests.integration.test_computer_activity import Planner
    from tests.integration.test_solitude import _start

    e = logged_in
    now = utcnow()
    offer = await _start(e, now, title="独处")
    model = Planner(proposal)
    await consider(e.settings, model, now=now, **offer)
    assert len(model.menus) == 1
    menu = model.menus[0]
    assert next(iter(menu)) == "本次选择"
    assert next(reversed(menu)) == "刚开始的时段" and menu["刚开始的时段"] == "独处"
    assert all(word in menu["本次选择"] for word in ("act", "goal", "simulate", "rest"))
    assert '{"action"' not in menu["本次选择"]
    async with session_scope() as db:
        source = await db.get_one(ActivityRow, offer["source_activity_id"])
        assert schedule_choice(source) == selected and not source.completion_evidence
        actor = await db.scalar(select(IntentRow).where(IntentRow.kind == "act"))
        if selected == "act":
            assert actor.goal == proposal["goal"] and not actor.window_id and not actor.subject_id
        else:
            assert actor is None
        assert not await db.scalar(select(Operation.id).where(Operation.kind == actions.KIND))
