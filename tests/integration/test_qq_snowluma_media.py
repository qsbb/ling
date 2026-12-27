"""Scoped media and AI narration. Synthetic OneBot transport only."""

import pytest
from connectors.onebot.message import parse_message

from ling.capabilities.qq_state import describe_review_refs, keybox
from ling.infra.models import Message, MessageAttachment
from tests.integration.test_qq_snowluma_execution import (
    IMAGE,
    SOURCE,
    as_group,
    projected,
    witnessed,
)
from tests.integration.test_qq_snowluma_execution import (
    setup as setup,
)
from tests.integration.test_qq_snowluma_execution import (
    snow as snow,
)

AUDIO = "https://multimedia.nt.qq.com/demo.silk?rkey=hidden"
VOICES = [
    {
        "type": "日常",
        "characters": [
            {"character_id": "private-voice", "character_name": "明亮", "preview_url": AUDIO}
        ],
    }
]


async def test_group_voice_catalog_to_narration_then_independently_send(snow):
    run, c, calls, res, w, _, tx = snow
    as_group(w)
    res.update(
        get_ai_characters=VOICES, get_ai_record=AUDIO, send_group_ai_record={"message_id": -433}
    )
    schema = (await projected(c, w, "qq_send_group_ai_record"))["qq_send_group_ai_record"]
    assert set(schema["properties"]) == {"text", "group_ref", "voice_ref"}
    listing = (await run("qq_get_ai_characters", {}))["data"]
    assert "hidden" not in str(listing) and "private-voice" not in str(listing)
    voice = listing["voices"][0]
    assert voice["preview_ref"] and voice["name"] == "明亮"
    args = {"voice_ref": voice["voice_ref"], "text": "该吃午饭啦"}
    async with tx() as db:
        summary = await describe_review_refs(db, w, w.subject_id, args, box=keybox(c))
        assert "明亮" in str(summary) and "33333" in str(summary)
    r = await run("qq_get_ai_record", args)
    assert r["status"] == "observed" and r["data"]["sent"] is False
    assert r["data"]["resource_ref"] and "hidden" not in str(r)
    assert not any(a.startswith("send_") for a, _ in calls)
    assert (await run("qq_send_group_ai_record", args | {"character": "fake"}))[
        "status"
    ] == "denied"
    sent = await run("qq_send_group_ai_record", args)
    assert sent["status"] == "succeeded" and sent["data"]["own_message_ref"]
    assert [p for a, p in calls if a == "send_group_ai_record"] == [
        {"group_id": 33333, "character": "private-voice", "text": "该吃午饭啦"}
    ]
    res["send_group_ai_record"] = {"message_id": 0}
    assert (await run("qq_send_group_ai_record", args))["status"] == "unknown"
    res["get_ai_record"] = "file:///local/voice"
    assert (await run("qq_get_ai_record", args))["status"] == "unknown"


async def test_voice_target_cannot_cross_group(snow):
    run, _, calls, res, *_ = snow
    res.update(
        get_group_list=[{"group_id": n, "group_name": "组"} for n in (33333, 44444)],
        get_ai_characters=VOICES,
    )
    a, b = [{"group_ref": x["group_id_ref"]} for x in (await run("qq_get_group_list", {}))["data"]]
    ref = (await run("qq_get_ai_characters", a))["data"]["voices"][0]["voice_ref"]
    assert (await run("qq_send_group_ai_record", b | {"text": "问候", "voice_ref": ref}))[
        "status"
    ] == "denied"
    assert not any(x == "send_group_ai_record" for x, _ in calls)


async def store_attachment(snow, kind):
    await witnessed(snow)
    _, _, _, _, _, _, tx = snow
    segment = {"file": "cache.synthetic", "url": IMAGE + "?fileid=11&rkey=old"}
    (item,) = parse_message([{"type": kind, "data": segment}]).attachments
    async with tx() as db:
        att = await db.get(MessageAttachment, "example")
        att.kind = item.kind
        att.platform_ref = att.platform_ref | item.model_dump(exclude_none=True)


@pytest.mark.parametrize(
    "kind,method,wrong",
    [("image", "get_image", "get_record"), ("record", "get_record", "get_image")],
)
async def test_refresh_original_cached_media_then_ocr_and_withdraw(snow, kind, method, wrong):
    run, _, calls, res, _, _, tx = snow
    await store_attachment(snow, kind)
    url = IMAGE + "?fileid=11&rkey=fresh"
    res[method] = res["get_file"] = {
        "file": url,
        "url": url,
        "file_name": "cache.synthetic",
        "file_size": "1234",
    }
    args = {"message_ref": SOURCE}
    assert (await run("qq_" + wrong, args))["status"] == "denied"
    assert (await run("qq_" + method, args | {"ordinal": 5}))["status"] == "denied"
    assert (await run("qq_get_file", args | {"ordinal": 0}))["status"] == "observed"
    r = await run("qq_" + method, args)
    assert r["status"] == "observed" and "rkey" not in str(r) and "cache.synthetic" not in str(r)
    assert r["data"]["file_size"] == 1234 and r["data"]["content_state"] == "metadata_only"
    assert (method, {"file_id": "cache.synthetic"}) in calls
    ref = r["data"]["resource_ref"]
    if kind == "image":
        res["ocr_image"] = {
            "language": "zh",
            "texts": [
                {"text": "值日表", "confidence": 92, "secret": "hidden"},
                {"text": "https://example.test/private", "confidence": 1.0},
            ],
        }
        ocr = await run("qq_ocr_image", {"resource_ref": ref})
        assert ocr["data"]["texts"][0] == {"text": "值日表", "confidence": 92}
        assert "hidden" not in str(ocr) and "https" not in str(ocr)
        assert ("ocr_image", {"image": url}) in calls
    other = IMAGE + "?fileid=12&rkey=fresh"
    res[method].update(file=other, url=other)
    assert (await run("qq_" + method, args))["status"] == "unknown"
    from datetime import UTC, datetime

    async with tx() as db:
        (await db.get(Message, SOURCE)).retracted_at = datetime.now(UTC)
    assert (await run("qq_ocr_image", {"resource_ref": ref}))["status"] == "denied"
    assert (await run("qq_" + method, args))["status"] == "denied"


async def test_napcat_cache_key_is_not_a_group_file_identifier(setup):
    run, _, calls, res, _, _, _ = setup
    await store_attachment(setup, "image")
    res.update(
        get_group_list=[{"group_id": 33333, "group_name": "图集"}], get_image={"file_name": "图"}
    )
    group = (await run("qq_get_group_list", {}))["data"][0]["group_id_ref"]
    assert (await run("qq_delete_group_file", {"group_ref": group, "file_ref": SOURCE}))[
        "status"
    ] == "denied"
    assert not any(a == "delete_group_file" for a, _ in calls)
    assert (await run("qq_get_image", {"file_ref": SOURCE}))["status"] == "observed"
