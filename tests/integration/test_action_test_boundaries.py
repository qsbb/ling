"""Failures must keep their stage and never expose model output or private data."""

import errno
import json
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from ling.application.action_tests import life
from ling.domains.activity.service import ActivityService
from ling.domains.desktop import local_workshop
from ling.domains.evidence_kinds import schedule_outcome
from ling.infra.db import session_scope
from ling.infra.models import IntentRow, ScheduleSegmentRow
from ling.models import siliconflow_asr
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from ling.settings.service import ConfigService
from tests.integration import test_schedule_execution as schedule
from tests.integration.test_action_tests import URL, prepare_slot, run
from tests.integration.test_activity_boundaries import _at
from tests.integration.test_tools_turn_wiring import _draft, _publish
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web


async def _blockers(env):
    items = (await env.client.get(URL)).json()["items"]
    return {item["id"]: item.get("blocked", "") for item in items}


@pytest.mark.parametrize("change", ["withdrawn_source", "private_step"])
async def test_action_rechecks_refined_schedule_sources(logged_in, monkeypatch, change):
    env = logged_in
    monkeypatch.setenv("LING_USER_TIMEZONE", schedule.TZ)
    parent = await schedule.outline()
    await schedule.split(env, parent, [540, 570, 600], 510)
    await schedule.tick(schedule.START)
    await schedule.consider(env, Model({"action": "simulate"}))
    monkeypatch.setattr(life, "utcnow", lambda: schedule.START + timedelta(minutes=35))
    model = Model({
        "action": "creative_draft", "kind": "creative_sketch", "caption": "窗", "image_prompt": "雨滴",
    })
    monkeypatch.setattr(env.app.state, "router", model)
    available = await _blockers(env)
    assert not available["creative_draft"] and not available["public_search"]
    result = await run(env, "creative_draft")
    assert result["status"] == "ok" and result["work"]["text"] == "窗\n\n雨滴"
    first, current = await schedule.refine._children_of(parent)
    async with session_scope() as db:
        intent, = await db.scalars(select(IntentRow))
        assert intent.source_ref == f"segment:{parent}" and intent.expires_at == schedule.END
        if change == "withdrawn_source":
            step = await db.get_one(ScheduleSegmentRow, first.id)
            step.source_event_ids = [*step.source_event_ids, "agenda_fact:authored:gone"]
        else:
            (await db.get_one(ScheduleSegmentRow, current.id)).visibility = "subject_private"
    problems = await _blockers(env)
    assert "独处时段" in problems["creative_draft"]
    search = await run(env, "public_search", 2)
    assert search["status"] == "blocked" and search["summary"] == problems["public_search"]
    assert len(model.inputs) == 1


@pytest.mark.parametrize("state", ["pending", "skipped", "legacy", "before_start", "expired"])
async def test_plan_alone_cannot_start_a_private_action(logged_in, monkeypatch, state):
    env = logged_in
    monkeypatch.setenv("LING_USER_TIMEZONE", schedule.TZ)
    parent = await schedule.outline()
    now = schedule.START + timedelta(minutes=1)
    if state == "legacy":
        async with session_scope() as db:
            await ActivityService(db, actor_id=env.settings.actor_id).start_for_segment(
                segment_id=parent, kind="work", now=schedule.START,
            )
    else:
        await schedule.tick(schedule.START)
        if state == "skipped":
            await schedule.consider(env, Model({"action": "rest"}))
        elif state in {"before_start", "expired"}:
            await schedule.consider(env, Model({"action": "simulate"}), now=now)
            now = schedule.START if state == "before_start" else schedule.END
    monkeypatch.setattr(life, "utcnow", lambda: now)
    model = Model()
    monkeypatch.setattr(env.app.state, "router", model)
    before = await schedule.one_activity()
    assert schedule_outcome(before) == {
        "pending": "pending",
        "skipped": "skipped",
        "legacy": "unverified",
        "before_start": "simulating",
        "expired": "simulating",
    }[state]
    problems = await _blockers(env)
    for n, feature in enumerate(("creative_draft", "public_search"), 1):
        result = await run(env, feature, n)
        assert result["status"] == "blocked" and "独处时段" in result["summary"]
        assert result["summary"] == problems[feature]
    after = await schedule.one_activity()
    assert (after.state, after.started_at, after.source_event_ids) == (
        before.state, before.started_at, before.source_event_ids,
    )
    assert not model.inputs
    async with session_scope() as db:
        assert not await db.scalar(select(IntentRow.id))


async def test_save_cannot_outlive_the_activity_window(logged_in, monkeypatch):
    env = logged_in
    await prepare_slot(env, monkeypatch)
    root = env.settings.data_dir / "actor-workspaces" / env.settings.actor_id
    root.mkdir(parents=True, exist_ok=True)

    now = _at(600)
    monkeypatch.setattr(life, "utcnow", lambda: now)

    async def late_reply():
        nonlocal now
        now = _at(630)
        return {"action": "save_work", "format": "md", "text": "迟到的正文"}

    model = Model(late_reply)
    monkeypatch.setattr(env.app.state, "router", model)
    assert not (await _blockers(env))["save_work"]
    result = await run(env, "save_work")
    assert result["status"] == "blocked" and model.inputs
    assert not list(root.iterdir())


async def test_permission_lost_during_save_is_specific_without_paths(logged_in, monkeypatch):
    env = logged_in
    await prepare_slot(env, monkeypatch)
    root = env.settings.data_dir / "actor-workspaces" / env.settings.actor_id
    root.mkdir(parents=True, exist_ok=True)

    async def stream(config, **kwargs):
        raw = json.dumps({"action": "save_work", "format": "md", "text": "测试正文"})
        yield ModelChunk(delta=raw), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=raw)

    def deny(*args, **kwargs):
        raise PermissionError(errno.EACCES, "private path", "/private/workspace")

    monkeypatch.setattr(env.app.state.router, "stream", stream)
    monkeypatch.setattr(local_workshop, "perform", deny)
    result = await run(env, "save_work")
    assert result["status"] == "failed" and "权限" in result["summary"]
    reread = (await env.client.get(URL + f"/results/{1:032x}")).json()
    assert reread["summary"] == result["summary"]
    assert "private" not in str([result, reread]) and "测试正文" not in str(reread)
    assert not list(root.iterdir())


async def test_readonly_workshop_does_not_block_drafts_or_old_works(logged_in, monkeypatch):
    env = logged_in
    await prepare_slot(env, monkeypatch)
    root = env.settings.data_dir / "actor-workspaces" / env.settings.actor_id
    root.mkdir(parents=True, exist_ok=True)
    local_workshop.perform(
        env.settings.data_dir,
        env.settings.actor_id,
        "old",
        1,
        {"action": "save_work", "format": "md", "text": "原稿"},
    )
    monkeypatch.setattr(
        local_workshop,
        "os",
        SimpleNamespace(
            **(
                vars(local_workshop.os)
                | {"fstatvfs": lambda fd: SimpleNamespace(f_flag=local_workshop.os.ST_RDONLY)}
            )
        ),
    )
    problems = await _blockers(env)
    assert "只读" in problems["save_work"]
    assert not problems["open_work"] and not problems["creative_draft"]
    assert (await run(env, "save_work"))["summary"] == problems["save_work"]
    assert (await env.client.get(URL + "/works")).json()[0]["text"] == "原稿"


@pytest.mark.parametrize("model", ["file-model", "qwen-realtime"])
async def test_asr_bound_file_interface_and_realtime_mismatch(logged_in, monkeypatch, model):
    env = logged_in
    await _publish(
        env,
        await _draft(
            env,
            {
                "providers": [
                    {
                        "provider_id": "asrfixture",
                        "kind": "siliconflow_asr",
                        "enabled": True,
                        "base_url": "https://asr.example.test/v1",
                        "models": [{"model_id": model}],
                    }
                ],
                "profiles": [
                    {"profile": "speech.asr", "provider_id": "asrfixture", "model_id": model}
                ],
            },
        ),
    )
    monkeypatch.setattr(ConfigService, "read_secret", AsyncMock(return_value="fixture"))
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, text="private body")
        return httpx.Response(200, json={"text": "无关内容"})

    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(
        siliconflow_asr, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": factory}))
    )
    result = await run(env, "asr")
    if model == "qwen-realtime":
        assert result["status"] == "blocked" and "文件" in result["summary"]
        assert not calls
    else:
        assert result["status"] == "failed" and "限流" in result["summary"]
        assert "private body" not in str(result)
        assert (await run(env, "asr", 2))["status"] == "ok"
        assert len(calls) == 2
        assert all(
            r.url.path.endswith("/audio/transcriptions") and model.encode() in r.content
            for r in calls
        )
