"""S3 单元测试：平台能力差异矩阵 + P1-1 情绪联动表情包管理。"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ling.api.deps import AuthContext, current_auth, get_settings_dep
from ling.api.error_handlers import register_error_handlers
from ling.api.routes import stickers as stickers_routes
from ling.capabilities.platform_matrix import (
    PLATFORM_MATRIX,
    PlatformCapabilities,
    get_platform_capabilities,
    list_platform_capabilities,
)
from ling.domains.media.stickers import (
    EMOTION_TAGS,
    MAX_STICKER_BYTES,
    STICKER_FREQUENCIES,
    StickerStore,
    select_sticker_for_channel,
)

TINY_PNG_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")
TINY_PNG_DATA_URL = f"data:image/png;base64,{TINY_PNG_B64}"


# ------------------------------------------------------------------ 平台能力矩阵


EXPECTED_MATRIX = {
    "web": (True, True, True, True, True, True),
    "onebot": (True, True, False, False, False, True),
    "qqbot": (False, False, False, False, False, False),
    "wechat": (True, True, False, False, False, False),
    "bilibili": (False, False, False, False, False, False),
    "stage": (False, False, False, False, False, True),
    "desktop": (False, False, False, False, False, True),
}


def test_platform_matrix_exhaustive_capabilities() -> None:
    assert set(PLATFORM_MATRIX.keys()) == set(EXPECTED_MATRIX.keys())
    listed = list_platform_capabilities()
    assert [item["channel"] for item in listed] == list(EXPECTED_MATRIX.keys())

    for channel, expected_flags in EXPECTED_MATRIX.items():
        cap = get_platform_capabilities(channel)
        assert isinstance(cap, PlatformCapabilities)
        assert cap.channel == channel
        assert cap.label.strip() != ""
        actual_flags = (
            cap.supports_stickers,
            cap.supports_voice_messages,
            cap.supports_realtime_voice_call,
            cap.supports_voice_barge_in,
            cap.supports_interactive_confirmation,
            cap.supports_proactive_push,
        )
        assert actual_flags == expected_flags, f"channel={channel} 能力位与矩阵定义不一致"
        if not cap.supports_stickers:
            assert cap.sticker_degradation_note.strip() != ""
        if not cap.supports_realtime_voice_call:
            assert cap.voice_call_degradation_note.strip() != ""


@pytest.mark.parametrize("raw_channel", ["WEB", " OneBot ", "QQBot"])
def test_platform_capabilities_normalizes_channel_name(raw_channel: str) -> None:
    expected = raw_channel.strip().lower()
    assert get_platform_capabilities(raw_channel) == PLATFORM_MATRIX[expected]


@pytest.mark.parametrize("unknown_channel", ["telegram", "discord", "", "   "])
def test_platform_capabilities_unknown_channel_fail_closed(unknown_channel: str) -> None:
    cap = get_platform_capabilities(unknown_channel)
    assert cap.supports_stickers is False
    assert cap.supports_voice_messages is False
    assert cap.supports_realtime_voice_call is False
    assert cap.supports_voice_barge_in is False
    assert cap.supports_interactive_confirmation is False
    assert cap.supports_proactive_push is False
    assert cap.sticker_degradation_note != ""
    assert cap.voice_call_degradation_note != ""


# ------------------------------------------------------------------ 表情包存储与降级选择


def test_sticker_store_crud_and_persistence(tmp_path: Path) -> None:
    store_path = tmp_path / "stickers.json"
    store = StickerStore(store_path)

    initial = store.list_state()
    assert initial == {"frequency": "occasional", "items": []}

    rec1 = store.add_sticker("开心比耶", "happy", TINY_PNG_DATA_URL, "image/png")
    rec2 = store.add_sticker(
        "加油打气",
        "cheer",
        "https://example.invalid/stickers/cheer.webp",
        "image/webp",
    )
    assert rec1.sticker_id != rec2.sticker_id
    assert store_path.exists()

    # 重新构造实例确认已原子落盘
    reloaded = StickerStore(store_path)
    state = reloaded.list_state()
    assert len(state["items"]) == 2
    assert {item["emotion"] for item in state["items"]} == {"happy", "cheer"}

    assert reloaded.set_frequency("active") == "active"
    assert StickerStore(store_path).list_state()["frequency"] == "active"

    assert reloaded.delete_sticker(rec1.sticker_id) is True
    assert reloaded.delete_sticker(rec1.sticker_id) is False
    assert reloaded.delete_sticker("stk_not_exist") is False
    assert [item["sticker_id"] for item in reloaded.list_state()["items"]] == [rec2.sticker_id]


def test_sticker_store_validation_guards(tmp_path: Path) -> None:
    store = StickerStore(tmp_path / "stickers.json")

    with pytest.raises(ValueError, match="情绪标签"):
        store.add_sticker("未知情绪", "angry", TINY_PNG_DATA_URL)

    for bad_url in (
        "javascript:alert(1)",
        "ftp://example.invalid/a.png",
        "file:///etc/passwd",
        "/relative/path.png",
        "data:text/plain;base64,SGVsbG8=",
        "data:image/png;base64,!!!not-base64!!!",
    ):
        with pytest.raises(ValueError):
            store.add_sticker("坏链接", "happy", bad_url)

    oversized_b64 = base64.b64encode(b"\x00" * (MAX_STICKER_BYTES + 1)).decode("ascii")
    with pytest.raises(ValueError, match="1.5MB"):
        store.add_sticker("超大表情包", "happy", f"data:image/png;base64,{oversized_b64}")

    with pytest.raises(ValueError, match="发送频率"):
        store.set_frequency("always")


def test_select_sticker_for_channel_platform_gate_and_frequency(tmp_path: Path) -> None:
    store = StickerStore(tmp_path / "stickers.json")
    s1 = store.add_sticker("开心一号", "happy", TINY_PNG_DATA_URL)
    s2 = store.add_sticker("开心二号", "happy", "https://example.invalid/happy2.png")
    store.add_sticker("害羞", "shy", "https://example.invalid/shy.png")

    # 支持表情包的平台：按 seed % len(matches) 确定性命中
    for supported_channel in ("web", "onebot", "wechat"):
        pick0 = select_sticker_for_channel(store, channel=supported_channel, emotion="happy", seed=0)
        pick1 = select_sticker_for_channel(store, channel=supported_channel, emotion="happy", seed=1)
        pick2 = select_sticker_for_channel(store, channel=supported_channel, emotion="happy", seed=2)
        assert pick0 == s1
        assert pick1 == s2
        assert pick2 == s1

    # 不支持表情包的平台与未知渠道：同一仓库、同一情绪、同一 seed 严格降级为 None
    for unsupported_channel in ("qqbot", "bilibili", "stage", "desktop", "unknown_im"):
        assert (
            select_sticker_for_channel(
                store, channel=unsupported_channel, emotion="happy", seed=0
            )
            is None
        )

    # 无匹配情绪：即使在 web 也返回 None
    assert select_sticker_for_channel(store, channel="web", emotion="goodnight", seed=0) is None

    # frequency == "never"：即使在支持平台也严格不发送
    store.set_frequency("never")
    assert select_sticker_for_channel(store, channel="web", emotion="happy", seed=0) is None
    assert select_sticker_for_channel(store, channel="onebot", emotion="happy", seed=0) is None

    # 恢复为 active 后重新可选
    store.set_frequency("active")
    assert select_sticker_for_channel(store, channel="web", emotion="happy", seed=0) == s1


# ------------------------------------------------------------------ HTTP 路由测试


@dataclass(frozen=True)
class _FakeUser:
    role: str
    subject_id: str = "sub_test"
    username: str = "tester"
    must_change_password: bool = False


@dataclass(frozen=True)
class _FakeSettings:
    data_dir: Path


def _build_test_client(tmp_path: Path, *, role: str, source: str = "bearer") -> TestClient:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(stickers_routes.router, prefix="/v1")

    fake_auth = AuthContext(user=_FakeUser(role=role), token="test-token", source=source)  # type: ignore[arg-type]
    fake_settings = _FakeSettings(data_dir=tmp_path)

    app.dependency_overrides[current_auth] = lambda: fake_auth
    app.dependency_overrides[get_settings_dep] = lambda: fake_settings
    return TestClient(app)


def test_stickers_and_platform_routes_owner_lifecycle(tmp_path: Path) -> None:
    client = _build_test_client(tmp_path, role="owner")

    caps_resp = client.get("/v1/platform-capabilities")
    assert caps_resp.status_code == 200
    platforms = caps_resp.json()["platforms"]
    assert {p["channel"] for p in platforms} == set(EXPECTED_MATRIX.keys())

    list_resp = client.get("/v1/stickers")
    assert list_resp.status_code == 200
    body = list_resp.json()
    assert body["frequency"] == "occasional"
    assert body["items"] == []
    assert body["emotion_tags"] == list(EMOTION_TAGS)
    assert len(body["platforms"]) == len(EXPECTED_MATRIX)

    # extra="forbid" 校验
    bad_extra = client.post(
        "/v1/stickers",
        json={
            "label": "非法多余字段",
            "emotion": "happy",
            "image_url": TINY_PNG_DATA_URL,
            "unexpected": True,
        },
    )
    assert bad_extra.status_code == 422

    # 新增
    created = client.post(
        "/v1/stickers",
        json={
            "label": "晚安贴贴",
            "emotion": "goodnight",
            "image_url": TINY_PNG_DATA_URL,
            "mime_type": "image/png",
        },
    )
    assert created.status_code == 201
    sticker_id = created.json()["item"]["sticker_id"]

    # 更新发送频率
    for freq in STICKER_FREQUENCIES:
        patch_resp = client.patch("/v1/stickers/policy", json={"frequency": freq})
        assert patch_resp.status_code == 200
        assert patch_resp.json() == {"frequency": freq}

    bad_policy = client.patch("/v1/stickers/policy", json={"frequency": "never", "extra": 1})
    assert bad_policy.status_code == 422

    # 删除与 404
    del_resp = client.delete(f"/v1/stickers/{sticker_id}")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"deleted": True, "sticker_id": sticker_id}

    del_again = client.delete(f"/v1/stickers/{sticker_id}")
    assert del_again.status_code == 404


def test_stickers_routes_enforce_owner_for_writes(tmp_path: Path) -> None:
    client = _build_test_client(tmp_path, role="member")

    assert client.get("/v1/platform-capabilities").status_code == 200
    assert client.get("/v1/stickers").status_code == 200

    assert (
        client.post(
            "/v1/stickers",
            json={"label": "无权新增", "emotion": "happy", "image_url": TINY_PNG_DATA_URL},
        ).status_code
        == 403
    )
    assert client.patch("/v1/stickers/policy", json={"frequency": "never"}).status_code == 403
    assert client.delete("/v1/stickers/stk_anything").status_code == 403


def test_stickers_routes_enforce_write_guards(tmp_path: Path) -> None:
    cookie_client = _build_test_client(tmp_path, role="owner", source="cookie")
    valid_origin = {"Origin": "http://testserver"}
    bad_origin = {"Origin": "https://evil.example"}

    # POST /v1/stickers: OwnerWrite (requires application/json + same-origin on cookie)
    no_origin_post = cookie_client.post(
        "/v1/stickers",
        json={"label": "无来源", "emotion": "happy", "image_url": TINY_PNG_DATA_URL},
    )
    assert no_origin_post.status_code == 403
    assert no_origin_post.json()["error"]["detail"] == "bad_origin"

    bad_ct_post = cookie_client.post(
        "/v1/stickers",
        content="not-json",
        headers={**valid_origin, "Content-Type": "text/plain"},
    )
    assert bad_ct_post.status_code == 422
    assert bad_ct_post.json()["error"]["detail"] == "content_type_required"

    ok_post = cookie_client.post(
        "/v1/stickers",
        json={"label": "同源新增", "emotion": "happy", "image_url": TINY_PNG_DATA_URL},
        headers=valid_origin,
    )
    assert ok_post.status_code == 201
    sticker_id = ok_post.json()["item"]["sticker_id"]

    # PATCH /v1/stickers/policy: OwnerWrite (requires application/json + same-origin on cookie)
    bad_origin_patch = cookie_client.patch(
        "/v1/stickers/policy",
        json={"frequency": "active"},
        headers=bad_origin,
    )
    assert bad_origin_patch.status_code == 403
    assert bad_origin_patch.json()["error"]["detail"] == "bad_origin"

    bad_ct_patch = cookie_client.patch(
        "/v1/stickers/policy",
        content="frequency=active",
        headers={**valid_origin, "Content-Type": "text/plain"},
    )
    assert bad_ct_patch.status_code == 422
    assert bad_ct_patch.json()["error"]["detail"] == "content_type_required"

    ok_patch = cookie_client.patch(
        "/v1/stickers/policy",
        json={"frequency": "active"},
        headers=valid_origin,
    )
    assert ok_patch.status_code == 200
    assert ok_patch.json() == {"frequency": "active"}

    # DELETE /v1/stickers/{id}: OwnerWriteAction (no Content-Type required, same-origin on cookie)
    no_origin_del = cookie_client.delete(f"/v1/stickers/{sticker_id}")
    assert no_origin_del.status_code == 403
    assert no_origin_del.json()["error"]["detail"] == "bad_origin"

    ok_del = cookie_client.delete(f"/v1/stickers/{sticker_id}", headers=valid_origin)
    assert ok_del.status_code == 200
    assert ok_del.json() == {"deleted": True, "sticker_id": sticker_id}
