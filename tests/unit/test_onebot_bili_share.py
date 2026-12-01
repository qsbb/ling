"""OneBot B 站分享卡片的数组段和 CQ 码解析。"""

import json

import pytest
from connectors.onebot.message import parse_message


def _segment(raw: object) -> dict:
    return {"type": "json", "data": {"data": raw}}


@pytest.mark.parametrize("form", ["object", "json", "double", "escaped", "cq"])
def test_bili_miniapp_card_becomes_readable_share_text(form: str) -> None:
    payload = {
        "meta": {
            "detail_1": {
                "qqdocurl": "https://b23.tv/FakeAbc123?p=2&share=1",
                "desc": "虚构纸桥\n实验",
            }
        }
    }
    raw = json.dumps(payload, ensure_ascii=False)
    escaped = json.dumps(raw, ensure_ascii=False)
    if form == "cq":
        cq = (
            raw.replace("&", "&amp;")
            .replace(",", "&#44;")
            .replace("[", "&#91;")
            .replace("]", "&#93;")
        )
        message = f"前[CQ:json,data={cq}]后"
    else:
        value = {"object": payload, "json": raw, "double": escaped, "escaped": escaped[1:-1]}[form]
        message = [
            {"type": "text", "data": {"text": "前"}},
            _segment(value),
            {"type": "text", "data": {"text": "后"}},
        ]
    result = parse_message(message)
    assert (
        result.text
        == result.display_text
        == "前[分享了B站视频《虚构纸桥 实验》 https://b23.tv/FakeAbc123?p=2]后"
    )
    assert result.parts == result.media_refs == []


@pytest.mark.parametrize(
    "payload",
    [
        {
            "meta": {
                "news": {
                    "jumpUrl": "https://m.bilibili.com/video/av987654321?p=3",
                    "title": "虚构视频",
                }
            }
        },
        {
            "meta": {
                "detail_1": {
                    "qqdocurl": "https://other.invalid",
                    "url": "https://m.bilibili.com/video/av987654321?p=3",
                    "title": "虚构视频",
                }
            }
        },
    ],
)
def test_bili_news_and_detail_url_fields_are_recognized(payload: dict) -> None:
    result = parse_message([_segment(json.dumps(payload))])
    assert (
        result.text
        == result.display_text
        == "[分享了B站视频《虚构视频》 https://www.bilibili.com/video/av987654321?p=3]"
    )


@pytest.mark.parametrize(
    "raw",
    [
        '{"meta":',
        {
            "meta": {
                "news": {"jumpUrl": "https://other.invalid", "title": "https://b23.tv/FakeAbc123"}
            }
        },
        {"meta": {"unrecognized": {"url": "https://b23.tv/FakeAbc123"}}},
        {"meta": {"news": {"jumpUrl": "https://other.invalid/?url=https://b23.tv/FakeAbc123"}}},
        {"meta": {"news": {"jumpUrl": "https://b23.tv.other.invalid/FakeAbc123"}}},
    ],
)
def test_non_bili_or_invalid_card_does_not_add_text(raw: object) -> None:
    result = parse_message([_segment(raw), {"type": "text", "data": {"text": "保留正文"}}])
    assert result.text == result.display_text == "保留正文"
    assert result.parts == result.media_refs == []
