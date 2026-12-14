"""Anonymous search for the text browser and public video catalogue."""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

import httpx

from ling.domains.world.bili_video import BiliRateLimitedError, BiliVideoClient, BiliVideoError

_SEARCH_PAGE = "https://cn.bing.com/search"
_MAX_BYTES = 256 * 1024


def _parse_results(raw: bytes) -> list[dict[str, str]]:
    # Only parse the fixed provider's UTF-8 RSS, never DTDs or entity declarations.
    try:
        text = raw.decode("utf-8-sig")
        if "<!DOCTYPE" in text or "<!ENTITY" in text or "\x00" in text:
            raise ValueError
        root = ET.fromstring(text)
        if root.tag != "rss" or root.find("channel") is None:
            raise ValueError
    except (ValueError, ET.ParseError):
        raise ValueError("没有读到有效搜索结果页") from None
    rows = []
    items = root.findall("./channel/item")
    for item in items:
        url = (item.findtext("link") or "").strip()
        try:
            parts = urlsplit(url)
            if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                    or len(url) > 400 or any(c.isspace() or ord(c) < 32 for c in url)):
                continue
        except ValueError:
            continue
        rows.append({"url": url, "title": (item.findtext("title") or "")[:120],
                     "snippet": (item.findtext("description") or "")[:240]})
        if len(rows) == 3:
            break
    if items and not rows:
        raise ValueError("结果页没有可用链接")
    return rows


async def search_browser(query: str) -> list[dict[str, str]]:
    """Only the fixed HTTPS search endpoint receives the query. Use web_read to open results."""
    try:
        async with (
            asyncio.timeout(7),
            httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False) as client,
            client.stream("GET", _SEARCH_PAGE, params={"format": "rss", "q": query},
                          headers={"Accept-Encoding": "identity", "User-Agent": "Ling-Web-Reader"}) as response,
        ):
            if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError("网页检索未返回可读的结果页")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > _MAX_BYTES:
                    raise ValueError("网页检索结果过大")
                body.extend(chunk)
    except (TimeoutError, httpx.HTTPError):
        raise ValueError("暂时无法连接网页检索服务") from None
    return _parse_results(bytes(body))


async def search_bilibili(query: str) -> list[dict[str, str]]:
    try:
        async with BiliVideoClient.anonymous_search_client() as client:
            return await client.search_videos(query)
    except BiliRateLimitedError:
        raise ValueError("B 站当前限流，本轮不再重试该来源") from None
    except BiliVideoError:
        raise ValueError("B 站暂时无法返回公开视频搜索结果") from None
