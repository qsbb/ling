"""QQ expressions can be browsed, used and managed without exposing the native storage."""

import json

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
