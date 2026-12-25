"""对方分享 B 站视频时，她先「看」一遍再回。

取数与整理在 `bili_video.py`（视频信息、字幕节选、热评、弹幕摘要，全部带来源
标注、按不可信外部文本处理）。本模块只做接线需要的三件事：

1. **复用**：同一视频的并发请求合并取数，成功后缓存 30 分钟。
2. **限时**：回复前最多等 `WATCH_TIMEOUT_SECONDS`；超时/失败就如实告诉她
   "没能打开"——**宁可说没看成，也不能让她凭标题编内容**。
3. **资料观察**：成功只证明打开资料页和交给本轮的字幕节选；没有播放或取帧回执。
   私聊可记下与该联系人一起读过资料页，群聊不写全角色公开自述。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from ling.domains.world.bili_video import (
    BiliVideoClient,
    VideoRef,
    VideoWatchDigest,
    _Cooldown,
    find_video_refs,
    render_for_prompt,
    watch_video,
)

__all__ = [
    "WATCH_TIMEOUT_SECONDS",
    "CANON_TTL_HOURS",
    "SharedWatch",
    "watch_shared_video",
]

logger = logging.getLogger("ling.domains.world.bili_watch")

#: 回复前最多等多久（含短链解析、视频信息、字幕、热评、弹幕）。
WATCH_TIMEOUT_SECONDS = 12.0
#: 同一视频的取数结果缓存多久。
CACHE_TTL_SECONDS = 30 * 60
#: 取数失败（不可用/超时/异常）的短缓存时长，避免重复请求死链。
FAILURE_CACHE_TTL_SECONDS = 3 * 60
#: 进上下文的字数上限。
PROMPT_BUDGET = 2400
#: 观影笔记在自述台账里保留多久。
CANON_TTL_HOURS = 72.0

_UNOPENED = (
    "对方分享了一个B站视频，你点开了但没能加载出来（{why}）。"
    "你不知道视频里讲了什么，不要编造视频内容。"
)

# 测试替换点：返回一个可 `async with` 的 BiliVideoClient。
_client_factory = BiliVideoClient
_cache: dict[str, tuple[float, VideoWatchDigest]] = {}
_cooldowns: dict[str, _Cooldown] = {}
_fetch_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


@dataclass(frozen=True)
class SharedWatch:
    """这次资料页访问的结果。``prompt`` 进本轮上下文；``watched`` 只表示真实播放，不由资料页置真。"""

    prompt: str
    watched: bool
    title: str = ""
    page_opened: bool = False
    cached: bool = False
    subtitle_starts: tuple[float, ...] = ()


def _open_client() -> Any:
    """构造客户端并共享进程级限流退避表，兼容测试中的零参 factory 替换。"""
    if _client_factory is BiliVideoClient:
        return BiliVideoClient(cooldowns=_cooldowns)
    try:
        sig = inspect.signature(_client_factory)
    except (TypeError, ValueError):
        return _client_factory()
    params = sig.parameters
    if "cooldowns" in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    ):
        return _client_factory(cooldowns=_cooldowns)
    return _client_factory()


def _cache_key(ref: VideoRef) -> str:
    """生成规范缓存键：直链按 bvid/aid + 分 P 归一，短链按规范 URL。"""
    if ref.short_code is not None:
        return ref.url
    page = ref.page or 1
    if ref.bvid is not None:
        return f"bvid:{ref.bvid}:p{page}"
    return f"aid:{ref.aid}:p{page}"


def _prune_cache(now_mono: float) -> None:
    expired = [key for key, (expires_at, _) in _cache.items() if expires_at <= now_mono]
    for key in expired:
        _cache.pop(key, None)


def _store_cache(
    raw_ref: VideoRef,
    digest: VideoWatchDigest,
    *,
    now_mono: float,
    ttl_seconds: float,
) -> None:
    _prune_cache(now_mono)
    expires_at = now_mono + ttl_seconds
    entry = (expires_at, digest)
    keys = {_cache_key(raw_ref), raw_ref.url}
    if digest.ref != raw_ref:
        keys.add(_cache_key(digest.ref))
        keys.add(digest.ref.url)
    for key in keys:
        _cache[key] = entry


def _failure_reason(digest: VideoWatchDigest) -> str:
    if "watch_timeout" in digest.missing:
        return "加载超时"
    if any("unavailable" in item for item in digest.missing):
        return "视频不可见或已失效"
    return "加载失败"


async def watch_shared_video(
    text: str, *, data_dir: Path, now: datetime | None = None
) -> SharedWatch | None:
    """正文里有 B 站视频就看一遍；没有返回 ``None``。只看第一个。"""
    refs = find_video_refs(text or "", limit=1)
    if not refs:
        return None
    ref = refs[0]
    # 保留旧调用方的 data_dir、now 参数。缓存和请求合并均按视频及分 P 区分。
    key = _cache_key(ref)
    async with _fetch_locks.setdefault(key, asyncio.Lock()):
        now_mono = time.monotonic()
        _prune_cache(now_mono)
        cached = _cache.get(key) or _cache.get(ref.url)
        if cached is not None:
            return _render(cached[1], used_cache=True)
        try:
            async with _open_client() as client:
                digest = await asyncio.wait_for(
                    watch_video(ref, client=client, budget_chars=PROMPT_BUDGET),
                    timeout=WATCH_TIMEOUT_SECONDS,
                )
        except TimeoutError:
            failed = VideoWatchDigest(ref, available=False, missing=("watch_timeout",))
            _store_cache(ref, failed, now_mono=time.monotonic(), ttl_seconds=FAILURE_CACHE_TTL_SECONDS)
            return SharedWatch(prompt=_UNOPENED.format(why="加载超时"), watched=False)
        except Exception as exc:  # noqa: BLE001 - 看不成不能拖垮回复
            logger.info("B站视频取数失败: %s", type(exc).__name__)
            failed = VideoWatchDigest(ref, available=False, missing=("watch_error",))
            _store_cache(ref, failed, now_mono=time.monotonic(), ttl_seconds=FAILURE_CACHE_TTL_SECONDS)
            return SharedWatch(prompt=_UNOPENED.format(why="加载失败"), watched=False)
        ttl = CACHE_TTL_SECONDS if digest.available else FAILURE_CACHE_TTL_SECONDS
        _store_cache(ref, digest, now_mono=time.monotonic(), ttl_seconds=ttl)
    return _render(digest, used_cache=False)


def _render(digest: VideoWatchDigest, *, used_cache: bool) -> SharedWatch:
    if not digest.available:
        return SharedWatch(prompt=_UNOPENED.format(why=_failure_reason(digest)), watched=False)
    starts: list[float] = []
    body = render_for_prompt(digest, budget_chars=PROMPT_BUDGET, subtitle_starts=starts)
    lead = ("使用已有的视频资料，没有重新打开资料页" if used_cache else "打开了对方分享的B站视频资料页")
    lead += "；没有实际播放，也没看到画面。"
    if not digest.has_subtitles:
        lead += "没有取得字幕。"
    return SharedWatch(prompt=f"{lead}\n{body}", watched=False, title=digest.title,
                       page_opened=not used_cache, cached=used_cache, subtitle_starts=tuple(starts))


def _reset_for_tests() -> None:
    _cache.clear()
    _cooldowns.clear()
