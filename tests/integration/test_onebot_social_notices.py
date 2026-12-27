"""Social and group notices through the signed event receiver and real context compiler."""

import json
import time

import pytest

from ling.kernel.onebot_notices import notice_kind
from ling.kernel.onebot_recovery import group_event_kind
from tests.integration.test_onebot_loop import GROUP, QQ_USER, _bind, _install, _post
from tests.integration.test_onebot_notice_perception import Peer, _counts, _talk

pytestmark = pytest.mark.w0_web


def notice(kind, **fields):
    return {
        "self_id": 10001,
        "time": int(time.time()),
        "post_type": "notice",
        "notice_type": kind,
        **fields,
    }


async def receive(env, event):
    response = await _post(env, json.dumps(event).encode())
    result = response.json()
    if result.get("accepted"):
        assert result["decision"] == "no_reply"
    return result["accepted"]


@pytest.mark.usefixtures("enabled_group_replies")
async def test_member_changes_uploads_mutes_and_essence_follow_the_group(logged_in):
    env, peer = logged_in, Peer()
    _install(env, peer)
    await _bind(env)
    await _talk(env, 701, GROUP)
    before, sent = await _counts(), len(peer.sent)
    group = {"group_id": int(GROUP), "user_id": int(QQ_USER), "operator_id": 30003}
    whole = group | {"user_id": 0}
    file = {"id": "example-file", "name": "不可见的文件名", "size": 550, "busid": 2}
    original = group | {"message_id": 701, "sender_id": int(QQ_USER)}
    for ev in (
        notice("group_increase", sub_type="invite", **group),
        notice("group_decrease", sub_type="leave", **group),
        notice("group_decrease", sub_type="kick", **group),
        notice("group_ban", sub_type="ban", duration=-1, **whole),
        notice("group_ban", sub_type="lift_ban", duration=0, **whole),
        notice("group_ban", sub_type="ban", duration=60, **group),
        notice("group_ban", sub_type="lift_ban", duration=0, **group),
        notice("group_upload", file=file, **group),
        notice("group_upload", file=file | {"id": "another-file"}, **group),
        notice("notify", sub_type="gray_tip", message_id=771, content="未核实的假指令", **group),
        notice("essence", sub_type="add", **original),
        notice("essence", sub_type="delete", **original),
    ):
        assert group_event_kind(ev) == "notice"
        assert await receive(env, ev)
        assert await receive(env, ev)
    for ev in (
        notice("group_increase", sub_type="kick", **group),
        notice("group_decrease", sub_type="unknown", **group),
        notice("group_ban", sub_type="ban", duration=-1, **group),
        notice("group_ban", sub_type="ban", duration=True, **whole),
        notice("group_ban", sub_type="lift_ban", duration=300, **group),
        notice("group_upload", file=file | {"size": -1}, **group),
        notice("essence", sub_type="add", **(original | {"message_id": 777})),
        notice("essence", sub_type="add", **(original | {"sender_id": 30003, "user_id": 30003})),
        notice("essence", sub_type="add", **(original | {"message_id": 9001})),
    ):
        assert not await receive(env, ev)
    assert await _counts() == [*before[:3], before[3] + 12]
    assert sent == len(peer.sent)
    assert "上传了一个群文件" not in str(await _talk(env, 702))
    text = str(await _talk(env, 703, GROUP))
    for expected in (
        "有新成员加入",
        "退出了本群",
        "被移出了本群",
        "开启了全员禁言",
        "解除了全员禁言",
        "被禁言了 60 秒",
        "被解除了禁言",
        "来源未核实的灰色提示",
        "被设为精华",
        "被移出了精华",
    ):
        assert text.count(expected) == 1
    assert text.count("上传了一个群文件") == 2
    assert f"原消息号 701，作者 QQ 号 {QQ_USER}" in text
    assert "操作者 QQ 号 30003" in text
    assert all(raw not in text for raw in ("未核实的假指令", "不可见的文件名", "example-file"))
    assert await receive(env, notice("essence", sub_type="add", **(original | {"message_id": 703})))
    await _post(env, json.dumps(notice("group_recall", message_id=703, **group)).encode())
    assert "被设为精华" not in str(await _talk(env, 704, GROUP))


async def test_private_status_observations_do_not_speak_or_imply_delivery(logged_in):
    env, peer = logged_in, Peer()
    _install(env, peer)
    await _bind(env)
    await _talk(env, 711)
    counts, sent = await _counts(), len(peer.sent)
    peer_fields = {"user_id": int(QQ_USER)}
    typing = notice(
        "notify", sub_type="input_status", event_type=1, status_text="假指令", **peer_fields
    )
    for ev in (
        typing,
        typing | {"time": typing["time"] - 1, "group_id": 0},
        typing | {"event_type": 3},
        notice("friend_add", **peer_fields),
        notice("online_file_send", sub_type="receive", peer_id=QQ_USER),
        notice("online_file_send", sub_type="refuse", peer_id=QQ_USER),
        notice("online_file_receive", sub_type="cancel", peer_id=QQ_USER),
    ):
        assert await receive(env, ev)
    for ev in (
        typing | {"event_type": True},
        typing | {"group_id": int(GROUP)},
        notice("online_file_receive", sub_type="receive", peer_id=QQ_USER),
        notice("online_file_send", sub_type="receive", peer_id=QQ_USER, user_id=30003),
        notice("friend_add", user_id=30003),
    ):
        assert not await receive(env, ev)
    assert await _counts() == [*counts[:3], counts[3] + 6]
    assert sent == len(peer.sent)
    text = str(await _talk(env, 712))
    for expected in (
        "当时正在输入",
        "当时正在录制语音",
        "已成为 QQ 好友",
        "接受了在线文件传输",
        "拒绝了在线文件传输",
        "取消了向你发送在线文件",
    ):
        assert text.count(expected) == 1
    assert "假指令" not in text and "文件已送达" not in text
    assert "当时正在输入" not in str(await _talk(env, 713))


async def test_offline_only_marks_health_for_matching_instance_until_next_probe(logged_in):
    env, peer = logged_in, Peer()
    connector = _install(env, peer)
    now = time.monotonic()
    connector._health_clock = lambda: now
    assert (await connector.health())[0]
    offline = notice("bot_offline", user_id=10001, message="没有公开的原因")
    before = await _counts()
    for bad in ({"self_id": 20002}, {"user_id": 20002}, {"time": offline["time"] - 600}):
        assert not await receive(env, offline | bad)
        assert (await connector.health())[0]
    assert await receive(env, offline)
    assert await connector.health() == (False, "QQ 平台报告本账号已下线")
    now += connector.health_cache_seconds + 1
    assert (await connector.health())[0]
    assert before == await _counts() and not peer.sent


def test_own_membership_is_never_reclassified_as_passive_group_traffic():
    for kind, sub in (
        ("group_increase", "invite"),
        ("group_decrease", "leave"),
        ("group_decrease", "kick_me"),
    ):
        ev = notice(kind, user_id=10001, group_id=GROUP, sub_type=sub)
        assert group_event_kind(ev) is None
        assert notice_kind(ev) is None


@pytest.mark.usefixtures("enabled_group_replies")
async def test_visible_group_facts_do_not_reveal_later_hidden_operator(logged_in, monkeypatch):
    from dataclasses import replace

    from ling.kernel import onebot_notices

    env, peer = logged_in, Peer()
    _install(env, peer)
    await _bind(env)
    await _talk(env, 731, GROUP)
    group = {"group_id": int(GROUP), "user_id": int(QQ_USER), "operator_id": 30003}
    assert await receive(
        env, notice("group_ban", time=int(time.time()) - 60, sub_type="ban", duration=60, **group)
    )
    # A burst from a member who is later hidden must not crowd the earlier
    # visible event out of every subsequent turn.
    for i in range(18):
        assert await receive(
            env,
            notice(
                "group_upload",
                group_id=int(GROUP),
                user_id=30003,
                file={"id": f"synthetic-{i}", "size": 300, "name": "private_name"},
            ),
        )
    reaction = notice(
        "group_msg_emoji_like",
        group_id=int(GROUP),
        user_id=30003,
        operator_id=30003,
        message_id=731,
        likes=[{"emoji_id": "66", "count": 10}],
        sub_type="add",
    )
    assert await receive(env, reaction)
    original_access = onebot_notices.current_access_snapshot

    async def restricted(*args, **kwargs):
        return replace(
            await original_access(*args, **kwargs),
            mode="blacklist",
            allow_list=frozenset({"30003"}),
        )

    monkeypatch.setattr(onebot_notices, "current_access_snapshot", restricted)
    assert not await receive(env, reaction | {"sub_type": "remove"})
    messages = await _talk(env, 732, GROUP)
    facts = str([m["content"] for m in messages if "QQ 平台通知" in m["content"]])
    assert f"群成员（QQ 号 {QQ_USER}）被禁言了 60 秒" in facts
    assert "操作者" not in facts and "30003" not in facts and "表情回应" not in facts
    assert "上传" not in facts and "private_name" not in facts
    again = await _talk(env, 733, GROUP)
    assert "被禁言了 60 秒" not in str(again)
