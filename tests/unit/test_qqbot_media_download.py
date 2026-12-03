from __future__ import annotations

import httpx
import pytest
from connectors.qqbot.connector import QQBotConnector
from connectors.qqbot.settings import QQBotConfig

from ling.ports.channel import ChannelError

CDN = "https://multimedia.nt.qq.com.cn/download?appid=example"


@pytest.mark.parametrize(
    "url",
    [
        "https://other.example/image",
        "https://badqpic.cn/p.png",
        "http://gchat.qpic.cn/p",
        "https://gchat.qpic.cn:8443/p",
        "https://user:pass@gchat.qpic.cn/p",
    ],
)
async def test_unapproved_attachment_does_not_request(url: str) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("no GET"))
    ) as http:
        with pytest.raises(ChannelError):
            await QQBotConnector(QQBotConfig(), http=http).fetch_media(url)


@pytest.mark.parametrize("case", ["ok", "redirect", "declared_large", "stream_large", "compressed"])
async def test_cdn_read_stays_bounded_and_unauthenticated(case: str) -> None:
    calls = []

    def serve(r: httpx.Request) -> httpx.Response:
        assert str(r.url) == CDN and "Authorization" not in r.headers and "Cookie" not in r.headers
        calls.append(str(r.url))
        if case == "redirect":
            return httpx.Response(302, headers={"location": "https://other.example/next"})
        if case == "compressed":
            return httpx.Response(200, headers={"content-encoding": "gzip"}, content=b"")
        if case == "declared_large":
            return httpx.Response(200, headers={"content-length": "1000"}, content=b"a")
        if case == "stream_large":
            return httpx.Response(200, headers={"content-length": "1"}, content=b"12345")
        return httpx.Response(200, headers={"content-type": "audio/silk"}, content=b"1234")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(serve),
        follow_redirects=True,
        headers={"Authorization": "QQBot dummy", "Cookie": "private=1"},
    ) as http:
        bot = QQBotConnector(QQBotConfig(media_download_max_bytes=4), http=http)
        if case == "ok":
            assert await bot.fetch_media(CDN) == (b"1234", "audio/silk")
        else:
            with pytest.raises(ChannelError):
                await bot.fetch_media(CDN)
        assert calls == [CDN]
