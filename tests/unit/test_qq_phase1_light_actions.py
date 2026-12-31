"""Phase 1 的 QQ 标记、卡片、合并转发和轻互动交付。"""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import httpx
import pytest
from connectors.onebot import connector as onebot
from connectors.onebot.message import parse_message
from connectors.onebot.settings import OneBotConfig
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import (
    EmojiLikeAction,
    InteractionEnvelope,
    LightInteractionAction,
    PokeAction,
    ReplyTarget,
)
from ling.infra.models import Operation, Turn, Window
from ling.kernel.bridge import InboundBridge
from ling.kernel.marker_stream import extract_light_interactions, stream_safe_all
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage

CONFIG = OneBotConfig(api_base="http://onebot.test:5700", instance_id="onebot-qq-phase1")
GROUP_ID = "100200400"
USER_ID = "100200300"


def _event(message: list[dict] | str) -> dict:
    return {
        "post_type": "message",
        "message_type": "group",
        "self_id": 10001,
        "message_id": 701,
        "group_id": GROUP_ID,
        "user_id": USER_ID,
        "sender": {"nickname": "群友甲", "card": "", "role": "member"},
        "message": message,
    }


def _ok(data: object) -> httpx.Response:
    return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})


@pytest.mark.parametrize(
    ("marker", "actions", "reply_target"),
    [
        ("<<贴表情 m701 👍>>", [EmojiLikeAction(message_ref="m701", emoji_id="👍", emoji_label="👍")], None),
        ("<<戳 u300>>", [PokeAction(target_user_ref="u300")], None),
        ("<<引用 m702>>", [], ReplyTarget(message_ref="m702")),
    ],
    ids=["emoji", "poke", "quote"],
)
def test_light_markers_are_hidden_at_every_stream_boundary_and_extracted_at_completion(
    marker: str, actions: list[LightInteractionAction], reply_target: ReplyTarget | None,
) -> None:
    body = "1<<2 就是 4。"
    pending = ""
    for offset, char in enumerate(marker, 1):
        visible, pending = stream_safe_all(pending + char)
        assert visible == ""
        assert pending == (marker[:offset] if offset < len(marker) else "")
    assert stream_safe_all(pending + body) == (body, "")

    source = f"前文。{marker}{body}"
    assert stream_safe_all(source) == (f"前文。{body}", "")
    assert extract_light_interactions(source) == (f"前文。{body}", actions, reply_target)


def test_stream_releases_left_shift_as_soon_as_it_cannot_be_a_marker() -> None:
    visible, pending = stream_safe_all("1<")
    assert (visible, pending) == ("1", "<")
    visible, pending = stream_safe_all(pending + "<")
    assert (visible, pending) == ("", "<<")
    visible, pending = stream_safe_all(pending + "2")
    assert (visible, pending) == ("<<2", "")
    body = "1<<2 就是 4"
    assert extract_light_interactions(body) == (body, [], None)


def _node(name: str, message: list[dict] | str) -> dict:
    return {"type": "node", "data": {"nickname": name, "content": message}}


def _forward(forward_id: str) -> dict:
    return {"type": "forward", "data": {"id": forward_id}}


@pytest.mark.parametrize(
    ("max_nodes", "expected_lines", "omitted"),
    [
        (20, ("群友乙：外层首条", "群友丁：子层正文", "群友丙：外层尾条"), ("第三层正文",)),
        (2, ("群友乙：外层首条", "群友丁：子层正文", "…（已截断）"), ("第三层正文", "外层尾条")),
    ],
    ids=["depth-limit", "shared-node-budget"],
)
@pytest.mark.asyncio
@pytest.mark.parametrize("chat_kind", ["group", "private"])
async def test_forward_enrichment_expands_nested_nodes_with_depth_and_node_limits(
    chat_kind: str, max_nodes: int, expected_lines: tuple[str, ...], omitted: tuple[str, ...],
) -> None:
    responses = {
        "root": [
            _node("群友乙", [{"type": "text", "data": {"text": "外层首条"}}, _forward("child")]),
            _node("群友丙", "外层尾条"),
        ],
        "child": [_node("群友丁", "子层正文[CQ:forward,id=grandchild]")],
        "grandchild": [_node("群友戊", "第三层正文")],
    }
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/get_forward_msg"
        params = json.loads(request.content)
        forward_id = params["message_id"]
        assert params["id"] == forward_id
        calls.append(forward_id)
        return _ok({"messages": responses[forward_id]})

    payload = _event("转发前[CQ:forward,id=root]转发后")
    if chat_kind == "private":
        payload["message_type"] = "private"
        del payload["group_id"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        connector = onebot.OneBotV11Connector(replace(CONFIG, forward_max_nodes=max_nodes), http=client)
        envelope = connector.normalize_inbound(payload)
        assert isinstance(envelope, InteractionEnvelope)
        assert envelope.parts[0].text == "转发前[合并转发记录]转发后"
        enriched = await connector.enrich_inbound_display(envelope, payload)
        if chat_kind == "group":
            # Group ingress only registers the card. Its selected open uses this
            # same connector operation from quote_media, not an inline body.
            assert calls == []
            assert enriched.parts[0].text == "转发前[合并转发记录]转发后"
            (card,) = enriched.attachments
            assert (card.kind, card.file_id) == ("forward", "root")
            (text,) = await connector._expand_forwards([card.file_id])
            assert text.startswith("[合并转发记录") and text.endswith("]")
        else:
            # Private chat retains its configured inline enrichment.
            text = enriched.parts[0].text
            assert text is not None
            assert text.startswith("转发前[合并转发记录") and text.endswith("]转发后")

    assert calls == ["root", "child"]
    offsets = [text.index(line) for line in expected_lines]
    assert offsets == sorted(offsets)
    assert "[合并转发记录：已截断]" in text
    assert all(line not in text for line in omitted)


@pytest.mark.parametrize(
    ("kind", "link_key", "fields", "url", "summary"),
    [
        (
            "music", "jumpUrl", {"title": "纸桥", "artist": "示例乐队", "desc": "现场版"},
            "https://music.163.com/song?id=42", "[网易云音乐《纸桥》 示例乐队 现场版]",
        ),
        (
            "music", "url", {"name": "雨声", "singer": "示例歌手", "summary": "录音室版"},
            "https://i.y.qq.com/v8/playsong.html?songmid=FakeSong", "[QQ音乐《雨声》 示例歌手 录音室版]",
        ),
        (
            "news", "jumpUrl", {"title": "桥梁实验", "publisher": "示例公众号", "desc": "实验记录"},
            "https://mp.weixin.qq.com/s/FakeArticle", "[公众号文章《桥梁实验》 示例公众号 实验记录]",
        ),
    ],
    ids=["netease", "qq-music", "wechat-article"],
)
def test_cards_summarize_recognized_providers_and_ignore_host_lookalikes(
    kind: str, link_key: str, fields: dict, url: str, summary: str,
) -> None:
    card = {"type": "json", "data": {"data": json.dumps({"meta": {kind: {**fields, link_key: url}}})}}
    body = {"type": "text", "data": {"text": "正文"}}
    parsed = parse_message([card, body])
    assert parsed.display_text == f"{summary}正文"
    if kind == "news":
        assert parsed.text == f"{summary} {url} 正文"
        assert len(parsed.link_items()) == 1
    else:
        # These known music providers require query parameters; keep their title,
        # never bypass the existing no-credential/no-query public reader.
        assert parsed.text == parsed.display_text and not parsed.link_items()
    assert parsed.parts == parsed.media_refs == []

    link = urlsplit(url)
    for unknown_url in (
        f"https://{link.hostname}.other.invalid{link.path}",
        f"https://{link.hostname}@other.invalid{link.path}",
        f"https://other.invalid/?jump={url}",
    ):
        card["data"]["data"] = {"meta": {kind: {**fields, link_key: unknown_url}}}
        parsed = parse_message([card, body])
        assert parsed.text == parsed.display_text == "正文"


@pytest.mark.parametrize("alias", ["jump_url", "url"])
def test_news_link_alias_is_used_only_when_the_primary_link_is_missing(alias: str) -> None:
    news = {"title": "桥梁实验", alias: "https://mp.weixin.qq.com/s/FakeArticle"}
    card = {"type": "json", "data": {"data": {"meta": {"news": news}}}}
    body = {"type": "text", "data": {"text": "正文"}}

    parsed = parse_message([card, body])
    assert parsed.display_text == "[公众号文章《桥梁实验》]正文"
    assert "https://mp.weixin.qq.com/s/FakeArticle" in parsed.text
    assert len(parsed.link_items()) == 1

    news["jumpUrl"] = "https://other.invalid"
    parsed = parse_message([card, body])
    assert parsed.text == parsed.display_text == "正文"


@pytest.mark.asyncio
async def test_onebot_reactions_require_a_group_even_for_direct_or_stale_requests() -> None:
    from ling.capabilities.delivery import DeliveryService
    from ling.kernel.turn import _resolve_light_interactions

    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"不应调用 {request.url.path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
        connector = onebot.OneBotV11Connector(CONFIG, http=client)
        caps = connector.capabilities()
        assert caps.supports_emoji_like_in(is_group=True)
        assert not caps.supports_emoji_like_in(is_group=False)
        for disabled in (replace(CONFIG, supports_group=False), replace(CONFIG, emoji_like_enabled=False)):
            other = onebot.OneBotV11Connector(disabled, http=client)
            assert not other.capabilities().supports_emoji_like_in(is_group=True)
            with pytest.raises(ChannelError):
                await other.set_msg_emoji_like("701", "👍", group_id=GROUP_ID)
        # 旧标记路径的私聊引用、戳一戳仍应保留。
        actions, target = _resolve_light_interactions(
            [EmojiLikeAction(message_ref="m1", emoji_id="👍"), PokeAction(target_user_ref="u" + USER_ID)],
            ReplyTarget(message_ref="m1"), replyable_ids={"1": "701"}, user_ref="u" + USER_ID,
            capabilities=caps, is_group=False,
        )
        assert actions == [PokeAction(target_user_ref=USER_ID)]
        assert target == ReplyTarget(message_ref="701")
        stale = OutboundMessage(
            operation_id="op_stale", window_ref=f"{CONFIG.instance_id}:private:{USER_ID}",
            text="", actions=[EmojiLikeAction(message_ref="701", emoji_id="👍")],
        )
        with pytest.raises(ChannelError) as blocked:
            await connector.set_msg_emoji_like("701", "👍")
        assert blocked.value.kind == ChannelErrorKind.unsupported
        for request in (stale, replace(stale, is_group=True)):
            with pytest.raises(ChannelError) as blocked:
                await connector.send(request)
            assert blocked.value.kind == ChannelErrorKind.unsupported
        session = AsyncMock(spec=AsyncSession)
        session.scalar.return_value = None
        outcome = await DeliveryService(session).deliver(
            connector=connector, message=stale, actor_id="actor_test", subject_id="subject_test",
        )
        assert not outcome.delivered and outcome.receipt and outcome.receipt.state == "unsupported"


@pytest.mark.asyncio
async def test_emoji_like_resolves_semantic_ids_and_limits_each_group_for_thirty_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(onebot, "time", SimpleNamespace(monotonic=lambda: now))
    sent: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/set_msg_emoji_like"
        sent.append(json.loads(request.content))
        return _ok({"result": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        connector = onebot.OneBotV11Connector(CONFIG, http=client)
        for message_id, (emoji, emoji_id) in enumerate((("👍", "76"), ("❤️", "66"), ("😂", "63")), 701):
            assert await connector.set_msg_emoji_like(str(message_id), emoji, group_id=GROUP_ID) == emoji_id

        now = 129.999
        with pytest.raises(ChannelError) as limited:
            await connector.set_msg_emoji_like("704", "😮", group_id=GROUP_ID)
        assert limited.value.kind is ChannelErrorKind.rate_limited
        assert len(sent) == 3
        assert await connector.set_msg_emoji_like("705", "😭", group_id="100200401") == "5"

        now = 130.0
        assert await connector.set_msg_emoji_like("704", "😮", group_id=GROUP_ID) == "109"
        assert await connector.set_msg_emoji_like("706", "👏", group_id=GROUP_ID) == "99"

    assert sent == [
        {"message_id": message_id, "emoji_id": emoji_id, "set": True}
        for message_id, emoji_id in [(701, "76"), (702, "66"), (703, "63"), (705, "5"), (704, "109"), (706, "99")]
    ]


@pytest.mark.parametrize(
    ("text", "include_actions", "expected_paths"),
    [
        ("", True, ["/set_msg_emoji_like", "/send_poke"]),
        ("收到", True, ["/send_group_msg", "/set_msg_emoji_like", "/send_poke"]),
        ("", False, []),
    ],
    ids=["actions-only", "text-and-actions", "empty-turn"],
)
@pytest.mark.asyncio
async def test_turn_delivery_sends_light_actions_even_without_text(
    text: str, include_actions: bool, expected_paths: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ling.settings.service.published_group_reply_delivery_enabled", AsyncMock(return_value=True))
    bodies: dict[str, dict] = {
        "/send_group_msg": {"group_id": GROUP_ID, "message": [{"type": "text", "data": {"text": text}}]},
        "/set_msg_emoji_like": {"message_id": 701, "emoji_id": "76", "set": True},
        "/send_poke": {"group_id": GROUP_ID, "user_id": USER_ID},
    }
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        assert json.loads(request.content) == bodies[request.url.path]
        return _ok({"message_id": 801} if request.url.path == "/send_group_msg" else {"result": True})

    actions: list[LightInteractionAction] = []
    if include_actions:
        actions = [EmojiLikeAction(message_ref="701", emoji_id="👍"), PokeAction(target_user_ref=USER_ID)]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        connector = onebot.OneBotV11Connector(CONFIG, http=client)
        envelope = connector.normalize_inbound(_event("群聊消息"))
        assert isinstance(envelope, InteractionEnvelope)
        session = AsyncMock(spec=AsyncSession)
        # 授权和撤回在投递前重新加载，读取次数随动作而变。
        records = {
            Turn: Turn(window_id="window_phase1"),
            Window: Window(connector_window_ref=envelope.window_ref, archived=False),
        }
        session.get.side_effect = lambda model, *args, **kwargs: records.get(model)
        session.scalar.return_value = None
        session.execute.return_value = Mock(
            one_or_none=Mock(return_value=None), scalar_one_or_none=Mock(return_value=None),
        )
        bridge = InboundBridge(session, coordinator=object(), connector=connector, secret_box=object())
        result = await bridge._deliver(
            envelope=envelope, text=text, subject_id="subject_phase1", turn_id="turn_phase1", actions=actions,
        )

    assert paths == expected_paths
    assert (result.parts_sent, result.parts_total, result.delivered) == (
        int(include_actions), int(include_actions), include_actions,
    )
    if include_actions:
        (operation,) = (
            call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], Operation)
        )
        assert operation.payload["delivered_actions"] == [
            EmojiLikeAction(message_ref="701", emoji_id="76").model_dump(mode="json"),
            PokeAction(target_user_ref=USER_ID, group_id=GROUP_ID).model_dump(mode="json"),
        ]
    else:
        session.add.assert_not_called()


@pytest.mark.asyncio
async def test_open_forward_reads_all_95_nodes_but_ingress_is_still_a_preview() -> None:
    from ling.kernel.qq_browse import _OPEN_RESULT_CHARS, _open_page
    from ling.kernel.qq_open_content import OpenedContent

    nodes = [_node("群友", f"节点 {n:02} 号") for n in range(1, 96)]
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/get_forward_msg"
        calls.append(json.loads(request.content))
        return _ok({"messages": nodes})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        connector = onebot.OneBotV11Connector(replace(CONFIG, forward_max_nodes=20), http=client)
        parsed = parse_message([{"type": "forward", "data": {"forward_id": "canonical"}}])
        assert parsed.forward_ids == [parsed.attachments[0].file_id] == ["canonical"]
        (preview,) = await connector._expand_forwards(parsed.forward_ids)
        assert "节点 20 号" in preview and "节点 21 号" not in preview
        assert "已截断" in preview
        full = await connector._open_forward(parsed.forward_ids[0])
    assert calls == [{"id": "canonical", "message_id": "canonical"}] * 2
    assert all(f"节点 {n:02} 号" in full for n in range(1, 96)) and "已截断" not in full
    opened = OpenedContent("forward", "readable", "123", "attachment", body=full)
    encoded, excerpt = _open_page(opened, 0)
    assert len(encoded) < _OPEN_RESULT_CHARS and excerpt == full
    assert "next_offset" not in json.loads(encoded)


@pytest.mark.parametrize("kind", ["forward", "file", "link"])
def test_large_pages_are_valid_json_and_tied_to_the_same_record(kind: str) -> None:
    from ling.kernel.qq_browse import _OPEN_RESULT_CHARS, _open_page
    from ling.kernel.qq_open_content import OpenedContent

    text = '\\"转发这一段\n' * 3000
    opened = OpenedContent(kind, "readable", "123", "attachment", body=text)
    offset, version, consumed = 0, None, []
    while True:
        encoded, excerpt = _open_page(opened, offset, version)
        result = json.loads(encoded)
        assert len(encoded) <= _OPEN_RESULT_CHARS and excerpt == result["body"]
        assert result["offset"] == offset and result["total_chars"] == len(text)
        consumed.append(excerpt)
        if "next_offset" not in result:
            break
        assert result["truncated"] is True
        offset, version = result["next_offset"], result["content_version"]
        assert json.loads(_open_page(replace(opened, body=text + "变了"), offset, version)[0])["state"] == "content_changed"
    assert "".join(consumed) == text



def test_news_card_registers_exact_public_jump_only() -> None:
    from connectors.onebot.message import source_links

    url = "https://paper.example.test/local/story"
    card = {"type": "json", "data": {"data": {"meta": {"news": {
        "title": "市集改期", "jumpUrl": url,
        "url": "https://wrong.example.test/alias", "preview": "https://wrong.example.test/image",
    }}}}}
    parsed = parse_message([card])
    assert parsed.display_text == "[链接卡片《市集改期》]"
    (link,) = parsed.link_items()
    assert link.display_name == "paper.example.test"
    assert source_links(parsed.text) == {link.file_id: (url, "paper.example.test")}
    card["data"]["data"]["meta"]["news"]["jumpUrl"] = url + "?token=SECRET_FIXTURE"
    unsafe = parse_message([card])
    assert not unsafe.link_items() and "SECRET_FIXTURE" not in unsafe.text



@pytest.mark.parametrize("question", ["那个链接别打开", "展开前面那份聊天记录？不用展开了", "这个链接先不要点"])
def test_negative_reference_does_not_auto_open(question: str) -> None:
    from ling.kernel.qq_browse import mentioned_card_kinds

    assert not mentioned_card_kinds(question)
    assert mentioned_card_kinds("打开刚才那个链接") == {"link"}
    assert mentioned_card_kinds("上面那个聊天记录讲了啥") == {"forward"}


def test_opening_requests_and_negations_are_scoped_to_the_object():
    from ling.kernel.qq_browse import mentioned_card_kinds

    assert mentioned_card_kinds("别看图，打开链接") == {"link"}
    assert not mentioned_card_kinds("不用看图片，链接看起来很怪")
    assert mentioned_card_kinds("别看上面的图片，打开刚才那个链接") == {"link"}
    assert mentioned_card_kinds("不要点那个链接，展开上面的聊天记录") == {"forward"}
    assert mentioned_card_kinds("看看前面那份转发记录。不要打开那篇文章") == {"forward"}
    assert not mentioned_card_kinds("打开上面那个链接。算了，还是不要点")
    assert not mentioned_card_kinds("别看那个链接，打开图片")
    assert not mentioned_card_kinds("先别打开图片和链接，看这个链接也不急")
