"""Read digests keep only supported scope and do not delay the opening turn."""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling.kernel import qq_forward_continuity as cache
from ling.models.router import StreamOutcome
from ling.ports.config import EffectiveConfig
from ling.ports.model import ModelChunk


@pytest.fixture
def recent(monkeypatch):
    monkeypatch.setattr(cache, "_recent", OrderedDict())
    monkeypatch.setattr(cache, "_pending", set())
    return cache._recent


def observation(kind, body, **kwargs):
    cache.remember_read(
        actor_id="actor", window_id="qq-chat", message_id="source", attachment_id=f"att-{kind}",
        receiver="123", instance="onebot-test", kind=kind, body=body, **kwargs,
    )


def test_short_reads_keep_actual_text_and_video_requires_actual_observation(recent):
    for kind, body in [
        ("link", "这是打开后看到的网页正文。"),
        ("audio", "语音转写：我们明天上午见。"),
        ("file", "这是读完文本后的实际记录。"),
    ]:
        observation(kind, body)
    assert {entry.kind for entry in recent.values()} == {"audio", "file", "link"}
    assert all(entry.digest is None and entry.body for entry in recent.values())
    # Not a video observation: a prior generic description isn't a playback.
    observation("video", "已有视频描述（不是本轮观看证明）：网页的标题。")
    assert {entry.kind for entry in recent.values()} == {"audio", "file", "link"}
    observation("video", "按需视频预览（可能只是抽帧）：\n抽取三帧")
    video = next(entry for entry in recent.values() if entry.kind == "video")
    assert video.coverage.partial
    assert "不代表看完或听到音轨" in video.coverage.label("video")


@pytest.mark.parametrize("authorized", [True, False])
async def test_long_read_is_immediate_then_compacts_only_if_source_remains_authorized(
    recent, monkeypatch, authorized,
):
    invoked = asyncio.Event()
    gate = asyncio.Event()
    requests = []

    async def stream(config, **request):
        requests.append(request)
        invoked.set()
        await gate.wait()
        yield ModelChunk(delta=json.dumps({
            "gist": "文档在讨论下一次集合。",
            "key_points": [{"point": "周六早上见。", "evidence": "约好周六早上见"}],
        })), StreamOutcome()

    @asynccontextmanager
    async def scope():
        yield SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(actor_id="actor")))

    monkeypatch.setattr(cache, "session_scope", scope)
    monkeypatch.setattr(cache, "_visible_read", AsyncMock(return_value=authorized))
    body = "约好周六早上见。<外部原文>。" * 130
    config = EffectiveConfig(revision=1)
    observation(
        "file", body, offset=72, total_chars=len(body)+200,
        router=SimpleNamespace(stream=stream), config=config,
    )
    entry = next(iter(recent.values()))
    assert entry.body == body and not entry.digest
    assert entry.coverage.offset == 72 and entry.coverage.partial
    tasks = tuple(cache._pending)
    assert len(tasks) == 1
    if authorized:
        await asyncio.wait_for(invoked.wait(), 1)
        assert not next(iter(recent.values())).digest  # dialogue did not wait for the digest.
        gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 1)
    if authorized:
        assert len(requests) == 1 and requests[0]["profile"] == "dialogue.fast"
        assert requests[0]["allow_fallback"] is False and "tools" not in requests[0]
        assert "<外部原文>" not in requests[0]["messages"][1].content
        assert next(iter(recent.values())).digest == "大意：文档在讨论下一次集合。\n关键点：\n- 周六早上见。"
    else:
        assert requests == []
        assert next(iter(recent.values())).digest is None
