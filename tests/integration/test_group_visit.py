"""A free slot can lead to a scoped group visit, without a fabricated inbound message."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling.domains.activity.service import schedule_choice
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, IntentRow, Operation, OutboxEvent, utcnow
from ling.kernel import channel_actions, independent_activity
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_activity_tool_discovery import (
    ACCOUNT,
    ALBUMS,
    GROUP,
    PHOTOS,
    SECRET,
    decide,
    dispatch,
    group_window,
)
from tests.integration.test_solitude import _start

URL = "/v1/settings/qq-capabilities/windows/gallery"
ALIAS = "纸艺小组"
TOOLS = [ALBUMS, PHOTOS, "qq_set_group_name", "qq_set_group_remark", "qq_get_group_file_url"]
BROWSE = {"action": "browse_groups"}
ENTER = {"action": "visit", "target": "g1"}


async def save(env, *, label=ALIAS, tools=None, revision=1, status=200):
    data = {"revision": revision, "tools": TOOLS if tools is None else tools}
    if label is not None:
        data["independent_browse_label"] = label
    r = await env.client.put(
        URL, json=data, headers={"Origin": str(env.client.base_url).rstrip("/")}
    )
    assert r.status_code == status, r.text
    if status == 200:
        assert r.json().get("independent_browse_label") == label
        return r.json()


@pytest.fixture
async def free_slot(logged_in):
    async with group_window(logged_in) as f:
        f.settings = replace(f.settings, autonomous_life_enabled=True)
        f.now = utcnow()
        f.slot = await _start(logged_in, f.now, title="私人的傍晚练习")
        f.env = logged_in
        yield f


async def choose(f, *answers, during=None):
    menus = []
    f.prompts = []

    async def stream(*_, **kw):
        f.prompts.append(kw["messages"][0].content)
        m = json.loads(kw["messages"][-1].content)
        menus.append(m)
        if during:
            await during(len(menus))
        yield (
            ModelChunk(delta=json.dumps(answers[len(menus) - 1]), done=True, finish_reason="stop"),
            StreamOutcome(),
        )

    await independent_activity.consider(
        f.settings, SimpleNamespace(stream=stream), now=f.now, **f.slot
    )
    return menus


async def accepted():
    async with session_scope() as db:
        return (await db.scalars(select(IntentRow).where(IntentRow.kind == "act"))).one_or_none()


async def begin(f):
    await save(f.env)
    menus = await choose(f, BROWSE, ENTER)
    assert len(menus) == 2 and "相册" in str(menus[0]["可用能力"])
    assert ALIAS not in str(menus[0]) and ALIAS in str(menus[1])
    assert "私人的傍晚练习" not in str(menus[1])
    assert all(
        k not in str(menus)
        for k in ("合成影社", "gallery", ACCOUNT, GROUP, "群文件", "qq_set_group_name")
    )
    assert not f.calls
    item = await accepted()
    assert (
        item
        and item.source_kind == "self"
        and item.window_id == "gallery"
        and item.visibility == "actor_private"
    )
    assert item.state == "handed_off" and item.explicit_deadline
    aid = item.handoff_ref.removeprefix("activity:")
    async with session_scope() as db:
        assert schedule_choice(await db.get_one(ActivityRow, f.slot["source_activity_id"])) == "act"
        event = await db.get_one(OutboxEvent, f"step_{aid}_0")
        assert event.payload == {"activity_id": aid, "step": 0}
    return aid


async def test_free_slot_can_reach_an_album_then_finish_without_sending(free_slot):
    f = free_slot
    aid = await begin(f)
    assert await choose(f, BROWSE, ENTER) == []
    [(m, shown)] = await decide(f, 0, ALBUMS, activity_id=aid)
    assert shown == {ALBUMS, "activity_stop"}
    assert "群文件" not in m["最初目的"]
    assert PHOTOS not in str(m)
    assert "私人的傍晚练习" not in str(m)
    await dispatch(f, activity_id=aid)
    [(m, shown)] = await decide(f, 1, PHOTOS, {"album_ref": "album_2"}, activity_id=aid)
    assert "纸船" in str(m) and SECRET not in str(m) and PHOTOS in shown
    assert PHOTOS in m["此刻"] and "album_ref" in m["此刻"]
    await dispatch(f, activity_id=aid)
    [(m, shown)] = await decide(f, 2, "activity_finish", activity_id=aid)
    assert "雨后" in str(m) and "activity_finish" in shown
    assert PHOTOS not in shown and ALBUMS in shown
    assert PHOTOS not in m["此刻"]
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        assert row.state == "completed"
        assert not await db.scalar(select(IntentRow.id).where(IntentRow.kind != "act"))
    assert [
        name
        for name, _ in f.calls
        if name not in {"get_login_info", "get_version_info", "get_group_member_info"}
    ] == ["get_qun_album_list", "get_group_album_media_list"]


@pytest.mark.parametrize("omit", ["withheld", "trimmed"])
async def test_visit_hint_follows_current_definitions(free_slot, monkeypatch, omit):
    from ling.kernel import tool_discovery

    f = free_slot
    await save(f.env, tools=[ALBUMS] if omit == "withheld" else TOOLS)
    await choose(f, BROWSE, ENTER)
    aid = (await accepted()).handoff_ref.removeprefix("activity:")
    await decide(f, 0, ALBUMS, activity_id=aid)
    await dispatch(f, activity_id=aid)
    if omit == "trimmed":
        monkeypatch.setattr(tool_discovery, "fit_optional", lambda *_, **_kw: ())
    [(m, shown)] = await decide(f, 1, "activity_stop", activity_id=aid)
    assert PHOTOS not in shown and PHOTOS not in str(m)
    assert {"activity_finish", "activity_stop"} <= shown
    assert "纸船" in str(m)


async def test_visit_never_unwraps_invented_album_arguments(free_slot):
    f = free_slot
    aid = await begin(f)
    await decide(f, 0, ALBUMS, {"参数": "{}"}, activity_id=aid)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        assert row.state == "paused" and row.checkpoint["outcome"] == "decision_unavailable"
        assert not await db.scalar(select(Operation.id).where(Operation.kind == channel_actions.KIND))
    assert not any(name == "get_qun_album_list" for name, _ in f.calls)


async def test_visit_never_resolves_a_guessed_alias(free_slot):
    f = free_slot
    aid = await begin(f)
    await decide(f, 0, ALBUMS, activity_id=aid)
    await dispatch(f, activity_id=aid)
    [(m, shown)] = await decide(
        f, 1, "qq_get_qun_album_media_list", {"album_ref": "album_1"}, activity_id=aid
    )
    assert PHOTOS in shown and "qq_get_qun_album_media_list" not in shown
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        assert row.state == "paused" and row.checkpoint["outcome"] == "decision_unavailable"
    assert [name for name, _ in f.calls if "album" in name] == ["get_qun_album_list"]


async def test_visit_can_return_to_the_list_and_choose_a_different_album(free_slot):
    f = free_slot
    aid = await begin(f)
    for i, album in enumerate(("album_1", "album_2")):
        [(m, shown)] = await decide(f, i * 2, ALBUMS, activity_id=aid)
        assert ALBUMS in shown and PHOTOS not in shown
        if i:
            assert "activity_finish" in shown and "雨后" in str(m)
        await dispatch(f, activity_id=aid)
        [(_, shown)] = await decide(f, i * 2 + 1, PHOTOS, {"album_ref": album}, activity_id=aid)
        assert PHOTOS in shown
        await dispatch(f, activity_id=aid)
    assert [p["album_id"] for k, p in f.calls if k == "get_group_album_media_list"] == [
        "first",
        SECRET,
    ]


async def test_visit_offers_folder_reads_only_with_a_current_folder(free_slot):
    from tests.integration.test_activity_tool_discovery import FILES_ROOT

    f = free_slot
    folder = "qq_get_group_files_by_folder"
    await save(f.env, tools=[*TOOLS, FILES_ROOT, folder])
    await choose(f, BROWSE, ENTER)
    aid = (await accepted()).handoff_ref.removeprefix("activity:")
    f.data["get_group_files_by_folder"] = {
        "files": [{"file_id": "mock-old", "file_name": "海风.txt"}],
        "folders": [],
    }
    [(initial, shown)] = await decide(f, 0, FILES_ROOT, {"file_count": 10}, activity_id=aid)
    assert shown == {"activity_stop", ALBUMS, FILES_ROOT}
    assert "相册或群文件" in initial["最初目的"] and "先挑一份" in initial["最初目的"]
    await dispatch(f, activity_id=aid)
    [(m, shown)] = await decide(
        f, 1, folder, {"folder_ref": "folder_2", "file_count": 10}, activity_id=aid
    )
    assert shown == {"activity_stop", "activity_finish", ALBUMS, FILES_ROOT, folder}
    assert folder in m["此刻"] and "folder_ref" in m["此刻"] and PHOTOS not in m["此刻"]
    await dispatch(f, activity_id=aid)
    [(m, shown)] = await decide(f, 2, "activity_stop", activity_id=aid)
    assert "海风.txt" in str(m) and "mock-old" not in str(m)
    assert shown == {"activity_stop", "activity_finish", ALBUMS, FILES_ROOT}
    assert [p["folder_id"] for k, p in f.calls if k == "get_group_files_by_folder"] == [
        "raw-folder"
    ]


@pytest.mark.parametrize(
    "state", ["existing", "disabled", "rest", "unknown", "with_text", "changed", "decline"]
)
async def test_visit_cannot_be_inferred_from_window_grants_or_free_text(free_slot, state):
    f = free_slot
    if state != "existing":
        await save(f.env)
    if state == "disabled":
        f.settings = replace(f.settings, autonomous_life_enabled=False)

    async def change(i):
        if state == "changed" and i == 2:
            await save(f.env, label=None, revision=2)

    first = {"action": "rest"} if state == "rest" else BROWSE
    second = {
        "unknown": dict(ENTER, target="g2"),
        "with_text": dict(ENTER, goal="用私稿改群名"),
        "decline": {"action": "stop"},
    }.get(state, ENTER)
    menus = await choose(f, first, second, during=change)
    offered = state not in ("existing", "disabled")
    assert ("相册" in str(menus[0])) == offered
    assert ("browse_groups" in f.prompts[0]) == offered
    assert ("act 不能选群" in f.prompts[0]) == offered
    assert all("browse_groups" not in prompt for prompt in f.prompts[1:])
    assert len(menus) == (1 if state in ("existing", "disabled", "rest") else 2)
    assert not f.calls and await accepted() is None


@pytest.mark.parametrize("tools", [[], [PHOTOS], ["qq_set_group_name"], ["qq_get_group_file_url"]])
async def test_grant_requires_at_least_one_listing_root(free_slot, tools):
    await save(free_slot.env, tools=tools, status=422)
    assert (await free_slot.env.client.get(URL)).json()["revision"] == 1


@pytest.mark.parametrize("when", ["before", "pending", "after", "write"])
async def test_visit_cannot_outlive_a_grant_or_pick_up_chat_writes(free_slot, when):
    f = free_slot
    aid = await begin(f)
    if when == "write":
        await decide(f, 0, "qq_set_group_remark", {"remark": "周末"}, activity_id=aid)
        async with session_scope() as db:
            assert not await db.scalar(
                select(Operation.id).where(Operation.kind == channel_actions.KIND)
            )
        assert not [n for n, _ in f.calls if n.startswith("set_")]
        return
    if when != "before":
        await decide(f, 0, ALBUMS, activity_id=aid)
        if when == "after":
            await dispatch(f, activity_id=aid)
    await save(f.env, label=None, revision=2)
    await save(f.env, revision=3)
    f.calls.clear()
    if when == "pending":
        async with session_scope() as db:
            oid = (await db.get_one(ActivityRow, aid)).checkpoint["observation"]["operation_id"]
        await channel_actions.dispatch(f.settings, oid, f.resolve, decision="execute")
        async with session_scope() as db:
            assert (await db.get_one(Operation, oid)).state in {"denied", "cancelled"}
    else:
        assert await decide(f, int(when == "after"), ALBUMS, activity_id=aid) == []
        async with session_scope() as db:
            assert (await db.get_one(ActivityRow, aid)).state == "cancelled"
    assert not f.calls


@pytest.mark.parametrize(
    "change", ["paused", "reset_stop", "deadline", "account", "off", "lost_permit"]
)
async def test_selection_stays_bound_to_this_slot_and_account(free_slot, change):
    from datetime import timedelta

    from ling.infra.models import Window
    from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry

    f = free_slot
    aid = await begin(f)
    if change == "paused":
        for i, paused in enumerate([True, False]):
            result = await f.env.client.put(
                "/v1/life/observations/autonomous-pause",
                json={"paused": paused, "expected_revision": i},
            )
            assert result.status_code == 200
    elif change == "reset_stop":
        stop = EmergencyStopRegistry(f.settings.data_dir / EMERGENCY_STOP_FILENAME)
        stop.activate("gallery")
        stop.clear("gallery")
    elif change == "off":
        f.settings = replace(f.settings, autonomous_life_enabled=False)
    else:
        async with session_scope() as db:
            row = await db.get_one(ActivityRow, aid)
            if change == "deadline":
                intent = await db.get_one(IntentRow, row.intent_id)
                intent.expires_at = utcnow() - timedelta(seconds=1)
            elif change == "account":
                window = await db.get_one(Window, "gallery")
                window.platform_account_ref = "888999"
            else:
                row.checkpoint = {k: v for k, v in row.checkpoint.items() if k != "visit_permit"}
    assert not await decide(f, 0, ALBUMS, activity_id=aid)
    assert not f.calls
    async with session_scope() as db:
        assert (await db.get_one(ActivityRow, aid)).state in {"cancelled", "paused"}


async def test_worker_routes_only_the_group_chosen_from_the_list(free_slot, monkeypatch):
    from ling import worker
    from ling.infra.models import Window
    from ling.ports.model import ToolCall
    from tests.integration.test_activity_tool_discovery import FILES_ROOT

    f = free_slot
    await save(f.env)
    other_group = "700088"
    f.data["get_group_member_info"]["group_id"] = other_group
    async with session_scope() as db:
        db.add(
            Window(
                id="gallery-b",
                actor_id=f.settings.actor_id,
                persona_id=f.settings.persona_id,
                subject_id="s",
                title="不会给模型的标题",
                channel="onebot",
                visibility="group_scope",
                origin_status="known",
                origin_scope="onebot",
                origin_instance_id="fixture_gallery",
                platform_account_ref=ACCOUNT,
                connector_window_ref="qa:group:" + other_group,
            )
        )
        await db.flush()
        await channel_actions.set_grants(
            db,
            actor=f.settings.actor_id,
            window_id="gallery-b",
            target_window_id=None,
            revision=0,
            tools=[FILES_ROOT, PHOTOS, "qq_get_group_file_url", "qq_set_group_remark"],
            independent_browse_label="观星社",
        )
    prompts = []

    async def stream(*_, **kw):
        data = json.loads(kw["messages"][-1].content)
        tools = {t.name for t in kw.get("tools", ())}
        prompts.append((data, tools))
        i = len(prompts)
        if i <= 2:
            reply = BROWSE if i == 1 else dict(ENTER, target="g2")
            yield (
                ModelChunk(delta=json.dumps(reply), done=True, finish_reason="stop"),
                StreamOutcome(),
            )
        else:
            name = FILES_ROOT if i == 3 else "activity_finish"
            arguments = {"file_count": 10} if i == 3 else {}
            yield (
                ModelChunk(
                    tool_call=ToolCall(f"c{i}", name, json.dumps(arguments)),
                    tool_call_complete=True,
                ),
                StreamOutcome(),
            )
            yield ModelChunk(done=True, finish_reason="tool_calls"), StreamOutcome()

    async def connector(window):
        assert window.id == "gallery-b"
        return f.resolve(window)

    monkeypatch.setattr(worker, "get_settings", lambda: f.settings)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", SimpleNamespace(stream=stream))
    monkeypatch.setattr(worker, "_connector_for_window", connector)
    await worker.handle_activity_intent_consider(f.slot)
    item = await accepted()
    assert item and item.window_id == "gallery-b"
    assert "纸艺小组" not in str(prompts[0]) and "观星社" not in str(prompts[0])
    assert prompts[1][0]["可选群"] == {"g1": ["纸艺小组", "相册"], "g2": ["观星社", "群文件"]}
    assert "不会给模型的标题" not in str(prompts)
    aid = item.handoff_ref.removeprefix("activity:")
    async with session_scope() as db:
        first = (await db.get_one(OutboxEvent, f"step_{aid}_0")).payload
    await worker.handle_activity_intent_step(first)
    assert prompts[2][1] == {FILES_ROOT, "activity_stop"}
    assert "纸艺小组" not in str(prompts[2]) and "观星社" in str(prompts[2])
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        oid = row.checkpoint["observation"]["operation_id"]
    receipt = {"contract": 1, "operation_id": oid}
    await worker.handle_reserved_qq_action(receipt)
    await worker.handle_qq_action_observed(receipt)
    await worker.handle_activity_intent_step({"activity_id": aid, "step": 1})
    assert len(prompts) == 4 and "船.txt" in str(prompts[3])
    assert all(
        n not in (PHOTOS, "qq_get_group_file_url", "qq_set_group_remark")
        for _, names in prompts
        for n in names
    )
    assert [(n, str(p["group_id"])) for n, p in f.calls if n == "get_group_root_files"] == [
        ("get_group_root_files", other_group)
    ]
    async with session_scope() as db:
        assert (await db.get_one(ActivityRow, aid)).state == "completed"


async def test_change_while_considering_a_listing_cannot_dispatch_it(free_slot):
    f = free_slot
    aid = await begin(f)

    async def revoke(*_):
        await save(f.env, label=None, revision=2)

    assert await decide(f, 0, ALBUMS, inspect=revoke, activity_id=aid)
    assert not [n for n, _ in f.calls if n == "get_qun_album_list"]
    async with session_scope() as db:
        assert not await db.scalar(
            select(Operation.id).where(Operation.kind == channel_actions.KIND)
        )


async def test_explicit_browse_label_is_not_a_private_window_grant(free_slot):
    from ling.infra.models import Window

    f = free_slot
    for label in ("   ", "a\nb", "x" * 61):
        await save(f.env, label=label, status=422)
    async with session_scope() as db:
        window = await db.get_one(Window, "gallery")
        window.visibility = "subject_private"
        window.connector_window_ref = "qa:private:911"
    await save(f.env, status=422)


@pytest.mark.parametrize("change", ["disabled", "permit"])
async def test_visit_receipt_cannot_reopen_a_closed_reader(free_slot, change):
    f = free_slot
    aid = await begin(f)
    await decide(f, 0, ALBUMS, activity_id=aid)
    await dispatch(f, activity_id=aid)
    f.calls.clear()

    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        obs = row.checkpoint["observation"]
        assert await channel_actions.activity_receipt(db, f.settings, row, obs) == obs
        if change == "disabled":
            f.settings = replace(f.settings, autonomous_life_enabled=False)
        else:
            row.checkpoint = {k: v for k, v in row.checkpoint.items() if k != "visit_permit"}
        assert await channel_actions.activity_receipt(db, f.settings, row, obs) is None
        assert await channel_actions.activity_listing(db, f.settings, row, obs, f.resolve) is None
    assert f.calls == []


@pytest.mark.parametrize("both", [False, True])
async def test_no_immediate_repeat_after_verified_empty_group_lists(free_slot, both):
    from tests.integration.test_activity_tool_discovery import FILES_ROOT

    f = free_slot
    f.data["get_qun_album_list"] = {"album_list": [], "has_more": False}
    f.data["get_group_root_files"] = {"files": [], "folders": []}
    await save(f.env, tools=TOOLS + ([FILES_ROOT] if both else []))
    await choose(f, BROWSE, ENTER)
    aid = (await accepted()).handoff_ref.removeprefix("activity:")
    await decide(f, 0, ALBUMS, activity_id=aid)
    await dispatch(f, activity_id=aid)
    endings = {"activity_stop", "activity_finish"}
    if both:
        [(_, shown)] = await decide(f, 1, FILES_ROOT, {"file_count": 10}, activity_id=aid)
        assert shown == endings | {FILES_ROOT}
        await dispatch(f, activity_id=aid)
    [(m, shown)] = await decide(f, 1 + int(both), "activity_finish", activity_id=aid)
    assert shown == endings and "没有返回条目" in m["进展"]
    assert [n for n, _ in f.calls if n in {"get_qun_album_list", "get_group_root_files"}] == [
        "get_qun_album_list",
        *(["get_group_root_files"] if both else []),
    ]
    async with session_scope() as db:
        assert (await db.get_one(ActivityRow, aid)).state == "completed"


async def test_partial_or_rescheduled_view_preserves_a_fresh_read(free_slot):
    from datetime import timedelta

    from ling.kernel import activity_continuity

    f = free_slot
    aid = await begin(f)
    f.data["get_qun_album_list"] = {"album_list": [], "has_more": True}
    await decide(f, 0, ALBUMS, activity_id=aid)
    await dispatch(f, activity_id=aid)
    f.data["get_qun_album_list"] = {"album_list": [], "has_more": False}
    [(m, shown)] = await decide(f, 1, ALBUMS, activity_id=aid)
    assert ALBUMS in shown and m["上一步真实结果"]["data"]["partial"] is True
    await dispatch(f, activity_id=aid)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        due = utcnow()
        await activity_continuity.move_work(db, row, now=due - timedelta(seconds=1), due=due)
    f.data["get_qun_album_list"] = {"album_list": [{"album_id": "new", "album_name": "新出游"}]}
    [(_, shown)] = await decide(f, 3, ALBUMS, activity_id=aid)
    assert ALBUMS in shown
    await dispatch(f, activity_id=aid)
    [(m, shown)] = await decide(f, 4, "activity_stop", activity_id=aid)
    assert PHOTOS in shown and "新出游" in str(m)


async def test_recent_visit_progress_keeps_only_the_verified_kinds(free_slot):
    from tests.integration.test_activity_tool_discovery import FILES_ROOT

    f = free_slot
    folder = "qq_get_group_files_by_folder"
    f.data["get_group_files_by_folder"] = {
        "files": [{"file_id": "hidden", "file_name": "黄河.txt"}],
        "folders": [],
    }
    await save(f.env, tools=TOOLS + [FILES_ROOT, folder])
    await choose(f, BROWSE, ENTER)
    aid = (await accepted()).handoff_ref.removeprefix("activity:")
    for step, (tool, args) in enumerate(
        [
            (ALBUMS, {}),
            (PHOTOS, {"album_ref": "album_1"}),
            (FILES_ROOT, {"file_count": 10}),
            (folder, {"folder_ref": "folder_2", "file_count": 10}),
            (ALBUMS, {}),
        ]
    ):
        [(m, shown)] = await decide(f, step, tool, args, activity_id=aid)
        assert tool in shown
        if step < 3:
            assert "本次还看过的清单" not in m
        else:
            assert m["本次还看过的清单"] == ["相册"]
            assert "春日" not in str(m) and "雨后" not in str(m)
            assert {"activity_finish", "activity_stop", ALBUMS} <= shown
        await dispatch(f, activity_id=aid)
    [(m, shown)] = await decide(f, 5, "activity_stop", activity_id=aid)
    assert m["本次还看过的清单"] == ["群文件"] and PHOTOS in shown
    assert "黄河" not in str(m) and "水边" not in str(m)
    async with session_scope() as db:
        cp = (await db.get_one(ActivityRow, aid)).checkpoint
        assert set(cp["visit_seen"]) == {FILES_ROOT, ALBUMS}
        assert all(value not in str(cp) for value in ("黄河", "春日", "雨后", "水边"))


async def test_nonempty_file_result_lets_a_visit_check_albums_again(free_slot):
    from tests.integration.test_activity_tool_discovery import FILES_ROOT

    f = free_slot
    await save(f.env, tools=TOOLS + [FILES_ROOT])
    await choose(f, BROWSE, ENTER)
    aid = (await accepted()).handoff_ref.removeprefix("activity:")
    f.data["get_qun_album_list"] = {"album_list": [], "has_more": False}
    await decide(f, 0, ALBUMS, activity_id=aid)
    await dispatch(f, activity_id=aid)
    [(_, shown)] = await decide(f, 1, FILES_ROOT, {"file_count": 8}, activity_id=aid)
    assert FILES_ROOT in shown and ALBUMS not in shown
    await dispatch(f, activity_id=aid)
    [(m, shown)] = await decide(f, 2, "activity_finish", activity_id=aid)
    assert ALBUMS in shown and "船.txt" in str(m)


async def test_page_recheck_uses_current_privacy_purge_and_binding_for_each_group(free_slot):
    from sqlalchemy import event

    from ling.infra.models import MemoryPurgeTombstone, SessionPolicyRow, Window
    from ling.kernel import group_visit

    f = free_slot
    async with session_scope() as db:
        for i, state in enumerate(
            (
                "default",
                "per_window",
                "continuous",
                "sealed",
                "pending",
                "running",
                "failed",
                "done",
                "archived",
                "paused",
            )
        ):
            key = "group-" + state
            w = Window(
                id=key,
                actor_id=f.settings.actor_id,
                persona_id=f.settings.persona_id,
                subject_id=key,
                title="不提供的群名",
                channel="onebot",
                visibility="group_scope",
                origin_status="known",
                origin_scope="onebot",
                origin_instance_id="fixture_gallery",
                platform_account_ref=ACCOUNT,
                connector_window_ref=f"qa:group:{800000 + i}",
            )
            db.add(w)
            await db.flush()
            await channel_actions.set_grants(
                db,
                actor=f.settings.actor_id,
                window_id=key,
                target_window_id=None,
                revision=0,
                tools=[ALBUMS],
                independent_browse_label=state,
            )
            if state in ("per_window", "continuous", "sealed"):
                db.add(SessionPolicyRow(subject_id=key, mode=state))
            if state in ("pending", "running", "failed", "done"):
                db.add(MemoryPurgeTombstone(id=key, subject_id=key, generation=1, state=state))
            if state == "archived":
                w.archived = True
            if state == "paused":
                w.external_tools_paused = True
    async with session_scope() as db:
        conn = (await db.connection()).sync_connection
        statements = []

        def count(*_):
            statements.append(1)

        event.listen(conn, "before_cursor_execute", count)
        try:
            choices = await group_visit.options(db, f.settings)
            assert {w.label for w in choices} == {"default", "per_window", "continuous", "done"}
            statements.clear()
            assert await group_visit.current_page(db, f.settings, choices[:1])
            one = len(statements)
            statements.clear()
            assert await group_visit.current_page(db, f.settings, choices)
            assert len(statements) == one
        finally:
            event.remove(conn, "before_cursor_execute", count)

        async with session_scope() as update:
            policy = await update.get_one(SessionPolicyRow, "group-continuous")
            policy.mode = "sealed"
            other = await update.get_one(Window, "group-default")
            other.platform_account_ref = "333771"
        assert not await group_visit.current_page(db, f.settings, choices)
        assert {w.label for w in await group_visit.options(db, f.settings)} == {
            "per_window",
            "done",
        }
    assert f.calls == []
