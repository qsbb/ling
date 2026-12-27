"""End-to-end wire fixtures for the two QQ space integrations, without a live account."""

import json

import pytest

from ling.capabilities import qq_qzone, qq_snowluma
from ling.capabilities.qq_catalog import capability_specs, onebot_rows, row_for

from .test_qq_capability_execution import setup as setup  # noqa: F401

NC = {"app_name": "NapCat.Onebot", "app_version": "4.18.42", "protocol_version": "v11"}
SL = {"app_name": "SnowLuma", "app_version": "2.4.2-node", "protocol_version": "v11"}
NATIVE = {"union_id": {"ugc_id": "hidden-post", "feed_id": "hidden-key"}, "like_key": "hidden-like"}
FEED = {
    "cell_common": {"union_id": NATIVE["union_id"], "cur_like_key": "hidden-like"},
    "cell_user_info": {"user": {"nick": "夏天", "uin": "22222"}},
    "cell_summary": {"summary": [{"type": 0, "content": "公园的花开了"}]},
    "cell_future": "hidden-extra",
}
COMMENT = {
    "id": "hidden-comment",
    "like": {"id": "hidden-clike"},
    "user": {"uin": "22222", "nick": "夏天"},
    "content": [{"type": 0, "content": "真好看"}],
    "reply_attach_info": "hidden-page",
}
REPLY = {
    "id": "hidden-reply",
    "like": {"id": "hidden-rlike"},
    "user": {"uin": "33333"},
    "content": [{"type": 0, "content": "同感"}],
}


def assert_safe(observation):
    assert observation["status"] == "observed", observation
    assert "hidden-" not in json.dumps(observation)
    return observation["data"]


@pytest.mark.parametrize("version", ["4.18.42", qq_snowluma.VERSION])
async def test_complete_granted_projection_is_private_and_writes_require_review(setup, version):
    run, c, calls, res, w, *_ = setup
    c._qq_observed_version = version
    res["get_version_info"] = SL if version == qq_snowluma.VERSION else NC
    rows = [r for r in onebot_rows() if "qzone" in (r["action"] or "")]
    assert {r["action"] for r in rows} == qq_qzone.ACTIONS
    allowed = (
        set(qq_qzone.SL_TYPES)
        if version == qq_snowluma.VERSION
        else {r["action"] for r in rows if version in r["versions"]}
    )
    assert len(allowed) == (29 if version == qq_snowluma.VERSION else 28)
    grants = frozenset(r["grant_key"] for r in rows)

    def specs():
        return capability_specs(channel="onebot", grants=grants, window=w, connector=c)

    assert {row_for(spec.tool_id)["action"] for spec in specs()} == allowed
    for spec in specs():
        assert spec.requires_confirmation == (
            not spec.tool_id.startswith("qq_get_") or spec.tool_id == "qq_get_qzone_share_ark"
        )
        assert not set(spec.input_schema["properties"]) & {
            "tid",
            "target_uin",
            "feed",
            "user_id",
            "cursor",
            "reply",
            "comment",
            "images",
        }
    w.visibility = "group_scope"
    assert not specs()
    assert (await run("qq_get_qzone_feeds", {}))["status"] == "denied"
    assert not calls


@pytest.mark.parametrize("version", [NC, SL])
async def test_posts_rights_and_profile_have_explicit_audiences_and_receipts(setup, version):
    run, c, calls, res, window, _, tx = setup
    sl = version == SL
    res["get_version_info"] = version
    res["get_friend_list"] = [{"user_id": 22222, "nickname": "小夏"}]
    res["get_qzone_profile"] = {"name": "四季", "description": "记录", "uid": "hidden-user"}
    res["set_qzone_profile"] = res["set_qzone_ban"] = res["delete_qzone_msg"] = None
    res["send_qzone_msg"] = {"tid": "hidden-post", "time": 123}
    res["set_qzone_msg_right"] = {"ugc_right": 128}
    contact = assert_safe(await run("qq_get_friend_list", {}))[0]["user_id_ref"]
    assert (await run("qq_set_qzone_profile", {}))["status"] == "denied"
    assert (await run("qq_set_qzone_profile", {"name": "四季"}))["status"] == "succeeded"
    assert (await run("qq_set_qzone_profile", {"description": "新描述"}))["status"] == "submitted"
    assert assert_safe(await run("qq_get_qzone_profile", {"person_ref": contact})) == {
        "name": "四季",
        "description": "记录",
    }
    assert (await run("qq_set_qzone_ban", {"person_ref": contact, "enable": False}))[
        "status"
    ] == "submitted"
    assert calls[-1] == ("set_qzone_ban", {"user_id": 22222 if sl else "22222", "enable": False})
    for params in (
        {},
        {"ugc_right": 2},
        {"ugc_right": 16},
        {"ugc_right": 128},
        {"ugc_right": 1, "target_uins_refs": [contact]},
    ):
        assert (await run("qq_send_qzone_msg", {"content": "发布内容", **params}))[
            "status"
        ] == "denied"
    assert not any(a == "send_qzone_msg" for a, _ in calls)
    receipt = await run("qq_send_qzone_msg", {"content": "发布内容", "ugc_right": 64})
    assert receipt["status"] == "submitted" and "hidden-" not in str(receipt)
    ref = receipt["data"]["tid_ref"]
    from ling.capabilities.qq_state import describe_review_refs

    async with tx() as db:
        review = await describe_review_refs(
            db, window, window.subject_id, {"tid_ref": ref}, box=c._qq_ref_box
        )
    assert "发布内容" in str(review) and "hidden-post" not in str(review)
    assert (
        await run(
            "qq_set_qzone_msg_right",
            {"tid_ref": ref, "ugc_right": 128, "target_uins_refs": [contact]},
        )
    )["status"] == "submitted"
    assert calls[-1] == (
        "set_qzone_msg_right",
        {"tid": "hidden-post", "ugc_right": 128, "target_uins": [22222 if sl else "22222"]},
    )
    assert (await run("qq_delete_qzone_msg", {"tid_ref": ref}))["status"] == "submitted"
    assert calls[-1] == ("delete_qzone_msg", {"tid": "hidden-post"})
    res["send_qzone_msg"] = {}
    assert (await run("qq_send_qzone_msg", {"content": "仅自己", "ugc_right": 64}))[
        "status"
    ] == "unknown"


@pytest.mark.parametrize("version", [NC, SL])
async def test_timeline_to_details_comments_replies_and_likes(setup, version):
    run, _, calls, res, w, *_ = setup
    sl = version == SL
    res["get_version_info"] = version
    item = {"tid": "hidden-post", "content": "晚霞", "time": 123}
    entry = {
        **item,
        **(
            {"uin": 22222, "html": "hidden-html"}
            if sl
            else {"feed_ref": NATIVE, "user_id": "22222"}
        ),
    }
    res["get_qzone_feeds"] = {"feeds": [entry], "has_more": True, "next_cursor": "hidden-next"}
    res["get_qzone_msg_list"] = (
        {"total": 1, "msglist": [item]}
        if sl
        else {"msglist": [{**entry, "user_id": "11111"}], "has_more": False}
    )
    res["get_qzone_msg_detail"] = (
        {
            **item,
            "comments": [
                {"uin": 22222, "name": "夏天", "content": "好看", "comment_id": "hidden-comment"}
            ],
        }
        if sl
        else {**entry, "comments": [COMMENT]}
    )
    res["like_qzone"] = res["unlike_qzone"] = None
    res["comment_qzone"] = {
        "comment_id": "hidden-new",
        **(
            {"parent_comment_id": "hidden-comment", "parent_comment_uin": 22222}
            if sl
            else {"comment": {"id": "hidden-new"}}
        ),
    }
    page = assert_safe(await run("qq_get_qzone_feeds", {}))
    ref = page["feeds"][0]["feed_ref"]
    assert "tid_ref" not in page["feeds"][0]
    assert_safe(await run("qq_get_qzone_feeds", {"cursor_ref": page["cursor_ref"]}))
    assert (
        "get_qzone_feeds",
        {"cursor": "hidden-next", **({} if sl else {"format": "native"})},
    ) in calls
    mine = assert_safe(await run("qq_get_qzone_msg_list", {}))["msglist"][0]
    assert mine["own"] and mine["tid_ref"]
    detail = assert_safe(await run("qq_get_qzone_msg_detail", {"feed_ref": ref}))
    comment = detail["comments"][0]["comment_ref"]
    for action in ("like_qzone", "unlike_qzone"):
        assert (await run("qq_" + action, {"feed_ref": ref}))["status"] == "submitted"
        assert calls[-1] == (
            action,
            {"tid": "hidden-post", "target_uin": 22222, "abstime": 123}
            if sl
            else {"feed_ref": NATIVE},
        )
    args = {"feed_ref": ref, "comment_ref": comment, "content": "谢谢"}
    assert (await run("qq_comment_qzone", args))["status"] == "submitted"
    assert calls[-1] == (
        "comment_qzone",
        {
            "content": "谢谢",
            **(
                {
                    "tid": "hidden-post",
                    "target_uin": 22222,
                    "comment_id": "hidden-comment",
                    "comment_uin": 22222,
                }
                if sl
                else {"feed_ref": NATIVE, "comment": COMMENT}
            ),
        },
    )
    assert (await run("qq_comment_qzone", {**args, "feed_ref": mine["feed_ref"]}))[
        "status"
    ] == "denied"
    res["comment_qzone"] = {
        "comment_id": "other",
        "parent_comment_id": "different",
        "parent_comment_uin": 33333,
        "comment": {"id": "different"},
    }
    assert (await run("qq_comment_qzone", args))["status"] == "unknown"
    if not sl:
        refreshed = {**NATIVE, "like_key": "hidden-new-like", "cell_feed_transfer": {"new": True}}
        res["get_qzone_msg_detail"] = {
            **entry,
            "feed_ref": refreshed,
            "comments": [],
            "comment_has_more": True,
            "comment_next_cursor": "hidden-fresh",
        }
        fresh = assert_safe(await run("qq_get_qzone_msg_detail", {"feed_ref": ref}))
        res["get_qzone_comment_list"] = {
            "feed_ref": NATIVE,
            "comments": [{"comment": COMMENT, "content": "真好看"}],
            "has_more": False,
        }
        comments = assert_safe(
            await run(
                "qq_get_qzone_comment_list", {"feed_ref": ref, "cursor_ref": fresh["cursor_ref"]}
            )
        )
        assert (
            "get_qzone_comment_list",
            {"feed_ref": refreshed, "cursor": "hidden-fresh"},
        ) in calls
        res["get_qzone_comment_replies"] = {
            "feed_ref": NATIVE,
            "comment_id": COMMENT["id"],
            "replies": [{"content": "同感"}],
        }
        target = {"feed_ref": ref, "comment_ref": comments["comments"][0]["comment_ref"]}
        assert assert_safe(await run("qq_get_qzone_comment_replies", target))["replies"] == [
            {"content": "同感"}
        ]
        res["get_qzone_comment_replies"]["comment_id"] = "other"
        assert (await run("qq_get_qzone_comment_replies", target))["status"] == "unknown"
    res["get_qzone_msg_detail"] = {
        "tid": "other",
        "feed_ref": {"union_id": {"ugc_id": "other"}},
        "comments": [],
    }
    assert (await run("qq_get_qzone_msg_detail", {"feed_ref": ref}))["status"] == "unknown"
    w.id = "different-window"
    assert (await run("qq_like_qzone", {"feed_ref": ref}))["status"] == "denied"
    w.id = "w1"
    res["get_version_info"] = NC if sl else SL
    assert (await run("qq_like_qzone", {"feed_ref": ref}))["status"] == "denied"
    assert sum(a == "like_qzone" for a, _ in calls) == 1


@pytest.mark.parametrize("version", [NC, SL])
async def test_public_recommendations_keep_opaque_threads_and_pagination_separate(setup, version):
    run, _, calls, res, *_ = setup
    res["get_version_info"] = version
    flags = {"can_upvote": True, "other": "hidden-data"}
    res["get_qzone_public_capabilities"] = (
        flags if version == SL else {"results": [{"uin": "11111", "entrances": flags}]}
    )
    assert assert_safe(await run("qq_get_qzone_public_capabilities", {})) == {"can_upvote": True}
    res["get_qzone_public_feeds"] = {
        "feeds": [FEED, {"cell_common": {"union_id": {"uf_key": "hidden-two"}}}],
        "has_more": False,
    }
    a, b = assert_safe(await run("qq_get_qzone_public_feeds", {}))["feeds"]
    assert a["content"] == "公园的花开了"
    feed = {"feed_ref": a["feed_ref"]}
    res["get_qzone_public_feed_detail"] = {
        "feed": {"feed": {**FEED, "cell_comment": {"comments": [COMMENT]}}},
        "has_more": True,
        "attach_info": "hidden-cursor",
    }
    detail = assert_safe(await run("qq_get_qzone_public_feed_detail", feed))
    res["get_qzone_public_comments"] = {"cell_comment": {"comments": [COMMENT]}, "has_more": False}
    cursor = {"cursor_ref": detail["cursor_ref"]}
    assert (await run("qq_get_qzone_public_comments", {**cursor, "feed_ref": b["feed_ref"]}))[
        "status"
    ] == "denied"
    assert_safe(await run("qq_get_qzone_public_comments", {**cursor, **feed}))
    assert ("get_qzone_public_comments", {"feed": FEED, "cursor": "hidden-cursor"}) in calls
    parent = {**feed, "comment_ref": detail["comments"][0]["comment_ref"]}
    res["get_qzone_public_replies"] = {"replys": [REPLY], "has_more": False}
    replies = assert_safe(await run("qq_get_qzone_public_replies", parent))
    child = {**parent, "reply_ref": replies["replies"][0]["reply_ref"]}
    for action, params, receipt in [
        ("set_qzone_public_like", {**feed, "enable": True}, {"like": {}}),
        ("set_qzone_public_upvote", {**feed, "enable": False}, {"upvote": {}}),
        ("set_qzone_public_follow", {**feed, "enable": True}, {}),
        ("set_qzone_public_comment_like", {**child, "enable": False}, {"like": {}}),
        ("comment_qzone_public_feed", {**feed, "content": "花开了"}, {"comment": COMMENT}),
        ("reply_qzone_public_feed", {**child, "content": "好看"}, {"reply": REPLY}),
        ("forward_qzone_public_feed", {**feed, "reason": "春天"}, {}),
        ("delete_qzone_public_reply", child, {}),
        ("delete_qzone_public_comment", parent, {}),
    ]:
        res[action] = receipt
        r = await run("qq_" + action, params)
        assert r["status"] == "submitted" and "hidden-" not in str(r), (action, r)
        assert calls[-1][1]["feed"] == FEED
        if "reply_ref" in params:
            assert calls[-1][1]["reply"] == REPLY and calls[-1][1]["comment"] == COMMENT
    for params in ({**feed, "content": '[{"type":0}]'}, {"feed": FEED, "content": "文本"}):
        assert (await run("qq_comment_qzone_public_feed", params))["status"] == "denied"
    assert (await run("qq_like_qzone", feed))["status"] == "denied"
    assert (await run("qq_delete_qzone_public_reply", {**child, "feed_ref": b["feed_ref"]}))[
        "status"
    ] == "denied"
    assert sum(a == "delete_qzone_public_reply" for a, _ in calls) == 1
    res["get_qzone_public_comments"]["cell_comment"]["comments"] = [
        {**COMMENT, "replys": [REPLY, {"id": "hidden-orphan"}]}
    ]
    inline = assert_safe(await run("qq_get_qzone_public_comments", {**cursor, **feed}))["comments"][
        0
    ]

    async def respond(index):
        return await run(
            "qq_reply_qzone_public_feed",
            {
                **feed,
                "comment_ref": inline["comment_ref"],
                "reply_ref": inline["replies"][index]["reply_ref"],
                "content": "谢谢",
            },
        )

    assert (await respond(0))["status"] == "submitted"
    assert calls[-1][1]["reply"] == REPLY
    assert (await respond(1))["status"] == "denied"
    assert sum(a == "reply_qzone_public_feed" for a, _ in calls) == 2


async def test_proposal_rechecks_grants_and_repeated_approval_never_reposts(logged_in):
    import httpx
    from connectors.onebot.connector import OneBotV11Connector
    from connectors.onebot.settings import OneBotConfig

    from ling.infra.db import session_scope
    from ling.kernel import channel_actions as actions
    from tests.integration.test_qq_private_defaults import PERSONAL, private_chat, save

    writes = []

    def respond(request):
        method = request.url.path.lstrip("/")
        if method == "get_login_info":
            data = {"user_id": 800001}
        elif method == "get_version_info":
            data = SL
        elif method == "get_qzone_feeds":
            data = {
                "feeds": [{"uin": 200001, "tid": "hidden-post", "content": "门前的花开了"}],
                "has_more": False,
                "next_cursor": None,
            }
        else:
            writes.append((method, json.loads(request.content)))
            data = None
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    settings = logged_in.app.state.settings
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        connector = OneBotV11Connector(
            OneBotConfig(self_id="800001", instance_id="qa", api_base="https://synthetic.invalid"),
            http=client,
        )
        project = await private_chat(logged_in, connector)
        assert set(await project()) == PERSONAL
        granted = ["qq_get_qzone_feeds", "qq_like_qzone", "qq_unlike_qzone"]
        await save(logged_in, revision=0, tools=granted)
        tools = await project()
        assert set(tools) == set(granted)
        page = assert_safe(json.loads(await tools["qq_get_qzone_feeds"][1]({})))
        args = {"feed_ref": page["feeds"][0]["feed_ref"]}
        proposal = json.loads(await tools["qq_like_qzone"][1](args))
        assert proposal["state"] == "awaiting_confirmation" and not writes

        async def confirm(item):
            return await actions.dispatch(
                settings,
                item["id"],
                lambda w: connector,
                decision="confirm",
                expected_digest=item["digest"],
                operator="operator",
            )

        async with session_scope() as db:
            review = await actions.inspect_operation(db, settings, proposal["id"])
            assert review["can_confirm"] and "门前的花开了" in str(review["objects"])
            assert "hidden-post" not in str(review)
        assert (await confirm(proposal))["state"] == "submitted"
        assert (await confirm(proposal))["state"] == "submitted"
        revoke = json.loads(await tools["qq_unlike_qzone"][1](args))
        await save(logged_in, revision=1, tools=[])
        assert (await confirm(revoke))["state"] == "denied"
        assert writes == [("like_qzone", {"tid": "hidden-post", "target_uin": 200001})]


async def test_snowluma_home_detail_to_card_and_exact_reviewed_delivery(setup):
    from ling.capabilities.qq_state import describe_review_refs

    run, c, calls, res, w, _, tx = setup
    res["get_version_info"] = SL
    tid = "fbc112341111aaaa22220000"
    item = FEED | {
        "cell_common": {"union_id": {"feed_id": tid}, "operate_mask": 0},
        "cell_feed_transfer": "hidden-transfer",
        "cell_operation": {
            "share_outside": {
                "share_access_resource": {
                    "busi_id": "qzone_feed",
                    "resource_id": "hidden-resource",
                }
            }
        },
    }
    raw = '{ "app": "com.tencent.tuwen.lua", "config": {"token":"hidden-card"} }'
    res.update(
        get_qzone_home_feeds={"feeds": [item], "has_more": True, "next_cursor": "hidden-page"},
        get_qzone_msg_list={"msglist": [{"tid": tid, "uin": 11111, "content": "四季"}], "total": 1},
        get_qzone_feed_detail={"feed": item, "attach_info": None},
        get_qzone_share_ark={
            "ark": raw,
            "notice": "分享后所有人可见",
            "requires_confirmation": True,
        },
    )
    home = assert_safe(await run("qq_get_qzone_home_feeds", {}))
    assert home["feeds"][0]["shareable"] is True
    assert_safe(await run("qq_get_qzone_home_feeds", {"cursor_ref": home["cursor_ref"]}))
    assert ("get_qzone_home_feeds", {"cursor": "hidden-page"}) in calls
    assert (await run("qq_get_qzone_feeds", {"cursor_ref": home["cursor_ref"]}))[
        "status"
    ] == "denied"
    post = assert_safe(await run("qq_get_qzone_msg_list", {}))["msglist"][0]
    for kind in ("feed_ref", "tid_ref"):
        detail = assert_safe(await run("qq_get_qzone_feed_detail", {kind: post[kind]}))
        assert detail["shareable"] and "公园" in detail["content"]
        assert ("get_qzone_feed_detail", {"tid": tid}) in calls
    assert (await run("qq_get_qzone_share_ark", {"feed_ref": post["feed_ref"]}))[
        "status"
    ] == "denied"
    prepared = await run("qq_get_qzone_share_ark", {"feed_ref": detail["feed_ref"]})
    assert prepared["status"] == "succeeded" and "hidden-" not in json.dumps(prepared)
    assert ("get_qzone_share_ark", {"feed": item}) in calls
    assert not any(k == "send_msg" for k, _ in calls)
    ready = assert_safe(await run("qq_get_qzone_home_feeds", {}))["feeds"][0]
    ref = prepared["data"]["card_ref"]
    assert ready["card_ref"] == ref and "所有人可见" in ready["share_notice"]
    assert sum(k == "get_qzone_share_ark" for k, _ in calls) == 1
    args = {"modality": "card", "resource_ref": ref}
    async with tx() as db:
        preview = str(await describe_review_refs(db, w, "s1", args, box=c._qq_ref_box))
        assert "所有人可见" in preview and "公园" in preview and "hidden-" not in preview
    w.id = "other"
    assert (await run("qq_messages_send_attachment", args))["status"] == "denied"
    w.id = "w1"
    res["get_version_info"] = NC
    assert (await run("qq_messages_send_attachment", args))["status"] == "denied"
    assert (await run("qq_get_qzone_home_feeds", {}))["status"] == "unsupported"
    res.update(get_version_info=SL, send_msg={"message_id": -162})
    assert (await run("qq_messages_send_attachment", args))["status"] == "succeeded"
    assert [d for k, d in calls if k == "send_msg"] == [
        {"user_id": 22222, "message": [{"type": "json", "data": {"data": raw}}]}
    ]


async def test_snowluma_share_rejects_restricted_feed_and_invalid_card(setup):
    run, _, calls, res, _, *_ = setup
    res["get_version_info"] = SL
    item = FEED | {
        "cell_feed_transfer": "hidden",
        "cell_operation": {
            "share_outside": {"share_access_resource": {"busi_id": "b", "resource_id": "r"}}
        },
    }
    masked = item | {"cell_common": item["cell_common"] | {"operate_mask": 1 << 17}}
    res["get_qzone_public_feeds"] = {"feeds": [masked, item], "has_more": False}
    masked_ref, allowed_ref = assert_safe(await run("qq_get_qzone_public_feeds", {}))["feeds"]
    assert not masked_ref["shareable"] and allowed_ref["shareable"]
    assert (await run("qq_get_qzone_share_ark", {"feed_ref": masked_ref["feed_ref"]}))[
        "status"
    ] == "denied"
    assert not any(k == "get_qzone_share_ark" for k, _ in calls)
    raw = json.dumps({"app": "com.tencent.tuwen.lua"})
    for bad in (
        {"ark": raw, "notice": None, "requires_confirmation": True},
        {"ark": "{}", "notice": None, "requires_confirmation": False},
        {"ark": raw, "notice": "https://invalid.example/private", "requires_confirmation": True},
    ):
        res["get_qzone_share_ark"] = bad
        result = await run("qq_get_qzone_share_ark", {"feed_ref": allowed_ref["feed_ref"]})
        assert result["status"] == "unknown" and "data" not in result
    res["get_qzone_msg_list"] = {"msglist": [{"tid": "f" * 24, "uin": 11111}], "total": 1}
    post = assert_safe(await run("qq_get_qzone_msg_list", {}))["msglist"][0]
    res["get_qzone_feed_detail"] = {"feed": item, "attach_info": None}
    assert (await run("qq_get_qzone_feed_detail", {"feed_ref": post["feed_ref"]}))[
        "status"
    ] == "unknown"
