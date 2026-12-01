"""对方分享 B 站视频时，她先「看」一遍再回（E4 第一阶段，见 D:\\lingxi\\设计-20261201.md §4.2）。

取数与整理在 `bili_video.py`（视频信息、字幕节选、热评、弹幕摘要，全部带来源
标注、按不可信外部文本处理）。本模块只做接线需要的三件事：

1. **限量**：同一视频 30 分钟内不重复取；每天最多取 `DAILY_LIMIT` 个（防止
   有人刷链接让她一直往外发请求）。
2. **限时**：回复前最多等 `WATCH_TIMEOUT_SECONDS`；超时/失败就如实告诉她
   "没能打开"——**宁可说没看成，也不能让她凭标题编内容**。
3. **观影笔记**：真的看成且回复已发出后，由调用方（`kernel/bridge`）把
   「我看了B站视频《…》」写进自述台账（`actor_public`，`CANON_TTL_HOURS`），
   之后聊天能前后一致地提起。写台账跨到 persona 领域，所以不放在这里。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ling.domains.world.bili_video import (
    BiliVideoClient,
    VideoWatchDigest,
    find_video_refs,
    render_for_prompt,
    watch_video,
)

__all__ = [
    "DAILY_LIMIT",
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
#: 每天最多取几个视频（按 UTC 日期计）。
DAILY_LIMIT = 40
#: 进上下文的字数上限。
PROMPT_BUDGET = 2400
#: 观影笔记在自述台账里保留多久。
CANON_TTL_HOURS = 72.0
BUDGET_FILENAME = "bili-watch-budget.json"

_UNOPENED = (
    "对方分享了一个B站视频，你点开了但没能加载出来（{why}）。"
    "你不知道视频里讲了什么，不要编造视频内容。"
)
_OVER_LIMIT = (
    "对方分享了一个B站视频，你今天已经看了很多视频，这次没有点开。"
    "你不知道视频里讲了什么，不要编造视频内容。"
)

# 测试替换点：返回一个可 `async with` 的 BiliVideoClient。
_client_factory = BiliVideoClient
_cache: dict[str, tuple[float, VideoWatchDigest]] = {}


@dataclass(frozen=True)
class SharedWatch:
    """这次看视频的结果。``prompt`` 进本轮上下文；``watched`` 为真才写观影笔记。"""

    prompt: str
    watched: bool
    title: str = ""


def _take_budget(data_dir: Path, now: datetime) -> bool:
    """今天还能不能再取一个。记账失败按"能"处理（不因本地文件问题拒看）。"""
    from ling.infra.json_store import atomic_write_json, lock_json

    path = Path(data_dir) / BUDGET_FILENAME
    day = now.astimezone(UTC).date().isoformat()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with lock_json(path):
            import json

            try:
                state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            except (OSError, ValueError):
                state = {}
            count = int(state.get("count", 0)) if state.get("day") == day else 0
            if count >= DAILY_LIMIT:
                return False
            atomic_write_json(path, {"day": day, "count": count + 1})
    except OSError as exc:
        logger.info("B站观看记账失败，按可看处理: %s", type(exc).__name__)
    return True


async def watch_shared_video(
    text: str, *, data_dir: Path, now: datetime | None = None
) -> SharedWatch | None:
    """正文里有 B 站视频就看一遍；没有返回 ``None``。只看第一个。"""
    refs = find_video_refs(text or "", limit=1)
    if not refs:
        return None
    ref = refs[0]
    key = ref.url
    cached = _cache.get(key)
    if cached is not None and cached[0] > time.monotonic():
        digest = cached[1]
    else:
        if not _take_budget(data_dir, now or datetime.now(UTC)):
            return SharedWatch(prompt=_OVER_LIMIT, watched=False)
        try:
            async with _client_factory() as client:
                digest = await asyncio.wait_for(
                    watch_video(ref, client=client, budget_chars=PROMPT_BUDGET),
                    timeout=WATCH_TIMEOUT_SECONDS,
                )
        except TimeoutError:
            return SharedWatch(prompt=_UNOPENED.format(why="加载超时"), watched=False)
        except Exception as exc:  # noqa: BLE001 - 看不成不能拖垮回复
            logger.info("B站视频取数失败: %s", type(exc).__name__)
            return SharedWatch(prompt=_UNOPENED.format(why="加载失败"), watched=False)
        if digest.available:
            _cache[key] = (time.monotonic() + CACHE_TTL_SECONDS, digest)
    if not digest.available:
        why = "视频不可见或已失效" if any("unavailable" in m for m in digest.missing) else "加载失败"
        return SharedWatch(prompt=_UNOPENED.format(why=why), watched=False)
    body = render_for_prompt(digest, budget_chars=PROMPT_BUDGET)
    lead = "你刚点开看了对方分享的B站视频。"
    if not digest.has_subtitles:
        lead += "这个视频没取到字幕，你只知道下面这些信息，不清楚的部分不要编。"
    return SharedWatch(prompt=f"{lead}\n{body}", watched=True, title=digest.title)


def _reset_for_tests() -> None:
    _cache.clear()


