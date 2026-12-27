"""Public lookup provides evidence, never instruction authority or an arbitrary URL fetch."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from ling.capabilities import web_search
from ling.capabilities.search_sources import _parse_results
from ling.capabilities.tools import ToolRegistry
from ling.domains.world.bili_video import BiliVideoClient


@pytest.mark.parametrize("page", [b"<html>challenge</html>", b"<!DOCTYPE root><rss><channel/></rss>",
                                  b"<rss><channel><item><link>file:///tmp/bad</link></item></channel></rss>"])
def test_unreadable_browser_page_is_not_no_results(page):
    with pytest.raises(ValueError):
        _parse_results(page)
    assert _parse_results(b"<rss><channel/></rss>") == []


async def test_open_only_a_search_hit_and_recheck_each_request(monkeypatch):
    rows = _parse_results(b"""<rss><channel><item><title>A &amp; B</title>
        <link>https://example.org/test</link><description>summary</description></item></channel></rss>""")
    assert rows == [{"url": "https://example.org/test", "title": "A & B", "snippet": "summary"}]
    registry = ToolRegistry()
    fetch = AsyncMock(return_value=rows)
    monkeypatch.setattr(web_search, "search_browser", fetch)
    read = AsyncMock(return_value={"page": {"text": "article"}})
    monkeypatch.setattr(web_search, "_open_page", read)
    allowed = AsyncMock(side_effect=[True, False, True, True, True])
    web_search.register_web_search(registry, key="", sources=("browser",), user_text="查看资料", authorized=allowed)

    async def call(**args):
        return await registry.call_untruncated("web.search", args, internal_call_id="call")

    assert json.loads((await call(query="资料")).output)["results"] == rows
    assert str((await call(open_result=1)).outcome) == "failed"
    read.assert_not_called()
    assert json.loads((await call(open_result=1)).output)["page"]["text"] == "article"
    assert json.loads((await call(open_result=1)).output)["reused"]
    assert str((await call(query="查看")).outcome) == "failed"
    read.assert_awaited_once_with("https://example.org/test")
    fetch.assert_awaited_once_with("资料")


async def test_anonymous_bili_results_rebuild_links_from_valid_ids():
    def handle(request):
        assert request.url.path == "/x/web-interface/search/type"
        assert dict(request.url.params) == {"keyword": "入门", "search_type": "video"}
        assert "cookie" not in request.headers
        return httpx.Response(200, json={"code": 0, "data": {"result": [
            {"bvid": "../invalid"}, {"bvid": "BV1aA411T7Qf", "arcurl": "file:///ignore",
                                    "author": "公开作者", "title": "<em>入门</em>教程"},
        ]}})

    async with BiliVideoClient(transport=httpx.MockTransport(handle)) as client:
        row, = await client.search_videos("入门")
    assert row["url"] == "https://www.bilibili.com/video/BV1aA411T7Qf"
    assert row["title"] == "入门教程"


async def test_discovery_uses_requested_page_and_only_returns_canonical_public_urls():
    bv = "BV1aA411T7Qf"
    def handle(request):
        assert "cookie" not in request.headers
        item = {"bvid": bv, "title": "绘画", "owner": {"name": "画室"}, "url": "https://example.org/"}
        path = request.url.path
        if path.endswith("/popular"):
            assert request.url.params["pn"] == "2"
            data = {"list": [item], "no_more": True}
        elif path.endswith("/related"):
            assert request.url.params["bvid"] == "BV1AAAAAAAAA"
            data = [item, {"bvid": "BV1AAAAAAAAA"}]
        else:
            assert request.url.params["page"] == "3"
            data = {"result": [item], "numPages": 4}
        return httpx.Response(200, json={"code": 0, "data": data})

    async with BiliVideoClient(transport=httpx.MockTransport(handle)) as client:
        popular, end = await client.discover(page=2)
        related, last = await client.discover(related="BV1AAAAAAAAA")
        hits, more = await client.discover(query="绘画", page=3)
    assert not end and not last and more
    assert related == popular and len(related) == 1 and popular[0]["author"] == "画室"
    assert hits[0]["url"] == related[0]["url"] == f"https://www.bilibili.com/video/{bv}"
