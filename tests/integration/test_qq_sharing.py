"""Sharing creates visible effects only through the corresponding confirmed action."""

from datetime import UTC, datetime

import pytest

from ling.capabilities.qq_catalog import row_for
from ling.capabilities.qq_state import describe_review_refs, keybox
from ling.infra.models import IdempotencyKey, Message
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE
from ling.kernel.qq_native_witness import READER
from tests.integration.test_qq_qzone import NC
from tests.integration.test_qq_snowluma_execution import (
    IMAGE,
    SOURCE,
    as_group,
    projected,
    witnessed,
)
from tests.integration.test_qq_snowluma_execution import setup as setup
from tests.integration.test_qq_snowluma_execution import snow as snow

CARD = "qq_send_tuwen_ark"
UPLOAD = "qq_upload_forward_msg"
GET = "qq_get_forward_msg"
URL = "https://www.bilibili.com/video/example"
BASE = {"title": "示例标题", "desc": "摘要", "summary": "分享", "jump_message_ref": SOURCE}
FORWARD = {"res_id": "hidden-resource", "forward_id": "hidden-resource", "message_id": 0}
SECOND = "msg_second"


@pytest.mark.parametrize("group", [False, True])
async def test_card_uses_current_link_visible_domain_and_approved_original_image(snow, group):
    run, c, calls, res, w, _, tx = snow
    if group:
        as_group(w)
    await witnessed(snow)
    res["send_tuwen_ark"] = None
    names = CARD, UPLOAD
    specs = await projected(c, w, *names)
    assert set(names) == set(specs)
    assert all(row_for(k)["requires_confirmation"] for k in names)
    assert "jump_url" not in specs[CARD]["properties"]
    assert "destination_ref" not in specs[UPLOAD]["properties"]
    args = BASE | {"preview_image_ref": SOURCE}
    async with tx() as db:
        summary = await describe_review_refs(
            db, w, w.subject_id, args, read_port=READER, box=keybox(c)
        )
        assert "www.bilibili.com" in str(summary) and URL not in str(summary)
    for patch in (
        {"jump_url": URL},
        {"preview_url": IMAGE},
        {"link_index": 2},
        {"jump_message_ref": "msg_unknown"},
        {"group_id": 12345},
    ):
        assert (await run(CARD, args | patch))["status"] == "denied"
    r = await run(CARD, args)
    assert r["status"] == "submitted" and "own_message_ref" not in str(r)
    dest = {"group_id": 33333} if group else {"user_id": 22222}
    assert [p for a, p in calls if a == "send_tuwen_ark"] == [
        dest
        | {
            "title": "示例标题",
            "desc": "摘要",
            "summary": "分享",
            "jump_url": URL,
            "preview_url": IMAGE,
        }
    ]
    res["send_tuwen_ark"] = {"message_id": 0}
    assert (await run(CARD, BASE))["status"] == "unknown"
    res["get_version_info"] = NC
    assert (await run(CARD, BASE))["status"] == "unsupported"


async def test_link_selection_and_withdrawal(snow):
    run, _, calls, res, _, _, tx = snow
    await witnessed(snow)
    res["send_tuwen_ark"] = None
    async with tx() as db:
        m = await db.get(Message, SOURCE)
        m.text = URL + " https://example.org/other"
    assert (await run(CARD, BASE))["status"] == "denied"
    assert (await run(CARD, BASE | {"link_index": 2}))["status"] == "submitted"
    for text in (
        "http://example.org/test",
        "https://localhost/",
        "https://127.0.0.1/",
        "https://example.org/?token=secret",
        "https://example.org/#fragment",
    ):
        async with tx() as db:
            (await db.get(Message, SOURCE)).text = text
        assert (await run(CARD, BASE))["status"] == "denied"
    async with tx() as db:
        m = await db.get(Message, SOURCE)
        m.text = URL
        m.recalled_at = datetime.now(UTC)
    assert (await run(CARD, BASE))["status"] == "denied"
    assert [p["jump_url"] for a, p in calls if a == "send_tuwen_ark"] == [
        "https://example.org/other"
    ]


@pytest.mark.parametrize("group", [False, True])
async def test_upload_does_not_send_and_every_node_remains_witnessed(snow, group):
    run, _, calls, res, w, _, tx = snow
    if group:
        as_group(w)
    await witnessed(snow)
    proof = "11111:-457:33333:22222" if group else "11111:-457::22222"
    async with tx() as db:
        db.add_all(
            [
                Message(
                    id=SECOND,
                    window_id=w.id,
                    role="user",
                    sender_subject_id=w.subject_id,
                    text="第二条",
                    state="completed",
                    sequence=2,
                ),
                IdempotencyKey(
                    id="two", key=SECOND, scope=PLATFORM_MESSAGE_ID_SCOPE, result_ref="-457"
                ),
                IdempotencyKey(
                    id="two-origin", key=SECOND, scope=ONEBOT_VIEW_SOURCE_SCOPE, result_ref=proof
                ),
            ]
        )
    dest = {"group_id": 33333} if group else {}
    current = await run("qq_messages_current_objects", {})
    assert {i["platform_message_id"]: i["message_ref"] for i in current["data"]["messages"]} == {
        "-456": SOURCE,
        "-457": SECOND,
    }
    res["upload_forward_msg"] = FORWARD | dest
    args = {"source_message_refs": [SOURCE, SECOND]}
    for bad in (
        {"source_message_refs": [SOURCE, "msg_missing"]},
        args | {"message": []},
        args | {"destination_ref": SOURCE},
    ):
        assert (await run(UPLOAD, bad))["status"] == "denied"
    r = await run(UPLOAD, args)
    assert r["status"] == "succeeded" and set(r["data"]) == {"forward_ref"}
    assert "hidden-resource" not in str(r)
    assert [p for a, p in calls if a == "upload_forward_msg"] == [
        dest | {"message": [{"type": "node", "data": {"id": i}} for i in ("-456", "-457")]}
    ]
    assert not any(a in {"send_msg", "send_forward_msg", "delete_msg"} for a, _ in calls)
    res["get_forward_msg"] = {
        "messages": [
            {
                "message_id": 0,
                "sender": {"nickname": "示例"},
                "message": [{"type": "text", "data": {"text": line}}],
            }
            for line in ("第一条", "第二条")
        ]
    }
    back = await run(GET, r["data"])
    assert back["status"] == "observed" and [x["text"] for x in back["data"]["messages"]] == [
        "第一条",
        "第二条",
    ]
    assert ("get_forward_msg", {"id": "hidden-resource"}) in calls
    res["get_forward_msg"]["messages"].pop()
    assert (await run(GET, r["data"]))["status"] == "unknown"
    for bad in (
        {"res_id": "other"},
        {"group_id": 12345},
        {"message_id": False},
        {"message_id": 123},
    ):
        res["upload_forward_msg"] = FORWARD | dest | bad
        assert (await run(UPLOAD, args))["status"] == "unknown"
    async with tx() as db:
        (await db.get(Message, SECOND)).memory_hidden_at = datetime.now(UTC)
    assert (await run(GET, r["data"]))["status"] == "denied"
    assert len([1 for a, _ in calls if a == "get_forward_msg"]) == 2
