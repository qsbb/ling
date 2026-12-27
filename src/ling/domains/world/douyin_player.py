"""Explicit owner preview via Douyin's official get_iframe_by_video endpoint.

Never follow a vendor-supplied URL, forward browser state, inject remote HTML or
read media here. The browser receives an ID, plain title and aspect ratio only.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx

PLAYER_API = "https://open.douyin.com/api/douyin/v1/video/get_iframe_by_video"
VIDEO_ID = r"[1-9][0-9]{0,23}"
SHARE = r"[-_A-Za-z0-9]{1,80}"


@dataclass(frozen=True)
class Preview:
    video_id: str
    title: str
    width: int | None
    height: int | None


class Unavailable(Exception):
    """Only locally authored, displayable explanations."""


def parse_url(url: str) -> tuple[str, str] | None:
    if len(url) > 2048 or re.search(r"[\x00-\x20\x7f\\]", url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != parsed.hostname:
        return None
    if parsed.hostname == "v.douyin.com" and (short := re.fullmatch(rf"/({SHARE})/?", parsed.path)):
        return "short", short[1]
    if parsed.hostname not in {"www.douyin.com", "douyin.com", "www.iesdouyin.com"}:
        return None
    if match := re.fullmatch(rf"/(?:share/)?(video|note)/({VIDEO_ID})/?", parsed.path):
        return match[1], match[2]
    modal = parse_qs(parsed.query).get("modal_id")
    if (parsed.hostname != "www.iesdouyin.com" and modal and len(modal) == 1
            and re.fullmatch(VIDEO_ID, modal[0])):
        return "video", modal[0]
    return None


class _PlayerMarkup(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str | None] = []

    def handle_starttag(self, tag, attrs):
        if tag == "iframe":
            self.sources.extend(value for name, value in attrs if name == "src")


def _verified(data, code: str) -> Preview:
    if not isinstance(data, dict) or type(data.get("err_no")) is not int or data["err_no"] != 0:
        raise Unavailable("抖音未提供公开播放器，请到原站确认作品是否可见")
    item = data.get("data")
    if not isinstance(item, dict) or not isinstance(item.get("iframe_code"), str):
        raise Unavailable("暂未获取到抖音播放器，请稍后再试或去原站")
    markup = _PlayerMarkup()
    markup.feed(item["iframe_code"])
    markup.close()
    src = markup.sources[0] if len(markup.sources) == 1 else None
    url = urlsplit(src or "")
    if (url.scheme, url.netloc, url.path) != ("https", "open.douyin.com", "/player/video") or (
        parse_qs(url.query, keep_blank_values=True).get("vid") != [code]
    ):
        raise Unavailable("抖音返回的播放器与本条作品不一致，请去原站查看")
    title = item.get("video_title")
    w, h = item.get("video_width"), item.get("video_height")
    if type(w) is not int or type(h) is not int or min(w, h) < 1:
        w = h = None
    return Preview(code, title.strip()[:240] if isinstance(title, str) else "", w, h)


async def _resolve_share(client: httpx.AsyncClient, token: str) -> str:
    async with client.stream("GET", f"https://v.douyin.com/{token}/") as result:
        target = parse_url(result.headers.get("location", "")) if result.is_redirect else None
    if not target:
        raise Unavailable("这条短链接没有给出明确的作品编号，请粘贴抖音视频长链接或去原站")
    kind, code = target
    if kind != "video":
        raise Unavailable("这条分享未指向可预览的视频，请去抖音查看")
    return code


async def preview(key: str, *, transport: httpx.AsyncBaseTransport | None = None) -> Preview:
    kind, _, code = key.partition(":")
    short = kind == "short" and re.fullmatch(SHARE, code)
    if not short and not (kind == "video" and re.fullmatch(VIDEO_ID, code)):
        raise Unavailable("仅支持已保存的抖音视频或视频短链接")
    try:
        async with asyncio.timeout(10), httpx.AsyncClient(
            follow_redirects=False, transport=transport, timeout=7,
        ) as client:
            if short:
                code = await _resolve_share(client, code)
                client.cookies.clear()
            async with client.stream("GET", PLAYER_API, params={"video_id": code}) as result:
                result.raise_for_status()
                body = bytearray()
                async for chunk in result.aiter_bytes():
                    if len(body) + len(chunk) > 64 * 1024:
                        raise Unavailable("抖音播放器信息超出预期大小，请去原站查看")
                    body.extend(chunk)
            return _verified(json.loads(body), code)
    except (httpx.HTTPError, TimeoutError, ValueError, RecursionError) as exc:
        raise Unavailable("暂时无法加载抖音播放器，请稍后再试或去原站") from exc
