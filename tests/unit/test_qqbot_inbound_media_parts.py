from __future__ import annotations

import pytest
from connectors.qqbot.connector import QQBotConnector
from connectors.qqbot.settings import QQBotConfig

from ling.contracts.v1 import Modality


@pytest.mark.parametrize("app_id,receiver", [("", None), ("app-test", "app-test")])
@pytest.mark.parametrize(
    "event", ["C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"]
)
def test_opaque_official_attachments_use_declared_kind_without_making_up_a_codec(
    event: str, app_id: str, receiver: str | None,
) -> None:
    bot = QQBotConnector(QQBotConfig(app_id=app_id, accept_full_group=True))
    base = "https://multimedia.nt.qq.com.cn/download?fileid="
    env = bot.normalize_inbound(
        {
            "op": 0,
            "t": event,
            "d": {
                "id": "heard",
                "author": {"user_openid": "a", "member_openid": "a"},
                "group_openid": "group",
                "attachments": [
                    {
                        "content_type": "voice",
                        "url": base + "1",
                        "asr_refer_text": "仅供参考，不冒充来信",
                        "voice_wav_url": "https://unsupported.example/audio",
                    },
                    {"content_type": "image/jpeg", "url": base + "2"},
                    {"content_type": "file", "url": base + "3"},
                    {"content_type": "video/mp4", "url": base + "4"},
                    {"content_type": "voice", "url": "file:///not-a-message"},
                    {"content_type": "audio/ogg; codecs=opus", "url": base + "5"},
                ],
            },
        }
    )
    assert env.receiver_account_ref == receiver
    assert env.parts[0].text == "[voice][image][file][video][voice]"
    assert [(p.modality, p.mime_type, p.media_ref) for p in env.parts[1:]] == [
        (Modality.audio, None, base + "1"),
        (Modality.image, "image/jpeg", base + "2"),
        (Modality.video, "video/mp4", base + "4"),
        (Modality.audio, "audio/ogg", base + "5"),
    ]
    assert env.media_refs == [base + str(i) for i in range(1, 6)]
