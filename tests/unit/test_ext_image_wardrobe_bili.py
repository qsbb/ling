"""E3 真生图执行器/衣橱一致性与 E4 B站弹幕折叠/限流退避/观影自述台账单元测试。"""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ling.capabilities.image_executor import (
    ImageGenerationResult,
    ImageProviderEndpoint,
    execute_creative_image,
)
from ling.domains.persona.self_canon import SelfCanonStore, render_self_canon_hint
from ling.domains.world.danmaku_digest import (
    BiliPollBackoff,
    DanmakuItem,
    build_bili_watch_canon_entry,
    fold_danmaku_digest,
)
from ling.domains.world.wardrobe import (
    WARDROBE_FILENAME,
    DailyOutfit,
    OutfitItem,
    WardrobeStore,
    select_or_get_daily_outfit,
)


def _endpoints() -> tuple[ImageProviderEndpoint, ImageProviderEndpoint]:
    primary = ImageProviderEndpoint(
        name="primary-img",
        base_url="https://img-primary.example.test/v1/",
        api_key="test-token-primary",
        model="flux-schnell-v1",
        timeout_seconds=12.0,
    )
    backup = ImageProviderEndpoint(
        name="backup-img",
        base_url="https://img-backup.example.test/v1",
        api_key="test-token-backup",
        model="sdxl-lightning-v1",
        timeout_seconds=15.0,
    )
    return primary, backup


# ---------------------------------------------------------------------------
# E3.1: 真生图执行器与计费安全故障切换
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_creative_image_merges_outfit_tags_and_records_recipe() -> None:
    primary, _ = _endpoints()
    captured_requests: list[tuple[str, dict[str, str], dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append((str(request.url), dict(request.headers), body))
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "url": "https://cdn.example.test/generated/selfie_01.png",
                        "revised_prompt": "windowside reading, outfit: cream knit cardigan",
                    }
                ]
            },
        )

    result = await execute_creative_image(
        "sitting by rain-streaked cafe window",
        [primary],
        outfit_tags="cream knit cardigan, pleated skirt",
        negative_prompt="blurry, extra fingers",
        transport=httpx.MockTransport(handler),
    )

    assert isinstance(result, ImageGenerationResult)
    assert result.ok is True
    assert result.provider_name == "primary-img"
    assert result.image_url_or_b64 == "https://cdn.example.test/generated/selfie_01.png"
    assert result.revised_prompt == "windowside reading, outfit: cream knit cardigan"
    assert result.error_code is None
    assert result.failover_attempted is False

    assert len(captured_requests) == 1
    url, headers, body = captured_requests[0]
    assert url == "https://img-primary.example.test/v1/images/generations"
    assert headers["authorization"] == "Bearer test-token-primary"
    sent_prompt = str(body["prompt"])
    assert "cream knit cardigan, pleated skirt" in sent_prompt
    assert "blurry, extra fingers" in sent_prompt

    meta = result.recipe_metadata
    assert meta["model"] == "flux-schnell-v1"
    assert meta["size"] == "1024x1024"
    assert meta["outfit_tags"] == "cream knit cardigan, pleated skirt"
    assert meta["prompt"] == sent_prompt
    assert isinstance(meta["timestamp"], str) and len(meta["timestamp"]) >= 19


@pytest.mark.asyncio
async def test_execute_creative_image_accepts_b64_json_response() -> None:
    primary, _ = _endpoints()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"b64_json": "iVBORw0KGgoAAAANSUhEUg=="}]})

    result = await execute_creative_image(
        "sketch of a cat",
        [primary],
        transport=httpx.MockTransport(handler),
    )
    assert result.ok is True
    assert result.image_url_or_b64 == "iVBORw0KGgoAAAANSUhEUg=="
    assert result.revised_prompt == "sketch of a cat"


@pytest.mark.parametrize("precharge_status", [401, 403, 429])
@pytest.mark.asyncio
async def test_precharge_http_errors_fail_over_to_backup(precharge_status: int) -> None:
    primary, backup = _endpoints()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "img-primary.example.test":
            return httpx.Response(precharge_status, json={"error": {"message": "upstream busy"}})
        return httpx.Response(
            200,
            json={"data": [{"url": "https://cdn.example.test/backup_ok.png"}]},
        )

    result = await execute_creative_image(
        "evening street",
        [primary, backup],
        outfit_tags="navy trench coat",
        transport=httpx.MockTransport(handler),
    )

    assert calls == ["img-primary.example.test", "img-backup.example.test"]
    assert result.ok is True
    assert result.provider_name == "backup-img"
    assert result.image_url_or_b64 == "https://cdn.example.test/backup_ok.png"
    assert result.failover_attempted is True
    assert result.error_code is None
    assert result.recipe_metadata["model"] == "sdxl-lightning-v1"


@pytest.mark.asyncio
async def test_connect_error_fails_over_to_backup() -> None:
    primary, backup = _endpoints()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "img-primary.example.test":
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(
            200,
            json={"data": [{"url": "https://cdn.example.test/from_backup.png"}]},
        )

    result = await execute_creative_image(
        "quiet library corner",
        [primary, backup],
        transport=httpx.MockTransport(handler),
    )
    assert calls == ["img-primary.example.test", "img-backup.example.test"]
    assert result.ok is True
    assert result.provider_name == "backup-img"
    assert result.failover_attempted is True


@pytest.mark.parametrize(
    ("failure_mode", "expected_error_code"),
    [
        ("read_timeout", "timeout"),
        ("connect_timeout", "timeout"),
        ("http_400", "http_400"),
        ("http_500", "http_500"),
        ("http_502", "http_502"),
        ("http_503", "http_503"),
        ("http_504", "http_504"),
        ("post_200_invalid_json", "malformed_post_200_payload"),
        ("post_200_empty_data", "malformed_post_200_payload"),
        ("post_200_missing_url_and_b64", "malformed_post_200_payload"),
    ],
)
@pytest.mark.asyncio
async def test_potentially_billed_or_invalid_failures_never_fail_over(
    failure_mode: str,
    expected_error_code: str,
) -> None:
    """配对反例：备用端点已就绪且会返回 200，但主端点发生可能已计费异常时绝不调用备用端点。"""
    primary, backup = _endpoints()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "img-primary.example.test":
            if failure_mode == "read_timeout":
                raise httpx.ReadTimeout("upstream timed out", request=request)
            if failure_mode == "connect_timeout":
                raise httpx.ConnectTimeout("handshake timed out", request=request)
            if failure_mode == "http_400":
                return httpx.Response(400, json={"error": "content policy"})
            if failure_mode == "http_500":
                return httpx.Response(500, json={"error": "internal crash after render"})
            if failure_mode in {"http_502", "http_503", "http_504"}:
                return httpx.Response(int(failure_mode[5:]), json={"error": "gateway failure"})
            if failure_mode == "post_200_invalid_json":
                return httpx.Response(200, content=b"{corrupted-json")
            if failure_mode == "post_200_empty_data":
                return httpx.Response(200, json={"data": []})
            if failure_mode == "post_200_missing_url_and_b64":
                return httpx.Response(200, json={"data": [{"revised_prompt": "missing asset"}]})
        return httpx.Response(
            200,
            json={"data": [{"url": "https://cdn.example.test/should_never_be_called.png"}]},
        )

    result = await execute_creative_image(
        "watercolor sunset",
        [primary, backup],
        outfit_tags="white hoodie",
        transport=httpx.MockTransport(handler),
    )

    assert calls == ["img-primary.example.test"]
    assert result.ok is False
    assert result.provider_name == "primary-img"
    assert result.image_url_or_b64 is None
    assert result.error_code == expected_error_code
    assert result.failover_attempted is False


@pytest.mark.asyncio
async def test_all_precharge_endpoints_failing_reports_last_failure_with_failover_flag() -> None:
    primary, backup = _endpoints()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "img-primary.example.test":
            return httpx.Response(429, json={"error": "rate_limited"})
        return httpx.Response(503, json={"error": "overloaded"})

    result = await execute_creative_image(
        "starry balcony",
        [primary, backup],
        transport=httpx.MockTransport(handler),
    )
    assert calls == ["img-primary.example.test", "img-backup.example.test"]
    assert result.ok is False
    assert result.provider_name == "backup-img"
    assert result.error_code == "http_503"
    assert result.failover_attempted is True


# ---------------------------------------------------------------------------
# E3.2: 衣橱与单日穿搭一致性
# ---------------------------------------------------------------------------


def _sample_wardrobe_items() -> list[OutfitItem]:
    return [
        OutfitItem(
            outfit_id="rain_trench",
            name="浅卡其防风风衣",
            description_zh="浅卡其防风短风衣配防水短靴",
            prompt_tags_en="light khaki trench coat, waterproof ankle boots",
            weather_suitability=["rainy"],
            formality="outing",
        ),
        OutfitItem(
            outfit_id="cozy_fleece",
            name="奶白居家绒毛卫衣",
            description_zh="宽松奶白色摇粒绒家居卫衣与长袜",
            prompt_tags_en="oversized cream fleece hoodie, warm knee socks",
            weather_suitability=["cold", "indoor"],
            formality="home",
        ),
        OutfitItem(
            outfit_id="summer_linen",
            name="薄荷绿亚麻衬衫裙",
            description_zh="清爽薄荷绿无袖亚麻连衣裙配草编包",
            prompt_tags_en="mint green sleeveless linen dress, straw tote",
            weather_suitability=["sunny", "hot"],
            formality="outing",
        ),
    ]


def test_empty_wardrobe_returns_none_without_inventing_outfit(tmp_path: Path) -> None:
    store = WardrobeStore(tmp_path)
    assert store.path == tmp_path / WARDROBE_FILENAME
    assert select_or_get_daily_outfit(store, actor_id="ling", date_str="2026-11-30") is None


def test_wardrobe_weather_selection_and_same_day_persistence(tmp_path: Path) -> None:
    store = WardrobeStore(tmp_path)
    store.set_items(_sample_wardrobe_items())

    # 早晨下雨出门 -> 选中防风风衣
    morning = select_or_get_daily_outfit(
        store,
        actor_id="ling",
        date_str="2026-11-30",
        weather_condition="小雨",
        is_outing=True,
    )
    assert isinstance(morning, DailyOutfit)
    assert morning.outfit_id == "rain_trench"
    assert "trench coat" in morning.prompt_tags_en

    # 同一天下午重新打开 Store，即使外部传入“晴”+“居家”，只要没有显式换装事件，仍保持同一套衣服！
    reopened = WardrobeStore(tmp_path)
    afternoon = select_or_get_daily_outfit(
        reopened,
        actor_id="ling",
        date_str="2026-11-30",
        weather_condition="晴",
        is_outing=False,
    )
    assert afternoon == morning

    # 次日寒冷居家 -> 自动按新日期选出保暖居家卫衣，且不覆盖前一日记录
    next_day = select_or_get_daily_outfit(
        reopened,
        actor_id="ling",
        date_str="2026-12-01",
        weather_condition="寒潮大雪",
        is_outing=False,
    )
    assert next_day is not None
    assert next_day.outfit_id == "cozy_fleece"
    assert reopened.get_daily_outfit("ling", "2026-11-30") == morning

    # 显式换装事件（如回家换家居服）可主动更新当日穿搭并持久化
    changed = reopened.change_daily_outfit(
        actor_id="ling",
        date_str="2026-11-30",
        outfit_id="cozy_fleece",
        reason="returned_home_soaked",
    )
    assert changed is not None
    assert changed.outfit_id == "cozy_fleece"
    assert changed.reason == "returned_home_soaked"
    assert select_or_get_daily_outfit(
        WardrobeStore(tmp_path),
        actor_id="ling",
        date_str="2026-11-30",
        weather_condition="小雨",
        is_outing=True,
    ) == changed


def test_wardrobe_sunny_outing_avoids_homewear(tmp_path: Path) -> None:
    store = WardrobeStore(tmp_path / WARDROBE_FILENAME)
    store.set_items(_sample_wardrobe_items())

    chosen = select_or_get_daily_outfit(
        store,
        actor_id="ling",
        date_str="2026-07-15",
        weather_condition="晴，高温",
        is_outing=True,
    )
    assert chosen is not None
    assert chosen.outfit_id == "summer_linen"


# ---------------------------------------------------------------------------
# E4: Bilibili 弹幕折叠、-509 指数退避与观影自述台账衔接
# ---------------------------------------------------------------------------


def test_fold_danmaku_normalizes_slang_and_counts_within_bucket() -> None:
    items: list[DanmakuItem] = []
    # 12 条不同长短与标点的“哈哈+”应归一为“哈哈 ×12”
    for idx in range(12):
        laughs = "哈" * (2 + (idx % 5)) + ("！" * (idx % 4))
        items.append(DanmakuItem(timestamp_sec=5.0 + idx * 0.5, text=laughs, uid=f"u{idx}"))
    # 4 条“2333+”应归一为“233 ×4”
    for idx, text in enumerate(["233", "2333", "233333！！", "【23333】"]):
        items.append(DanmakuItem(timestamp_sec=12.0 + idx, text=text))
    # 3 条“草+”应归一为“草 ×3”
    for idx, text in enumerate(["草", "草草草", "草！！！！"]):
        items.append(DanmakuItem(timestamp_sec=18.0 + idx, text=text))
    # 两条带不同编号的正常评论绝不能被误合并
    items.append(DanmakuItem(timestamp_sec=22.0, text="分镜细节绝了1"))
    items.append(DanmakuItem(timestamp_sec=23.0, text="分镜细节绝了2"))

    digest = fold_danmaku_digest(items, window_sec=30.0, max_windows=3, max_chars=600)
    assert "[00:00-00:30]" in digest
    assert "哈哈 ×12" in digest
    assert "233 ×4" in digest
    assert "草 ×3" in digest
    assert "分镜细节绝了1" in digest
    assert "分镜细节绝了2" in digest
    assert "分镜细节绝了1 ×2" not in digest
    assert len(digest) <= 600


def test_fold_danmaku_selects_non_adjacent_highest_density_windows() -> None:
    items: list[DanmakuItem] = []
    # 桶 0 [0-30s]: 20 条（密度第 1 -> 必选）
    items.extend(DanmakuItem(10.0, "开场高能") for _ in range(20))
    # 桶 1 [30-60s]: 19 条（密度第 2，但紧邻桶 0 -> 必须跳过！）
    items.extend(DanmakuItem(40.0, "紧邻桶零不应入选") for _ in range(19))
    # 桶 2 [60-90s]: 14 条（密度第 3，与桶 0 不相邻 -> 必选）
    items.extend(DanmakuItem(70.0, "中段反转") for _ in range(14))
    # 桶 3 [90-120s]: 13 条（紧邻桶 2 -> 必须跳过！）
    items.extend(DanmakuItem(100.0, "紧邻桶二不应入选") for _ in range(13))
    # 桶 4 [120-150s]: 9 条（与桶 0、桶 2 均不相邻 -> 第 3 个入选窗口）
    items.extend(DanmakuItem(130.0, "片尾泪目") for _ in range(9))

    digest = fold_danmaku_digest(items, window_sec=30.0, max_windows=3, max_chars=600)
    lines = digest.splitlines()
    assert len(lines) == 3
    assert lines[0].startswith("[00:00-00:30]") and "开场高能 ×20" in lines[0]
    assert lines[1].startswith("[01:00-01:30]") and "中段反转 ×14" in lines[1]
    assert lines[2].startswith("[02:00-02:30]") and "片尾泪目 ×9" in lines[2]
    assert "紧邻桶零不应入选" not in digest
    assert "紧邻桶二不应入选" not in digest


@pytest.mark.parametrize("budget", [600, 120, 45, 16])
def test_fold_danmaku_strictly_respects_max_chars(budget: int) -> None:
    items: list[DanmakuItem] = []
    for bucket in (0, 2, 4, 6):
        for idx in range(25):
            items.append(
                DanmakuItem(
                    timestamp_sec=bucket * 30.0 + 5.0,
                    text=f"这是一条信息量非常丰富且互不相同的测试弹幕评论内容编号{bucket}_{idx}",
                )
            )
    digest = fold_danmaku_digest(items, window_sec=30.0, max_windows=3, max_chars=budget)
    assert 0 < len(digest) <= budget


def test_bili_poll_backoff_escalates_on_509_and_relaxes_cleanly() -> None:
    backoff = BiliPollBackoff(min_interval_sec=60.0, max_interval_sec=1800.0)
    assert backoff.current_interval_sec == 60.0

    # 连续 -509 / 429 指数退避并严格封顶 1800s
    assert backoff.record_error(-509) == 120.0
    assert backoff.record_error(code=-509) == 240.0
    assert backoff.record_error(code=0, status_code=429) == 480.0
    assert backoff.record_error(code=None, message="请求过于频繁 (-509)") == 960.0
    assert backoff.record_error(-509) == 1800.0
    assert backoff.record_error(-509) == 1800.0
    assert backoff.consecutive_rate_limits == 6

    # 白天单次成功轮询不会过早清零退避，需持续成功才逐步回落
    assert backoff.record_success(local_hour=14) == 1800.0
    assert backoff.record_success(local_hour=14) == 900.0
    assert backoff.record_success(local_hour=14) == 450.0

    # 凌晨静默时段加速恢复至基线 60s
    assert backoff.record_success(local_hour=3) <= 120.0
    assert backoff.record_success(local_hour=3) == 60.0
    assert backoff.consecutive_rate_limits == 0

    # 再次拉满后测试静默时长直接恢复
    for _ in range(6):
        backoff.on_rate_limit()
    assert backoff.current_interval_sec == 1800.0
    assert backoff.relax_for_quiet_hours(quiet_hours_elapsed=6.0) == 60.0


def test_build_bili_watch_canon_entry_creates_readonly_public_canon(tmp_path: Path) -> None:
    pinned_time = datetime(2026, 11, 30, 2, 0, tzinfo=UTC)
    entry = build_bili_watch_canon_entry(
        actor_id="ling",
        video_title="手工制作迷你木屋延时摄影",
        impression="暖光亮起来那一刻特别治愈，弹幕全在刷哈哈和好手艺",
        created_at=pinned_time,
    )

    assert entry.actor_id == "ling"
    assert entry.category == "activity"
    assert entry.source == "diary"
    assert entry.visibility == "actor_public"
    assert entry.subject_id is None
    assert "手工制作迷你木屋延时摄影" in entry.statement
    assert "特别治愈" in entry.statement

    # 验证只读不可变（frozen dataclass）
    with pytest.raises(FrozenInstanceError):
        entry.statement = "篡改内容"  # type: ignore[misc]

    # 接入 SelfCanonStore：私聊与群聊均可见，且清理单个用户隐私时不会误删公开观影记忆
    canon_store = SelfCanonStore(tmp_path)
    canon_store.add_entry(entry)

    group_visible = canon_store.list_active("ling", is_group=True, now=pinned_time)
    private_visible = canon_store.list_active(
        "ling", subject_id="user_alpha", is_group=False, now=pinned_time
    )
    assert group_visible == [entry]
    assert private_visible == [entry]
    assert canon_store.purge_subject("user_alpha") == 0
    assert canon_store.list_active("ling", is_group=True, now=pinned_time) == [entry]

    rendered = render_self_canon_hint(group_visible)
    assert "手工制作迷你木屋延时摄影" in rendered
