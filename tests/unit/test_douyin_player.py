"""No external site or player is opened in these tests."""

import httpx
import pytest

from ling.domains.world import douyin_player as dy

VIDEO = "7312345678901234567"
PLAYER = f"https://open.douyin.com/player/video?vid={VIDEO}&amp;autoplay=0"


def _response(src=PLAYER):
    return httpx.Response(200, json={"err_no": 0, "log_id": "private", "data": {
        "iframe_code": f'<iframe src="{src}" referrerpolicy="unsafe-url" onload="ignored"></iframe>',
        "video_title": "  星星  ", "video_width": 720, "video_height": 1280,
    }})


@pytest.mark.parametrize("short", [True, False])
async def test_explicit_public_player_uses_only_id_and_fixed_origins(short):
    calls = []

    def request(req: httpx.Request):
        assert req.method == "GET" and not req.headers.get("cookie") and "authorization" not in req.headers
        calls.append(str(req.url))
        if req.url.host == "v.douyin.com":
            return httpx.Response(302, headers={
                "Location": f"https://www.iesdouyin.com/share/video/{VIDEO}/?private=discard",
                "Set-Cookie": "tracking=discard; Domain=douyin.com",
            })
        return _response()

    result = await dy.preview("short:_token-" if short else "video:" + VIDEO, transport=httpx.MockTransport(request))
    assert calls == (["https://v.douyin.com/_token-/"] if short else []) + [dy.PLAYER_API + "?video_id=" + VIDEO]
    assert result == dy.Preview(VIDEO, "星星", 720, 1280)


@pytest.mark.parametrize("value", [
    "http://open.douyin.com/player/video?vid=" + VIDEO,
    "https://open.douyin.com.invalid/player/video?vid=" + VIDEO,
    "https://open.douyin.com/player/video?vid=123",
    PLAYER + "&vid=" + VIDEO, PLAYER.replace("player/video", "other"), "",
])
async def test_rejects_other_players(value):
    with pytest.raises(dy.Unavailable):
        await dy.preview("video:" + VIDEO, transport=httpx.MockTransport(lambda req: _response(value)))


@pytest.mark.parametrize("location", [
    "https://v.douyin.com/next/", "https://www.douyin.com/note/33", "https://other.example/?modal_id=33",
    "https://www.douyin.com@example.org/video/123", "https://example.org/?url=https://www.douyin.com/video/33",
])
async def test_short_links_never_follow_redirects(location):
    calls = []

    def bad(req):
        calls.append(str(req.url))
        return httpx.Response(302, headers={"location": location})

    with pytest.raises(dy.Unavailable):
        await dy.preview("short:demo", transport=httpx.MockTransport(bad))
    assert calls == ["https://v.douyin.com/demo/"]


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"err_no": 7, "err_msg": "private"}),
    httpx.Response(429), httpx.Response(200, text="private"), httpx.Response(200, content=b"!" * 65537),
    httpx.Response(200, json={"err_no": 0, "data": {}}),
])
async def test_provider_errors_do_not_pass_through_raw_responses(response):
    with pytest.raises(dy.Unavailable) as err:
        await dy.preview("video:" + VIDEO, transport=httpx.MockTransport(lambda req: response))
    assert "private" not in str(err.value)
