"""只读生活时间轴端点（P3）：受众裁决、双时区、跨日裁剪与四态（真 PostgreSQL）。

这组用例守设计 §7/§9 的可程序化验收：

1. owner 能拿到段、意向与**梦正文**；
2. 非 owner 拿不到梦正文，也看不到 `visibility=actor_private` 的段，
   也看不到私有存在性、计数、版本或实际空档；
3. 用户时区 ≠ 角色时区时，展示窗口与计划日窗口**两套都对**；
4. 23:30–00:30 的跨日段在两天各自被裁剪，并带 `continues_*`；
5. 空 / 降级 / 失败 / 不可用四态返回不同的 `state`；
6. 不存在的日期返回空态，**不是** 500。

使用固定日期与本地分钟换算成 UTC，覆盖临近午夜的仪表盘摘要。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient

from ling.api.routes import dashboard, life_calendar
from ling.domains.agenda.intents import IntentService
from ling.domains.agenda.timeline import ensure_day_plan, local_minute_instant, plan_day_window
from ling.domains.goals.service import GoalsService
from ling.domains.identity.service import IdentityService
from ling.domains.phone import DEFAULT_IDLE_MINUTES
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityForeground,
    ActivityRow,
    DayPlanRow,
    DreamReportRow,
    PhoneStateRow,
    SceneCommitRow,
    ScheduleSegmentRow,
)
from ling.infra.security import new_id
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web

ACTOR = "actor_ling"
TZ = "Asia/Shanghai"
DAY = date(2026, 11, 8)
NEXT_DAY = DAY + timedelta(days=1)
MEMBER = ("member", "member-password")
DREAM_NARRATIVE = "我站在一部只会向上的电梯里，楼层按钮全是别人的名字。"


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    """本地墙钟 day+hour:minute 的 UTC 瞬时。"""
    return local_minute_instant(day, hour * 60 + minute, TZ)


async def test_facts_only_span_days_when_an_interval_or_live_scene_supports_it(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.api.routes import life_timeline

    previous = DAY - timedelta(days=1)
    earlier = previous - timedelta(days=1)
    now = _at(DAY, 10)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(life_timeline, "datetime", Clock)
    async with session_scope() as session:
        rows = [
            ActivityRow(
                id="old_check", actor_id=ACTOR, kind="check", state="running",
                started_at=_at(earlier, 9), origin="simulated",
            ),
            ActivityRow(
                id="ends_at_midnight", actor_id=ACTOR, kind="rest", state="completed",
                started_at=_at(previous, 23), ended_at=_at(DAY, 0), origin="tool_receipt",
            ),
            ActivityRow(
                id="crosses_midnight", actor_id=ACTOR, kind="rest", state="completed",
                started_at=_at(previous, 23), ended_at=_at(DAY, 0, 30), origin="tool_receipt",
                completion_evidence="kind=observed;休息结束",
            ),
            ActivityRow(
                id="today_check", actor_id=ACTOR, kind="check", state="running",
                started_at=_at(DAY, 9), origin="simulated",
            ),
        ]
        session.add_all(rows)

    async def facts(day: date) -> dict:
        response = await logged_in.client.get("/v1/life/timeline", params={"date": day.isoformat()})
        assert response.status_code == 200, response.text
        return {fact["activity_id"]: fact for fact in response.json()["facts"]}

    assert set(await facts(earlier)) == {"old_check"}
    assert set(await facts(previous)) == {"ends_at_midnight", "crosses_midnight"}
    today = await facts(DAY)
    assert set(today) == {"crosses_midnight", "today_check"}
    assert today["crosses_midnight"]["kind"] == "rest"
    assert today["today_check"]["kind"] == "check"
    assert today["today_check"]["evidence_kind"] == "clock_only"
    assert today["crosses_midnight"]["evidence_kind"] == "observed"

    async with session_scope() as session:
        session.add(SceneCommitRow(
            actor_id=ACTOR, state="focus", activity_id="old_check",
            committed_at=now, valid_until=now + timedelta(minutes=10),
        ))
    today = await facts(DAY)
    assert set(today) == {"old_check", "crosses_midnight", "today_check"}
    assert today["old_check"]["scene_valid_until"] is not None
    assert set(await facts(previous)) == {"ends_at_midnight", "crosses_midnight"}
    assert (await facts(earlier))["old_check"]["scene_valid_until"] is None


async def _insert_plan(
    plan_day: date,
    *,
    state: str = "ready",
    revision: int = 1,
    error: str | None = None,
    actor_id: str = ACTOR,
    last_model_outline_at: datetime | None = None,
) -> str:
    """直接落一行计划头（模拟"夜里跑过、停在某个状态"的现场）。"""
    start, end = plan_day_window(plan_day, TZ)
    plan_id = new_id("plan")
    async with session_scope() as session:
        session.add(
            DayPlanRow(
                id=plan_id,
                actor_id=actor_id,
                plan_day=plan_day,
                timezone=TZ,
                timezone_source="preference",
                timezone_revision=0,
                routine_revision=1,
                window_start_at=start,
                window_end_at=end,
                revision=revision,
                state=state,
                generation_source="model" if state == "ready" else "rule",
                last_error_code=error,
                last_model_outline_at=last_model_outline_at,
                created_at=start,
                updated_at=start,
            )
        )
    return plan_id


async def _insert_segment(
    plan_id: str,
    *,
    start_at: datetime,
    end_at: datetime,
    title: str,
    is_leaf: bool = True,
    parent_id: str | None = None,
    layer: str = "block",
    anchor_kind: str = "",
    commitment_level: str = "tentative",
    visibility: str | None = None,
    status: str = "current",
    refs: tuple[str, ...] = (),
) -> str:
    segment_id = new_id("seg")
    async with session_scope() as session:
        session.add(
            ScheduleSegmentRow(
                id=segment_id,
                plan_id=plan_id,
                actor_id=ACTOR,
                parent_id=parent_id,
                parent_key=parent_id or "",
                layer=layer,
                kind="work",
                title=title,
                start_at=start_at,
                end_at=end_at,
                place_id=None,
                commitment_level=commitment_level,
                status=status,
                is_leaf=is_leaf,
                anchor_kind=anchor_kind,
                source="model",
                revision_created=1,
                revision_ended=None,
                source_event_ids=list(refs),
                visibility=visibility,
            )
        )
    return segment_id


async def _insert_activity(
    *, started_at: datetime, end_at: datetime | None = None, state: str = "running"
) -> str:
    activity_id = new_id("act")
    async with session_scope() as session:
        session.add(
            ActivityRow(
                id=activity_id,
                actor_id=ACTOR,
                kind="read",
                state=state,
                place_id=None,
                checkpoint={},
                started_at=started_at,
                ended_at=end_at,
                origin="simulated",
                source_event_ids=[],
                visibility="subject_private",
            )
        )
    return activity_id


async def _insert_dream(*, plan_id: str, sleep_date: date = DAY) -> str:
    dream_id = new_id("dream")
    async with session_scope() as session:
        session.add(
            DreamReportRow(
                id=dream_id,
                actor_id=ACTOR,
                sleep_date=sleep_date,
                status="ready",
                title="只会向上的电梯",
                narrative=DREAM_NARRATIVE,
                mood="uneasy",
                cue_ids=["cue_a", "cue_b"],
                transform_ids=["swap_place"],
                origin="simulated",
                visibility="actor_private",
                plan_id=plan_id,
            )
        )
    return dream_id


async def _insert_intent(*, target_day: date, visibility: str = "subject_private") -> str:
    """造一条**有来源**的未来意向（目标日 = target_day）。"""
    moment = _at(DAY, 12)
    async with session_scope() as session:
        view = await IntentService(session, actor_id=ACTOR).create(
            kind="leisure",
            title="去看展",
            target_start_day=target_day,
            target_end_day=target_day,
            source_kind="user",
            source_ref="turn:intent-1",
            state="planned",
            target_timezone=TZ,
            visibility=visibility,
            now=moment,
        )
    return view.intention_id


async def _seed_day(plan_day: date = DAY) -> dict[str, str]:
    """造一天：父段 + 子段 + 私密段 + 跨日段 + 一个活动 + 一份私密梦 + 一条意向。"""
    plan_id = await _insert_plan(plan_day)
    parent = await _insert_segment(
        plan_id, start_at=_at(plan_day, 13), end_at=_at(plan_day, 17), title="工作", is_leaf=False
    )
    child = await _insert_segment(
        plan_id,
        start_at=_at(plan_day, 14),
        end_at=_at(plan_day, 15),
        title="写代码",
        parent_id=parent,
        layer="hour",
    )
    private = await _insert_segment(
        plan_id,
        start_at=_at(plan_day, 16),
        end_at=_at(plan_day, 17),
        title="私事",
        visibility="actor_private",
    )
    night = await _insert_segment(
        plan_id,
        start_at=_at(plan_day, 23, 30),
        end_at=_at(plan_day + timedelta(days=1), 0, 30),
        title="夜谈",
    )
    activity = await _insert_activity(started_at=_at(plan_day, 13))
    dream = await _insert_dream(plan_id=plan_id, sleep_date=plan_day)
    intention = await _insert_intent(target_day=plan_day + timedelta(days=2))
    return {
        "plan_id": plan_id,
        "parent": parent,
        "child": child,
        "private": private,
        "night": night,
        "activity": activity,
        "dream": dream,
        "intention": intention,
    }


async def _create_member() -> str:
    username, password = MEMBER
    async with session_scope() as session:
        view = await IdentityService(session).create_user(
            username=username, password=password, role="member"
        )
    return view.subject_id


def _member_client(web_env: TestEnv) -> AsyncClient:
    """另开一个客户端：cookie 罐独立，才能同时以两个身份登录。"""
    return AsyncClient(transport=ASGITransport(app=web_env.app), base_url="http://testserver")


async def _login(client: AsyncClient) -> None:
    username, password = MEMBER
    response = await client.post(
        "/v1/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text


# ---------------------------------------------------------------- ① owner


async def test_timeline_lists_all_visible_goals_in_the_week(logged_in: TestEnv) -> None:
    async with session_scope() as db:
        service = IntentService(db, actor_id=ACTOR)
        for n in range(21):
            await service.create(
                kind="leisure", title=f"写生 {n}", target_start_day=NEXT_DAY, target_end_day=NEXT_DAY,
                source_kind="user", source_ref=f"turn:goal-{n}", state="planned",
                target_timezone=TZ, now=_at(DAY, 12),
            )
    response = await logged_in.client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
    assert response.status_code == 200
    assert len({item["intention_id"] for item in response.json()["intents"]}) == 21


async def test_owner_gets_segments_intents_and_dream_narrative(logged_in: TestEnv) -> None:
    ids = await _seed_day()
    response = await logged_in.client.get(
        "/v1/life/timeline", params={"date": DAY.isoformat()}
    )
    assert response.status_code == 200, response.text
    body = response.json()

    # 双时区字段齐全（这个部署里两边都是 Asia/Shanghai，但字段必须都在）
    assert body["display_date"] == DAY.isoformat()
    assert body["display_timezone"] == TZ
    assert body["display_timezone_source"] in {"default", "env", "preference"}
    assert body["actor_timezone"] == TZ
    assert body["plan_day"] == DAY.isoformat()
    assert body["plan_window_start_at"].startswith("2026-11-07T16:00:00")
    assert body["plan_window_end_at"].startswith("2026-11-08T16:00:00")
    assert body["outline_due_at"].startswith("2026-11-07T13:00:00")

    # 计划状态与版本
    assert body["state"] == "ready"
    assert body["plan_state"] == "ready"
    assert body["revision"] == 1
    assert body["generated_at"]
    assert body["last_model_outline_at"] is None  # 旧记录不能推测成功时间
    assert body["horizon_unplanned"] is True
    assert body["has_private_content"] is False

    # 段：父子段都在，私密段 owner 也能看到
    segment_ids = {s["segment_id"] for s in body["segments"]}
    assert {ids["parent"], ids["child"], ids["private"], ids["night"]} <= segment_ids
    child = next(s for s in body["segments"] if s["segment_id"] == ids["child"])
    assert child["parent_id"] == ids["parent"]
    assert child["layer"] == "hour"
    assert child["is_leaf"] is True
    assert child["source"] == "model"
    assert child["commitment_level"] == "tentative"
    assert child["display_start_at"].startswith("2026-11-08T06:00:00")  # 14:00 上海

    # 事实层：活动是**独立**的一层，且证据种类诚实（simulated → clock_only）
    assert len(body["facts"]) == 1
    fact = body["facts"][0]
    assert fact["activity_id"] == ids["activity"]
    assert fact["state"] == "running"
    assert fact["origin"] == "simulated"
    assert fact["evidence_kind"] == "clock_only"
    assert fact["scene_valid_until"] is None

    # 未来 7 天意向（D+2 落在窗口内）
    assert [i["intention_id"] for i in body["intents"]] == [ids["intention"]]
    assert body["intents"][0]["state"] == "planned"
    assert body["intents"][0]["source_kind"] == "user"
    assert body["intents"][0]["target_start_day"] == (DAY + timedelta(days=2)).isoformat()

    # 梦：owner 能看到正文，且明确标 simulated
    assert body["dream"] is not None
    assert body["dream"]["status"] == "ready"
    assert body["dream"]["origin"] == "simulated"
    assert body["dream"]["visibility"] == "actor_private"
    assert body["dream"]["narrative"] == DREAM_NARRATIVE
    assert body["dream"]["restricted"] is False


# ---------------------------------------------------------------- ② 非 owner


async def test_non_owner_cannot_read_private_segment_or_dream(
    web_env: TestEnv, logged_in: TestEnv
) -> None:
    ids = await _seed_day()
    await _create_member()
    async with _member_client(web_env) as client:
        await _login(client)
        response = await client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
    assert response.status_code == 200, response.text
    body = response.json()

    segment_ids = {segment["segment_id"] for segment in body["segments"]}
    assert ids["private"] not in segment_ids
    assert ids["child"] in segment_ids
    assert body["hidden_segment_count"] == 0
    assert body["has_private_content"] is False
    assert body["dream"] is None
    assert body["revision"] == 0 and body["generated_at"] is None
    assert all(segment["revision"] == 0 for segment in body["segments"])
    assert body["unplanned"] is None

    async with _member_client(web_env) as client:
        await _login(client)
        controls = await client.get("/v1/life/agenda-controls")
        assert controls.status_code == 404
        edit = await client.patch(
            f"/v1/life/agenda-controls/segments/{ids['private']}",
            json={"operation": "cancel", "revision": 1},
        )
        assert edit.status_code == 404


async def test_gaps_are_exact_for_owner_and_unknown_for_member(
    web_env: TestEnv, logged_in: TestEnv
) -> None:
    plan_id = await _insert_plan(DAY)
    parent = await _insert_segment(
        plan_id, start_at=_at(DAY, 8), end_at=_at(DAY, 12), title="上午", is_leaf=False
    )
    await _insert_segment(
        plan_id, start_at=_at(DAY, 9), end_at=_at(DAY, 10), title="阅读", parent_id=parent,
        layer="hour",
    )
    await _insert_segment(
        plan_id, start_at=_at(DAY, 14), end_at=_at(DAY, 15), title="私事",
        visibility="actor_private",
    )
    await _insert_segment(
        plan_id, start_at=_at(DAY, 17), end_at=_at(DAY, 18), title="旧计划",
        status="superseded",
    )
    owner_response = await logged_in.client.get(
        "/v1/life/timeline", params={"date": DAY.isoformat()}
    )
    assert owner_response.status_code == 200
    coverage = owner_response.json()["unplanned"]
    assert coverage is not None

    def parse(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    assert [(parse(item["start_at"]), parse(item["end_at"])) for item in coverage["periods"]] == [
        (_at(DAY, 0), _at(DAY, 8)),
        (_at(DAY, 12), _at(DAY, 14)),
        (_at(DAY, 15), _at(NEXT_DAY, 0)),
    ]
    await _create_member()
    async with _member_client(web_env) as client:
        await _login(client)
        member_response = await client.get(
            "/v1/life/timeline", params={"date": DAY.isoformat()}
        )
    assert member_response.status_code == 200
    assert member_response.json()["unplanned"] is None
    assert member_response.json()["hidden_segment_count"] == 0


async def test_explanation_and_last_success_are_scoped_to_actor(logged_in: TestEnv) -> None:
    older = _at(DAY - timedelta(days=1), 10)
    latest = _at(DAY, 10)
    await _insert_plan(DAY - timedelta(days=1), last_model_outline_at=older)
    await _insert_plan(DAY, state="degraded", error="model_timeout", last_model_outline_at=latest)
    await _insert_plan(DAY, actor_id="another_actor", last_model_outline_at=latest + timedelta(days=1))
    response = await logged_in.client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
    assert response.status_code == 200
    body = response.json()
    assert body["reason_explanation"] == "生成日程时模型请求超时。"
    assert datetime.fromisoformat(body["last_model_outline_at"].replace("Z", "+00:00")) == latest


async def test_member_cannot_infer_private_gap_scope_when_timezones_differ(
    web_env: TestEnv, logged_in: TestEnv
) -> None:
    await _insert_plan(DAY)
    await _create_member()
    async with _member_client(web_env) as client:
        await _login(client)
        saved = await client.put(
            "/v1/settings/preferences", json={"timezone": "America/New_York"}
        )
        assert saved.status_code == 200
        response = await client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
    assert response.status_code == 200
    body = response.json()
    assert body["unplanned"] is None
    assert body["display_timezone"] == "America/New_York"
    assert body["actor_timezone"] == TZ
    assert body["display_window_start_at"].startswith("2026-11-08T05:00:00")


# ---------------------------------------------------------------- ③ 双时区


async def test_display_and_plan_windows_differ_when_timezones_differ(
    web_env: TestEnv, logged_in: TestEnv
) -> None:
    await _seed_day()
    await _create_member()
    async with _member_client(web_env) as client:
        await _login(client)
        # 成员把自己的展示时区设成美东；角色规范时区仍是上海（owner 的偏好）
        saved = await client.put(
            "/v1/settings/preferences", json={"timezone": "America/New_York"}
        )
        assert saved.status_code == 200, saved.text
        response = await client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["display_timezone"] == "America/New_York"
    assert body["display_timezone_source"] == "preference"
    assert body["actor_timezone"] == TZ
    # 美东 2026-11-08 00:00 = 05:00Z；上海 2026-11-08 00:00 = 前一日 16:00Z
    assert body["display_window_start_at"].startswith("2026-11-08T05:00:00")
    assert body["display_window_end_at"].startswith("2026-11-09T05:00:00")
    assert body["plan_day"] == DAY.isoformat()
    assert body["plan_window_start_at"].startswith("2026-11-07T16:00:00")
    assert body["plan_window_end_at"].startswith("2026-11-08T16:00:00")
    # 展示窗口里能看到上海下午的段（14:00 = 06:00Z），说明两套换算都生效
    assert any(s["title"] == "写代码" for s in body["segments"])


# ---------------------------------------------------------------- ④ 跨日裁剪


async def test_cross_midnight_segment_is_clipped_on_both_days(logged_in: TestEnv) -> None:
    plan_id = await _insert_plan(DAY)
    night = await _insert_segment(
        plan_id,
        start_at=_at(DAY, 23, 30),
        end_at=_at(NEXT_DAY, 0, 30),
        title="夜谈",
    )
    # 次日也有自己的计划行：真实部署里午夜是被切开的，两行各自成日
    await _insert_plan(NEXT_DAY)

    first = (
        await logged_in.client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
    ).json()
    seg_first = next(s for s in first["segments"] if s["segment_id"] == night)
    assert seg_first["plan_day"] == DAY.isoformat()
    assert seg_first["display_start_at"].startswith("2026-11-08T15:30:00")
    assert seg_first["display_end_at"].startswith("2026-11-08T16:00:00")
    assert seg_first["start_at"].startswith("2026-11-08T15:30:00")
    assert seg_first["end_at"].startswith("2026-11-08T16:30:00")
    assert seg_first["continues_from_previous_day"] is False
    assert seg_first["continues_next_day"] is True

    second = (
        await logged_in.client.get(
            "/v1/life/timeline", params={"date": NEXT_DAY.isoformat()}
        )
    ).json()
    assert second["plan_day"] == NEXT_DAY.isoformat()
    seg_second = next(s for s in second["segments"] if s["segment_id"] == night)
    # 段的归属仍是**前一天的计划**：plan_day 来自计划行 join，不从 start_at 反推
    assert seg_second["plan_day"] == DAY.isoformat()
    assert seg_second["display_start_at"].startswith("2026-11-08T16:00:00")
    assert seg_second["display_end_at"].startswith("2026-11-08T16:30:00")
    assert seg_second["continues_from_previous_day"] is True
    assert seg_second["continues_next_day"] is False


# ---------------------------------------------------------------- ⑤ 四态


async def test_four_states_are_distinguishable(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """空 / 降级 / 失败 / 不可用 —— 不许都表现成"没有安排"。"""

    async def _fetch(day: date) -> dict:
        response = await logged_in.client.get(
            "/v1/life/timeline", params={"date": day.isoformat()}
        )
        assert response.status_code == 200, response.text
        return response.json()

    # ① 没有计划行
    empty = await _fetch(DAY + timedelta(days=3))
    assert empty["state"] == "empty"
    assert empty["plan_state"] is None
    assert empty["segments"] == []
    assert empty["note"] == "这一天还没有安排"

    # ② 规则兜底
    await _insert_plan(DAY + timedelta(days=1), state="degraded", error="model_unavailable")
    degraded = await _fetch(DAY + timedelta(days=1))
    assert degraded["state"] == "degraded"
    assert degraded["plan_state"] == "degraded"
    assert degraded["last_error_code"] == "model_unavailable"

    # ③ 生成失败（行还是 pending，但已记下原因码）
    await _insert_plan(DAY + timedelta(days=2), state="pending", error="model_unavailable")
    failed = await _fetch(DAY + timedelta(days=2))
    assert failed["state"] == "failed"
    assert failed["plan_state"] == "pending"
    assert failed["last_error_code"] == "model_unavailable"

    # ④ 读取出错
    async def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("模拟数据库抖动")

    monkeypatch.setattr("ling.api.routes.life_timeline._load_plan", _boom)
    unavailable = await _fetch(DAY)
    assert unavailable["state"] == "unavailable"
    assert unavailable["note"] == "暂时无法读取时间轴"
    # 时区是纯换算，读失败也照常给出——否则界面连"看的是哪一天"都显示不出来
    assert unavailable["display_timezone"] == TZ

    assert len({empty["state"], degraded["state"], failed["state"], unavailable["state"]}) == 4


# ---------------------------------------------------------------- ⑥ 不存在的日期


async def test_unknown_date_returns_empty_state_not_500(logged_in: TestEnv) -> None:
    response = await logged_in.client.get(
        "/v1/life/timeline", params={"date": "1999-01-01"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "empty"
    assert body["segments"] == []
    assert body["facts"] == []
    assert body["intents"] == []
    assert body["dream"] is None
    assert body["display_date"] == "1999-01-01"


# ---------------------------------------------------------------- 仪表盘两块


def _freeze_dashboard(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    # 这组验证读取成功后的日期、内容和可见范围，给真实查询留出首屏请求的 2 秒上限。
    # 默认的 300 毫秒读取时限及超时回退由 test_dashboard_first_paint 独立验证。
    monkeypatch.setattr(dashboard, "SCHEDULE_READ_BUDGET_SECONDS", 2.0)
    monkeypatch.setattr(dashboard, "datetime", Clock)
    monkeypatch.setattr(dashboard, "local_today", lambda _: DAY)
    monkeypatch.setattr(life_calendar, "datetime", Clock)


async def _core(client: AsyncClient) -> dict:
    response = await client.get("/v1/dashboard?scope=core")
    assert response.status_code == 200, response.text
    sections = response.json()["sections"]
    for key in ("today_outline", "phone", "intent_teaser", "activity", "presence", "agenda"):
        assert sections[key]["status"] in {"empty", "ok"}, key
    return sections


async def test_dashboard_adds_today_outline_and_intent_teaser(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一读者可以同时有今天的安排、明天的计划与意向。"""
    _freeze_dashboard(monkeypatch, _at(DAY, 14, 30))
    plan_day = DAY
    plan_id = await _insert_plan(plan_day)
    await _insert_plan(NEXT_DAY)
    await _insert_segment(
        plan_id, start_at=_at(DAY, 14), end_at=_at(DAY, 15), title="写代码",
    )
    await _insert_segment(
        plan_id, start_at=_at(DAY, 17), end_at=_at(DAY, 18), title="和人约好",
        anchor_kind="commitment", commitment_level="confirmed", is_leaf=False,
    )
    intention = await _insert_intent(target_day=NEXT_DAY)

    body = (await logged_in.client.get("/v1/dashboard")).json()
    sections = body["sections"]
    # 旧块仍在（语义不变：最多几件小事）
    assert "agenda" in sections

    outline = sections["today_outline"]
    assert outline["status"] == "ok", outline
    data = outline["data"]
    assert data["state"] == "ready"
    assert data["plan_day"] == plan_day.isoformat()
    assert data["display_timezone"] == TZ
    assert data["actor_timezone"] == TZ
    relations = [item["relation"] for item in data["items"]]
    assert relations[0] == "now"
    assert "anchor" in relations
    assert data["items"][0]["title"] == "写代码"

    teaser = sections["intent_teaser"]
    assert teaser["status"] == "ok", teaser
    tdata = teaser["data"]
    assert tdata["horizon_unplanned"] is True
    assert tdata["note"] is None
    assert sections["agenda"]["status"] == "empty"
    assert [item["intention_id"] for item in tdata["items"]] == [intention]
    assert tdata["items"][0]["source_kind"] == "user"


async def test_ready_gap_until_sleep_keeps_state_and_next_plan(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """22:13 没有覆盖段，且旧登记为空；加上未来的睡眠后应能看到下一段。"""
    _freeze_dashboard(monkeypatch, _at(DAY, 22, 13))
    plan_id = await _insert_plan(DAY)
    await _insert_segment(plan_id, start_at=_at(DAY, 20), end_at=_at(DAY, 21), title="读书")
    before = await _core(logged_in.client)
    assert before["today_outline"]["status"] == "ok"
    assert before["today_outline"]["data"]["state"] == "ready"
    assert before["today_outline"]["data"]["items"] == []
    assert before["agenda"]["status"] == "empty"
    assert before["phone"]["data"]["fallback"]["state"] == "ready"
    assert before["phone"]["data"]["next_look_interval_minutes"] == DEFAULT_IDLE_MINUTES
    sleep = await _insert_segment(
        plan_id, start_at=_at(DAY, 23), end_at=_at(NEXT_DAY, 0), title="睡觉",
        anchor_kind="sleep", commitment_level="confirmed", is_leaf=False,
    )
    after = await _core(logged_in.client)
    assert after["phone"]["data"] == before["phone"]["data"]
    assert [(item["relation"], item["segment_id"]) for item in after["today_outline"]["data"]["items"]] == [
        ("next", sleep)
    ]


async def test_generated_commitments_follow_their_own_subject_and_cancellation(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """由真正的 rule_outline 写非叶约定，交换登录主体与取消约定后再走相同入口。"""
    _freeze_dashboard(monkeypatch, _at(DAY, 10))
    member = await _create_member()
    async with session_scope() as session:
        goals = GoalsService(session, actor_id=ACTOR)
        own = await goals.create_commitment(
            subject_id=logged_in.subject_id, text="周报交接", due_at=_at(DAY, 11),
        )
        await goals.create_commitment(subject_id=member, text="演出排练", due_at=_at(DAY, 15))
        result = await ensure_day_plan(
            session, actor_id=ACTOR, plan_day=DAY, timezone=TZ, now=_at(DAY - timedelta(days=1), 21),
        )
        assert result.state == "degraded"

    async def titles(client: AsyncClient) -> list[str]:
        page = await client.get(f"/v1/life/timeline?date={DAY}")
        assert page.status_code == 200, page.text
        assert page.json()["state"] == ("degraded" if client is logged_in.client else "ready")
        if client is not logged_in.client:
            assert page.json()["plan_state"] is None
        rows = [s for s in page.json()["segments"] if s["anchor_kind"] == "commitment"]
        assert all(not row["is_leaf"] for row in rows)
        core = await _core(client)
        items = core["today_outline"]["data"]["items"]
        assert [item["segment_id"] for item in items if item["relation"] == "anchor"] == [
            row["segment_id"] for row in rows
        ]
        assert any(item["relation"] == "next" and item["title"] == "睡觉" for item in items)
        return [row["title"] for row in rows]

    async with _member_client(logged_in) as client:
        await _login(client)
        assert await titles(logged_in.client) == ["约定：周报交接"]
        assert await titles(client) == ["约定：演出排练"]
        async with session_scope() as session:
            await GoalsService(session, actor_id=ACTOR).cancel(own.commitment_id)
        assert await titles(logged_in.client) == []
        assert await titles(client) == ["约定：演出排练"]


async def _book(client: AsyncClient, hour: int, title: str, *, day: date = DAY) -> str:
    result = await client.post("/v1/life/calendar", json={
        "kind": "appointment", "title": title, "request_key": str(uuid4()),
        "date_start": str(day), "date_end": str(day),
        "start_minute": hour * 60, "end_minute": (hour + 1) * 60,
    })
    assert result.status_code == 200, result.text
    return result.json()["id"]


async def test_manual_appointment_is_private_before_and_after_a_day_exists(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_dashboard(monkeypatch, _at(DAY, 10))
    await _create_member()
    owner = logged_in.client
    later = await _book(owner, 14, "私人预约")
    month = await owner.get(f"/v1/life/calendar?month={DAY:%Y-%m}")
    assert any(item["title"] == "私人预约" for item in month.json()["entries"])
    before = await _core(owner)
    assert before["today_outline"]["data"]["state"] == "empty"
    assert before["today_outline"]["data"]["items"] == []
    assert before["agenda"]["status"] == "ok"
    assert before["agenda"]["data"]["plans"] == []
    appointment, = before["agenda"]["data"]["appointments"]
    assert appointment["plan_id"] == later
    assert appointment["title"] == "私人预约"
    assert datetime.fromisoformat(appointment["start_at"]) == _at(DAY, 14)
    assert datetime.fromisoformat(appointment["end_at"]) == _at(DAY, 15)
    assert before["phone"]["data"]["fallback"]["state"] == "empty"

    async with _member_client(logged_in) as client:
        await _login(client)
        assert (await _core(client))["agenda"]["status"] == "empty"
        assert (await client.get(f"/v1/life/calendar?month={DAY:%Y-%m}")).status_code == 403
        await _insert_plan(DAY)
        # 同名的两条约定，只有较早一条被摘要选中，另一条仍须展示。
        earlier = await _book(owner, 12, "私人预约")
        after = await _core(owner)
        anchor, = after["today_outline"]["data"]["items"]
        assert anchor["relation"] == "anchor"
        assert datetime.fromisoformat(anchor["start_at"]) == _at(DAY, 12)
        assert earlier != later
        assert after["agenda"]["data"]["appointments"] == [appointment]
        member = await _core(client)
        assert member["today_outline"]["data"]["items"] == []
        assert member["agenda"]["status"] == "empty"
        response = await client.get("/v1/dashboard")
        assert response.status_code == 200
        assert all(key not in response.text for key in ("私人预约", earlier, later))


async def test_manual_appointment_respects_local_midnight_end_time_and_cancellation(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_dashboard(monkeypatch, _at(DAY, 10))
    owner = logged_in.client
    current = await _book(owner, 11, "今天")
    cancelled = await _book(owner, 15, "已取消")
    await _book(owner, 0, "明天零点", day=NEXT_DAY)
    before = (await _core(owner))["agenda"]["data"]["appointments"]
    assert [item["plan_id"] for item in before] == [current, cancelled]
    month = (await owner.get(f"/v1/life/calendar?month={DAY:%Y-%m}")).json()
    revision = next(item["revision"] for item in month["entries"] if item["id"] == cancelled)
    response = await owner.delete(f"/v1/life/calendar/appointment/{cancelled}?revision={revision}")
    assert response.status_code == 200, response.text
    _freeze_dashboard(monkeypatch, _at(DAY, 11, 59))
    assert (await _core(owner))["agenda"]["data"]["appointments"] == [before[0]]
    _freeze_dashboard(monkeypatch, _at(DAY, 12))
    assert (await _core(owner))["agenda"]["status"] == "empty"


async def test_private_calendar_ancestor_does_not_change_member_summary_scene_or_phone(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _at(DAY, 14, 30)
    _freeze_dashboard(monkeypatch, now)
    await _create_member()
    plan_id = await _insert_plan(DAY)
    public = await _insert_segment(plan_id, start_at=_at(DAY, 18), end_at=_at(DAY, 19), title="散步")
    async with session_scope() as session:
        session.add(PhoneStateRow(actor_id=ACTOR, last_looked_at=now - timedelta(minutes=10)))
    async with _member_client(logged_in) as client:
        await _login(client)
        before = await _core(client)
        parent = await _insert_segment(
            plan_id, start_at=_at(DAY, 13), end_at=_at(DAY, 16), title="私人日历",
            is_leaf=False, refs=("life_calendar",),
        )
        hour = await _insert_segment(
            plan_id, start_at=_at(DAY, 14), end_at=_at(DAY, 15), title="细化",
            layer="hour", parent_id=parent, is_leaf=False, refs=(f"refine:{parent}",),
        )
        leaf = await _insert_segment(
            plan_id, start_at=_at(DAY, 14, 15), end_at=_at(DAY, 14, 45), title="个人事务",
            layer="minute", parent_id=hour, refs=(f"refine:{hour}",),
        )
        async with session_scope() as session:
            phone = await session.get(PhoneStateRow, ACTOR)
            assert phone is not None
            phone.next_look_at = now + timedelta(minutes=35)
            phone.last_result = "私人事务"
            session.add_all([
                ActivityRow(
                    id="private-activity", actor_id=ACTOR, state="running", visibility="public",
                    kind="work", schedule_segment_id=leaf, started_at=now, origin="simulated",
                ),
                ActivityForeground(
                    actor_id=ACTOR, target_ref="activity:private-activity", observed_at=now, receipt_ref="event:1",
                ),
                SceneCommitRow(
                    actor_id=ACTOR, state="focus", activity_id="private-activity", origin="simulated",
                    committed_at=now, valid_until=datetime.now(UTC) + timedelta(hours=1),
                ),
            ])
        owner = await _core(logged_in.client)
        assert [item["segment_id"] for item in owner["today_outline"]["data"]["items"]] == [leaf, public]
        assert owner["activity"]["data"]["activity_id"] == "private-activity"
        assert owner["presence"]["data"]["scene"]["state"] == "focus"
        assert owner["phone"]["data"]["next_look_at"]
        assert owner["phone"]["data"]["last_result"] == "私人事务"
        assert owner["phone"]["data"]["next_look_interval_minutes"] != DEFAULT_IDLE_MINUTES
        after = await _core(client)
        assert [item["segment_id"] for item in after["today_outline"]["data"]["items"]] == [public]
        for key in ("activity", "today_outline", "presence", "phone"):
            assert after[key]["status"] == before[key]["status"]
            assert after[key]["data"] == before[key]["data"], key


async def test_dashboard_today_outline_is_empty_without_a_plan(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_dashboard(monkeypatch, _at(DAY, 10))
    body = (await logged_in.client.get("/v1/dashboard")).json()
    outline = body["sections"]["today_outline"]
    assert outline["status"] == "empty", outline
    assert outline["data"]["state"] == "empty"
    assert outline["data"]["items"] == []
    teaser = body["sections"]["intent_teaser"]
    assert teaser["status"] == "empty"
    assert teaser["data"]["horizon_unplanned"] is True


# ---------------------------------------------------------------- 鉴权


async def test_timeline_requires_login(web_env: TestEnv) -> None:
    """未登录一律 401（与其它端点同一条登录依赖，不另开后门）。"""
    response = await web_env.client.get("/v1/life/timeline")
    assert response.status_code == 401, response.text
    assert response.json()["error"]["code"] == "unauthorized"


async def test_default_date_is_the_viewers_today(logged_in: TestEnv) -> None:
    """不传 `date` = 当前登录者时区的今天（服务端解析，不信浏览器时区）。"""
    response = await logged_in.client.get("/v1/life/timeline")
    assert response.status_code == 200, response.text
    body = response.json()
    today = datetime.now(UTC).astimezone(ZoneInfo(body["display_timezone"])).date()
    assert body["display_date"] == today.isoformat()
    # 此刻必须落在展示窗口内（半开区间 [start, end)）
    start = datetime.fromisoformat(body["display_window_start_at"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(body["display_window_end_at"].replace("Z", "+00:00"))
    assert start <= datetime.now(UTC) < end
    assert body["state"] in {"empty", "pending", "ready", "degraded", "failed"}


async def test_bad_date_is_rejected_not_silently_ignored(logged_in: TestEnv) -> None:
    """非法日期返回 422，**不**静默当成"没安排"（那会掩盖前端的拼写错误）。"""
    response = await logged_in.client.get(
        "/v1/life/timeline", params={"date": "2026-13-45"}
    )
    assert response.status_code == 422, response.text


async def test_agenda_owner_corrects_and_cancels_only_a_future_leaf(logged_in: TestEnv) -> None:
    future_day = datetime.now(UTC).date() + timedelta(days=2)
    plan = await _insert_plan(future_day)
    target = await _insert_segment(
        plan, start_at=_at(future_day, 10), end_at=_at(future_day, 11), title="旧标题",
    )
    neighbour = await _insert_segment(
        plan, start_at=_at(future_day, 12), end_at=_at(future_day, 13), title="邻近不改",
        commitment_level="confirmed",
    )
    url = "/v1/life/agenda-controls"
    view = await logged_in.client.get(url, params={"date": future_day.isoformat()})
    assert view.status_code == 200, view.text
    editable, = view.json()["editable_segments"]
    assert editable["id"] == target and editable["revision"] == 1
    assert not view.json()["opportunities"]
    wrong = await logged_in.client.patch(f"{url}/segments/{neighbour}", json={"operation": "cancel", "revision": 1})
    assert wrong.status_code == 409
    corrected = await logged_in.client.patch(
        f"{url}/segments/{target}", json={"operation": "correct", "title": "修正标题", "revision": 1},
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["revision"] == 2
    again = await logged_in.client.get(url, params={"date": future_day.isoformat()})
    replacement, = again.json()["editable_segments"]
    assert replacement["title"] == "修正标题" and replacement["id"] != target
    stale = await logged_in.client.patch(
        f"{url}/segments/{replacement['id']}", json={"operation": "cancel", "revision": 1},
    )
    assert stale.status_code == 409
    cancelled = await logged_in.client.patch(
        f"{url}/segments/{replacement['id']}", json={"operation": "cancel", "revision": 2},
    )
    assert cancelled.status_code == 200, cancelled.text
    day = await logged_in.client.get("/v1/life/timeline", params={"date": future_day.isoformat()})
    assert [row["segment_id"] for row in day.json()["segments"]] == [neighbour]
    assert day.json()["facts"] == []


async def test_member_response_does_not_change_when_private_sources_appear(
    web_env: TestEnv, logged_in: TestEnv,
) -> None:
    plan = await _insert_plan(DAY)
    await _insert_segment(plan, start_at=_at(DAY, 8), end_at=_at(DAY, 9), title="公开安排")
    await _create_member()
    async with _member_client(web_env) as client:
        await _login(client)
        url = f"/v1/life/timeline?date={DAY.isoformat()}"
        before = await client.get(url)
        assert before.status_code == 200
        await _insert_segment(
            plan, start_at=_at(DAY, 10), end_at=_at(DAY, 11), title="不可察觉私密安排",
            visibility="actor_private",
        )
        async with session_scope() as session:
            row = await session.get(DayPlanRow, plan)
            row.revision += 1
            row.last_error_code = "model_timeout"
            session.add(ActivityRow(
                id="private-appearance", actor_id=ACTOR, kind="check", state="running",
                started_at=_at(DAY, 9), origin="simulated", visibility="actor_private",
            ))
        after = await client.get(url)
        assert after.status_code == 200
        assert after.json() == before.json()


async def test_owner_cannot_recover_an_expired_fact_from_an_old_title(
    logged_in: TestEnv,
) -> None:
    from ling.infra.agenda_source_refs import current_authored_references
    from ling.infra.models import AgendaObservationItemRow

    now = datetime.now(UTC)
    future = now.date() + timedelta(days=2)
    async with session_scope() as session:
        fact = AgendaObservationItemRow(
            actor_id=ACTOR, key="private_opaque_title_fact",
            content={"text": "只用于本案例的可撤回事实"},
            valid_until=now + timedelta(days=1),
        )
        session.add(fact)
        await session.flush()
        ref, = await current_authored_references(session, ACTOR, now)
    plan = await _insert_plan(future)
    segment = await _insert_segment(
        plan, start_at=_at(future, 9), end_at=_at(future, 10), title="来自已授权状态的私标题",
        visibility="actor_private", refs=(ref,),
    )
    url = f"/v1/life/timeline?date={future}"
    controls = f"/v1/life/agenda-controls?date={future}"
    first = await logged_in.client.get(url)
    assert first.status_code == 200 and "来自已授权状态的私标题" in first.text
    async with session_scope() as session:
        fact = await session.get(AgendaObservationItemRow, (ACTOR, "private_opaque_title_fact"))
        fact.valid_until = now - timedelta(seconds=1)
    later = await logged_in.client.get(url)
    assert later.status_code == 200
    row, = later.json()["segments"]
    assert row["title"] == "来源已失效的安排"
    assert row["segment_id"] == segment
    assert "来自已授权状态的私标题" not in later.text
    edit_view = await logged_in.client.get(controls)
    assert edit_view.status_code == 200 and edit_view.json()["editable_segments"] == []


async def test_move_refined_item_across_neighbour_then_adjust_only_its_future_step(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.api.routes import life_timeline
    from ling.domains.agenda.state_replan import _targets

    now = _at(DAY, 8)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(life_timeline, "datetime", Clock)
    plan = await _insert_plan(DAY)
    root = await _insert_segment(
        plan, start_at=_at(DAY, 9), end_at=_at(DAY, 10), title="改短篇", is_leaf=False,
    )
    steps = [await _insert_segment(
        plan, start_at=a, end_at=b, title=title, layer="hour", parent_id=root, refs=(f"refine:{root}",),
    ) for a, b, title in (
        (_at(DAY, 9), _at(DAY, 9, 30), "读回"),
        (_at(DAY, 9, 30), _at(DAY, 10), "试写开头"),
    )]
    neighbour = await _insert_segment(
        plan, start_at=_at(DAY, 10), end_at=_at(DAY, 11), title="改短篇", commitment_level="confirmed",
    )
    async with session_scope() as db:
        (await db.get_one(ScheduleSegmentRow, root)).detail = "先改开头，结尾明天再看"
        for review in (False, True):
            targets = await _targets(db, ACTOR, plan, now, _at(DAY, 23), review=review)
            assert [t.id for t in targets.values() if t.editable] == [root]
            assert targets["b1"].detail == "先改开头，结尾明天再看"
    url = "/v1/life/agenda-controls"

    async def edits():
        response = await logged_in.client.get(url, params={"date": DAY.isoformat()})
        assert response.status_code == 200
        return response.json()["editable_segments"]

    async def move(key, start, end, revision):
        response = await logged_in.client.patch(f"{url}/segments/{key}", json={
            "operation": "move", "revision": revision, "start": start.isoformat(), "end": end.isoformat(),
        })
        return response.status_code

    item, = await edits()
    assert item["id"] == root and item["revision"] == 1
    assert await move(steps[0], _at(DAY, 9), _at(DAY, 9, 15), 1) == 409
    assert await move(root, _at(DAY, 10), _at(DAY, 11), 1) == 409
    assert await move(root, _at(DAY, 11), _at(DAY, 12), 1) == 200
    shifted, = await edits()
    async with session_scope() as db:
        from sqlalchemy import select

        moved = await db.get_one(ScheduleSegmentRow, shifted["id"])
        assert moved.id != root and moved.detail == "先改开头，结尾明天再看" and not moved.is_leaf
        assert "agenda_action:" + root in moved.source_event_ids
        assert (await db.get_one(ScheduleSegmentRow, neighbour)).status == "current"
        for key in [root, *steps]:
            assert (await db.get_one(ScheduleSegmentRow, key)).status == "superseded"
        first, last = (await db.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.parent_id == moved.id,
        ).order_by(ScheduleSegmentRow.start_at))).all()
        assert first.start_at == _at(DAY, 11) and last.end_at == _at(DAY, 12)
        assert last.source_event_ids == [f"refine:{moved.id}"]
    now = _at(DAY, 11, 15)
    step, = await edits()
    assert (step["id"], step["parent_id"], step["parent_title"]) == (last.id, moved.id, moved.title)
    assert await move(moved.id, _at(DAY, 12), _at(DAY, 13), 2) == 409
    assert await move(last.id, _at(DAY, 11, 40), _at(DAY, 12, 30), 2) == 409
    assert await move(last.id, _at(DAY, 11, 40), _at(DAY, 12), 2) == 200
    changed, = await edits()
    assert changed["id"] != last.id and changed["parent_id"] == moved.id
    async with session_scope() as db:
        for key in (first.id, moved.id, neighbour):
            assert (await db.get_one(ScheduleSegmentRow, key)).status == "current"
