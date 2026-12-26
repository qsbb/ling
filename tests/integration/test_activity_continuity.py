"""A scheduled decision reopens its actual source; a clock is not a completion receipt."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.intent.service import IntentService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow


async def new_activity(env):
    async with session_scope() as db:
        item = await IntentService(db, actor_id=env.settings.actor_id).propose(
            kind="act",
            goal="明天继续查资料",
            source_kind="event",
            source_ref="continuity-test",
            visibility="actor_private",
        )
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        return await db.scalar(
            select(ActivityRow.id).where(ActivityRow.intent_id == item.intent_id)
        )


async def test_moved_work_ignores_old_revision_then_can_cancel(logged_in):
    aid = await new_activity(logged_in)
    url = f"/v1/activity/{aid}/schedule"
    due = datetime.now(UTC) + timedelta(days=3)
    changed = await logged_in.client.patch(url, json={"not_before": due.isoformat()})
    assert changed.status_code == 200, changed.text
    assert changed.json()["step"] == 1
    for revision in (0, 1):
        await worker.handle_activity_intent_step({"activity_id": aid, "step": revision})
    async with session_scope() as db:
        row = await db.get(ActivityRow, aid)
        assert row.state == "proposed" and not row.completion_evidence
    cancelled = await logged_in.client.patch(url, json={"cancel": True})
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "cancelled"


async def test_simulated_progress_has_its_own_recall_not_a_real_receipt(logged_in):
    from ling.domains.activity.service import ActivityService, InvalidTransition
    from ling.domains.memory.self_timeline import SelfTimelineService
    from ling.kernel.self_view import SelfViewBuilder

    actor = logged_in.settings.actor_id
    async with session_scope() as db:
        svc = ActivityService(db, actor_id=actor)
        activity = await svc.propose(
            kind="shopping", origin="simulated", visibility="actor_private"
        )
        await svc.transition(activity.activity_id, "running")
        with pytest.raises(InvalidTransition):
            await svc.transition(
                activity.activity_id,
                "completed",
                evidence_kind="observed",
                completion_evidence="付款",
            )
        await svc.transition(
            activity.activity_id,
            "completed",
            evidence_kind="simulated_outcome",
            completion_evidence="模拟逛书店",
        )
        mem = SelfTimelineService(db, actor_id=actor)
        assert await mem.record_completed_activity(activity.activity_id) is None
        projected = await SelfViewBuilder(
            db, actor_id=actor, subject_id=logged_in.subject_id, window_id="win"
        ).build()
        assert any(
            f.source == "simulated_activity" and "模拟逛书店" in f.text for f in projected.fragments
        )
        assert "self_timeline" not in projected.sources()


@pytest.mark.parametrize(("authorize_editor", "expired"), [(False, False), (True, False), (True, True)])
async def test_repair_must_reread_selected_copy_before_continuing(
    logged_in, monkeypatch, tmp_path, authorize_editor, expired
):
    from uuid import uuid4

    from connectors.desktop.checkpoint import verify_copy
    from connectors.desktop.companion import DesktopCompanion

    from ling.api.routes import desktop
    from ling.domains.desktop.service import HEARTBEAT_TTL
    from ling.infra.db import dispose_engine, init_engine
    from ling.kernel import independent_activity as lane
    from tests.integration.test_desktop_tasks import PATH, POLL, _client, _pair

    settings = logged_in.settings
    desk = settings.data_dir / "actor-workspaces" / settings.actor_id
    desk.mkdir(parents=True, exist_ok=True)
    aid = await new_activity(logged_in)
    calls = []

    async def choose(_s, _r, _p, context, *, profile):
        assert profile == "life.action"
        calls.append(context)
        if context["上一步真实结果"] and "write" in context["工具"]:
            return {"action": "write"}
        return (
            {"action": "finish"}
            if context["上一步真实结果"]
            else {"action": "save_work", "format": "md", "text": "已保存的稿子"}
        )

    monkeypatch.setattr(lane, "_decision", choose)
    await lane.step(settings, None, activity_id=aid, revision=0, clock=lambda: datetime.now(UTC))
    async with session_scope() as db:
        obs = (await db.get(ActivityRow, aid)).checkpoint["observation"]
    other_file = tmp_path / obs["file"]
    other_file.write_text("同名但已改过的稿子")
    owner = logged_in.client
    token = await _pair(owner)
    async with _client(logged_in, token) as device:
        await device.post(POLL, json={"ready": True})
        await owner.put(f"{PATH}/control", json={"paused": False})
        assert not await verify_copy(device, aid, other_file)
        await dispose_engine()
        init_engine(settings)
        await lane.step(
            settings, None, activity_id=aid, revision=1, clock=lambda: datetime.now(UTC)
        )
        assert len(calls) == 1
        other_file.write_text("已保存的稿子")
        assert await verify_copy(device, aid, other_file)
        # A successful copy check is not a heartbeat. The earlier heartbeat
        # may already have expired during the failed check and engine restart.
        now = datetime.now(UTC)
        monkeypatch.setattr(desktop, "utcnow", lambda: now)
        assert (await device.post(POLL, json={"ready": True})).is_success
        if authorize_editor:
            result = await owner.put(
                f"{PATH}/autonomy",
                json={
                    "request_id": str(uuid4()),
                    "start_at": (now - timedelta(seconds=1)).isoformat(),
                    "end_at": (now + timedelta(minutes=5)).isoformat(),
                    "text": "新设备上另起的第二段",
                },
            )
            assert result.status_code == 200, result.text
    async with session_scope() as db:
        row = await db.get(ActivityRow, aid)
        revision = row.checkpoint["step"]
    if expired:
        now += HEARTBEAT_TTL
    await lane.step(
        settings, None, activity_id=aid, revision=revision, clock=lambda: now
    )
    assert calls[-1]["已核对的设备副本"]["file"] == other_file.name
    can_write = authorize_editor and not expired
    assert ("write" in calls[-1]["工具"]) == can_write
    if can_write:
        # A file-backed stand-in for the native Notepad editor, using the production
        # polling/ordered step protocol. No physical Windows desktop or external message.
        target = tmp_path / "device-B-editor.txt"

        class FileEditor:
            def ready(self):
                return True

            async def open(self, directory, deadline):
                target.touch(exist_ok=False)

            def write(self, text, deadline):
                target.write_text(text)

            def read(self, deadline):
                return target.read_text()

        async with session_scope() as db:
            assert (await db.get(ActivityRow, aid)).state == "running"
        async with _client(logged_in, token) as device:
            companion = DesktopCompanion(device, FileEditor())
            await companion.tick()
            await companion.tick()
        assert target.read_text() == "新设备上另起的第二段"
    async with session_scope() as db:
        row = await db.get(ActivityRow, aid)
        assert row.state == "completed"
    assert list(desk.iterdir()) == [desk / obs["file"]]
    assert other_file.read_text() == "已保存的稿子"


async def test_derived_memory_only_in_originating_dm_and_revocation_wins(logged_in, monkeypatch):
    from ling.domains.knowledge.service import KnowledgeService
    from ling.domains.memory.self_timeline import SelfTimelineService
    from ling.infra.models import Message, SelfExperienceRow
    from ling.kernel import independent_activity as lane
    from ling.kernel.self_view import SelfViewBuilder
    from tests.integration.test_w0_web import _new_session, _send

    person, actor = logged_in.subject_id, logged_in.settings.actor_id
    window = await _new_session(logged_in.client, "原会话")
    other = await _new_session(logged_in.client, "另一个会话")
    await _send(logged_in.client, window, "查了之后记一下这事")
    async with session_scope() as db:
        mid = await db.scalar(
            select(Message.id).where(Message.window_id == window, Message.role == "user")
        )
        await KnowledgeService(db).add(
            topic="水彩",
            claim="湿画法",
            visibility="public",
            source_url="https://example.org/paint",
        )
        intent = await IntentService(db, actor_id=actor).propose(
            kind="act",
            goal="查水彩",
            source_kind="message",
            source_ref=f"msg:{mid}",
            window_id=window,
            subject_id=person,
            visibility="window_private",
        )
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        aid = await db.scalar(
            select(ActivityRow.id).where(ActivityRow.intent_id == intent.intent_id)
        )

    async def choose(_s, _r, _p, ctx, *, profile, audience_bound, action_tools, wire_rows):
        assert profile == "life.action"
        assert audience_bound and not action_tools and not wire_rows
        return (
            {"action": "finish"} if ctx["上一步真实结果"] else {"action": "search", "query": "水彩"}
        )

    monkeypatch.setattr(lane, "_decision", choose)
    for revision in (0, 1):
        await lane.step(
            logged_in.settings,
            None,
            activity_id=aid,
            revision=revision,
            clock=lambda: datetime.now(UTC),
        )
    async with session_scope() as db:
        timeline = SelfTimelineService(db, actor_id=actor)
        assert await db.scalar(
            select(SelfExperienceRow.id).where(SelfExperienceRow.dedupe_key == f"activity:{aid}")
        )
        for win, visible in ((window, True), (other, False)):
            ctx = await SelfViewBuilder(
                db, actor_id=actor, subject_id=person, window_id=win
            ).build()
            assert ("self_timeline" in ctx.sources()) == visible
        (await db.get(Message, mid)).retracted_at = datetime.now(UTC)
        await db.flush()
        assert not await timeline.recent()
        ctx = await SelfViewBuilder(db, actor_id=actor, subject_id=person, window_id=window).build()
        assert "self_timeline" not in ctx.sources()


async def test_empty_search_does_not_complete_the_parent_intent(logged_in, monkeypatch):
    from ling.infra.models import SelfExperienceRow
    from ling.kernel import independent_activity as lane

    aid = await new_activity(logged_in)

    async def choose(_s, _r, _p, ctx, *, profile):
        return {"action": "finish"} if ctx["上一步真实结果"] else {"action": "search", "query": "不存在的资料"}

    monkeypatch.setattr(lane, "_decision", choose)
    for rev in (0, 1):
        await lane.step(logged_in.settings, None, activity_id=aid, revision=rev, clock=lambda: datetime.now(UTC))
    async with session_scope() as db:
        row = await db.get(ActivityRow, aid)
        assert row.state == "paused" and not row.completion_evidence
        assert row.checkpoint["outcome"] == "search_empty"
        assert not await db.scalar(select(SelfExperienceRow.id).where(SelfExperienceRow.dedupe_key == f"activity:{aid}"))


async def test_changed_source_requires_explicit_fresh_observation(logged_in, monkeypatch):
    from ling.domains.knowledge.service import KnowledgeService
    from ling.infra.models import KnowledgeItem
    from ling.kernel import independent_activity as lane

    aid = await new_activity(logged_in)
    async with session_scope() as db:
        source = await KnowledgeService(db).add(
            topic="作品编号",
            claim="旧版本3817",
            visibility="public",
            source_url="https://example.org/version",
        )
        key = source.item_id
    seen = []

    async def choose(_s, _r, _p, ctx, *, profile):
        assert profile == "life.action"
        seen.append(ctx["上一步真实结果"])
        return {"action": "finish"} if seen[-1] else {"action": "search", "query": "作品编号"}

    monkeypatch.setattr(lane, "_decision", choose)

    async def step(rev):
        await lane.step(
            logged_in.settings, None, activity_id=aid, revision=rev, clock=lambda: datetime.now(UTC)
        )

    await step(0)
    async with session_scope() as db:
        (await db.get(KnowledgeItem, key)).claim = "新版本1925"
    await step(1)
    assert seen == [None]
    async with session_scope() as db:
        assert (await db.get(ActivityRow, aid)).state == "paused"
    r = await logged_in.client.patch(f"/v1/activity/{aid}/schedule", json={"reassess": True})
    assert r.status_code == 200, r.text
    for rev in (r.json()["step"], r.json()["step"] + 1):
        await step(rev)
    assert seen[:2] == [None, None]
    assert "新版本1925" in str(seen[-1]) and "旧版本3817" not in str(seen)
    async with session_scope() as db:
        assert (await db.get(ActivityRow, aid)).state == "completed"


@pytest.mark.parametrize("action", ["stop", "unavailable", "invalid", "malformed"])
async def test_choice_unavailable_preserves_progress_for_one_review(logged_in, monkeypatch, action):
    import json

    from ling.infra.models import OutboxEvent
    from ling.models.router import StreamOutcome
    from ling.ports.model import ModelChunk

    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    aid = await new_activity(logged_in)

    class Router:
        calls = 0

        async def stream(self, *args, **kwargs):
            self.calls += 1
            answer = json.dumps({"action": action}) if action != "malformed" else "..."
            yield ModelChunk(delta=answer, done=True, finish_reason="stop"), StreamOutcome()

    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", None if action == "unavailable" else router)
    await worker.handle_activity_intent_step({"activity_id": aid, "step": 0})
    async with session_scope() as s:
        row = await s.get(ActivityRow, aid)
        assert not row.completion_evidence
        if action == "stop":
            assert row.state == "cancelled"
            assert not await s.get(OutboxEvent, f"step_{aid}_1")
            return
        assert row.state == "paused" and row.checkpoint["outcome"] == "decision_unavailable"
        assert row.checkpoint["goal"] == "明天继续查资料"
        job = await s.get(OutboxEvent, f"step_{aid}_1")
        due = datetime.fromisoformat(row.checkpoint["not_before"])
        assert job and job.available_at == due
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    before = router.calls
    await worker.handle_activity_intent_step({"activity_id": aid, "step": 1})
    assert router.calls == before
    monkeypatch.setattr(worker, "utcnow", lambda: due)
    if action == "unavailable":
        action = "stop"
    for step in (0, 1, 1):
        await worker.handle_activity_intent_step({"activity_id": aid, "step": step})
    assert router.calls == before + 1
    async with session_scope() as s:
        row = await s.get(ActivityRow, aid)
        assert row.state == ("cancelled" if action == "stop" else "paused")
        assert not row.completion_evidence and not await s.get(OutboxEvent, f"step_{aid}_2")
