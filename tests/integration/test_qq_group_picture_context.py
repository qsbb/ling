"""Bound OneBot group, real reverse socket and dialogue adapter, synthetic media and replies."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
import websockets
from connectors.onebot.ws_server import OneBotWsServer
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import (
    MediaEvidenceRow,
    Message,
    MessageAttachment,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    Window,
    WindowContext,
)
from ling.kernel.qq_forward_continuity import recent_reads
from tests.integration.test_onebot_fresh_fixture import _bind
from tests.integration.test_onebot_loop import _grant_inbound
from tests.integration.test_onebot_private_pictures import PNG, pic
from tests.integration.test_onebot_recovery import GROUP, RECEIVER, SENDER, _connector, _message
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _publish
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web
LISTEN = "<<<LISTEN/>>>"
REPLY = "<<<REPLY>>>这把伞是蓝色的。<<<REPLY/>>>"
BLUE = "蓝色雨伞上有一颗星。"


def _answer(text):
    return ({"content": text}, "stop")


def _open(mid, number):
    return ({"tool_calls": [{
        "index": 0, "id": f"look_{mid}_{number}", "type": "function", "function": {
            "name": "qq_open",
            "arguments": json.dumps({"message_id": str(mid), "item_number": number}),
        },
    }]}, "tool_calls")


@pytest.fixture
async def group(logged_in, endpoint, monkeypatch, enabled_group_replies, request):
    env = logged_in
    await _bind_model(env, enabled=False, context_window=getattr(request, "param", None))
    await _publish(env, await _draft(env, {
        "test_mode": False,
        "profiles": [
            {"profile": key, "provider_id": "fixture", "model_id": "fixture-chat"}
            for key in ("dialogue.fast", "dialogue.group", "memory.extract", "perception.vision")
        ],
        "dialogue": {"inbound_merge_enabled": False, "group_attention_deferred": False},
    }))
    await _grant_inbound(env)
    sent, fetched = [], []
    fetching, release = asyncio.Event(), asyncio.Event()
    release.set()

    async def platform(request):
        action = request.url.path.rsplit("/", 1)[-1]
        if action == "send_group_msg":
            sent.append(json.loads(request.content))
        data = {"user_id": int(RECEIVER)} if action == "get_login_info" else {"message_id": 91234}
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    async def fetch(ref):
        fetched.append(ref)
        fetching.set()
        await asyncio.wait_for(release.wait(), 15)
        return PNG, "image/png"

    async with httpx.AsyncClient(transport=httpx.MockTransport(platform)) as http:
        connector = _connector(env, http)
        monkeypatch.setattr(connector, "fetch_media", fetch)
        assert await _bind(env, 0) == 1
        server = OneBotWsServer(
            host="127.0.0.1", port=0, token="offline", app=env.app, connector=connector,
            trusted_instance_key=("onebot", "default"),
        )
        done = asyncio.Queue()
        handle = server.handle_raw

        async def observe(*args, **kwargs):
            result = await handle(*args, **kwargs)
            done.put_nowait(result)
            return result

        monkeypatch.setattr(server, "handle_raw", observe)
        await server.start()
        try:
            port = server._server.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{port}", additional_headers={
                "Authorization": "Bearer offline", "X-Self-ID": RECEIVER,
            }) as socket:
                async def send(mid, parts, *, sender=SENDER, room=GROUP):
                    await socket.send(json.dumps({
                        **_message(mid, "", group=room), "time": int(time.time()),
                        "user_id": sender, "message": parts,
                    }))

                async def post(mid, parts, *steps, **kwargs):
                    endpoint.requests.clear()
                    endpoint.script[:] = [*steps, _answer("null")]
                    await send(mid, parts, **kwargs)
                    result = await asyncio.wait_for(done.get(), timeout=30)
                    assert result and result["accepted"], result
                    return result

                yield SimpleNamespace(
                    post=post, sent=sent, fetched=fetched, calls=endpoint.requests,
                    send=send, fetching=fetching, release=release, done=done,
                )
        finally:
            await server.stop()


@pytest.mark.parametrize("choice", [LISTEN, "<<<SILENCE/>>>", REPLY])
async def test_bound_group_read_is_independent_of_speaking(group, choice):
    outcome = await group.post(21437, [pic()], _open(21437, 1), _answer(BLUE), _answer(choice))
    assert group.fetched == ["photo.png"]
    decisions = group.calls[2]["messages"]
    assert decisions[-1]["role"] == "tool" and BLUE in decisions[-1]["content"]
    assert any("<<<SILENCE/>>>" in m["content"] and "<<<LISTEN/>>>" in m["content"]
               for m in decisions if m["role"] == "system")
    assert outcome["delivered"] is (choice == REPLY)
    assert outcome["decision"] == ("reply" if choice == REPLY else "silence")
    assert len(group.sent) == int(choice == REPLY)
    if group.sent:
        assert "这把伞是蓝色的" in json.dumps(group.sent, ensure_ascii=False)

    async with session_scope() as db:
        attachment = (await db.scalars(select(MessageAttachment))).one()
        window = await db.get_one(Window, attachment.window_id)
        assert window.platform_account_ref is None
        ctx = await db.scalar(select(WindowContext).where(WindowContext.window_id == window.id))
        assert ctx and ctx.read_observations
        [note] = ctx.read_observations
        assert (note["message_id"], note["attachment_id"], note["platform_id"]) == (
            attachment.message_id, attachment.id, "21437",
        )
        assert BLUE not in str(note)
        if choice == REPLY:
            reply = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
            assert {f"message:{attachment.message_id}", f"media:{attachment.evidence_id}"} <= set(
                reply.context_sources or ()
            )


async def test_read_requires_the_current_group_receipt_and_receiver(group):
    await group.post(21437, [pic()], _open(21437, 1), _answer(BLUE), _answer(LISTEN))
    async with session_scope() as db:
        source = (await db.scalars(select(Message).where(Message.role == "user"))).one()
        window = await db.get_one(Window, source.window_id)
        binding = (await db.scalars(select(OneBotRecoveryReceiver))).one()
        receipt = (await db.scalars(select(OneBotRecoveryInput))).one()
        evidence = (await db.scalars(select(MediaEvidenceRow))).one()
        ctx = await db.scalar(select(WindowContext).where(WindowContext.window_id == window.id))

        async def reads():
            await db.flush()
            return await recent_reads(
                db, window=window, subject_id=source.sender_subject_id, context=ctx,
                history_message_ids={source.id}, history_turn_ids=set(),
            )

        from ling.domains.media.service import MediaEvidenceService

        async def descriptions():
            await db.flush()
            return await MediaEvidenceService(db, actor_id=window.actor_id).described_in_window(window_id=window.id)

        [read] = await reads()
        [description] = await descriptions()
        assert BLUE in description.description
        item = (await db.scalars(select(MessageAttachment))).one()
        assert BLUE in read.body
        for row, key, invalid in (
            (binding, "account_digest", "f" * 64),
            (binding, "epoch", binding.epoch + 1),
            (receipt, "platform_id", "21438"),
            (evidence, "source_event_id", f"{RECEIVER}:21438"),
            (evidence, "media_ref", "other-photo.png"),
            (item, "platform_ref", {**item.platform_ref, "instance": "different"}),
            (item, "platform_ref", {**item.platform_ref, "receiver": "88801"}),
            (source, "memory_hidden_at", source.created_at),
            (source, "retracted_at", source.created_at),
            (window, "platform_account_ref", "100200300"),
        ):
            original = getattr(row, key)
            setattr(row, key, invalid)
            assert not await reads(), key
            assert not await descriptions(), key
            setattr(row, key, original)
            assert await reads(), key
            assert await descriptions(), key
        ctx.read_observations = [{**ctx.read_observations[0], "platform_id": "21439"}]
        assert not await reads()
        window.platform_account_ref = RECEIVER
        assert not await reads()


def _screen(messages):
    opening = '<external_data kind="qq_viewport" untrusted="true">'
    [text] = [m["content"] for m in messages if opening in m["content"]]
    return json.loads(text.split(opening, 1)[1].split("</external_data>", 1)[0])["messages"]


@pytest.mark.parametrize(("kind", "segment", "field"), [
    ("video", "video", "visual_inference"), ("audio", "record", "audio_inference"),
])
async def test_group_media_stays_on_its_own_visible_bubble(group, monkeypatch, kind, segment, field):
    from ling.infra.models import Subject
    from ling.kernel.qq_viewport import QQViewport

    initialize = QQViewport.__init__

    def two_bubbles(self, *args, **kwargs):
        initialize(self, *args, **{**kwargs, "page_size": 2})

    monkeypatch.setattr(QQViewport, "__init__", two_bubbles)
    await group.post(21437, [{"type": segment, "data": {"file": "clip.mp4" if kind == "video" else "clip.silk"}}],
                     _answer(LISTEN))
    async with session_scope() as db:
        evidence = (await db.scalars(select(MediaEvidenceRow))).one()
        assert evidence.kind == kind
        evidence.description, evidence.description_origin = "测试录制材料里的木鱼声", "model_inference"
        evidence.describe_failed_at = None
        (await db.get_one(Subject, evidence.subject_id)).display_name = "其他窗口的全局名字"
    await group.post(21438, "接着说", _answer(LISTEN), sender=SENDER + 1)
    request = group.calls[0]["messages"]
    bubble = next(m for m in _screen(request) if m["message_id"] == "21437")
    assert bubble["attachments"][0][field] == "测试录制材料里的木鱼声"
    assert "其他窗口的全局名字" not in str(request)
    assert bubble["sender_account"] == str(SENDER)
    assert str(request).count("测试录制材料里的木鱼声") == 1
    await group.post(21439, "新一页", _answer(LISTEN), sender=SENDER + 1)
    request = group.calls[0]["messages"]
    assert all(m["message_id"] != "21437" for m in _screen(request))
    assert "测试录制材料里的木鱼声" not in str(request)
    if kind == "video":
        from ling.domains.media.video import short_ref_for

        async with session_scope() as db:
            hidden = (await db.scalars(select(MediaEvidenceRow))).one()
            hidden.description, hidden.description_origin = None, None
            marker = short_ref_for(hidden.id)
        await group.post(21440, "现在看什么？", _answer(LISTEN), sender=SENDER + 1)
        assert marker not in str(group.calls[0]["messages"])


@pytest.mark.parametrize("loss", ["retracted_at", "memory_hidden_at", "recalled_at", "recovery_record_only"])
async def test_channel_attachment_without_a_turn_cannot_survive_its_source(group, loss):
    from ling.domains.media.service import MediaEvidenceService

    await group.post(21437, [pic()], _answer(LISTEN))
    async with session_scope() as db:
        attachment = (await db.scalars(select(MessageAttachment))).one()
        evidence = await db.get_one(MediaEvidenceRow, attachment.evidence_id)
        original = await db.get_one(Message, attachment.message_id)
        original.turn_id = None
        evidence.source_event_id = f"{RECEIVER}:21437"
        evidence.description, evidence.description_origin = BLUE, "model_inference"
        service = MediaEvidenceService(db, actor_id=attachment.actor_id)
        await db.flush()
        assert await service.described_in_window(window_id=original.window_id)
        setattr(original, loss, True if loss == "recovery_record_only" else original.created_at)
        await db.flush()
        assert not await service.described_in_window(window_id=original.window_id)
        assert not await service.get(evidence.id, window_id=original.window_id, require_authorization=True)


async def test_album_stays_with_original_sender_and_numbers_after_listening(group):
    await group.post(21436, "前面说的是雨具。", _answer(LISTEN), sender=SENDER + 1)
    descriptions = [BLUE, "白色雨衣。", "黑色胶鞋。", "粉色小伞。"]
    steps = [step for n in (3, 1, 4, 2)
             for step in (_open(21437, n), _answer(descriptions[n - 1]))]
    await group.post(21437, [pic(f"{i}.png") for i in range(1, 6)], *steps, _answer(LISTEN))
    before, photo = _screen(group.calls[0]["messages"])
    assert "雨具" in before["text"] and before["sender_account"] != photo["sender_account"]
    assert all("visual_inference" not in item for item in photo["attachments"])
    decision = group.calls[8]["messages"]
    tools = [json.loads(json.loads(m["content"])["data"]) for m in decision if m["role"] == "tool"]
    assert len(tools) == 4
    await group.post(21438, "第一张和第四张有什么不同？", _answer(LISTEN), sender=SENDER + 1)
    follow = group.calls[0]["messages"]
    first, album, last = _screen(follow)
    assert [m["message_id"] for m in (first, album, last)] == ["21436", "21437", "21438"]
    assert first["sender_account"] == last["sender_account"] != album["sender_account"]
    assert "雨具" in first["text"] and "第四张" in last["text"]
    assert [(a["number"], a.get("visual_inference")) for a in album["attachments"]] == list(
        enumerate([*descriptions, None], 1)
    )
    assert all(json.dumps(follow, ensure_ascii=False).count(d) == 1 for d in descriptions)
    for item, n in zip(tools, (3, 1, 4, 2), strict=True):
        assert (item["message_id"], item["item_number"]) == ("21437", n)
        assert descriptions[n - 1] in item["body"]
    assert "发送人、引用和前后话题" in str(decision) and "仍可旁听或静默" in str(decision)
    assert group.fetched == ["3.png", "1.png", "4.png", "2.png"]
    assert not group.sent


@pytest.mark.parametrize("choice", [LISTEN, REPLY])
async def test_quoted_picture_allows_listening_when_mentioned_and_records_reply_sources(group, choice):
    await group.post(21437, [pic()], _open(21437, 1), _answer(BLUE), _answer(LISTEN))
    result = await group.post(21438, [
        {"type": "reply", "data": {"id": "21437"}},
        {"type": "at", "data": {"qq": RECEIVER}},
        {"type": "text", "data": {"text": "这把伞是什么颜色？"}},
    ], _answer(choice), sender=SENDER + 1)
    messages = group.calls[0]["messages"]
    photo, question = _screen(messages)
    assert question["quote_message_id"] == photo["message_id"] == "21437"
    assert photo["sender_account"] != question["sender_account"]
    guidance = "\n".join(m["content"] for m in messages if m["role"] == "system")
    assert "按用户设置回应点名" not in guidance and "仍可旁听或静默" in guidance
    assert "<<<LISTEN/>>>" in guidance and "<<<SILENCE/>>>" in guidance
    assert str(messages).count(BLUE) == 1
    assert result["delivered"] is (choice == REPLY)
    assert result["decision"] == ("reply" if choice == REPLY else "silence")
    assert len(group.sent) == int(choice == REPLY) and group.fetched == ["photo.png"]
    async with session_scope() as db:
        attachment = (await db.scalars(select(MessageAttachment))).one()
        replies = (await db.scalars(select(Message).where(Message.role == "actor"))).all()
        if choice == LISTEN:
            assert not replies
            return
        [reply] = replies
        assert {f"message:{attachment.message_id}", f"media:{attachment.evidence_id}"} <= set(reply.context_sources)


@pytest.mark.parametrize("change", ["revoke", "withdraw", "wrong_event", "other_group"])
async def test_picture_cannot_reappear_through_another_context_lane(group, logged_in, change):
    await group.post(21437, [pic()], _open(21437, 1), _answer(BLUE), _answer(LISTEN))
    await group.post(21438, "接着看刚才的图片。", _answer(LISTEN))
    assert BLUE in str(group.calls[0]["messages"])
    if change == "revoke":
        await _grant_inbound(logged_in, granted=False)
        await _grant_inbound(logged_in)  # A new grant must not revive earlier descriptions.
    elif change == "withdraw":
        async with session_scope() as db:
            attachment = (await db.scalars(select(MessageAttachment))).one()
            source = await db.get_one(Message, attachment.message_id)
            source.retracted_at = source.created_at
    elif change == "wrong_event":
        async with session_scope() as db:
            evidence = (await db.scalars(select(MediaEvidenceRow))).one()
            evidence.source_event_id = f"{RECEIVER}:21438"
    await group.post(21439, "还记得之前的图片吗？", _answer(LISTEN),
                     room=GROUP + 1 if change == "other_group" else GROUP)
    messages = group.calls[0]["messages"]
    assert "还记得" in str(messages) and BLUE not in str(messages)
    assert group.fetched == ["photo.png"] and not group.sent
    if change == "wrong_event":
        await group.post(21440, "重新打开那张图。", _open(21437, 1), _answer(LISTEN))
        tool = group.calls[1]["messages"][-1]
        assert tool["role"] == "tool" and "unavailable" in tool["content"] and BLUE not in tool["content"]


@pytest.mark.parametrize("changed", [False, True])
async def test_picture_after_scrolling_offscreen_still_requires_the_original_event(group, monkeypatch, changed):
    from ling.kernel.qq_viewport import QQViewport

    initialize = QQViewport.__init__

    def two_bubbles(self, *args, **kwargs):
        initialize(self, *args, **{**kwargs, "page_size": 2})

    monkeypatch.setattr(QQViewport, "__init__", two_bubbles)
    await group.post(21437, [pic()], _open(21437, 1), _answer(BLUE), _answer(LISTEN))
    await group.post(21438, "说的是下雨那天拍的照片。", _answer(LISTEN))
    if changed:
        async with session_scope() as db:
            evidence = (await db.scalars(select(MediaEvidenceRow))).one()
            evidence.source_event_id = f"{RECEIVER}:21438"
    await group.post(21439, "刚才照片里有什么？", _answer(LISTEN if changed else REPLY))
    messages = group.calls[0]["messages"]
    assert [m["message_id"] for m in _screen(messages)] == ["21438", "21439"]
    if changed:
        assert BLUE not in str(messages)
    else:
        [note] = [m["content"] for m in messages if BLUE in m["content"]]
        assert "qq_read_observation" in note and "21437" in note and "附件 1" in note
        async with session_scope() as db:
            attachment = (await db.scalars(select(MessageAttachment))).one()
            reply = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
            assert f"media:{attachment.evidence_id}" in (reply.context_sources or ())


@pytest.mark.parametrize("group,full", [(None, True), (32768, True), (8192, False)], indirect=["group"])
async def test_long_inference_shares_real_screen_space_without_hiding_the_bubble(group, full):
    await group.post(21437, [pic(), pic("boots.png")], _answer(LISTEN))
    long = "堤边的灯。" + "檐下还有 <两只> 小鸟。" * 900 + "最后看清是木雕。"
    async with session_scope() as db:
        album = (await db.execute(
            select(MessageAttachment, MediaEvidenceRow)
            .join(MediaEvidenceRow, MediaEvidenceRow.id == MessageAttachment.evidence_id)
            .order_by(MessageAttachment.ordinal)
        )).all()
        assert len(album) == 2
        for (_, evidence), description in zip(album, [long, "短描述，蓝色鞋带。"], strict=True):
            evidence.description, evidence.description_origin = description, "model_inference"
            evidence.describe_failed_at = None
    await group.post(21438, "刚才的第二张。", _answer(LISTEN))
    screen = _screen(group.calls[0]["messages"])
    assert [m["message_id"] for m in screen] == ["21437", "21438"]
    first, second = screen[0]["attachments"]
    assert first["number"] == 1 and second["number"] == 2
    assert second["visual_inference"] == "短描述，蓝色鞋带。"
    if full:
        assert first["visual_inference"] == long
    else:
        assert first["description_omitted"] and "visual_inference" not in first
        assert "qq_open" in str(group.calls[0])
    assert not group.fetched and not group.sent


async def test_omitted_description_keeps_its_number_and_can_be_reopened(group, monkeypatch):
    from ling.kernel.context import DEFAULT_BUDGETS, estimate_tokens

    other = "黑色胶鞋。"
    await group.post(21437, [pic(), pic("boots.png")], _open(21437, 1), _answer(BLUE),
                     _open(21437, 2), _answer(other), _answer(LISTEN))
    monkeypatch.setenv("LING_CONTEXT_BUDGET_SCALE", "1")
    monkeypatch.setitem(DEFAULT_BUDGETS, "media", estimate_tokens(BLUE))
    await group.post(21438, "再看第二张。", _open(21437, 2), _answer(LISTEN))
    first = group.calls[0]["messages"]
    shown, omitted = _screen(first)[0]["attachments"]
    assert shown["number"] == 1 and shown["visual_inference"] == BLUE
    assert omitted["number"] == 2 and omitted["description_omitted"]
    assert other not in str(first)
    reopened = group.calls[1]["messages"][-1]
    assert reopened["role"] == "tool" and other in reopened["content"]
    assert group.fetched == ["photo.png", "boots.png"] and not group.sent


async def test_correction_during_photo_download_reaches_choice_with_the_open_result(group):
    correction = "发错图了，先别回。"
    group.release.clear()
    pending = asyncio.create_task(group.post(
        21437, [pic()], _open(21437, 1), _answer(BLUE), _answer(REPLY), _answer(LISTEN), _answer(LISTEN),
    ))
    try:
        await asyncio.wait_for(group.fetching.wait(), 10)
        await group.send(21438, correction)
        async with asyncio.timeout(10):
            while True:
                async with session_scope() as db:
                    if await db.scalar(select(Message.id).where(Message.text == correction)):
                        break
                await asyncio.sleep(0.025)
    finally:
        group.release.set()
        await pending
    assert (await asyncio.wait_for(group.done.get(), 30))["accepted"]
    initial, updated = [request["messages"] for request in group.calls
                        if any(m["role"] == "tool" for m in request["messages"])]
    assert correction not in str(initial) and BLUE in str(initial)
    assert correction in str(updated) and BLUE in str(updated)
    assert "这把伞是蓝色的" not in str(updated)
    assert not group.sent and group.fetched == ["photo.png"]
