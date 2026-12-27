"""QQ avatar selection, approval and dispatch with synthetic OneBot responses."""

import json
from datetime import UTC, datetime

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig

from ling.capabilities.qq_catalog import observe_version
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Message, MessageAttachment
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE
from ling.kernel import channel_actions as actions
from tests.integration.test_qq_private_defaults import private_chat, save
from tests.integration.test_qq_qzone import NC, SL
from tests.integration.test_qq_snowluma_execution import IMAGE, SOURCE, as_group, witnessed
from tests.integration.test_qq_snowluma_execution import setup as setup


@pytest.mark.parametrize("vendor", ["NapCat", "SnowLuma"])
@pytest.mark.parametrize("group", [False, True])
async def test_avatar_selects_only_images_and_honors_original_ordinal(setup, vendor, group):
    run, c, calls, res, w, _, tx = setup
    sl = vendor == "SnowLuma"
    res["get_version_info"] = SL if sl else NC
    await observe_version(c, stable_instance=w.origin_instance_id)
    if group:
        as_group(w)
        res["get_group_member_info"] = {
            "group_id": 33333,
            "user_id": 11111,
            "nickname": "示例",
            "role": "owner",
        }
    await witnessed(setup)
    method = "set_group_portrait" if group else "set_qq_avatar"
    tool = "qq_" + method
    res[method] = {"result": 0} if group and not sl else None
    args = {"resource_ref": SOURCE}
    second = "https://gchat.qpic.cn/second.png"

    async def attach(ordinal, kind, url):
        async with tx() as db:
            db.add(
                MessageAttachment(
                    id=f"media-{ordinal}",
                    message_id=SOURCE,
                    actor_id=w.actor_id,
                    window_id=w.id,
                    ordinal=ordinal,
                    kind=kind,
                    platform_ref={
                        "instance": c.instance_id,
                        "receiver": "11111",
                        **({"url": url} if url else {"element_id": "74", "segment_type": "face"}),
                    },
                )
            )

    await attach(1, "audio", "https://gchat.qpic.cn/sample.amr")
    await attach(3, "emoji", None)
    assert (await run(tool, args))["status"] == "submitted"
    await attach(2, "image", second)
    assert (await run(tool, args))["status"] == "denied"
    for ordinal in (1, 3, 4, -1, False, None):
        assert (await run(tool, args | {"ordinal": ordinal}))["status"] == "denied"
    selected = args | {"ordinal": 2}
    assert (await run(tool, selected))["status"] == "submitted"
    async with tx() as db:
        (await db.get(Message, SOURCE)).retracted_at = datetime.now(UTC)
    assert (await run(tool, selected))["status"] == "denied"
    group_arg = {"group_id": 33333 if sl else "33333"} if group else {}
    assert [p for a, p in calls if a == method] == [
        group_arg | {"file": IMAGE},
        group_arg | {"file": second},
    ]


@pytest.mark.parametrize("opaque", [False, True])
async def test_avatar_checks_file_and_object_bytes_not_extension_or_reported_type(
    setup, monkeypatch, opaque
):
    from ling.capabilities.qq_execution import scope_for
    from ling.capabilities.qq_state import keybox, remember

    run, c, calls, res, w, _, tx = setup
    res["set_qq_avatar"] = None
    if opaque:
        async with tx() as db:
            ref = await remember(
                db, scope_for(c, w, "11111", "s1"), keybox(c), kind="resource", value=IMAGE
            )
    else:
        await witnessed(setup, "file")
        async with tx() as db:
            att = await db.get(MessageAttachment, "example")
            att.platform_ref = {**att.platform_ref, "url": IMAGE}
        ref = SOURCE
    args = {"resource_ref": ref}
    content = b"#!AMR\nexample"
    reads = []

    async def read(url):
        reads.append(url)
        return content, "image/png"

    monkeypatch.setattr(c, "fetch_media", read)
    assert (await run("qq_set_qq_avatar", args))["status"] == "denied"
    content = b"\x89PNG\r\n\x1a\nexample"
    if opaque:
        assert (await run("qq_set_qq_avatar", args | {"ordinal": 0}))["status"] == "denied"
    assert (await run("qq_set_qq_avatar", args))["status"] == "submitted"
    assert reads == [IMAGE, IMAGE]
    assert [p for a, p in calls if a == "set_qq_avatar"] == [{"file": IMAGE}]


async def test_operator_sees_selected_attachment_and_cannot_approve_withdrawn_picture(logged_in):
    writes = []
    tool = "qq_set_group_portrait"
    second = "https://gchat.qpic.cn/second.png"

    def respond(req):
        method = req.url.path[1:]
        if method == "get_login_info":
            data = {"user_id": 800001}
        elif method == "get_version_info":
            data = NC
        elif method == "get_group_list":
            data = [{"group_id": "33333", "group_name": "读书会"}]
        elif method == "get_group_member_info":
            data = {"group_id": 33333, "user_id": 800001, "role": "admin", "nickname": "示例"}
        else:
            writes.append((method, json.loads(req.content)))
            data = {"result": 0}
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    settings = logged_in.app.state.settings
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        connector = OneBotV11Connector(
            OneBotConfig(self_id="800001", instance_id="qa", api_base="https://synthetic.invalid"),
            http=client,
        )
        project = await private_chat(logged_in, connector)
        await save(
            logged_in, revision=0, tools=[tool, "qq_messages_current_objects", "qq_get_group_list"]
        )
        async with session_scope() as db:
            db.add(
                Message(
                    id=SOURCE,
                    window_id="qa_local_chat",
                    role="user",
                    sender_subject_id=logged_in.subject_id,
                    text="换成第二张",
                    state="completed",
                    sequence=1,
                )
            )
            await db.flush()
            db.add_all(
                [
                    IdempotencyKey(
                        id="mid", key=SOURCE, scope=PLATFORM_MESSAGE_ID_SCOPE, result_ref="456"
                    ),
                    IdempotencyKey(
                        id="origin",
                        key=SOURCE,
                        scope=ONEBOT_VIEW_SOURCE_SCOPE,
                        result_ref="800001:456::200001",
                    ),
                ]
            )
            for index, url in enumerate([IMAGE, second]):
                db.add(
                    MessageAttachment(
                        id=f"image-{index}",
                        message_id=SOURCE,
                        actor_id=settings.actor_id,
                        window_id="qa_local_chat",
                        ordinal=index,
                        kind="image",
                        platform_ref={"instance": "qa", "receiver": "800001", "url": url},
                    )
                )

        tools = await project()
        messages = json.loads(await tools["qq_messages_current_objects"][1]({}))["data"]["messages"]
        assert messages[0]["attachments"] == [{"kind": "image", "ordinal": i} for i in range(2)]
        groups = json.loads(await tools["qq_get_group_list"][1]({}))["data"]
        args = {"resource_ref": messages[0]["message_ref"], "group_ref": groups[0]["group_id_ref"]}

        async def propose(extra):
            op = json.loads(await tools[tool][1](args | extra))
            assert op["state"] == "awaiting_confirmation", op
            async with session_scope() as db:
                review = await actions.inspect_operation(db, settings, op["id"])
            assert "qpic.cn" not in str(review)
            return review

        async def confirm(op):
            return await actions.dispatch(
                settings,
                op["id"],
                lambda w: connector,
                decision="confirm",
                expected_digest=op["digest"],
                operator="operator",
            )

        ambiguous = await propose({})
        assert not ambiguous["can_confirm"]
        assert (await confirm(ambiguous))["state"] == "denied"
        chosen = await propose({"ordinal": 1})
        assert chosen["can_confirm"] and "附件序号 1" in str(chosen["objects"])
        assert not writes
        assert (await confirm(chosen))["state"] == "submitted"
        assert (await confirm(chosen))["state"] == "submitted"
        later = await propose({"ordinal": 0})
        async with session_scope() as db:
            (await db.get(Message, SOURCE)).retracted_at = datetime.now(UTC)
        assert (await confirm(later))["state"] == "denied"
        assert writes == [("set_group_portrait", {"group_id": "33333", "file": second})]
