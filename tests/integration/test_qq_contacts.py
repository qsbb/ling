"""Contact grants, typed one-use invitations and cross-provider boundaries."""

import time

import pytest

from ling.capabilities import qq_events
from tests.integration.test_qq_qzone import NC, SL
from tests.integration.test_qq_snowluma_execution import (
    as_group,
    projected,
)
from tests.integration.test_qq_snowluma_execution import (
    setup as setup,
)
from tests.integration.test_qq_snowluma_execution import (
    snow as snow,
)


@pytest.mark.parametrize("version", [NC, SL])
async def test_like_visitors_require_a_distinct_grant_and_can_only_be_liked(setup, version):
    run, c, calls, res, w, *_ = setup
    from ling.capabilities.qq_catalog import observe_version

    res.update(
        get_version_info=version,
        send_like=None,
        get_profile_like={
            "uid": "hidden-owner",
            "time": 1,
            "favoriteInfo": {"total_count": 10, "today_count": 1},
            "voteInfo": {
                "total_count": 30,
                "new_count": 4,
                "userInfos": [
                    {
                        "uin": 45678,
                        "uid": "hidden-native",
                        "nick": "青叶",
                        "count": 4,
                        "latestTime": 15,
                        "age": 24,
                    },
                    {"uin": 0, "nick": "不确定的来源"},
                ],
            },
        },
    )
    await observe_version(c, refresh=True)
    assert "qq_profile_like_people" not in await projected(c, w, "qq_get_profile_like")
    assert "青叶" not in str(await run("qq_get_profile_like", {}))
    assert "qq_profile_like_people" in await projected(c, w, "qq_profile_like_people")
    assert (await run("qq_profile_like_people", {"user_id": 22222}))["status"] == "denied"
    result = await run("qq_profile_like_people", {"count": 10, "start": 2})
    assert result["status"] == "observed" and result["data"]["incomplete"]
    assert all(s not in str(result) for s in ("hidden-", "45678", "不确定", "age"))
    visitor = result["data"]["visitors"][0]
    assert visitor["nickname"] == "青叶" and visitor["count"] == 4
    person = {"person_ref": visitor["person_ref"]}
    assert (await run("qq_send_like", person))["status"] == "submitted"
    assert [str(p["user_id"]) for a, p in calls if a == "send_like"] == ["45678"]
    assert (await run("qq_send_msg", {"destination_ref": visitor["person_ref"], "text": "示例"}))[
        "status"
    ] == "denied"
    assert (await run("qq_delete_friend", person))["status"] == "denied"
    as_group(w)
    assert not await projected(c, w, "qq_profile_like_people", "qq_get_profile_like")
    assert (await run("qq_profile_like_people", {}))["status"] == "denied"


async def test_private_book_grouping_and_scoped_contact_views(snow):
    run, c, calls, res, w, *_ = snow
    friend = {"user_id": 55555, "nickname": "清风", "phone_num": "hidden-phone"}
    source = {"categoryId": 0, "categoryName": "默认", "buddyList": [friend]}
    dest = {"categoryId": 3, "categoryName": "同学", "buddyList": []}
    res.update(
        get_friends_with_category=[source, dest],
        set_friends_category=None,
        _get_friend_dress={
            "target_uin": "55555",
            "items": [{"kind": "挂件", "name": "太阳", "preview_url": "hidden"}],
        },
        get_unidirectional_friend_list=[{"uint64_uin": "99999", "extra": "hidden"}],
        get_online_clients={
            "clients": [{"device_name": "示例设备", "device_kind": "电脑", "other": "hidden"}]
        },
        translate_en2zh={"words": ["早上好"]},
        get_collection_list={
            "errCode": 0,
            "collectionSearchList": {
                "collectionItemList": [
                    {
                        "summary": {"textSummary": {"text": "日记", "path": "hidden"}},
                        "shareUrl": "hidden",
                    }
                ]
            },
        },
    )
    book = (await run("qq_get_friends_with_category", {}))["data"]
    assert "hidden" not in str(book)
    person = book[0]["buddyList"][0]["user_id_ref"]
    args = {"person_ref": person, "category_ref": book[1]["category_ref"]}
    source["buddyList"], dest["buddyList"] = [], [friend]
    assert (await run("qq_set_friends_category", args))["status"] == "succeeded"
    assert ("set_friends_category", {"uin": 55555, "categoryId": 3}) in calls
    source["buddyList"] = [friend]
    assert (await run("qq_set_friends_category", args))["status"] == "submitted"
    dress = await run("qq_get_friend_dress", {"person_ref": person})
    assert dress["data"]["items"] == [{"name": "太阳", "kind": "挂件"}]
    res["_get_friend_dress"]["target_uin"] = "55556"
    assert (await run("qq_get_friend_dress", {"person_ref": person}))["status"] == "unknown"
    one_way = (await run("qq_get_unidirectional_friend_list", {}))["data"][0]
    assert (await run("qq_set_friends_category", args | {"person_ref": one_way["person_ref"]}))[
        "status"
    ] == "denied"
    assert (await run("qq_translate_en2zh", {"words": ["Hello"]}))["data"] == {"words": ["早上好"]}
    assert (await run("qq_translate_en2zh", {"words": ["Hello", "World"]}))["status"] == "unknown"
    for tool in ("qq_get_collection_list", "qq_get_online_clients"):
        output = await run(tool, {})
        assert output["status"] == "observed" and "hidden" not in str(output)
    as_group(w)
    assert not await projected(
        c,
        w,
        "qq_set_friends_category",
        "qq_get_friends_with_category",
        "qq_get_collection_list",
        "qq_get_online_clients",
    )


async def test_snowluma_inbox_cannot_substitute_flag_subtype_or_applicant(snow):
    run, c, calls, res, _, app, _ = snow
    event = {"post_type": "request", "self_id": 11111, "user_id": 22222, "time": int(time.time())}
    for kind in ("add", "invite", "friend"):
        group = (
            {"request_type": "group", "sub_type": kind, "group_id": 33333}
            if kind != "friend"
            else {"request_type": "friend"}
        )
        assert (
            await qq_events.observe_event(
                app=app,
                connector=c,
                payload=event | group | {"flag": "hidden-" + kind},
                instance=("onebot", "default"),
                transport_verified=True,
            )
        )["accepted"]
    res.update(
        get_group_system_msg=[
            {
                "group_id": 33333,
                "group_name": "夏天",
                "requester_nick": "青禾",
                "checked": False,
                "flag": "hidden-list",
            }
        ],
        set_group_add_request=None,
        set_friend_add_request=None,
        get_group_member_info={"user_id": 11111, "group_id": 33333, "role": "member"},
    )
    inbox = await run("qq_membership_list_requests", {})
    assert "hidden" not in str(inbox)
    handles = {
        r["request_type"]: {"request_ref": r["request_ref"], "approve": False}
        for r in inbox["data"]["authenticated_requests"]
    }
    assert (await run("qq_membership_review_applicant", handles["invite"]))["status"] == "denied"
    assert (await run("qq_membership_review_applicant", handles["add"]))["status"] == "denied"
    res["get_group_member_info"]["role"] = "admin"
    for kind, tool in (
        ("invite", "qq_membership_respond_invite"),
        ("add", "qq_membership_review_applicant"),
        ("friend", "qq_contacts_respond_request"),
    ):
        assert (await run(tool, handles[kind], kind))["status"] == "submitted"
        assert (await run(tool, handles[kind], kind + "2"))["status"] == "denied"
    assert [p for name, p in calls if name == "set_group_add_request"] == [
        {"flag": "hidden-invite", "sub_type": "invite", "approve": False},
        {"flag": "hidden-add", "sub_type": "add", "approve": False},
    ]
    assert [p for name, p in calls if name == "set_friend_add_request"] == [
        {"flag": "hidden-friend", "approve": False}
    ]


async def test_suspicious_request_requires_same_live_request_and_actual_approval_semantics(snow):
    run, c, calls, res, w, *_ = snow
    pending = {"uid": "hidden-uid", "nick": "甲", "user_id": 88888, "reqTime": 101}
    res.update(get_doubt_friends_add_request=[pending], set_doubt_friends_add_request=None)
    tool = "qq_contacts_review_doubt"
    assert set(await projected(c, w, tool, "qq_set_doubt_friends_add_request")) == {tool}
    observed = await run("qq_get_doubt_friends_add_request", {})
    assert "hidden" not in str(observed)
    req = observed["data"]["requests"][0]["request_ref"]
    args = {"request_ref": req, "approve": False}
    res["get_version_info"] = NC
    assert (await run(tool, args))["status"] == "unsupported"
    res["get_version_info"] = SL
    pending["reqTime"] = 102
    assert (await run(tool, args))["status"] == "denied"
    fresh = (await run("qq_get_doubt_friends_add_request", {}))["data"]["requests"][0][
        "request_ref"
    ]
    assert fresh != req
    assert (await run(tool, args | {"request_ref": fresh}))["status"] == "submitted"
    assert (await run("qq_get_doubt_friends_add_request", {}))["data"]["requests"] == []
    assert [p for name, p in calls if name == "set_doubt_friends_add_request"] == [
        {"flag": "hidden-uid", "approve": False}
    ]


@pytest.mark.parametrize(
    "owner,profile_id,profile_uid,rotated,expected",
    [
        ("u_friend", 44444, "u_friend", False, "observed"),
        ("u_myself", 44444, "u_friend", False, "unknown"),
        ("u_friend", 55555, "u_friend", False, "unknown"),
        ("u_friend", None, None, False, "unknown"),
        ("", 44444, "", False, "unknown"),
        ("u_friend", 44444, "u_friend", True, "denied"),
    ],
)
async def test_napcat_never_attributes_own_like_counts_to_unresolved_contact(
    setup, owner, profile_id, profile_uid, rotated, expected
):
    run, _, calls, res, *_ = setup
    res.update(
        get_version_info=NC,
        get_friend_list=[{"user_id": 44444, "nickname": "白云"}],
        get_profile_like={"uid": owner, "voteInfo": {"total_count": 113}},
    )

    def checked_profile(params):
        import httpx

        assert params == {"user_id": "44444", "no_cache": True}
        if profile_id is None:
            raise httpx.ReadTimeout("synthetic")
        if rotated:
            res["get_login_info"] = {"user_id": 98765}
        return {"user_id": profile_id, "uid": profile_uid, "nickname": "private_name"}

    res["get_stranger_info"] = checked_profile
    friend = (await run("qq_get_friend_list", {}))["data"][0]["user_id_ref"]
    own = await run("qq_get_profile_like", {})
    assert own["status"] == "observed"
    assert all(a != "get_stranger_info" for a, _ in calls)
    result = await run("qq_get_profile_like", {"person_ref": friend})
    assert result["status"] == expected
    if expected == "observed":
        assert result["data"] == {"voteInfo": {"total_count": 113}}
    else:
        assert "data" not in result
    assert all(s not in str(result) for s in ("u_friend", "u_myself", "private_name"))


@pytest.mark.parametrize("version", [NC, SL])
async def test_private_profile_grants_separate_totals_visitors_and_reviewed_return_like(
    logged_in, version
):
    import json

    import httpx
    from connectors.onebot.connector import OneBotV11Connector
    from connectors.onebot.settings import OneBotConfig

    from ling.infra.db import session_scope
    from ling.kernel import channel_actions as actions
    from tests.integration.test_qq_private_defaults import private_chat, save

    settings = logged_in.app.state.settings
    writes = []
    nickname = "小溪"
    stats, visitors, like, profile = (
        "qq_get_profile_like",
        "qq_profile_like_people",
        "qq_send_like",
        "qq_set_qq_profile",
    )

    def receive(request):
        nonlocal nickname
        method = request.url.path[1:]
        data = {
            "get_login_info": {"user_id": 800001},
            "get_version_info": version,
            "get_profile_like": {
                "uid": "hidden-owner",
                "time": 1,
                "favoriteInfo": {"total_count": 10, "today_count": 1},
                "voteInfo": {
                    "total_count": 30,
                    "new_count": 4,
                    "userInfos": [
                        {
                            "uin": 45678,
                            "uid": "hidden-native",
                            "nick": "青叶",
                            "count": 4,
                            "latestTime": 15,
                        }
                    ],
                },
            },
            "get_stranger_info": {"user_id": 800001, "nickname": nickname, "long_nick": ""},
            "set_qq_profile": None if version == SL else {"result": 0},
            "send_like": None,
        }[method]
        if method in {"set_qq_profile", "send_like"}:
            params = json.loads(request.content)
            writes.append((method, params))
            if method == "set_qq_profile":
                nickname = params["nickname"]
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        connector = OneBotV11Connector(
            OneBotConfig(self_id="800001", instance_id="qa", api_base="https://synthetic.invalid"),
            http=client,
        )
        project = await private_chat(logged_in, connector)
        await save(logged_in, revision=0, tools=[stats, profile])
        tools = await project()
        assert set(tools) == {stats, profile}
        totals = json.loads(await tools[stats][1]({}))
        assert totals["data"]["favoriteInfo"]["total_count"] == 10
        assert not any(word in str(totals) for word in ("hidden-", "45678", "青叶"))
        renamed = json.loads(await tools[profile][1]({"nickname": "山茶"}))
        assert renamed["state"] == "succeeded", renamed
        assert writes == [("set_qq_profile", {"nickname": "山茶"})]

        await save(logged_in, revision=1, tools=[visitors, like])
        tools = await project()
        assert set(tools) == {visitors, like}
        listing = json.loads(await tools[visitors][1]({}))
        visitor = listing["data"]["visitors"][0]
        assert visitor["nickname"] == "青叶" and "45678" not in str(listing)
        args = {"person_ref": visitor["person_ref"], "times": 3}
        offer = json.loads(await tools[like][1](args))
        assert offer["state"] == "awaiting_confirmation" and len(writes) == 1
        async with session_scope() as db:
            review = await actions.inspect_operation(db, settings, offer["id"])
            assert review["can_confirm"] and "45678" in str(review["objects"])
            assert "hidden-" not in str(review)

        async def confirm(item):
            return await actions.dispatch(
                settings,
                item["id"],
                lambda w: connector,
                decision="confirm",
                expected_digest=item["digest"],
                operator="operator",
            )

        assert (await confirm(offer))["state"] == "submitted"
        assert (await confirm(offer))["state"] == "submitted"
        more = json.loads(await tools[like][1](args | {"times": 1}))
        await save(logged_in, revision=2, tools=[stats])
        assert (await confirm(more))["state"] == "denied"
        assert writes[1:] == [
            ("send_like", {"user_id": 45678 if version == SL else "45678", "times": 3})
        ]
