from __future__ import annotations

import base64
import json

import httpx
import pytest
from connectors.qqbot.connector import QQBotConnector
from connectors.qqbot.settings import QQBotConfig

from ling.contracts.v1 import AttachmentKind, DeliveryState, Modality, OutboundAttachment
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 2500
SILK = b"\x02#!SILK_V3" + b"x" * 50


def inbound(group: bool) -> dict:
    return {
        "op": 0,
        "t": "GROUP_AT_MESSAGE_CREATE" if group else "C2C_MESSAGE_CREATE",
        "d": {
            "id": "qq-in",
            "group_openid": "g01",
            "author": {"member_openid": "u01", "user_openid": "u01"},
            "content": "你好",
        },
    }


def config(**kw) -> QQBotConfig:  # noqa: ANN003
    return QQBotConfig(
        app_id="x",
        client_secret="test",
        instance_id="qq",
        api_base="https://qq.invalid",
        token_url="https://token.invalid/token",
        **kw,
    )


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize(
    ("kind", "raw", "fmt"), [(AttachmentKind.image, PNG, 1), (AttachmentKind.audio, SILK, 3)]
)
async def test_two_phase_upload_to_same_target_then_deliver(
    group: bool, kind: AttachmentKind, raw: bytes, fmt: int
) -> None:
    seen = []
    dest = "groups/g01" if group else "users/u01"
    encoded = base64.b64encode(raw).decode()

    def handler(req: httpx.Request) -> httpx.Response:
        data = json.loads(req.content)
        seen.append(req.url.path)
        if req.url.path == "/token":
            return httpx.Response(200, json={"access_token": "test-token", "expires_in": 7200})
        if req.url.path.endswith("/files"):
            assert req.url.path == f"/v2/{dest}/files"
            assert data == {"file_type": fmt, "srv_send_msg": False, "file_data": encoded,
                            "file_name": "image.png" if kind == AttachmentKind.image else "audio.silk"}
            return httpx.Response(
                200, json={"file_info": "destination-scoped", "file_uuid": "not-the-receipt"}
            )
        assert req.url.path == f"/v2/{dest}/messages"
        assert data["msg_type"] == 7 and data["media"] == {"file_info": "destination-scoped"}
        assert data["msg_id"] == "qq-in" and data["msg_seq"] == 1
        return httpx.Response(200, json={"id": "actual-id"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        bot = QQBotConnector(config(), http=http)
        event = bot.normalize_inbound(inbound(group))
        assert bot.capabilities().media_supported(
            Modality.image
        ) and bot.capabilities().media_supported(Modality.audio)
        r = await bot.send(
            OutboundMessage(
                "op",
                event.window_ref,
                "",
                is_group=group,
                attachments=[OutboundAttachment(kind=kind, ref="base64://" + encoded)],
            )
        )
    assert (
        len(seen) == 3
        and r.state == DeliveryState.delivered
        and r.platform_message_id == "actual-id"
    )


@pytest.mark.parametrize(
    "fail", ["upload", "missing_info", "no_receipt", "uncertain", "platform_code"]
)
async def test_failed_stage_never_delivers_or_retries_uncertain_send(fail: str) -> None:
    sent = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/token":
            return httpx.Response(200, json={"access_token": "test", "expires_in": 1000})
        sent.append(req.url.path)
        if req.url.path.endswith("/files"):
            if fail == "upload":
                return httpx.Response(403, json={})
            if fail == "missing_info":
                return httpx.Response(200, json={"file_uuid": "not-receipt"})
            if fail == "platform_code":
                return httpx.Response(200, json={"code": 12345, "file_info": "invalid"})
            return httpx.Response(200, json={"file_info": "stage"})
        if fail == "uncertain":
            return httpx.Response(500, json={})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        bot = QQBotConnector(config(), http=http)
        ev = bot.normalize_inbound(inbound(False))
        with pytest.raises(ChannelError) as e:
            await bot.send(
                OutboundMessage(
                    "o",
                    ev.window_ref,
                    "",
                    media_refs=["base64://" + base64.b64encode(PNG).decode()],
                )
            )
    if fail in ("upload", "missing_info", "platform_code"):
        assert len(sent) == 1
    else:
        assert len(sent) == 2 and e.value.kind == ChannelErrorKind.uncertain


@pytest.mark.parametrize(
    "case",
    [
        "no_window",
        "wrong_id",
        "foreign",
        "group_disabled",
        "media_disabled",
        "extra",
        "path",
        "url",
        "wrong_format",
    ],
)
async def test_no_bytes_uploaded_before_validation_and_authority(case: str) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected upload"))
    ) as http:
        bot = QQBotConnector(
            config(
                supports_group=case != "group_disabled", supports_media=case != "media_disabled"
            ),
            http=http,
        )
        if case == "group_disabled":
            with pytest.raises(ChannelError):
                bot.normalize_inbound(inbound(True))
        ev = bot.normalize_inbound(inbound(True)) if case not in {"no_window", "group_disabled"} else None
        window = ev.window_ref if ev else "qq:group:g01"
        if case == "foreign":
            window = "foreign:group:g01"
        ref = {
            "path": "/private/photo",
            "url": "https://arbitrary.example/photo.png",
            "wrong_format": "base64://YWJj",
        }.get(case, "base64://" + base64.b64encode(PNG).decode())
        with pytest.raises(ChannelError):
            await bot.send(
                OutboundMessage(
                    "o",
                    window,
                    "说明",
                    is_group=True,
                    media_refs=[ref] * (2 if case == "extra" else 1),
                    reply_to="foreign-id" if case == "wrong_id" else None,
                )
            )
