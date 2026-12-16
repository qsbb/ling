"""单元测试：角色日记、现实位置与天气感知、模拟拍照/创作分享与 world_extras API。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ling.api.deps import AuthContext, current_auth, get_settings_dep
from ling.api.error_handlers import register_error_handlers
from ling.api.routes import world_extras as world_extras_routes
from ling.capabilities.creative_actions import (
    OPTIONAL_CREATIVE_ACTIONS,
    CreativeStudioStore,
    plan_share_delivery,
)
from ling.domains.world.diary import DIARY_ORIGIN, DiaryEntry, DiaryStore
from ling.domains.world.reality import (
    LocationConfig,
    RealityService,
    RealityStore,
    WeatherSnapshot,
    render_reality_prompt_block,
)

# ------------------------------------------------------------------ 角色主观日记


def test_diary_store_crud_and_fact_ineligible_invariant(tmp_path: Path) -> None:
    store_path = tmp_path / "diary.json"
    store = DiaryStore(store_path)

    assert store.list_entries() == []

    e1 = store.add_entry(
        "窗外的雨声",
        "下午下起细雨，书桌上的台灯显得格外暖。",
        mood="calm",
        weather_note="杭州 小雨 18.5°C",
        date_str="2026-11-29",
        source_activity_ids=["act_1", "  ", "act_2"],
    )
    assert e1.origin == DIARY_ORIGIN == "subjective_diary"
    assert e1.fact_eligible is False
    assert e1.source_activity_ids == ["act_1", "act_2"]
    assert e1.date == "2026-11-29"

    # 即便外部尝试篡改构造函数或 JSON 落盘字段，反序列化后仍强制 fact_eligible=False
    forged = DiaryEntry(
        entry_id="diary_forged",
        date="2026-11-29",
        title="伪造事实",
        content="尝试伪装成事实记忆",
        origin="user_fact",
        fact_eligible=True,
    )
    assert forged.origin == "subjective_diary"
    assert forged.fact_eligible is False

    raw = json.loads(store_path.read_text(encoding="utf-8"))
    raw["entries"][0]["origin"] = "user_fact"
    raw["entries"][0]["fact_eligible"] = True
    store_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    reloaded = DiaryStore(store_path).list_entries(limit=10)
    assert len(reloaded) == 1
    assert reloaded[0].origin == "subjective_diary"
    assert reloaded[0].fact_eligible is False

    # 删除与不存在的条目
    assert store.delete_entry(e1.entry_id) is True
    assert store.delete_entry(e1.entry_id) is False
    assert store.list_entries() == []


# ------------------------------------------------------------------ 现实位置与天气感知


@pytest.mark.asyncio
async def test_reality_service_unconfigured_ready_cached_and_unavailable(tmp_path: Path) -> None:
    store = RealityStore(tmp_path / "reality.json")
    now = [datetime(2026, 11, 29, 10, 0, tzinfo=UTC)]
    calls = 0

    def ok_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert "api.open-meteo.com" in str(request.url)
        assert request.url.params.get("current") == "temperature_2m,weather_code,is_day"
        return httpx.Response(
            200,
            json={
                "current": {
                    "time": "2026-11-29T10:00",
                    "temperature_2m": 21.4,
                    "weather_code": 61,
                    "is_day": 1,
                }
            },
        )

    service = RealityService(
        store,
        transport=httpx.MockTransport(ok_handler),
        clock=lambda: now[0],
    )

    # 未配置时返回 unconfigured，prompt_block 为空
    unconfigured = await service.get_weather()
    assert unconfigured.status == "unconfigured"
    assert unconfigured.condition == ""
    assert unconfigured.temperature_c is None
    assert render_reality_prompt_block(unconfigured) == ""
    assert calls == 0

    # 配置后正常请求 Open-Meteo 并解析中文天气
    service.update_location(
        LocationConfig(city="杭州", latitude=30.2741, longitude=120.1551, enabled=True)
    )
    snap1 = await service.get_weather()
    assert snap1.status == "ready"
    assert snap1.city == "杭州"
    assert snap1.condition == "小雨"
    assert snap1.temperature_c == 21.4
    assert snap1.is_day is True
    assert calls == 1
    prompt_line = render_reality_prompt_block(snap1)
    assert "杭州" in prompt_line and "小雨" in prompt_line and "21.4°C" in prompt_line

    # 30 分钟内命中缓存，不重复请求
    now[0] += timedelta(minutes=20)
    snap2 = await service.get_weather()
    assert snap2 == snap1
    assert calls == 1

    # 超过 30 分钟重新请求
    now[0] += timedelta(minutes=15)
    snap3 = await service.get_weather()
    assert snap3.status == "ready"
    assert calls == 2

    # 断网/网络异常时返回 unavailable，绝不编造虚假天气
    def offline_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network unreachable", request=request)

    offline_service = RealityService(
        store,
        transport=httpx.MockTransport(offline_handler),
        clock=lambda: now[0] + timedelta(hours=2),
    )
    unavailable = await offline_service.get_weather(force_refresh=True)
    assert unavailable.status == "unavailable"
    assert unavailable.condition == ""
    assert unavailable.temperature_c is None
    assert unavailable.is_day is None
    assert render_reality_prompt_block(unavailable) == ""


def test_render_reality_prompt_block_non_ready_returns_empty() -> None:
    snap = WeatherSnapshot(
        city="北京",
        condition="晴",
        temperature_c=20.0,
        is_day=True,
        observed_at="2026-11-29T10:00",
        status="unavailable",
        note="断网",
    )
    assert render_reality_prompt_block(snap) == ""


# ------------------------------------------------------------------ 创作分享与平台能力裁决


def test_creative_store_and_plan_share_delivery_branches(tmp_path: Path) -> None:
    assert "photo_share" in OPTIONAL_CREATIVE_ACTIONS
    assert "creative_sketch" in OPTIONAL_CREATIVE_ACTIONS

    store = CreativeStudioStore(tmp_path / "creative_drafts.json")
    draft = store.create_draft(
        kind="photo_share",
        caption="傍晚阳台上的橘色晚霞",
        image_prompt="warm sunset balcony",
        image_url="https://example.invalid/sunset.png",
    )
    assert draft.state == "draft"
    assert len(store.list_drafts()) == 1

    # 支持发图的平台：web / onebot
    for channel in ("web", "onebot"):
        plan = plan_share_delivery(draft, channel=channel, dnd_active=False, daily_remaining=2)
        assert plan["decision"] == "share_with_image"
        assert plan["channel"] == channel
        assert plan["image_url"] == "https://example.invalid/sunset.png"
        assert (plan["simulated"], plan["delivered"], plan["state"]) == (True, False, "draft")

    # 不支持直接发图的平台：qqbot / bilibili 自动降级为纯文字
    for channel in ("qqbot", "bilibili"):
        plan = plan_share_delivery(draft, channel=channel, dnd_active=False, daily_remaining=2)
        assert plan["decision"] == "text_only_share"
        assert plan["channel"] == channel
        assert plan["image_url"] is None
        assert "纯文字" in plan["reason"]

    # 勿扰时段：即便在 web 也跳过
    dnd_plan = plan_share_delivery(draft, channel="web", dnd_active=True, daily_remaining=3)
    assert dnd_plan["decision"] == "skipped"
    assert "勿扰" in dnd_plan["reason"]

    # 配额耗尽：即便在 web 且非勿扰也跳过
    quota_plan = plan_share_delivery(draft, channel="web", dnd_active=False, daily_remaining=0)
    assert quota_plan["decision"] == "skipped"
    assert "额度" in quota_plan["reason"]


# ------------------------------------------------------------------ HTTP 路由与 extra="forbid"


@dataclass(frozen=True)
class _FakeUser:
    role: str
    subject_id: str = "sub_test"
    username: str = "tester"
    must_change_password: bool = False


@dataclass(frozen=True)
class _FakeSettings:
    data_dir: Path


def _build_client(
    tmp_path: Path,
    *,
    role: str,
    reality_transport: httpx.AsyncBaseTransport | None = None,
) -> TestClient:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(world_extras_routes.router, prefix="/v1")
    if reality_transport is not None:
        app.state.reality_transport = reality_transport

    fake_auth = AuthContext(user=_FakeUser(role=role), token="test-token", source="bearer")  # type: ignore[arg-type]
    fake_settings = _FakeSettings(data_dir=tmp_path)

    app.dependency_overrides[current_auth] = lambda: fake_auth
    app.dependency_overrides[get_settings_dep] = lambda: fake_settings
    # This fixture exercises the manual JSON store without the PostgreSQL worker.
    app.dependency_overrides[world_extras_routes._private_drafts] = lambda: []
    return TestClient(app)


def test_world_extras_routes_lifecycle_and_extra_forbid(tmp_path: Path) -> None:
    def mock_weather(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "current": {
                    "time": "2026-11-29T12:00",
                    "temperature_2m": 16.0,
                    "weather_code": 0,
                    "is_day": 1,
                }
            },
        )

    client = _build_client(
        tmp_path,
        role="owner",
        reality_transport=httpx.MockTransport(mock_weather),
    )

    # Reality: GET 未配置 -> PUT extra="forbid" 422 -> PUT 成功
    r_get = client.get("/v1/world/reality")
    assert r_get.status_code == 200
    assert r_get.json()["weather"]["status"] == "unconfigured"

    r_bad = client.put(
        "/v1/world/reality",
        json={"city": "上海", "latitude": 31.23, "longitude": 121.47, "enabled": True, "extra": 1},
    )
    assert r_bad.status_code == 422

    r_put = client.put(
        "/v1/world/reality",
        json={"city": "上海", "latitude": 31.23, "longitude": 121.47, "enabled": True},
    )
    assert r_put.status_code == 200
    assert r_put.json()["weather"]["status"] == "ready"
    assert r_put.json()["weather"]["condition"] == "晴"

    # Diary: extra="forbid" 422 -> POST 201 -> GET -> DELETE -> DELETE 404
    d_bad = client.post(
        "/v1/world/diary",
        json={"title": "标题", "content": "正文", "unexpected": "x"},
    )
    assert d_bad.status_code == 422

    d_post = client.post(
        "/v1/world/diary",
        json={"title": "晴朗午后", "content": "阳光落在窗台上。", "mood": "happy"},
    )
    assert d_post.status_code == 201
    entry = d_post.json()["entry"]
    assert entry["origin"] == "subjective_diary"
    assert entry["fact_eligible"] is False

    d_list = client.get("/v1/world/diary")
    assert d_list.status_code == 200
    assert len(d_list.json()["entries"]) == 1

    assert client.delete(f"/v1/world/diary/{entry['entry_id']}").status_code == 200
    assert client.delete(f"/v1/world/diary/{entry['entry_id']}").status_code == 404

    # Creative: extra="forbid" 422 -> POST 201 -> share qqbot 降级 & share extra="forbid" 422
    c_bad = client.post(
        "/v1/world/creative",
        json={"kind": "creative_sketch", "caption": "草图", "extra": True},
    )
    assert c_bad.status_code == 422

    c_post = client.post(
        "/v1/world/creative",
        json={
            "kind": "creative_sketch",
            "caption": "画了一只打盹的小猫",
            "image_prompt": "sleeping cat sketch",
        },
    )
    assert c_post.status_code == 201
    draft_id = c_post.json()["draft"]["draft_id"]

    s_bad = client.post(
        f"/v1/world/creative/{draft_id}/share",
        json={"channel": "qqbot", "unknown_field": 1},
    )
    assert s_bad.status_code == 422

    s_qqbot = client.post(
        f"/v1/world/creative/{draft_id}/share",
        json={"channel": "qqbot", "dnd_active": False, "daily_remaining": 2},
    )
    assert s_qqbot.status_code == 200
    assert s_qqbot.json()["plan"]["decision"] == "text_only_share"
    plan, unchanged = s_qqbot.json()["plan"], s_qqbot.json()["draft"]
    assert (plan["simulated"], plan["delivered"], plan["state"]) == (True, False, "draft")
    assert unchanged == c_post.json()["draft"]
    assert client.get("/v1/world/creative").json()["drafts"] == [unchanged]
    # An image-capable platform still cannot preview an image that does not exist.
    web_plan = client.post(
        f"/v1/world/creative/{draft_id}/share", json={"channel": "web"},
    ).json()["plan"]
    assert web_plan["decision"] == "text_only_share"
    assert web_plan["image_url"] is None and web_plan["delivered"] is False

    # Together: 未初始化 DB 时异常安全返回空列表
    t_resp = client.get("/v1/world/together")
    assert t_resp.status_code == 200
    assert t_resp.json() == {"sessions": []}



def test_legacy_share_status_never_implies_that_a_draft_was_delivered(tmp_path: Path) -> None:
    store = CreativeStudioStore(tmp_path / "creative_drafts.json")
    draft = store.create_draft("photo_share", "傍晚", "sunset", "https://example.invalid/sunset.png")
    store.update_draft(draft.draft_id, state="shared", target_channel="onebot", note="已分享的旧标记")

    recovered, = store.list_drafts()
    assert recovered.state == "draft"
    assert recovered.target_channel is None and recovered.note == ""
    assert recovered.image_url == draft.image_url


def test_world_extras_routes_enforce_owner_for_writes(tmp_path: Path) -> None:
    client = _build_client(tmp_path, role="member")

    assert client.get("/v1/world/reality").status_code == 200
    assert client.get("/v1/world/diary").status_code == 200
    assert client.get("/v1/world/creative").status_code == 200
    assert client.get("/v1/world/together").status_code == 200

    assert client.put("/v1/world/reality", json={"city": "杭州", "enabled": False}).status_code == 403
    assert client.post("/v1/world/diary", json={"title": "a", "content": "b"}).status_code == 403
    assert client.delete("/v1/world/diary/diary_x").status_code == 403
    assert (
        client.post(
            "/v1/world/creative",
            json={"kind": "photo_share", "caption": "照片"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/world/creative/draft_x/share",
            json={"channel": "web"},
        ).status_code
        == 403
    )
