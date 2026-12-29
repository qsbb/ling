from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling.domains.media import gif_collage
from ling.domains.media.describe import MediaDescriber, MediaRefPermanentError
from ling.domains.media.stickers import StickerStore, auto_tag_stickers
from ling.domains.speech.natural_voice import (
    extract_dual_reply_and_speech,
    normalize_fishaudio_emotion_cues,
    normalize_speech_text,
    should_reply_with_voice,
    stream_safe_voice_and_silence,
)
from ling.ports.model import ModelChunk


@pytest.mark.parametrize("script", ["朗读稿</speech>", "未关闭的朗读稿"])
def test_fragmented_controls_never_reach_the_display(script):
    full = "可以看见<speech>" + script
    hold = ""
    seen = ""
    for char in full:
        visible, hold = stream_safe_voice_and_silence(hold + char)
        seen += visible
    assert seen == "可以看见"
    display, spoken = extract_dual_reply_and_speech(full)
    assert display == seen
    assert spoken == ("朗读稿" if script.endswith("</speech>") else None)


def test_stream_keeps_normal_angle_text_and_hides_silence():
    hold = ""
    output = ""
    for char in "1<<2< SILENCE />继续":
        emitted, hold = stream_safe_voice_and_silence(hold + char)
        output += emitted
    assert output == "1<<2继续"
    assert hold == ""


def test_tts_cues_and_markup():
    raw = "[叹气] [panting] [groaning] [moaning] [喘息] [呻吟] **先等 2 秒** `print(1)` https://example.test"
    assert normalize_fishaudio_emotion_cues(normalize_speech_text(raw)) == "[sigh] 先等 二 秒"


def test_voice_qualifications_are_spoken_without_becoming_provider_cues():
    assert normalize_fishaudio_emotion_cues(normalize_speech_text("每天开门[周一除外]。")) == "每天开门周一除外。"
    assert normalize_speech_text("> 5 天") == "大于五 天"


def test_voice_context_respects_hard_denial():
    settings = dict(
        channel_supports_voice=True, user_sent_voice=True, local_hour=13,
        arousal=0.1, social_battery=0.8, has_code_or_links=False, text_length=20,
    )
    assert should_reply_with_voice(**settings) == (True, "modality_mirroring")
    assert should_reply_with_voice(**(settings | {"has_code_or_links": True})) == (
        False, "contains_code_or_links",
    )
    assert should_reply_with_voice(**(settings | {"user_sent_voice": False})) == (
        False, "text_preferred_by_context",
    )


def _media_describer():
    calls = []

    async def stream(config, **kwargs):
        calls.append(kwargs)
        yield ModelChunk(delta="playful"), SimpleNamespace(error=None)

    describer = MediaDescriber(
        service=SimpleNamespace(), fetch_media=AsyncMock(),
        router=SimpleNamespace(stream=stream),
        config_reader=SimpleNamespace(effective=AsyncMock()),
    )
    return describer, calls


async def test_gif_classification_calls_vision_with_a_single_nine_tile_png():
    Image = pytest.importorskip("PIL.Image")
    frames = [Image.new("RGB", (12, 10), (n * 20, 20, 200)) for n in range(9)]
    buffer = io.BytesIO()
    frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:], duration=100)
    descript, calls = _media_describer()
    assert await descript.classify_sticker(buffer.getvalue(), "image/gif", ("shy", "playful")) == "playful"
    assert calls[0]["profile"] == "perception.vision"
    message, = calls[0]["messages"]
    image, = message.images
    assert image.mime_type == "image/png"
    assert "从左到右" in message.content
    assert "shy, playful" in message.content
    png = base64.b64decode(image.url.split(",", 1)[1])
    with Image.open(io.BytesIO(png)) as collage:
        assert collage.width >= 3 * 12 and collage.height >= 3 * 10


async def test_broken_gif_and_missing_pillow_follow_original_path(monkeypatch):
    descript, calls = _media_describer()
    data = b"GIF89a_invalid"
    assert not gif_collage.build_gif_3x3_collage(data).ok
    monkeypatch.setattr(gif_collage, "Image", None)
    assert await descript.classify_sticker(data, "image/gif", ("playful",)) == "playful"
    image, = calls[0]["messages"][0].images
    assert image.mime_type == "image/gif"


async def test_gif_decoding_limits_reject_without_second_attempt(monkeypatch):
    descript, calls = _media_describer()
    monkeypatch.setattr(
        "ling.domains.media.describe.build_gif_3x3_collage",
        lambda _: gif_collage.GifCollageResult(False, None, 0, [], "frame_too_large"),
    )
    with pytest.raises(MediaRefPermanentError):
        await descript.classify_sticker(b"GIF89a_invalid", "image/gif", ("playful",))
    assert calls == []


async def test_auto_tags_apply_to_unedited_records_only_and_preserve_other_writes(tmp_path):
    store = StickerStore(tmp_path / "stickers.json")
    url = "https://images.example.test/test.png"
    legacy = store.add_sticker("旧记录", "shy", url)
    raw = json.loads(store.path.read_text())
    del raw["items"][0]["manual_edited"]
    store.path.write_text(json.dumps(raw))
    changed = store.add_unlabeled_sticker("并发人工编辑", url)
    deleted = store.add_unlabeled_sticker("并发删除", url)
    untouched = store.add_unlabeled_sticker("自动分类", url)
    seen = []

    async def classifier(record):
        seen.append(record.sticker_id)
        if record.sticker_id == changed.sticker_id:
            store.update_sticker_emotion(changed.sticker_id, "cheer")
            store.delete_sticker(deleted.sticker_id)
            store.set_frequency("never")
        return "playful"

    result = await auto_tag_stickers(store, classifier)
    assert legacy.sticker_id not in seen
    records = {record.sticker_id: record for record in store.list_records()}
    assert records[legacy.sticker_id].emotion == "shy"
    assert records[changed.sticker_id].emotion == "cheer"
    assert deleted.sticker_id not in records
    assert records[untouched.sticker_id].emotion == "playful"
    assert result["tagged"] == 1 and store.list_state()["frequency"] == "never"
