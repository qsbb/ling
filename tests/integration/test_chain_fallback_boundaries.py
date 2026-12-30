"""Exercise model selection through the worker, activity and settings endpoints."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.media.jobs import STICKER_TAG_TOPIC
from ling.domains.media.stickers import StickerCandidate, StickerCandidates
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, utcnow
from ling.kernel import independent_activity
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ModelChunk, ModelError, ModelErrorKind
from ling.settings.service import ConfigService
from tests.integration.test_activity_continuity import new_activity
from tests.integration.test_life_model_routing import publish, resolution, target
from tests.unit.test_qq_phase2_sticker_learning import TAGS, _observe


def _routes(monkeypatch, role, *, tools=False, seconds=120):
    config = EffectiveConfig(
        revision=1,
        providers={"p": ProviderConfig("p", "openai_compatible", timeout_seconds=seconds)},
        profiles={role: ProfileBinding(role, "p", "first", "p", "second")},
    )
    config = replace(config, dialogue=replace(config.dialogue, tools_enabled=tools))
    monkeypatch.setattr(ConfigService, "effective", AsyncMock(return_value=config))


def _router(requests, answer, *, on_failure=None):
    class Adapter:
        kind = "openai_compatible"
        supports_native_tools = True

        async def stream(self, request):
            requests.append(request)
            if request.model_id == "first":
                if on_failure:
                    await on_failure()
                raise ModelError(ModelErrorKind.timeout, "fixture timeout")
            yield ModelChunk(delta=json.dumps(answer), done=True, finish_reason="stop")

    class Registry(ProviderRegistry):
        def get(self, cfg):
            return Adapter()

    return ModelRouter(Registry(lambda _: None))


async def test_sticker_claim_covers_long_vision_request(logged_in):
    await _observe(logged_in.settings, "red")
    claim = await worker.claim_next_outbox_event(only_topic=STICKER_TAG_TOPIC)
    assert claim and claim.lease_until > utcnow() + timedelta(seconds=600)


async def test_sticker_slow_vision_is_not_cut_off_by_worker(logged_in, monkeypatch):
    settings = logged_in.settings
    await _observe(settings, "red")
    requests = []
    _routes(monkeypatch, "perception.vision", seconds=320)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    # Simulate elapsed time in the worker only. The real router owns the model timer.
    def advance(seconds):
        return asyncio.timeout(0 if seconds < 320 else seconds)

    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(**(vars(asyncio) | {"timeout": advance})))
    router = _router(requests, TAGS, on_failure=lambda: asyncio.sleep(0))
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    claim = await worker.claim_next_outbox_event(only_topic=STICKER_TAG_TOPIC)
    assert claim
    await worker.handle_sticker_tag(claim.payload)
    assert [request.timeout_seconds for request in requests] == [320, 320]
    async with session_scope() as db:
        assert await db.scalar(select(StickerCandidate.status)) == "pending_review"


@pytest.mark.parametrize("action", ["keep", "reject", "block"])
async def test_sticker_worker_rechecks_candidate_before_resending_image(logged_in, monkeypatch, action):
    settings = logged_in.settings
    digest = await _observe(settings, "red")
    async with session_scope() as db:
        cid = await db.scalar(select(StickerCandidate.id).where(StickerCandidate.sha256 == digest))
        assert cid

    async def change_candidate():
        if action != "keep":
            async with session_scope() as db:
                await StickerCandidates(db, settings.data_dir).reject(cid, block=action == "block")

    requests = []
    _routes(monkeypatch, "perception.vision")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", _router(requests, TAGS, on_failure=change_candidate))
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    await worker.handle_sticker_tag({"candidate_id": cid, "mode": "review"})
    assert [r.model_id for r in requests] == (["first", "second"] if action == "keep" else ["first"])
    assert all(r.profile == "perception.vision" and r.messages[0].images for r in requests)
    async with session_scope() as db:
        candidate = await db.get_one(StickerCandidate, cid)
        assert candidate.status == {"keep": "pending_review", "reject": "rejected", "block": "blocked"}[action]


@pytest.mark.parametrize("tools", [False, True])
async def test_first_local_action_with_no_observation_can_use_backup(logged_in, monkeypatch, tools):
    aid = await new_activity(logged_in)
    _routes(monkeypatch, "life.action", tools=tools)
    requests = []
    await independent_activity.step(
        logged_in.settings, _router(requests, {"action": "stop"}), activity_id=aid,
        revision=0, clock=lambda: datetime.now(UTC),
    )
    assert [r.model_id for r in requests] == ["first", "second"]
    assert all(json.loads(r.messages[-1].content)["上一步真实结果"] is None for r in requests)
    assert all(bool(r.tools) is tools for r in requests)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        assert row.state == "cancelled" and row.checkpoint["outcome"] == "stopped"


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("boundary", ["external", "empty_object", "observed", "readback"])
async def test_action_does_not_replay_receipts_or_external_tools(logged_in, monkeypatch, tools, boundary):
    _routes(monkeypatch, "life.action", tools=tools)
    requests = []
    context = {"工具": ["search"], "上一步真实结果": None}
    external = []
    if boundary == "external":
        external.append((SimpleNamespace(tool_id="external", description="test", input_schema={}), None))
    if boundary == "observed":
        context["上一步真实结果"] = {"tool": "search", "items": []}
    if boundary == "empty_object":
        context["上一步真实结果"] = {}
    if boundary == "readback":
        context["已核对的设备副本"] = {"file": "notes.md"}
    result = await independent_activity._decision(
        logged_in.settings, _router(requests, {"action": "stop"}), "选一步", context,
        profile="life.action", action_tools=external,
    )
    assert result == {}
    assert [r.model_id for r in requests] == ["first"]


@pytest.mark.parametrize("mode", ["override", "group_off", "action_off", "reset"])
async def test_quick_group_preview_matches_applied_source(logged_in, mode):
    client = logged_in.client
    action = {"profile": "life.action", **target("choose"), "enabled": mode != "action_off"}
    group = {"profile": "dialogue.group", **target("choose"), "enabled": mode != "group_off"}
    await publish(client, {"profiles": [action, group], "slots": [{"slot": "daily", **target("day")}]})
    edits = [{"profile": "life.action", "mode": "slot"}] if mode == "reset" else []
    response = await client.post("/v1/settings/quick-config/preview", json={"profiles": edits})
    assert response.is_success
    preview = response.json()
    row = next(r for r in preview["rows"] if r["profile"] == "dialogue.group")
    saved = await publish(client, {"profiles": [*edits, *preview["profiles"]]})
    applied = resolution(saved, "dialogue.group")
    assert row["model_id"] == (applied["effective"] or {}).get("model_id")
    if mode == "group_off":
        assert not applied["enabled"] and applied["effective"] is None
        assert row["slot"] is None and "follows" not in row and row["slot_label"] == "已停用"
    elif mode == "reset":
        assert applied["effective"] == target("day") and "follows" not in applied
        assert row["slot"] == "daily" and "follows" not in row and row["slot_label"] == "日常"
    else:
        assert applied["effective"] == (None if mode == "action_off" else target("choose"))
        assert row["slot"] is None and row["follows"] == applied["follows"] == "life.action"
        assert row["slot_label"] == "跟随 · 行动判断" and "日常" not in row["change"]

@pytest.mark.parametrize("tools", [False, True])
async def test_resumed_action_with_missing_observation_is_not_a_new_first_step(logged_in, monkeypatch, tools):
    aid = await new_activity(logged_in)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        row.checkpoint = {**row.checkpoint, "step": 1, "observation": None}
    _routes(monkeypatch, "life.action", tools=tools)
    requests = []
    await independent_activity.step(
        logged_in.settings, _router(requests, {"action": "stop"}), activity_id=aid,
        revision=1, clock=lambda: datetime.now(UTC),
    )
    assert [r.model_id for r in requests] == ["first"]
