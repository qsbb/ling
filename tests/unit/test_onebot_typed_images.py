from __future__ import annotations

import base64
import json

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig

from ling.contracts.v1 import AttachmentKind, DeliveryState, OutboundAttachment
from ling.ports.channel import ChannelError, OutboundMessage

IMAGE = "base64://" + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 2500).decode()


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("retry", [False, True])
async def test_typed_image_on_wire_and_decoration_retry(group: bool, retry: bool) -> None:
    sent = []

    def handler(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content)
        sent.append(payload)
        assert req.url.path == ("/send_group_msg" if group else "/send_private_msg")
        assert str(payload["group_id" if group else "user_id"]) == "10001"
        assert {"type": "image", "data": {"file": IMAGE}} in payload["message"]
        if len(sent) == 1 and retry:
            return httpx.Response(
                200, json={"status": "failed", "retcode": 100, "message": "decoration refused"}
            )
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 345}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        bot = OneBotV11Connector(
            OneBotConfig(instance_id="ob", api_base="https://test.invalid"), http=http
        )
        r = await bot.send(
            OutboundMessage(
                "o",
                "ob:" + ("group" if group else "private") + ":10001",
                "",
                attachments=[OutboundAttachment(kind=AttachmentKind.image, ref=IMAGE)],
                is_group=group,
                reply_to="11",
            )
        )
    assert r.state == DeliveryState.delivered
    assert len(sent) == 1 + retry


@pytest.mark.parametrize(
    "ref",
    ["https://untrusted.example/a.png", "file:///private/photo", "/tmp/opaque", "base64://YWJj"],
)
async def test_untrusted_image_not_delegated_to_napcat(ref: str) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("network"))
    ) as http:
        bot = OneBotV11Connector(OneBotConfig(instance_id="ob"), http=http)
        with pytest.raises(ChannelError):
            await bot.send(
                OutboundMessage(
                    "o",
                    "ob:private:10001",
                    "caption",
                    attachments=[OutboundAttachment(kind=AttachmentKind.image, ref=ref)],
                )
            )


async def test_wrong_target_or_unsupported_attachment_cannot_send_caption_alone() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("network"))
    ) as http:
        bot = OneBotV11Connector(OneBotConfig(instance_id="ob"), http=http)
        for win, kind in [
            ("ob:group:10001", "image"),
            ("other:private:10001", "image"),
            ("ob:private:10001", "file"),
        ]:
            with pytest.raises(ChannelError):
                await bot.send(
                    OutboundMessage(
                        "o",
                        win,
                        "caption",
                        attachments=[OutboundAttachment(kind=AttachmentKind(kind), ref=IMAGE)],
                    )
                )
