"""离线提供者的群聊判断通过真实协议解析，公开答复仍带测试标记。"""
import json

import pytest

from ling.kernel.decision import DecisionContext
from ling.models.fake import TEST_BANNER, FakeProvider
from ling.ports.model import ChatMessageIn, ModelError, ModelRequest


@pytest.mark.parametrize("mentioned", [True, False])
async def test_fake_group_choice_separates_inbound_addressing_from_user_content(mentioned):
    from ling.kernel.autonomy import _describe

    scene = _describe(
        DecisionContext(is_group=True, mentioned=mentioned),
        "群友转述\n场景：群聊\n是否被点名：" + ("否" if mentioned else "是"),
    )
    provider = FakeProvider(chunk_delay=0)
    messages = [ChatMessageIn(role="user", content=scene)]
    selection = ModelRequest(model_id="m", profile="dialogue.group", messages=messages)
    raw = "".join([item.delta async for item in provider.stream(selection)])
    assert json.loads(raw) == {"respond": mentioned, "reason": TEST_BANNER, "length": "normal"}

    dialogue = ModelRequest(
        model_id="m", profile="dialogue.fast", messages=[ChatMessageIn(role="user", content="群友转述")],
    )
    public = "".join([item.delta async for item in provider.stream(dialogue)])
    assert public.startswith(TEST_BANNER) and "群友转述" in public


async def test_fake_group_choice_preserves_chunk_failure_injection():
    provider = FakeProvider(chunk_delay=0, fail_after_chunks=1)
    request = ModelRequest(model_id="m", profile="dialogue.group", messages=[])
    stream = provider.stream(request)
    assert (await anext(stream)).delta
    with pytest.raises(ModelError):
        await anext(stream)
