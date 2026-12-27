"""Translate platform references into typed shelf entries without forwarding tracking data."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, urlsplit

from ling.domains.media.library import Source
from ling.domains.world import bili_watch
from ling.domains.world.bili_video import VideoRef, VideoTarget, resolve_lines


@dataclass(frozen=True)
class Resolution:
    line: int
    source: Source | None = None
    issue: str = ""
    parts: tuple[dict, ...] = ()
    correction: dict | None = None


def bilibili(target: VideoTarget) -> Source:
    info, part = target.info, target.part
    return Source(
        "bilibili", f"{info.bvid}:{part.cid}", info.title[:240], info.uploader[:120],
        {
            "kind": "bilibili", "bvid": info.bvid, "cid": part.cid,
            "url": replace(target.ref, start_sec=None).url,
            "page": part.page, "parts": len(info.pages), "part_title": part.title[:180],
            "duration_sec": part.duration_sec, "category": info.category[:80],
            "tags": [tag[:80] for tag in info.tags[:24]], "intro": info.description[:400],
        }, target.start_sec,
    )


def douyin_link(value: str) -> Source | None:
    """No server fetch. Keep only an exact video, gallery or validated share-code URL."""
    if len(value) > 2048:
        return None
    links = re.findall(r"https?://[a-zA-Z0-9.]+[^\s<>，。！？、]*", value)
    if len(links) > 1:
        return None
    value = links[0] if links else value.strip()
    if re.search(r"[\x00-\x20\x7f\\]", value):
        return None
    try:
        parsed = urlsplit(value if "://" in value else "https://" + value)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != parsed.hostname:
        return None
    if parsed.hostname == "v.douyin.com" and (short := re.fullmatch(r"/([-_A-Za-z0-9]{1,80})/?", parsed.path)):
        code = short[1]
        return Source("douyin", "short:" + code, "抖音分享链接", "",
                      {"kind": "link", "url": f"https://v.douyin.com/{code}/"})
    if parsed.hostname not in {"www.douyin.com", "douyin.com", "www.iesdouyin.com"}:
        return None
    match = re.fullmatch(r"/(?:share/)?(video|note)/([1-9][0-9]{0,23})/?", parsed.path)
    modal = parse_qs(parsed.query).get("modal_id")
    if match:
        kind, code = match[1], match[2]
    elif parsed.hostname != "www.iesdouyin.com" and modal and len(modal) == 1 and re.fullmatch(
        r"[1-9][0-9]{0,23}", modal[0]
    ):
        kind, code = "video", modal[0]
    else:
        return None
    label = "抖音图文" if kind == "note" else "抖音视频"
    return Source("douyin", f"{kind}:{code}", f"{label} · {code}", "",
                  {"kind": "link", "url": f"https://www.douyin.com/{kind}/{code}", "type": kind, "id": code})


async def resolve(platform: str, values: list[str]) -> list[Resolution]:
    results = []
    if platform == "douyin":
        for number, value in enumerate(values, 1):
            source = douyin_link(value)
            results.append(Resolution(number, source, "" if source else "请粘贴一条有效的抖音作品或分享链接"))
        return results
    async with bili_watch._open_client() as client:
        for line in await resolve_lines(client, values):
            info = line.target.info if line.target else line.alternatives
            if not info:
                results.append(Resolution(line.line, issue=line.issue))
            else:
                parts = tuple({
                    "page": p.page, "cid": p.cid, "title": p.title[:180], "duration_sec": p.duration_sec,
                } for p in info.pages)
                if line.target:
                    results.append(Resolution(line.line, bilibili(line.target), parts=parts))
                else:
                    # No valid source exists until the owner explicitly selects an actual part.
                    results.append(Resolution(line.line, issue=line.issue, parts=parts, correction={
                        "title": info.title, "author": info.uploader,
                        "details": {"url": VideoRef(bvid=info.bvid).url, "kind": "bilibili"},
                    }))
    return results
