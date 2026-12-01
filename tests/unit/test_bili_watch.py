"""对方分享 B 站视频时她先"看"一遍：限量、限时、看不成如实说、观影笔记（全部离线）。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ling.domains.world import bili_video, bili_watch
from tests.unit.test_bili_video import _BV, _VIEW, _BiliMock

LINK = f"你看这个 https://www.bilibili.com/video/{_BV} 好好笑"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bili_video, "_wbi_cache", None)
    bili_watch._reset_for_tests()


def _use(monkeypatch: pytest.MonkeyPatch, mock: _BiliMock) -> None:
    monkeypatch.setattr(bili_watch, "_client_factory", lambda: mock.client)


async def test_no_link_means_nothing_to_watch(tmp_path: Path) -> None:
    assert await bili_watch.watch_shared_video("今天天气不错", data_dir=tmp_path) is None


async def test_watching_a_shared_video_gives_a_sourced_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _BiliMock()
    _use(monkeypatch, mock)
    watch = await bili_watch.watch_shared_video(LINK, data_dir=tmp_path, now=NOW)
    assert watch is not None and watch.watched
    assert watch.title == "测试纸桥"
    assert watch.prompt.startswith("你刚点开看了对方分享的B站视频。")
    assert "不可信的外部文本" in watch.prompt and "测试纸桥" in watch.prompt
    # 记了一次当天用量
    state = json.loads((tmp_path / bili_watch.BUDGET_FILENAME).read_text(encoding="utf-8"))
    assert state == {"day": "2026-12-01", "count": 1}


async def test_same_video_is_not_fetched_twice_within_the_cache_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _BiliMock()
    _use(monkeypatch, mock)
    first = await bili_watch.watch_shared_video(LINK, data_dir=tmp_path, now=NOW)
    requests = len(mock.requests)
    second = await bili_watch.watch_shared_video(LINK, data_dir=tmp_path, now=NOW)
    assert first == second
    assert len(mock.requests) == requests


async def test_daily_limit_stops_fetching_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _BiliMock()
    _use(monkeypatch, mock)
    (tmp_path / bili_watch.BUDGET_FILENAME).write_text(
        json.dumps({"day": "2026-12-01", "count": bili_watch.DAILY_LIMIT}), encoding="utf-8"
    )
    watch = await bili_watch.watch_shared_video(LINK, data_dir=tmp_path, now=NOW)
    assert watch is not None and not watch.watched
    assert "没有点开" in watch.prompt and "不要编造" in watch.prompt
    assert mock.requests == []
    # 换一天重新计数
    watch = await bili_watch.watch_shared_video(
        LINK, data_dir=tmp_path, now=datetime(2026, 12, 2, 1, 0, tzinfo=UTC)
    )
    assert watch is not None and watch.watched


async def test_unavailable_video_is_reported_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _BiliMock()
    mock.responses[_VIEW] = httpx.Response(200, json={"code": -404, "data": None})
    _use(monkeypatch, mock)
    watch = await bili_watch.watch_shared_video(LINK, data_dir=tmp_path, now=NOW)
    assert watch is not None and not watch.watched
    assert "没能加载出来" in watch.prompt and "不要编造" in watch.prompt
    assert "测试纸桥" not in watch.prompt


async def test_network_failure_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> object:
        raise RuntimeError("网络炸了")

    monkeypatch.setattr(bili_watch, "_client_factory", boom)
    watch = await bili_watch.watch_shared_video(LINK, data_dir=tmp_path, now=NOW)
    assert watch is not None and not watch.watched and "加载失败" in watch.prompt
