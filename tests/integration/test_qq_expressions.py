"""QQ expressions can be browsed, used and managed without exposing the native storage."""

import json
from dataclasses import replace

import pytest

from ling.capabilities.qq_catalog import observe_version
from tests.integration.test_qq_snowluma_execution import (
    IMAGE,
    SOURCE,
    as_group,
    projected,
    witnessed,
)
from tests.integration.test_qq_snowluma_execution import (
    setup as setup,
)
from tests.integration.test_qq_snowluma_execution import (
    snow as snow,
)

FACE = {"q_sid": "74", "q_des": "太阳", "is_super": False, "url": "hidden-url"}
SYMBOL = FACE | {"q_sid": "🍃", "q_des": "叶子"}


async def test_system_face_search_to_native_attachment_and_super_lookup(snow):
    run, c, calls, res, w, *_ = snow
    res.update(
        fetch_sys_faces={"packs": [{"pack_name": "自然", "emojis": [SYMBOL, FACE]}]},
        search_sys_faces={"faces": [FACE]},
        fetch_face_entity=FACE,
        fetch_super_face_id={"is_super": False},
        send_msg={"message_id": -521},
    )
    names = {
        "qq_search_sys_faces",
        "qq_fetch_super_face_id",
        "qq_fetch_sys_faces",
        "qq_fetch_face_entity",
    }
    assert set(await projected(c, w, *names)) == names
    page = (await run("qq_fetch_sys_faces", {"count": 1}))["data"]
    assert page["faces"] == [{"pack": "自然", "name": "叶子", "is_super": False, "symbol": "🍃"}]
    assert page["next_offset"] == 1
    other = (await run("qq_fetch_sys_faces", {"offset": 1}))["data"]
    assert other["faces"][0]["face_id"] == 74 and other["next_offset"] is None
    match = (await run("qq_search_sys_faces", {"query": "太阳"}))["data"]["faces"][0]
    assert match["name"] == "太阳" and "hidden-url" not in str(match)
    assert ("search_sys_faces", {"query": "太阳"}) in calls
    for action in ("qq_fetch_super_face_id", "qq_fetch_face_entity"):
        assert (await run(action, {"face_id": 74}))["status"] == "observed"
    assert (await run("qq_fetch_face_entity", {"face_id": 99}))["status"] == "unknown"
    args = {"modality": "face", "resource_ref": match["emoji_ref"]}
    assert (await run("qq_messages_send_attachment", args))["status"] == "succeeded"
    assert (
        "send_msg",
        {"user_id": 22222, "message": [{"type": "face", "data": {"id": "74"}}]},
    ) in calls


async def test_favorites_are_private_and_use_native_ids_only_from_current_account(snow):
    run, c, calls, res, w, *_ = snow
    await witnessed(snow)
    first = "hidden-resource-id"
    res.update(
        fetch_custom_face=["hidden-other", first],
        fetch_custom_face_detail=[
            {
                "emoji_id": first,
                "resId": first,
                "md5": "hidden-md5",
                "desc": "好耶",
                "url": "hidden-url",
            }
        ],
        add_custom_face={"emoji_id": first},
        delete_custom_face=None,
        modify_custom_face=None,
        move_custom_face_to_front=None,
        send_custom_face={"message_id": -111},
        get_group_list=[{"group_id": 33333, "group_name": "读书会"}],
    )
    assert (await run("qq_add_custom_face", {"resource_ref": SOURCE}))["status"] == "submitted"
    assert ("add_custom_face", {"file": IMAGE}) in calls
    listed = await run("qq_fetch_custom_face", {"offset": 1, "count": 1})
    assert "hidden-" not in json.dumps(listed)
    assert ("fetch_custom_face", {"count": 3, "return_type": "id"}) in calls
    assert (
        await run(
            "qq_move_custom_face_to_front", {"face_ref": listed["data"]["faces"][0]["face_ref"]}
        )
    )["status"] == "submitted"
    assert ("move_custom_face_to_front", {"emoji_id": first}) in calls
    described = await run("qq_fetch_custom_face_detail", {})
    assert "hidden-" not in json.dumps(described)
    item = described["data"]["faces"][0]
    assert item["description"] == "好耶"
    ref = {"face_ref": item["face_ref"]}
    assert (await run("qq_modify_custom_face", ref | {"desc": ""}))["status"] == "submitted"
    assert ("modify_custom_face", {"emoji_id": first, "desc": ""}) in calls
    assert (await run("qq_send_custom_face", ref | {"reply_ref": SOURCE}))["status"] == "succeeded"
    assert ("send_custom_face", {"user_id": 22222, "reply_to": -456, "emoji_id": first}) in calls
    dest = (await run("qq_get_group_list", {}))["data"][0]["group_id_ref"]
    assert (await run("qq_send_custom_face", ref | {"destination_ref": dest, "reply_ref": SOURCE}))[
        "status"
    ] == "denied"
    assert (await run("qq_send_custom_face", ref | {"destination_ref": dest}, "second"))[
        "status"
    ] == "succeeded"
    assert ("send_custom_face", {"group_id": 33333, "emoji_id": first}) in calls
    assert (await run("qq_delete_custom_face", ref))["status"] == "submitted"
    assert ("delete_custom_face", {"emoji_id": first}) in calls
    assert (await run("qq_delete_custom_face", {"emoji_id": first}))["status"] == "denied"
    as_group(w)
    assert not await projected(c, w, "qq_fetch_custom_face_detail", "qq_delete_custom_face")
    assert (await run("qq_delete_custom_face", ref))["status"] == "denied"


async def test_napcat_reactions_are_group_only_even_with_a_private_message_reference(setup):
    run, c, calls, _, w, *_ = setup
    await observe_version(c, stable_instance=w.origin_instance_id)
    await witnessed(setup, "emoji")
    args = {"message_ref": SOURCE, "emoji_ref": SOURCE}
    names = {"qq_set_msg_emoji_like", "qq_get_emoji_likes", "qq_fetch_emoji_like"}
    assert set(await projected(c, w, *names, "qq_messages_reply")) == {"qq_messages_reply"}
    for name in names:
        response = await run(name, args)
        assert (response["status"], response["evidence_type"]) == ("unsupported", "group_only")
    assert not {action for action, _ in calls} & {name[3:] for name in names}


async def test_napcat_group_reactions_recheck_write_setting_and_inner_receipt(setup):
    run, c, calls, res, w, *_ = setup
    await observe_version(c, stable_instance=w.origin_instance_id)
    as_group(w)
    await witnessed(setup, "emoji")
    args = {"message_ref": SOURCE, "emoji_ref": SOURCE}
    reads = {"qq_get_emoji_likes", "qq_fetch_emoji_like"}
    write = "qq_set_msg_emoji_like"
    assert set(await projected(c, w, *reads, write)) == reads | {write}
    for data, expected in (
        ({"result": 0}, "submitted"),
        ({"result": True}, "submitted"),
        ({"result": False}, "failed"),
        ({"result": 9}, "failed"),
        ({"result": 0, "ok": False}, "failed"),
        ({"result": 0, "errMsg": "private-transport-detail"}, "failed"),
        (None, "unknown"),
        ({}, "unknown"),
        ({"result": "0"}, "unknown"),
    ):
        res["set_msg_emoji_like"] = data
        before = len(calls)
        response = await run(write, args)
        assert response["status"] == expected, response
        assert "private-transport-detail" not in str(response)
        assert [p for a, p in calls[before:] if a == "set_msg_emoji_like"] == [
            {"message_id": "-456", "emoji_id": "128077"}
        ]
    c._config = replace(c._config, emoji_like_enabled=False)
    before = len(calls)
    assert (await run(write, args))["status"] == "denied"
    assert all(action != "set_msg_emoji_like" for action, _ in calls[before:])
    assert set(await projected(c, w, *reads, write)) == reads
    res["get_emoji_likes"] = {"emoji_like_list": []}
    assert (await run("qq_get_emoji_likes", args))["status"] == "observed"
    assert (
        "get_emoji_likes",
        {"message_id": "-456", "emoji_id": "128077", "group_id": "33333"},
    ) in calls


async def test_reactions_are_scoped_to_original_group_message_and_emoji(snow):
    run, c, calls, res, w, *_ = snow
    names = {"qq_fetch_emoji_like", "qq_get_msg_emoji_likes"}
    assert not await projected(c, w, *names)
    as_group(w)
    await witnessed(snow)
    assert set(await projected(c, w, *names)) == names
    res.update(
        get_msg_emoji_likes=[
            {"emoji_id": str(n), "emoji_type": 1, "count": 2, "users": [{"user_id": 22222}]}
            for n in (74, 76)
        ],
        fetch_emoji_like={
            "result": 0,
            "emojiLikesList": [{"tinyId": "22222"}],
            "cookie": "1",
            "isLastPage": False,
        },
    )
    base = {"message_ref": SOURCE}
    a, b = (await run("qq_get_msg_emoji_likes", base))["data"]["reactions"]
    args = base | {"emoji_ref": a["emoji_ref"], "count": 1}
    response = (await run("qq_fetch_emoji_like", args))["data"]
    assert "22222" not in json.dumps(response)
    assert response["users"][0]["person_ref"]
    cursor = {"cursor_ref": response["cursor_ref"]}
    assert (await run("qq_fetch_emoji_like", args | cursor | {"emoji_ref": b["emoji_ref"]}))[
        "status"
    ] == "denied"
    res["fetch_emoji_like"].update(cookie="", isLastPage=True)
    assert (await run("qq_fetch_emoji_like", args | cursor))["status"] == "observed"
    assert (
        "fetch_emoji_like",
        {"message_id": -456, "emojiId": "74", "cookie": "1", "count": 1},
    ) in calls


@pytest.mark.parametrize("key", ["emoId", "emojiId", "emoji_id"])
async def test_napcat_favorite_detail_binds_real_identity_and_reads_back_only_that_face(setup, key):
    from ling.capabilities.qq_state import describe_review_refs, keybox
    from tests.integration.test_qq_qzone import NC

    run, c, calls, res, w, _, tx = setup
    res["get_version_info"] = NC
    native = {
        "resId": "hidden-resource",
        key: 0,
        "md5": "a" * 32,
        "desc": "一朵花",
        "emoPath": "/hidden-private/local",
        "thumbPath": "/hidden-private/thumb",
        "uin": "87654321",
        "ocrWord": "hidden-private",
        "url": IMAGE + "?rkey=hidden-private",
    }
    res["fetch_custom_face_detail"] = [native]
    res["set_custom_face_desc"] = {"result": 0}
    res["delete_custom_face"] = {"result": 0}
    out = await run("qq_fetch_custom_face_detail", {"count": 10})
    assert out["status"] == "observed", out
    item = out["data"][0]
    assert item["desc"] == "一朵花" and item["resource_ref"].startswith("qr_")
    assert item["face_ref"].startswith("qr_")
    assert set(item) == {"desc", "resource_ref", "face_ref"}
    assert not any(raw in json.dumps(out) for raw in ("hidden", "87654321", "qpic.cn", "a" * 32))
    arg = {"face_ref": item["face_ref"]}
    async with tx() as db:
        review = await describe_review_refs(db, w, w.subject_id, arg, box=keybox(c))
        assert "一朵花" in str(review) and "hidden" not in str(review)
    desired = arg | {"desc": "小花"}
    res["fetch_custom_face_detail"] = [native | {"desc": "小花"}]
    actual = await run("qq_set_custom_face_desc", desired)
    assert (actual["status"], actual["evidence_type"]) == ("succeeded", "native_state_readback")
    assert (
        "set_custom_face_desc",
        {"emoji_id": "0", "res_id": "hidden-resource", "md5": "a" * 32, "desc": "小花"},
    ) in calls
    original = native | {"desc": "小花"}
    for stale in (
        [native],
        [original | {"resId": "other"}],
        [original | {key: 1}],
        [original | {"md5": "b" * 32}],
        [original, original],
        [],
    ):
        res["fetch_custom_face_detail"] = stale
        assert (await run("qq_set_custom_face_desc", desired))["status"] == "submitted"
    assert (await run("qq_delete_custom_face", arg))["status"] == "submitted"
    assert ("delete_custom_face", {"res_id": "hidden-resource", "md5": "a" * 32}) in calls
    w.id = "another"
    assert (await run("qq_set_custom_face_desc", desired))["status"] == "denied"
    assert sum(a == "set_custom_face_desc" for a, _ in calls) == 7


async def test_napcat_conflicting_or_incomplete_favorite_identity_is_not_actionable(setup):
    run, _, calls, res, *_ = setup
    native = {"resId": "resource", "emoId": 2, "md5": "f" * 32, "desc": "一朵花"}
    res["fetch_custom_face_detail"] = [
        native | bad
        for bad in [
            {"emoId": False},
            {"emoId": 2**53 + 1},
            {"emoId": "not-an-id"},
            {"emoji_id": "3"},
            {"res_id": "different"},
            {"md5": "wrong"},
            {"resId": ""},
        ]
    ]
    out = await run("qq_fetch_custom_face_detail", {"count": 10})
    assert out["status"] == "observed"
    assert "face_ref" not in str(out) and "emoji_id_ref" not in str(out)
    assert (await run("qq_delete_custom_face", {"face_ref": "resource"}))["status"] == "denied"
    assert not any(a == "delete_custom_face" for a, _ in calls)


async def test_snowluma_modified_description_requires_unique_readback_on_same_account(snow):
    run, _, calls, res, *_ = snow
    native = {"resId": "hidden-id", "emoji_id": "hidden-id", "desc": "原名"}
    res["fetch_custom_face_detail"] = [native]
    res["modify_custom_face"] = None
    out = await run("qq_fetch_custom_face_detail", {})
    arg = {"face_ref": out["data"]["faces"][0]["face_ref"], "desc": "新的描述"}
    updated = native | {"desc": arg["desc"]}
    for stale in (
        [native],
        [updated | {"resId": "other", "emoji_id": "other"}],
        [updated, updated],
    ):
        res["fetch_custom_face_detail"] = stale
        assert (await run("qq_modify_custom_face", arg))["status"] == "submitted"
    res["fetch_custom_face_detail"] = [updated]
    assert (await run("qq_modify_custom_face", arg))["status"] == "succeeded"
    res["fetch_custom_face_detail"] = [native | {"desc": ""}]
    # The upstream substitutes an empty string if the details service omits this record.
    assert (await run("qq_modify_custom_face", arg | {"desc": ""}))["status"] == "submitted"

    def rotated(_):
        res["get_login_info"] = {"user_id": 22222}
        return [updated]

    res["fetch_custom_face_detail"] = rotated
    assert (await run("qq_modify_custom_face", arg))["status"] == "unknown"
    assert sum(method == "modify_custom_face" for method, _ in calls) == 6
