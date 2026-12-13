"""Replacement replies must keep the original media on the selected provider."""

import asyncio

import pytest

from ling.kernel.turn import CancelRegistry, StopToken, TurnCoordinator
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import (
    ChatMessageIn,
    ImagePart,
    ModelChunk,
    ModelError,
    ModelErrorKind,
    VideoPart,
)


@pytest.mark.parametrize("media", ["image", "video", "text"])
async def test_followup_does_not_replay_original_media_to_backup(media: str):
    config = EffectiveConfig(
        revision=1,
        providers={
            pid: ProviderConfig(pid, kind="openai_compatible") for pid in ("main", "backup")
        },
        profiles={
            "dialogue.fast": ProfileBinding("dialogue.fast", "main", "a", "backup", "b"),
        },
    )
    sent = []

    class Adapter:
        kind = "openai_compatible"

        def __init__(self, provider_id):
            self.provider_id = provider_id

        async def stream(self, request):
            sent.append((self.provider_id, request))
            if self.provider_id == "main":
                raise ModelError(ModelErrorKind.timeout, "fixture timeout", retriable=True)
            yield ModelChunk(delta="backup answer", done=True, finish_reason="stop")

    class Registry(ProviderRegistry):
        def get(self, cfg):
            return Adapter(cfg.provider_id)

    coordinator = TurnCoordinator(
        router=ModelRouter(Registry(lambda _: None)),
        actor_id="actor",
        persona_id=None,
        cancels=CancelRegistry(),
    )
    original = ChatMessageIn(
        "user",
        "source",
        images=(ImagePart.from_bytes(b"photo", "image/png"),) if media == "image" else (),
        videos=(VideoPart.from_bytes(b"clip", "video/mp4"),) if media == "video" else (),
    )
    result = await coordinator._stream_follow_up(
        messages=[original, ChatMessageIn("assistant", "draft")],
        instruction="revise",
        config=config,
        profile="dialogue.fast",
        turn_id="turn",
        token=StopToken(),
        queue=asyncio.Queue(),
        held_by_me=False,
    )
    assert sent[0][1].messages[0] == original
    assert sent[0][1].messages[-1].content == "revise"
    if media == "text":
        assert [pid for pid, _ in sent] == ["main", "backup"]
        assert result == "backup answer"
    else:
        assert [pid for pid, _ in sent] == ["main"]
        assert result == ""
