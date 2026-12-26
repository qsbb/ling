"""自我时间线：角色「做过什么」。

核心不是"能记住"，而是**不能编造**：

1. 只有**已完成且有完成证据**的活动才能派生经历
2. 计划/打算/想象永远不进自我经历
3. 同一件活动只派生一条（去重键）
4. 群聊不注入自我经历
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling.domains.activity.service import ActivityService
from ling.domains.memory.self_timeline import (
    SelfTimelineService,
    dedupe_key_for,
)
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, SelfExperienceRow
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web

ACTOR = "actor_ling"


async def _completed_activity(
    env: TestEnv,
    *,
    evidence: str = "读完了第二章",
    record: bool = True,
    origin: str = "tool_receipt",
    evidence_kind: str | None = None,
    visibility: str = "actor_private",
) -> str:
    """造一个已完成的活动；``record=True`` 时按生产链路派生经历。

    生产里由 `self.timeline` handler 的 backfill 完成派生，
    所以涉及"读时间线"的测试必须先派生——只完成活动是不会有经历的。

    事实夹具使用实际工具来源。模拟结果由单独的模拟经历读取测试覆盖。
    """
    async with session_scope() as session:
        svc = ActivityService(session, actor_id=ACTOR)
        act = await svc.propose(kind="reading", origin=origin, visibility=visibility)
        await svc.transition(act.activity_id, "running")
        await svc.transition(
            act.activity_id,
            "completed",
            completion_evidence=evidence,
            evidence_kind=evidence_kind or "observed",
        )
    if record:
        async with session_scope() as session:
            await SelfTimelineService(session, actor_id=ACTOR).record_completed_activity(
                act.activity_id
            )
    return act.activity_id


# ------------------------------------------------------------------ 证据规则


async def test_completed_with_evidence_creates_experience(logged_in: TestEnv) -> None:
    activity_id = await _completed_activity(logged_in)
    async with session_scope() as session:
        view = await SelfTimelineService(
            session, actor_id=ACTOR
        ).record_completed_activity(activity_id)
    assert view is not None
    assert "读" in view.summary
    assert view.origin == "tool_receipt"


async def test_running_activity_not_recorded(logged_in: TestEnv) -> None:
    """还在进行的活动不算"做过"。"""
    async with session_scope() as session:
        svc = ActivityService(session, actor_id=ACTOR)
        act = await svc.propose(kind="reading")
        await svc.transition(act.activity_id, "running")
    async with session_scope() as session:
        view = await SelfTimelineService(
            session, actor_id=ACTOR
        ).record_completed_activity(act.activity_id)
    assert view is None, "进行中的活动被写成了经历"


async def test_paused_activity_not_recorded(logged_in: TestEnv) -> None:
    async with session_scope() as session:
        svc = ActivityService(session, actor_id=ACTOR)
        act = await svc.propose(kind="reading")
        await svc.transition(act.activity_id, "running")
        await svc.transition(act.activity_id, "paused")
    async with session_scope() as session:
        assert (
            await SelfTimelineService(session, actor_id=ACTOR).record_completed_activity(
                act.activity_id
            )
            is None
        )


async def test_completed_without_evidence_not_recorded(logged_in: TestEnv) -> None:
    """没有完成证据的历史数据也不能写成经历。"""
    from sqlalchemy import update

    from ling.infra.models import ActivityRow

    async with session_scope() as session:
        svc = ActivityService(session, actor_id=ACTOR)
        act = await svc.propose(kind="reading")
        await svc.transition(act.activity_id, "running")
    # 绕过服务直接标 completed 且无证据（模拟历史脏数据）
    async with session_scope() as session:
        await session.execute(
            update(ActivityRow)
            .where(ActivityRow.id == act.activity_id)
            .values(state="completed", completion_evidence=None)
        )
    async with session_scope() as session:
        assert (
            await SelfTimelineService(session, actor_id=ACTOR).record_completed_activity(
                act.activity_id
            )
            is None
        ), "没有证据的活动被写成了经历"


# ------------------------------------------------------------------ 去重


async def test_dedupe_key_uses_activity_id(logged_in: TestEnv) -> None:
    assert dedupe_key_for("act_1") == "activity:act_1"


async def test_same_activity_recorded_once(logged_in: TestEnv) -> None:
    activity_id = await _completed_activity(logged_in)
    async with session_scope() as session:
        await SelfTimelineService(session, actor_id=ACTOR).record_completed_activity(activity_id)
    async with session_scope() as session:
        await SelfTimelineService(session, actor_id=ACTOR).record_completed_activity(activity_id)
    async with session_scope() as session:
        rows = list(
            (
                await session.execute(
                    select(SelfExperienceRow).where(
                        SelfExperienceRow.dedupe_key == dedupe_key_for(activity_id)
                    )
                )
            ).scalars()
        )
    assert len(rows) == 1, f"同一活动派生了 {len(rows)} 条经历"


async def test_backfill_is_idempotent(logged_in: TestEnv) -> None:
    """补齐历史：第一次补出经历，第二次一条都不补。

    这里刻意不派生（`record=False`）——否则测的就不是 backfill 了。
    """
    await _completed_activity(logged_in, evidence="写了两段", record=False)
    async with session_scope() as session:
        first = await SelfTimelineService(session, actor_id=ACTOR).backfill()
    async with session_scope() as session:
        second = await SelfTimelineService(session, actor_id=ACTOR).backfill()
    assert first >= 1, "backfill 没有补出任何经历"
    assert second == 0, "重复补齐又产生了经历"


# ------------------------------------------------------------------ 时间线读取


async def test_today_returns_recent(logged_in: TestEnv) -> None:
    await _completed_activity(logged_in, evidence="读完了第三章")
    async with session_scope() as session:
        today = await SelfTimelineService(session, actor_id=ACTOR).today()
    assert today, "今天的经历为空"


async def test_recent_respects_limit(logged_in: TestEnv) -> None:
    for i in range(5):
        await _completed_activity(logged_in, evidence=f"第{i}件事")
    async with session_scope() as session:
        recent = await SelfTimelineService(session, actor_id=ACTOR).recent(days=1, limit=2)
    assert len(recent) <= 2


# ------------------------------------------------------------------ 注入


async def test_injected_in_private_chat(logged_in: TestEnv) -> None:
    from ling.kernel.self_view import SelfViewBuilder

    await _completed_activity(logged_in, evidence="读完了第二章")
    async with session_scope() as session:
        view = await SelfViewBuilder(
            session,
            actor_id=ACTOR,
            subject_id=logged_in.subject_id,
            window_id="win_self",
        ).build()
    assert "self_timeline" in view.sources()
    text = view.render()
    assert "有实际工具回执" in text


async def test_self_library_checks_activity_evidence_and_viewer(logged_in: TestEnv) -> None:
    from ling.domains.identity.service import IdentityService

    private = await _completed_activity(
        logged_in, origin="tool_receipt", evidence="文件新建后已回读",
    )
    public = await _completed_activity(
        logged_in, visibility="public", evidence="翻过了模拟书的末页",
    )
    revoked = await _completed_activity(
        logged_in, visibility="public", evidence="待失效的练习",
    )
    await _completed_activity(logged_in, visibility="subject_private", evidence="私聊促成的经历")
    await _completed_activity(
        logged_in, visibility="public", evidence_kind="clock_only", evidence="计划时段结束",
    )
    event_time = datetime.now(UTC).replace(microsecond=0) - timedelta(days=2)
    async with session_scope() as session:
        revoked_row = await session.get_one(ActivityRow, revoked)
        revoked_row.completion_evidence = None
        public_experience = await session.scalar(
            select(SelfExperienceRow).where(SelfExperienceRow.dedupe_key == dedupe_key_for(public))
        )
        public_experience.occurred_at = event_time
        activity = await ActivityService(session, actor_id=ACTOR).propose(kind="future", visibility="public")
        assert await SelfTimelineService(session, actor_id=ACTOR).record_completed_activity(
            activity.activity_id,
        ) is None
        await IdentityService(session).create_user(
            username="memory-viewer", password="viewer-password", role="member",
        )

    path = "/v1/memory"
    params = {"view": "library", "object_id": "self"}
    owner_response = await logged_in.client.get(path, params=params)
    assert owner_response.status_code == 200, owner_response.text
    owner = owner_response.json()
    assert owner["total"] == 2
    actual = {next(tag for tag in row["source_event_ids"] if tag.startswith("activity:")): row
              for row in owner["memories"]}
    assert actual[f"activity:{private}"]["origin"] == "tool_receipt"
    private_record_id = actual[f"activity:{private}"]["memory_id"]
    evidence = await logged_in.client.get(f"{path}/{private_record_id}/activity-source")
    assert evidence.status_code == 200 and evidence.json()["activity_id"] == private
    owner_activities = (await logged_in.client.get("/v1/activity")).json()["history"]
    assert any(row["activity_id"] == private for row in owner_activities)
    public_record = actual[f"activity:{public}"]
    owner_dashboard = (await logged_in.client.get("/v1/dashboard")).json()["sections"]["timeline"]
    assert {item["experience_id"] for item in owner_dashboard["data"]["items"]} == {
        private_record_id, public_record["memory_id"],
    }
    assert public_record["origin"] == "tool_receipt"
    assert public_record["occurred_at"] == event_time.isoformat()
    assert public_record["created_at"] != public_record["occurred_at"]
    assert (await logged_in.client.get(path, params={**params, "q": "末页"})).json()["total"] == 1
    assert (await logged_in.client.get(
        path, params={**params, "conversation_scope": "private"},
    )).json()["total"] == 0

    login = await logged_in.client.post(
        "/v1/auth/login", json={"username": "memory-viewer", "password": "viewer-password"},
    )
    assert login.status_code == 200, login.text
    member_response = await logged_in.client.get(path, params=params)
    assert member_response.status_code == 200, member_response.text
    assert member_response.json()["memories"] == [public_record]
    assert (await logged_in.client.get(f"{path}/{private_record_id}/activity-source")).status_code == 404
    member_dashboard = (await logged_in.client.get("/v1/dashboard")).json()["sections"]["timeline"]
    assert [item["experience_id"] for item in member_dashboard["data"]["items"]] == [
        public_record["memory_id"],
    ]
    member_activities = (await logged_in.client.get("/v1/activity")).json()["history"]
    assert public in {row["activity_id"] for row in member_activities}
    assert private not in {row["activity_id"] for row in member_activities}
    denial = await logged_in.client.post(f"/v1/activity/{private}/transition", json={"to_state": "running"})
    assert denial.status_code == 403
    objects = (await logged_in.client.get(path + "/objects")).json()["objects"]
    assert next(row for row in objects if row["entity_id"] == "self")["count"] == 1


async def test_not_injected_in_group(logged_in: TestEnv) -> None:
    from ling.kernel.self_view import SelfViewBuilder

    await _completed_activity(logged_in, evidence="读完了第二章")
    async with session_scope() as session:
        view = await SelfViewBuilder(
            session,
            actor_id=ACTOR,
            subject_id=logged_in.subject_id,
            window_id="win_group_self",
            is_group=True,
        ).build()
    assert "self_timeline" not in view.sources()
    assert any("群聊不注入自我经历" in w for _, w in view.dropped)


async def test_nothing_injected_when_no_experience(logged_in: TestEnv) -> None:
    from ling.kernel.self_view import SelfViewBuilder

    async with session_scope() as session:
        view = await SelfViewBuilder(
            session,
            actor_id=ACTOR,
            subject_id=logged_in.subject_id,
            window_id="win_empty_self",
        ).build()
    assert "self_timeline" not in view.sources()

async def test_plan_window_end_closes_activity_without_a_memory(logged_in: TestEnv, monkeypatch) -> None:
    """仅走完计划时段会收起活动，不代表已经读完书。旧版时钟收尾也不能补成经历。"""
    from ling import worker
    from ling.domains.agenda.service import AgendaService
    from ling.domains.evidence import activity_evidence_kind, is_fact_eligible
    from ling.infra.models import AgendaPlanRow

    now = datetime.now(UTC)
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    async with session_scope() as session:
        agenda = AgendaService(session, actor_id=ACTOR)
        await agenda.set_routine(timezone="Asia/Shanghai", wake_minute=0, rest_minute=0)
        plan = await agenda.propose_plan(
            kind="reading", title="读会儿书",
            start_at=now - timedelta(minutes=1), end_at=now + timedelta(minutes=30),
        )
    await worker.handle_life_tick({})
    async with session_scope() as session:
        running, = await ActivityService(session, actor_id=ACTOR).scheduled()
        assert running.plan_id == plan.plan_id and running.state == "running"

    now += timedelta(minutes=30)
    await worker.handle_life_tick({})
    async with session_scope() as session:
        assert not await ActivityService(session, actor_id=ACTOR).scheduled()
        assert (await session.get_one(AgendaPlanRow, plan.plan_id)).state == "skipped"
        row = await session.get_one(ActivityRow, running.activity_id)
        assert row.state == "cancelled" and row.checkpoint.get("closed_by") == "schedule_window"
        assert not row.completion_evidence
        assert activity_evidence_kind(row).value == "clock_only" and not is_fact_eligible(row)
        assert await SelfTimelineService(session, actor_id=ACTOR).backfill() == 0

    old_id = await _completed_activity(
        logged_in, origin="simulated", evidence_kind="clock_only", evidence="计划时段结束", record=False,
    )
    async with session_scope() as session:
        old = await session.get_one(ActivityRow, old_id)
        assert old.state == "completed" and activity_evidence_kind(old).value == "clock_only"
        assert not is_fact_eligible(old)
        assert await SelfTimelineService(session, actor_id=ACTOR).backfill() == 0
        assert not await session.scalar(select(SelfExperienceRow).where(SelfExperienceRow.actor_id == ACTOR))
