"""QQ Phase 2 closes the loop from inbound OneBot events to approved outbound images."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from fastapi import FastAPI, Request
from PIL import Image
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from ling import worker
from ling.api import deps
from ling.api.errors import LingError, ling_error_handler, unauthorized
from ling.api.routes import stickers as sticker_routes
from ling.capabilities.channels import onebot_config
from ling.capabilities.sticker_choice import (
    parse_sticker_choice,
    pick_sticker_ref,
    record_sticker_sent,
)
from ling.config import Settings
from ling.contracts.v1 import InteractionEnvelope
from ling.domains.media import stickers
from ling.domains.media.jobs import STICKER_TAG_TOPIC, collect_sticker_sightings
from ling.domains.media.stickers import (
    StickerCandidate,
    StickerCandidates,
    StickerSighting,
    StickerStore,
    StickerTags,
)
from ling.infra.db import Base, dispose_engine, init_engine, session_scope
from ling.infra.models import (
    IdempotencyKey,
    MediaReadJob,
    OneBotRecoveryReceiver,
    OutboxEvent,
    Subject,
    Turn,
    Window,
)
from ling.kernel import bridge, inbound_intake
from ling.ports.channel import StickerCollection
from ling.settings.connector_overrides import build_onebot_config_from
from ling.settings.service import ConfigService

GROUP = "100200400"
OTHER_GROUP = "100200401"
SELF = "100200300"
MEMBER = "100200301"
NOW = datetime(2026, 1, 1, 23, 59, tzinfo=UTC)
TAGS = {
    "emotion_tags": ["happy", "playful"],
    "scene_hint": "庆祝比赛胜利",
    "caption": "猫猫举杯",
    "is_nsfw": False,
    "confidence": 0.99,
}


def _gif(color: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(
        buf, format="GIF", save_all=True, append_images=[Image.new("RGB", (4, 4), "black")],
        duration=100,
    )
    return buf.getvalue()


@pytest.fixture
async def settings(tmp_path: Path):
    database_url = os.environ.get("LING_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("LING_TEST_DATABASE_URL is required for PostgreSQL sticker tests")
    schema = f"sticker_test_{uuid4().hex}"
    admin = create_async_engine(database_url)
    async with admin.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
    config = Settings(database_url=database_url, db_search_path=schema, data_dir=tmp_path)
    engine = init_engine(config)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        StickerCandidate.__table__, OutboxEvent.__table__, IdempotencyKey.__table__,
                        Subject.__table__, OneBotRecoveryReceiver.__table__, MediaReadJob.__table__,
                    ],
                )
            )
        yield config
    finally:
        await dispose_engine()
        async with admin.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await admin.dispose()


def _event(event_id: int, message: list[dict] | str, **updates: object) -> dict:
    return {
        "post_type": "message",
        "message_type": "group",
        "self_id": SELF,
        "user_id": MEMBER,
        "group_id": GROUP,
        "message_id": event_id,
        "sender": {"nickname": "群友", "card": "", "role": "member"},
        "message": message,
        **updates,
    }


def _url(path: str) -> str:
    return f"https://gchat.qpic.cn/{path}"


def _image(path: str, subtype: str | int = 1) -> dict:
    return {"type": "image", "data": {"sub_type": subtype, "url": _url(path)}}


async def _snapshot() -> tuple[list[dict], list[dict]]:
    async with session_scope() as session:
        candidates = await session.scalars(select(StickerCandidate))
        jobs = await session.scalars(select(OutboxEvent).where(OutboxEvent.topic == STICKER_TAG_TOPIC))
        return [row.to_dict() for row in candidates], [row.payload for row in jobs]


async def test_ingress_deduplicates_content_and_enqueues_only_at_threshold(settings, monkeypatch):
    monkeypatch.setattr(bridge.InboundBridge, "handle", AsyncMock(return_value=bridge.BridgeResult(
        accepted=True, reason="observed",
    )))
    app = SimpleNamespace(state=SimpleNamespace(
        settings=settings, router=None, secret_box=None, bridge_coordinator=object(),
    ))
    data = _gif("red")
    calls = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, content=_gif("blue") if request.url.path == "/other" else data)

    config = OneBotConfig(sticker_group_whitelist=[GROUP, OTHER_GROUP], sticker_daily_quota=2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        connector = OneBotV11Connector(config, http=client)
        ignored = [
            _event(11, [_image("private")], message_type="private"),
            _event(12, [_image("outside")], group_id="100200402"),
            _event(13, [_image("normal", 0)]),
            _event(14, [_image("self")], user_id=SELF),
        ]
        for event in ignored:
            await inbound_intake.process_inbound_payload(app, connector, event)
        for idx, disabled in enumerate(
            (replace(config, sticker_collect_mode="off"), replace(config, sticker_group_whitelist="")),
            15,
        ):
            await inbound_intake.process_inbound_payload(
                app, OneBotV11Connector(disabled, http=client), _event(idx, [_image("disabled")]),
            )
        assert calls == []

        first = _event(1, [_image("first"), _image("same-message")])
        assert (await inbound_intake.process_inbound_payload(app, connector, first))["accepted"]
        assert (await inbound_intake.process_inbound_payload(app, connector, first))["duplicate"]
        [candidate], jobs = await _snapshot()
        assert candidate["sha256"] == hashlib.sha256(data).hexdigest()
        assert (candidate["seen_count"], candidate["status"], jobs) == (1, "pending_tag", [])

        second = _event(2, [{"type": "mface", "data": {"emoji_id": "ab" * 16}}], group_id=OTHER_GROUP)
        await inbound_intake.process_inbound_payload(app, connector, second)
        [candidate], jobs = await _snapshot()
        assert calls[-1] == f"/club/item/parcel/item/ab/{'ab' * 16}/raw300.gif"
        assert candidate["seen_count"] == 2
        assert jobs == [{"candidate_id": candidate["id"], "mode": "review"}]

        third = _event(3, f"[CQ:image,sub_type=1,url={_url('third')}]")
        await inbound_intake.process_inbound_payload(app, connector, third)
        await inbound_intake.process_inbound_payload(app, connector, _event(4, [_image("other", "1")]))
        candidates, jobs = await _snapshot()
        by_group = {item["sha256"]: item for item in candidates}
        assert by_group[candidate["sha256"]]["seen_count"] == 3
        assert by_group[candidate["sha256"]]["source_group_id"] == GROUP
        assert by_group[hashlib.sha256(_gif("blue")).hexdigest()]["seen_count"] == 1
        assert len(jobs) == 1


def test_sticker_config_defaults_and_runtime_overrides(monkeypatch):
    assert OneBotV11Connector(OneBotConfig()).sticker_collection(_event(1, [_image("first")])) is None
    expected = ("auto", 3, 0)
    values = {
        "LING_ONEBOT_STICKER_COLLECT_MODE": "auto",
        "LING_ONEBOT_STICKER_MIN_SEEN": "3",
        "LING_ONEBOT_STICKER_DAILY_QUOTA": "0",
        "LING_ONEBOT_STICKER_GROUP_WHITELIST": GROUP,
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    for config in (onebot_config(), build_onebot_config_from(values)):
        collection = OneBotV11Connector(config).sticker_collection(_event(1, [_image("first")]))
        assert collection is not None
        assert (collection.mode, collection.min_seen, collection.daily_quota) == expected


async def _observe(settings, color: str, *, group: str = GROUP, quota: int = 30,
                   mode: str = "review", min_seen: int = 1, now: datetime = NOW):
    asset = StickerSighting.from_image(_gif(color), _url(color))
    assert asset is not None
    async with session_scope() as session:
        await collect_sticker_sightings(
            session, settings.data_dir, StickerCollection(group, (), mode, min_seen, quota),
            [asset], now=now,
        )
    return asset.sha256


async def test_concurrent_daily_quota_counts_only_new_images_and_resets_at_utc_midnight(settings):
    hashes = await asyncio.gather(
        _observe(settings, "red", quota=1, min_seen=2),
        _observe(settings, "blue", quota=1, min_seen=2, group=OTHER_GROUP),
    )
    [stored], jobs = await _snapshot()
    assert stored["sha256"] in hashes
    assert [entry.name for entry in (settings.data_dir / "sticker_candidates").iterdir()] == [stored["sha256"]]
    assert jobs == []

    winner, loser = ("red", "blue") if stored["sha256"] == hashes[0] else ("blue", "red")
    await _observe(settings, winner, quota=1, min_seen=2, group=OTHER_GROUP)
    [repeated], jobs = await _snapshot()
    assert repeated["seen_count"] == 2
    assert len(jobs) == 1

    await _observe(settings, loser, quota=1, min_seen=2, now=NOW + timedelta(minutes=1))
    rows, _ = await _snapshot()
    assert {row["sha256"]: row["seen_count"] for row in rows} == dict(zip(hashes, (
        2 if winner == "red" else 1, 2 if winner == "blue" else 1,
    ), strict=True))


@pytest.mark.parametrize(
    ("mode", "model_result", "expected"),
    [
        ("auto", {"is_nsfw": True, "confidence": 1}, "blocked"),
        ("auto", {"confidence": 0.75}, "approved"),
        ("auto", {"confidence": 0.749}, "pending_review"),
        ("review", {}, "pending_review"),
        ("auto", {"is_nsfw": "false"}, "pending_tag"),
    ],
)
async def test_worker_uses_vision_on_gif_and_applies_moderation(settings, monkeypatch, mode, model_result, expected):
    class VisionRouter:
        async def stream(self, _config, *, profile, messages, allow_fallback):
            assert profile == "perception.vision"
            assert allow_fallback is False
            [image] = messages[0].images
            assert image.mime_type == "image/png"
            assert "连续采样帧" in messages[0].content
            yield SimpleNamespace(delta=json.dumps(TAGS | model_result)), SimpleNamespace(error=None)

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", VisionRouter())
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    monkeypatch.setattr(ConfigService, "effective", AsyncMock(return_value=SimpleNamespace(
        test_mode=False, resolve_profile=lambda _: SimpleNamespace(enabled=True),
    )))
    sha256 = await _observe(settings, "red", mode=mode)
    assert await worker.drain_outbox(limit=1, only_topic=STICKER_TAG_TOPIC) == int(expected != "pending_tag")

    [candidate], _ = await _snapshot()
    assert candidate["status"] == expected
    async with session_scope() as session:
        job = await session.scalar(select(OutboxEvent).where(OutboxEvent.topic == STICKER_TAG_TOPIC))
        assert job is not None
        expected_job = ("pending", 1) if expected == "pending_tag" else ("done", 0)
        assert (job.state, job.attempts) == expected_job
    store = StickerStore(settings.data_dir / "stickers.json")
    if expected == "approved":
        [record] = store.list_records()
        assert (record.sha256, record.emotion_tags, record.auto_collected) == (sha256, ("happy", "playful"), True)
    else:
        assert store.list_records() == []
    if expected in {"blocked", "approved"}:
        await _observe(settings, "red", group=OTHER_GROUP, mode="auto")
        [repeated], jobs = await _snapshot()
        assert repeated["seen_count"] == 1
        assert len(jobs) == 1


async def test_auto_eviction_uses_actual_send_recency_and_preserves_manual_approvals(settings, monkeypatch):
    monkeypatch.setattr(stickers, "MAX_AUTO_STICKERS", 2)
    for color in ("red", "blue", "green", "yellow"):
        await _observe(settings, color, min_seen=2)
    rows, _ = await _snapshot()
    ids = {row["sha256"]: row["id"] for row in rows}

    async def tag(color: str, *, mode: str = "auto") -> str:
        candidate_id = ids[hashlib.sha256(_gif(color)).hexdigest()]
        async with session_scope() as session:
            candidates = StickerCandidates(session, settings.data_dir)
            await candidates.finish_tagging(candidate_id, StickerTags(**TAGS), mode=mode)
            if mode == "review":
                await candidates.approve(candidate_id, StickerTags(**TAGS))
        return f"stk_{candidate_id}"

    manual = await tag("green", mode="review")
    oldest = await tag("red")
    never_used = await tag("blue")
    record_sticker_sent(settings.data_dir, "window", sticker_id=oldest)
    newest = await tag("yellow")
    kept = {record.sticker_id for record in StickerStore(settings.data_dir / "stickers.json").list_records()}
    assert kept == {manual, oldest, newest}
    assert never_used not in kept


def _api(settings) -> FastAPI:
    app = FastAPI()
    app.state.settings = settings
    app.add_exception_handler(LingError, ling_error_handler)
    app.include_router(sticker_routes.router, prefix="/v1")

    def auth(request: Request):
        bearer = request.headers.get("authorization")
        token = bearer or request.cookies.get("identity")
        if not token:
            raise unauthorized()
        return deps.AuthContext(
            user=SimpleNamespace(role="owner" if token == "owner" else "member"),
            token=token, source="bearer" if bearer else "cookie",
        )

    app.dependency_overrides[deps.current_auth] = auth
    return app


async def test_candidate_api_auth_filters_overrides_and_permanent_block(settings):
    for index, color in enumerate(("red", "blue", "green", "yellow")):
        await _observe(settings, color, group=OTHER_GROUP if index == 3 else GROUP, min_seen=2,
                       now=NOW + timedelta(seconds=index))
    candidates, _ = await _snapshot()
    red, blue, green, yellow = sorted(candidates, key=lambda row: row["created_at"])
    async with session_scope() as session:
        for row in candidates:
            await StickerCandidates(session, settings.data_dir).finish_tagging(
                row["id"], StickerTags(**TAGS), mode="review",
            )

    root = "/v1/stickers/candidates"
    approve_path, reject_path = f"{root}/{red['id']}/approve", f"{root}/{blue['id']}/reject"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_api(settings)), base_url="http://test") as client:
        assert (await client.get(root)).status_code == 401
        for path, body in (
            (approve_path, {}),
            (reject_path, {}),
            (f"{root}/batch", {"action": "block", "candidate_ids": [green["id"]]}),
        ):
            assert (await client.post(path, json=body)).status_code == 401
            assert (await client.post(path, json=body, headers={"Authorization": "member"})).status_code == 403
            assert (await client.post(path, json=body, headers={
                "Cookie": "identity=owner", "Origin": "http://other",
            })).status_code == 403
        owner = {"Authorization": "owner"}
        invalid = await client.post(approve_path, json={"caption": "invalid\u0000caption"}, headers=owner)
        assert invalid.status_code == 422
        assert StickerStore(settings.data_dir / "stickers.json").list_records() == []
        response = await client.get(
            root, headers=owner, params={"status": "pending_review", "group_id": GROUP, "limit": 1, "offset": 1},
        )
        assert [item["id"] for item in response.json()["items"]] == [blue["id"]]
        preview = await client.get(f"{root}/{red['id']}/image", headers=owner)
        assert (preview.status_code, preview.content, preview.headers["content-type"]) == (200, _gif("red"), "image/gif")

        overrides = {"emotion_tags": ["cheer"], "scene_hint": "比赛加油", "caption": "摇旗"}
        approved = await client.post(approve_path, json=overrides, headers={
            "Cookie": "identity=owner", "Origin": "http://test",
        })
        assert approved.status_code == 200
        assert approved.json()["item"]["status"] == "approved"
        assert (await client.post(reject_path, headers=owner)).json()["item"]["status"] == "rejected"

        for action, row, expected in (
            ("approve", yellow, "approved"),
            ("reject", blue, "rejected"),
            ("block", green, "blocked"),
        ):
            result = await client.post(f"{root}/batch", json={
                "action": action, "candidate_ids": [row["id"], "missing", row["id"]],
            }, headers=owner)
            assert result.status_code == 200
            assert [item["status"] for item in result.json()["items"]] == [expected]
            assert [error["status_code"] for error in result.json()["errors"]] == [404]
        assert (await client.post(f"{root}/{green['id']}/approve", headers=owner)).status_code == 409
        assert (await client.get(f"{root}/{green['id']}/image", headers=owner)).status_code == 404
        blocked = await client.post(f"{root}/{yellow['id']}/reject", json={"block": True}, headers=owner)
        assert blocked.json()["item"]["status"] == "blocked"

    await _observe(settings, "green", group=OTHER_GROUP, mode="auto")
    await _observe(settings, "red", group=OTHER_GROUP, mode="auto")
    candidates, _ = await _snapshot()
    assert {row["seen_count"] for row in candidates} == {1}
    [record] = StickerStore(settings.data_dir / "stickers.json").list_records()
    assert (list(record.emotion_tags), record.scene_hint, record.caption) == tuple(overrides.values())
    assert pick_sticker_ref(settings.data_dir, channel="onebot", window_id="new", emotion="cheer")[0] == record.sticker_id


@pytest.mark.parametrize(
    ("model_text", "expected_segments", "projection_fails"),
    [
        ("[sticker:happy]", [["image"]], False),
        ("恭喜赢下比赛[sticker:happy]", [["text"], ["image"]], False),
        ("[sticker:shy]", [], False),
        ("[sticker:happy]", [["image"]], True),
    ],
)
async def test_bridge_delivers_pure_sticker_and_text_plus_sticker(
    tmp_path: Path, monkeypatch, model_text: str, expected_segments: list[list[str]], projection_fails: bool,
):
    monkeypatch.setattr("ling.settings.service.published_group_reply_delivery_enabled", AsyncMock(return_value=True))
    settings = SimpleNamespace(data_dir=tmp_path)
    store = StickerStore(tmp_path / "stickers.json")
    store.add_sticker("赛后庆祝", "happy", _url("winner"))
    requests = []

    def upstream(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/send_group_msg"
        body = json.loads(request.content)
        assert body["group_id"] == GROUP
        requests.append(body["message"])
        return httpx.Response(
            200, json={"status": "ok", "retcode": 0, "data": {"message_id": len(requests)}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        connector = OneBotV11Connector(OneBotConfig(api_base="http://onebot.test:5700"), http=client)
        envelope = connector.normalize_inbound(_event(1, [{"type": "text", "data": {"text": "比赛赢了"}}]))
        assert isinstance(envelope, InteractionEnvelope)
        session = AsyncMock(spec=AsyncSession)
        session.get.side_effect = lambda model, *_args, **_kwargs: (
            Turn(window_id="window_phase2") if model is Turn
            else Window(connector_window_ref=envelope.window_ref, archived=False)
        )
        session.scalar.return_value = None
        session.execute.return_value = Mock(
            one_or_none=Mock(return_value=None), scalar_one_or_none=Mock(return_value=None),
        )
        if projection_fails:
            from ling.capabilities import sticker_timeline

            @asynccontextmanager
            async def nested():
                yield

            projection = AsyncMock(side_effect=RuntimeError("synthetic timeline failure"))
            monkeypatch.setattr(sticker_timeline, "record_confirmed_sticker", projection)
            session.begin_nested.side_effect = nested
        monkeypatch.setattr(bridge, "_gate_for", lambda _: SimpleNamespace(
            lock=asyncio.Lock(), pace=AsyncMock(),
        ))
        inbound = bridge.InboundBridge(
            session, settings=settings, coordinator=object(), connector=connector, secret_box=object(),
        )
        body, choice = parse_sticker_choice(model_text, allowed={"happy"})
        result = await inbound._deliver(
            envelope=envelope, text=body, subject_id="subject_phase2",
            turn_id="turn_phase2", expression={"sticker": choice},
        )
    assert [[segment["type"] for segment in request] for request in requests] == expected_segments
    assert result.delivered is bool(expected_segments)
    if projection_fails:
        projection.assert_awaited_once()
        session.rollback.assert_awaited_once()
    if expected_segments:
        assert requests[-1] == [{"type": "image", "data": {"file": _url("winner")}}]


async def test_recall_uses_secondary_emotions_scene_and_caption(settings):
    async with session_scope() as session:
        pool = StickerCandidates(session, settings.data_dir)
        for color, scene, caption in (
            ("red", "庆祝比赛", "挥旗"),
            ("blue", "收到礼物", "猫猫举杯"),
        ):
            image = StickerSighting.from_image(_gif(color), _url(color))
            assert image is not None
            candidate = await pool.observe(image, group_id=GROUP, daily_quota=30)
            assert candidate is not None
            await pool.finish_tagging(candidate.id, StickerTags(**(
                TAGS | {"scene_hint": scene, "caption": caption}
            )), mode="auto")
    records = {record.scene_hint: record.sticker_id for record in pool.library.list_records()}
    for context, scene in (("我们赢下比赛了", "庆祝比赛"), ("想发一张举杯的图", "收到礼物")):
        picked = pick_sticker_ref(
            settings.data_dir, channel="onebot", window_id="window", emotion="playful", context=context,
        )
        assert picked is not None
        assert picked[0] == records[scene]
