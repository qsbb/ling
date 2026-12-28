"""手动生成日程（真 PostgreSQL）：入队、幂等、force、用量与并发。

需求原话是「在日程界面，添加一个按钮可以手动生成日程」。这一组用例守的是
**按钮背后那件事必须诚实**：

1. 第一次点 → 202 且**真的投了一条** `schedule.outline`（与 21:00 自动生成
   同一条链路），计划行只有一行，revision 只增 1；
2. 重复点 → 幂等（不新增 revision、不多一次模型调用），返回同一个作业；
3. 已生成过且非 `force` → 200 + 「已经生成过」，vault 不动；
4. `force` → 新作业、revision+1，**旧的未开始段被 superseded**，已开始/已过去
   的段保留（计划不许改写历史）；
5. 无可用模型 → **409** 且零模型调用、零 outbox 事件
   （不许静默降级成一份"看起来生成成功的"规则日程）；
6. 生成中再点 → 202 且复用同一个作业 id，不对同一天产生第二条在途事件；
7. 作业状态可查，`note` 是人话，原因码不进 note。

链路跑法：入队用真 API（cookie 登录），跑作业用 worker 的
``handle_schedule_outline``（同一进程内直接调），模型用 stub router——
这样"路由 → outbox → worker → 日程域"整条链路都被覆盖。
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling.domains.agenda import outline_jobs as jobs
from ling.domains.agenda.timeline import (
    load_day_plan,
    load_segments,
    plan_day_window,
    resolve_plan_timezone,
)
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorRoutineRow,
    BehaviorModelCallRow,
    DayPlanRow,
    OutboxEvent,
    ScheduleSegmentRow,
)
from ling.models.router import StreamOutcome
from ling.ports.config import (
    EffectiveConfig,
    ProfileBinding,
    ProviderConfig,
    ProviderModel,
)
from ling.ports.model import ModelChunk
from tests.integration.conftest import TestEnv, logged_in  # noqa: F401 - fixture

pytestmark = pytest.mark.w0_web

ACTOR = "actor_ling"
TZ = "Asia/Shanghai"
OUTLINE_PROFILE = "memory.extract"

# 固定"现在"：**目标日 D 窗口开始前 1 小时**（上海 2026-11-06 23:00）。
#
# 这个时刻很关键：相位由"现在"与 D 的醒点相对位置决定——醒来之后（上午、
# 下午、半夜都算）是 ``late``，**零模型**，手动生成立刻退化成规则锚点，那种
# 用例验不出"按钮真的调了模型"。选在 D 窗口开始前，目标日就是 due 相位，
# 与生产里"晚上 21 点手动给明天排日程"完全同构。
TARGET_DAY = date(2026, 11, 7)
FIXED_NOW = datetime(2026, 11, 6, 15, 0, tzinfo=UTC)  # 上海 11-06 23:00


def _shanghai_now() -> datetime:
    """上海本地 2026-11-06 23:00（= UTC 15:00），即 D=11-07 的 due 相位。"""
    from zoneinfo import ZoneInfo

    return datetime(2026, 11, 6, 23, 0, tzinfo=ZoneInfo(TZ)).astimezone(UTC)


# ---------------------------------------------------------------- 种子与金手指


async def _seed_routine() -> None:
    async with session_scope() as session:
        session.add(
            ActorRoutineRow(
                actor_id=ACTOR,
                timezone=TZ,
                wake_minute=8 * 60,
                rest_minute=23 * 60,
                source="configured",
                revision=1,
            )
        )


async def _today() -> tuple[date, str]:
    """这次要生成的目标日与角色时区。

    目标日取 ``TARGET_DAY``（钉死）：固定时刻下"明天"就是它，相位是 due
    （会调模型）。用真实时钟推"今天"会让用例在夜里跑成 late。
    """
    async with session_scope() as session:
        timezone, _source = await resolve_plan_timezone(session)
    return TARGET_DAY, timezone


def _iso(plan_day: date, minute: int, timezone: str) -> str:
    from ling.domains.agenda.timeline import local_minute_instant

    return local_minute_instant(plan_day, minute, timezone).isoformat()


def _valid_outline(plan_day: date, timezone: str) -> str:
    """两段清醒时段的模型输出（不压睡眠锚点）。"""
    return json.dumps(
        {
            "segments": [
                {
                    "kind": "meal",
                    "title": "吃早饭",
                    "start_at": _iso(plan_day, 9 * 60, timezone),
                    "end_at": _iso(plan_day, 10 * 60, timezone),
                    "place_id": None,
                    "flexibility": "flexible",
                },
                {
                    "kind": "work",
                    "title": "写代码",
                    "start_at": _iso(plan_day, 13 * 60, timezone),
                    "end_at": _iso(plan_day, 15 * 60, timezone),
                    "place_id": None,
                    "flexibility": "fixed",
                },
            ]
        },
        ensure_ascii=False,
    )


class _StubStream:
    """stub router：每次调用吐一段合法 JSON，记录调用次数。"""

    def __init__(self, plan_day: date, timezone: str) -> None:
        self.calls = 0
        self._payload = _valid_outline(plan_day, timezone)

    async def stream(self, config, *, profile, messages, **kwargs):  # noqa: ANN001, ANN003, ARG002
        self.calls += 1
        yield ModelChunk(delta=self._payload), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=self._payload)


def _config(*, with_outline_model: bool) -> EffectiveConfig:
    """有效的模型配置；``with_outline_model=False`` 时大纲职责没绑定。"""
    providers = {
        "fake-main": ProviderConfig(
            provider_id="fake-main",
            kind="fake",
            models=(ProviderModel("plan-lite"),),
        )
    }
    profiles = (
        {
            OUTLINE_PROFILE: ProfileBinding(
                profile=OUTLINE_PROFILE,
                provider_id="fake-main",
                model_id="plan-lite",
            )
        }
        if with_outline_model
        else {}
    )
    return EffectiveConfig(revision=1, providers=providers, profiles=profiles, test_mode=True)


class _StubConfigReader:
    def __init__(self, config: EffectiveConfig) -> None:
        self._config = config

    async def effective(self) -> EffectiveConfig:
        return self._config


def _install_interfaces(
    env: TestEnv, *, with_outline_model: bool = True, monkeypatch: pytest.MonkeyPatch
) -> tuple[_StubStream, _StubConfigReader]:
    """把 app.state 上的 router / 配置换成桩，让模型预检与 worker 都走它。

    真实装配下 `ConfigDep` 读的是 secret_box 解密出的已发布修订；测试里没有
    已发布修订，所以这里把同一个 reader 同时给路由（依赖覆盖）与 worker。

    **必须用 ``monkeypatch``**：``worker._MEMORY_ROUTER`` / ``_config_reader``
    是**进程级全局**，直接赋值会漏到后面的用例里。曾经正是这里漏了——
    下一个模块的记忆提取读到本模块的桩 router，断言"应提取名字"直接变空，
    而那条用例单独跑永远是通过的（这类跨模块污染最难查）。
    """
    router = _StubStream(*(_seed_today_pair()))
    reader = _StubConfigReader(_config(with_outline_model=with_outline_model))
    env.app.dependency_overrides[_config_dep()] = lambda: reader
    env.app.dependency_overrides[_router_dep()] = lambda: router
    import ling.worker as worker_module

    monkeypatch.setattr(worker_module, "_MEMORY_ROUTER", router)
    monkeypatch.setattr(worker_module, "_config_reader", lambda session: reader)
    return router, reader


def _seed_today_pair() -> tuple[date, str]:
    """同步版本的 (今天, 时区)：桩在构造时要一个日期，这里用固定日期算。

    固定日期与 `FIXED_NOW` 一致（2026-11-07 上海 = 计划日 2026-11-07）。
    """
    return date(2026, 11, 7), TZ


def _config_dep():  # noqa: ANN202
    from ling.api.deps import config_service

    return config_service


def _router_dep():  # noqa: ANN202
    from ling.api.deps import get_router

    return get_router


async def _post(env: TestEnv, *, plan_day: date, force: bool = False):  # noqa: ANN201
    return await env.client.post(
        "/v1/life/outline-jobs",
        json={"plan_day": plan_day.isoformat(), "force": force},
    )


async def _run_job(job_id: str) -> None:
    """跑一次真实链路：认领 → handler → 确认（与 worker 循环完全一样）。

    刻意不手写状态：``claim_next_outbox_event`` / ``settle_outbox_event``
    就是生产里那两个短事务，绕开它们等于在测一个不存在的执行器。
    """
    import ling.worker as worker_module

    claim = await worker_module.claim_next_outbox_event()
    assert claim is not None, "没有可认领的事件"
    assert claim.event_id == job_id, f"认领到了别的事件：{claim.event_id}"
    await worker_module.handle_schedule_outline(claim.payload)
    await worker_module.settle_outbox_event(claim, ok=True)


async def _plan(plan_day: date) -> DayPlanRow | None:
    async with session_scope() as session:
        return await load_day_plan(session, actor_id=ACTOR, plan_day=plan_day)


async def _outline_events(plan_day: date) -> list[OutboxEvent]:
    async with session_scope() as session:
        return list(
            (
                await session.execute(
                    select(OutboxEvent)
                    .where(
                        OutboxEvent.topic == "schedule.outline",
                        # JSON 列在非 JSONB 上不能 .astext：按事件 id 前缀过滤，
                        # 前缀里就带日期（与生产同一条判据）。
                        OutboxEvent.id.like(
                            f"%:{plan_day.isoformat()}:%"
                        ),
                    )
                    .order_by(OutboxEvent.created_at)
                )
            ).scalars()
        )


async def _model_calls(plan_day: date) -> int:
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(BehaviorModelCallRow)
                    .where(BehaviorModelCallRow.plan_day == plan_day)
                )
            ).scalar_one()
        )


async def _leaves(plan_day: date) -> list[ScheduleSegmentRow]:
    row = await _plan(plan_day)
    assert row is not None
    async with session_scope() as session:
        return await load_segments(session, plan_id=str(row.id))


# ---------------------------------------------------------------- 夹具


def _fixed_now() -> datetime:
    """这个用例文件里的"现在"（固定值，让相位可预测）。

    不改成真的时钟：设计里"今天"由**角色时区**算，而测试要能在任何时间跑。
    所以把三个读时钟的地方都钉住：日程域的 ``utcnow``（相位判断）、
    worker handler 的 ``_schedule_now``、手动生成入队时用的时间戳。
    """
    return _shanghai_now()


@pytest.fixture(autouse=True)
def _patch_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """把"现在"钉在计划日窗口起点之后，让相位可预测（due/catchup）。"""
    import ling.domains.agenda.outline_jobs as jobs_module
    import ling.domains.agenda.timeline as timeline_module
    import ling.worker as worker_module

    monkeypatch.setattr(timeline_module, "utcnow", _fixed_now)
    monkeypatch.setattr(jobs_module, "_now", _fixed_now)
    # handler 里的"现在"也要钉住：相位由它与计划日窗口的相对位置决定。
    monkeypatch.setattr(worker_module, "_schedule_now", _fixed_now)


# ---------------------------------------------------------------- ① 首次生成


async def test_first_manual_outline_creates_plan_and_one_revision(
    web_env: TestEnv,
    logged_in: TestEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_routine()
    router, _reader = _install_interfaces(web_env, monkeypatch=monkeypatch)
    today, timezone = await _today()

    response = await _post(web_env, plan_day=today)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["state"] == "queued"
    assert body["enqueued"] is True
    assert body["plan_day"] == today.isoformat()
    job_id = body["job_id"]

    # 只是入队：还没生成、没有计划行
    assert await _plan(today) is None
    events = await _outline_events(today)
    assert [str(e.id) for e in events] == [job_id]
    assert events[0].topic == "schedule.outline"
    assert events[0].payload["manual"] is True

    # 跑作业（与 worker 循环同一调用）
    await _run_job(job_id)

    plan = await _plan(today)
    assert plan is not None, "生成之后必须有计划行"
    assert plan.state == "ready"
    assert plan.revision == 1, "第一次生成 revision 只能是 1"
    assert router.calls == 1
    assert await _model_calls(today) == 1

    # 作业状态可查：终态 + 人话
    status = await web_env.client.get(f"/v1/life/outline-jobs/{job_id}")
    assert status.status_code == 200, status.text
    payload = status.json()
    assert payload["state"] == "ready"
    assert payload["revision"] == 1
    assert "日程" in payload["note"]
    # 前端不许显示原因码：note 里不能出现下划线原因码
    assert "budget_exhausted" not in payload["note"]


# ---------------------------------------------------------------- ② 重复点


async def test_second_click_is_idempotent(
    web_env: TestEnv,
    logged_in: TestEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_routine()
    router, _reader = _install_interfaces(web_env, monkeypatch=monkeypatch)
    today, _tz = await _today()

    first = await _post(web_env, plan_day=today)
    assert first.status_code == 202
    job_id = first.json()["job_id"]

    # 作业还在跑（queued）时再点：202 + 同一个 job id，不投第二条
    again = await _post(web_env, plan_day=today)
    assert again.status_code == 202, again.text
    assert again.json()["job_id"] == job_id
    assert again.json()["enqueued"] is False
    assert len(await _outline_events(today)) == 1, "在途时不许再投一条"

    await _run_job(job_id)
    calls_after_first = router.calls
    assert calls_after_first == 1

    # 生成完之后再点（非 force）：200 + 已生成过，不增 revision、不调模型
    third = await _post(web_env, plan_day=today)
    assert third.status_code == 200, third.text
    body = third.json()
    assert body["state"] == "unchanged"
    assert body["enqueued"] is False
    assert "已经生成过" in body["note"]

    plan = await _plan(today)
    assert plan is not None and plan.revision == 1, "重复点不许增加 revision"
    assert router.calls == calls_after_first, "重复点不许再调模型"
    assert len(await _outline_events(today)) == 1, "重复点不许投事件"


async def test_manual_click_reuses_an_inflight_automatic_job(
    web_env: TestEnv,
    logged_in: TestEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """21:00 自动生成正在跑时点按钮：复用**那一条**，不另投。

    这是"手动与自动共享同一条链路"最容易做错的地方：如果手动用另一套幂等键，
    同一天就会有两个作业并行、两次模型调用、两个 revision。
    """
    from ling.infra.security import new_id

    await _seed_routine()
    _install_interfaces(web_env, monkeypatch=monkeypatch)
    today, _tz = await _today()

    # 模拟自动扫描已经投过一条（与 `_schedule_outline` 同形的事件 id）
    auto_id = f"outline:{ACTOR}:{today.isoformat()}:t0:r1:a1"
    async with session_scope() as session:
        session.add(
            OutboxEvent(
                id=auto_id,
                topic="schedule.outline",
                payload={
                    "actor_id": ACTOR,
                    "plan_day": today.isoformat(),
                    "phase": "due",
                    "timezone": TZ,
                    "attempt": 1,
                    "scanned_at": datetime.now(UTC).isoformat(),
                },
                available_at=datetime.now(UTC),
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()

    response = await _post(web_env, plan_day=today, force=True)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["job_id"] == auto_id, "必须复用自动作业，而不是另起一条"
    assert body["enqueued"] is False
    assert len(await _outline_events(today)) == 1
    assert new_id("x")  # 只是为了让 new_id 的导入不被 ruff 当成未使用


async def test_same_request_id_is_deduplicated_even_after_completion(
    web_env: TestEnv,
    logged_in: TestEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一次点击超时重发（带同一个 request_id）：不许重排第二版。

    这条比"在途复用"更严：作业可能已经跑完，此时再投一次 force 就会
    把日程重排一版——用户只点了一下。所以 request_id 的判据跨状态。
    """
    await _seed_routine()
    router, _reader = _install_interfaces(web_env, monkeypatch=monkeypatch)
    today, _tz = await _today()

    first = await web_env.client.post(
        "/v1/life/outline-jobs",
        json={"plan_day": today.isoformat(), "request_id": "click-1"},
    )
    assert first.status_code == 202, first.text
    job_id = first.json()["job_id"]
    await _run_job(job_id)
    assert (await _plan(today)).revision == 1
    calls = router.calls

    retry = await web_env.client.post(
        "/v1/life/outline-jobs",
        json={"plan_day": today.isoformat(), "request_id": "click-1", "force": True},
    )
    assert retry.status_code in (200, 202), retry.text
    assert retry.json()["job_id"] == job_id
    assert retry.json()["enqueued"] is False
    assert len(await _outline_events(today)) == 1
    assert (await _plan(today)).revision == 1, "重发不许再推进一版"
    assert router.calls == calls, "重发不许再调模型"


# ---------------------------------------------------------------- ③ force


async def test_force_regenerates_and_supersedes_only_future_segments(
    web_env: TestEnv,
    logged_in: TestEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_routine()
    router, _reader = _install_interfaces(web_env, monkeypatch=monkeypatch)
    today, timezone = await _today()

    job_id = (await _post(web_env, plan_day=today)).json()["job_id"]
    await _run_job(job_id)
    before = await _leaves(today)
    revision_before = (await _plan(today)).revision

    # 已开始的段：把某一段的起点挪到过去，模拟"这一天已经过了一部分"
    window_start, _end = plan_day_window(today, timezone)
    async with session_scope() as session:
        started = (
            await session.execute(
                select(ScheduleSegmentRow)
                .where(
                    ScheduleSegmentRow.actor_id == ACTOR,
                    ScheduleSegmentRow.status == "current",
                    ScheduleSegmentRow.is_leaf.is_(True),
                )
                .order_by(ScheduleSegmentRow.start_at)
            )
        ).scalars().first()
        assert started is not None
        started.start_at = window_start - timedelta(hours=1)
        started.end_at = window_start - timedelta(minutes=10)
        await session.commit()
        started_id = str(started.id)

    # Replacing the entire future is no longer allowed. The model explicitly
    # moves one still-editable block and must keep the other IDs.
    current = sorted((s for s in await _leaves(today) if s.status == "current" and s.end_at > window_start),
                     key=lambda s: s.start_at)
    moved = next(s for s in current if s.title == "写代码")
    router._payload = json.dumps({"decision": "revise", "reason": "", "items": [{
        "op": "move", "ref": f"b{current.index(moved) + 1}", "based_on": [],
        "window": [_iso(today, 16 * 60, timezone), _iso(today, 17 * 60, timezone)],
    }]})
    forced = await _post(web_env, plan_day=today, force=True)
    assert forced.status_code == 202, forced.text
    forced_body = forced.json()
    assert forced_body["enqueued"] is True
    assert forced_body["job_id"] != job_id, "force 是一个新作业"
    await _run_job(forced_body["job_id"])

    plan = await _plan(today)
    assert plan is not None
    assert plan.revision == revision_before + 1, "force 应当且只应当推进一版"

    # 未开始的旧段被 superseded；已开始的那段保留（计划不改写历史）
    after = await _leaves(today)
    current_ids = {str(row.id) for row in after if row.status == "current"}
    superseded = [row for row in before if row.status == "current"]
    superseded_now = [
        row
        for row in superseded
        if row.start_at >= window_start and str(row.id) not in current_ids
    ]
    assert {s.id for s in superseded_now} == {moved.id}
    assert {s.id for s in before if s.id != moved.id} <= current_ids
    original = await web_env.client.get(f"/v1/life/outline-jobs/{job_id}")
    assert original.json()["revision"] == revision_before
    # 已开始时段的原行仍在（同一 plan 里 superseded/current 都可查到）
    async with session_scope() as session:
        still = await session.get(ScheduleSegmentRow, started_id)
        assert still is not None, "已经开始的段不许被删"
        assert still.status == "current", "已开始的段不能被新版推倒"


# ---------------------------------------------------------------- ④ 调用历史与模型预检


@pytest.mark.parametrize(("count", "tokens"), [(2, 0), (1, 7000), (3, 9500)])
@pytest.mark.parametrize("review", [False, True])
async def test_page_jobs_ignore_prior_usage_and_still_commit(
    logged_in, monkeypatch, count, tokens, review,  # noqa: F811
):
    """次数与用量各自超标时都应真正调用模型，并能从时间轴读到新安排。"""
    await _seed_routine()
    day = TARGET_DAY
    router, _ = _install_interfaces(logged_in, monkeypatch=monkeypatch)
    if review:
        await _run_job((await _post(logged_in, plan_day=day)).json()["job_id"])
        router._payload = json.dumps({"decision": "revise", "reason": "", "items": [{
            "op": "reserve_time", "based_on": [], "kind": "leisure", "title": "挑照片",
            "window": [_iso(day, 960, TZ), _iso(day, 990, TZ)],
        }]})
    async with session_scope() as db:
        for i in range(count):
            db.add(BehaviorModelCallRow(
                id=f"prior-{i}", actor_id=ACTOR, plan_day=day, kind="replan" if review else "outline",
                idempotency_key=f"previous-{i}", attempt=1, state="failed" if i else "committed",
                reserved_input_tokens=0, reserved_output_tokens=0, actual_tokens=tokens,
            ))
    url = "/v1/life/outline-jobs"
    request = dict(plan_day=day.isoformat(), request_id="fresh-click", expected_revision=int(review),
                   intent="review" if review else "generate")
    response = await logged_in.client.post(url, json=request)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    await _run_job(job_id)
    receipt = (await logged_in.client.get(f"{url}/{job_id}")).json()
    assert receipt["state"] == "ready" and receipt["revision"] == 1 + int(review), receipt
    timeline = await logged_in.client.get("/v1/life/timeline", params={"date": day.isoformat()})
    assert ("挑照片" if review else "写代码") in {s["title"] for s in timeline.json()["segments"]}
    assert (await logged_in.client.post(url, json=request)).json()["job_id"] == job_id
    assert router.calls == 1 + int(review)
    assert await _model_calls(day) == count + router.calls


async def test_legacy_receipt_preserves_outcome_without_obsolete_instructions(logged_in, monkeypatch):  # noqa: F811
    _install_interfaces(logged_in, monkeypatch=monkeypatch)
    job_id = (await _post(logged_in, plan_day=TARGET_DAY)).json()["job_id"]
    async with session_scope() as db:
        event = await db.get(OutboxEvent, job_id)
        event.state = "done"
        event.payload = {**event.payload, "result": {
            "state": "failed", "revision": 0, "reason_code": "budget_exhausted",
            "note": "去设置里改上限", "plan_state": None,
        }}
    receipt = (await logged_in.client.get(f"/v1/life/outline-jobs/{job_id}")).json()
    assert receipt["state"] == "failed" and receipt["revision"] == 0
    assert "重新" in receipt["note"] and "设置" not in receipt["note"]


async def test_no_outline_model_returns_409(
    web_env: TestEnv,
    logged_in: TestEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没有可用模型时不投递、不生成规则日程——手动生成要的是模型版。"""
    await _seed_routine()
    _install_interfaces(web_env, with_outline_model=False, monkeypatch=monkeypatch)
    today, _tz = await _today()

    response = await _post(web_env, plan_day=today)
    assert response.status_code == 409, response.text
    assert "模型" in json.dumps(response.json(), ensure_ascii=False)
    assert await _outline_events(today) == []


# ---------------------------------------------------------------- ⑤ 日期与权限


async def test_out_of_range_day_is_422(
    web_env: TestEnv,
    logged_in: TestEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_interfaces(web_env, monkeypatch=monkeypatch)
    today, _tz = await _today()
    # 允许范围是 [角色今天, 角色今天+1]；固定时钟下"今天"是 TARGET_DAY-1。
    for bad in (today - timedelta(days=2), today + timedelta(days=1)):
        response = await _post(web_env, plan_day=bad)
        assert response.status_code == 422, (bad, response.text)


async def test_member_cannot_trigger_generation(
    web_env: TestEnv,
    logged_in: TestEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from httpx import ASGITransport, AsyncClient

    from ling.infra.security import hash_password

    _install_interfaces(web_env, monkeypatch=monkeypatch)
    today, _tz = await _today()
    async with session_scope() as session:
        from ling.infra.models import User
        from ling.infra.security import new_id

        session.add(
            User(
                id=new_id("user"),
                username="member2",
                password_hash=hash_password("member-password-2"),
                role="member",
                subject_id="subj_member2",
            )
        )
        await session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=web_env.app), base_url="http://testserver"
    ) as client:
        login = await client.post(
            "/v1/auth/login",
            json={"username": "member2", "password": "member-password-2"},
        )
        assert login.status_code == 200, login.text
        response = await client.post(
            "/v1/life/outline-jobs", json={"plan_day": today.isoformat()}
        )
    assert response.status_code == 403, response.text
    assert await _outline_events(today) == []


async def test_owner_requests_reuse_inflight_then_allow_more_reviews(logged_in, monkeypatch):  # noqa: F811
    router, _ = _install_interfaces(logged_in, monkeypatch=monkeypatch)
    pending = [await _post(logged_in, plan_day=TARGET_DAY) for _ in range(8)]
    assert all(r.status_code == 202 for r in pending)
    jobs_seen = {r.json()["job_id"] for r in pending}
    assert len(jobs_seen) == 1
    await _run_job(pending[0].json()["job_id"])
    router._payload = json.dumps({"decision": "keep", "reason": "", "items": []})
    for _ in range(7):
        res = await _post(logged_in, plan_day=TARGET_DAY, force=True)
        assert res.status_code == 202, res.text
        job = res.json()["job_id"]
        assert job not in jobs_seen
        jobs_seen.add(job)
        await _run_job(job)
        receipt = (await logged_in.client.get(f"/v1/life/outline-jobs/{job}")).json()
        assert receipt["reason_code"] == "keep" and receipt["revision"] == 1
    assert router.calls == len(jobs_seen) == len(await _outline_events(TARGET_DAY)) == 8


# ---------------------------------------------------------------- ⑥ 状态映射


def test_job_state_mapping_is_honest() -> None:
    """状态合成必须能区分"在跑""跑成了""跑失败""降级了"。"""
    assert jobs.job_state(outbox_state="pending", plan_state=None, plan_revision=0) == "queued"
    assert jobs.job_state(outbox_state="in_flight", plan_state=None, plan_revision=0) == "running"
    assert jobs.job_state(outbox_state="done", plan_state="ready", plan_revision=1) == "ready"
    assert (
        jobs.job_state(outbox_state="done", plan_state="degraded", plan_revision=1)
        == "degraded"
    )
    # 跑过但没落版 = 失败，不是"生成中"
    assert jobs.job_state(outbox_state="done", plan_state=None, plan_revision=0) == "failed"
    assert jobs.job_state(outbox_state="dead", plan_state="ready", plan_revision=1) == "failed"


def test_failure_notes_are_human_readable() -> None:
    """原因码不进界面，且未知码也有兜底文案。"""
    assert jobs.failure_note("budget_exhausted") != jobs.failure_note("unknown_code")
    assert "budget_exhausted" not in jobs.failure_note("budget_exhausted")
    assert jobs.failure_note(None)
    assert "重新" in jobs.note_for("unchanged", already_planned=True)


@pytest.mark.parametrize("choice", ["keep", "leave_open", "need_info", "same", "invalid", "revised", "stale"])
async def test_page_review_preserves_existing_segments_and_receipt(logged_in, monkeypatch, choice):  # noqa: F811
    await _seed_routine()
    router, _ = _install_interfaces(logged_in, monkeypatch=monkeypatch)
    day = TARGET_DAY
    first = (await _post(logged_in, plan_day=day)).json()
    await _run_job(first["job_id"])
    before = {s.id for s in await _leaves(day) if s.status == "current"}
    item = {"op": "reserve_time", "based_on": [], "kind": "leisure", "title": "挑照片",
            "window": [_iso(day, 960, TZ), _iso(day, 990, TZ)]}
    if choice == "same":
        item = {"op": "move", "based_on": [], "ref": "b2", "window": [_iso(day, 540, TZ), _iso(day, 600, TZ)]}
    if choice == "stale":
        item["window"] = [_iso(day, 60, TZ), _iso(day, 120, TZ)]  # overlaps a non-leaf sleep anchor
    change = choice in {"same", "revised", "stale"}
    router._payload = "bad" if choice == "invalid" else json.dumps({
        "decision": "revise" if change else choice, "items": [item] if change else [], "reason": "",
    })
    request = dict(plan_day=day.isoformat(), intent="review", expected_revision=1, request_id="review-1")
    url = "/v1/life/outline-jobs"
    response = await logged_in.client.post(url, json=request)
    assert response.status_code == 202, response.text
    job = response.json()["job_id"]
    await _run_job(job)
    receipt = (await logged_in.client.get(f"{url}/{job}")).json()
    assert receipt["reason_code"] == choice, receipt
    assert before <= {s.id for s in await _leaves(day) if s.status == "current"}
    assert receipt["revision"] == (await _plan(day)).revision == 1 + int(choice == "revised")
    assert ((await logged_in.client.post(url, json=request)).json()["job_id"]) == job
    assert (await logged_in.client.post(url, json={**request, "expected_revision": 2})).status_code == 409
    assert router.calls == 2


async def test_plan_step_survives_outline_and_review(logged_in, monkeypatch):  # noqa: F811
    router, _ = _install_interfaces(logged_in, monkeypatch=monkeypatch)
    day = TARGET_DAY
    payload = json.loads(router._payload)
    payload["segments"][1]["detail"] = "接着写上次没写完的函数"
    router._payload = json.dumps(payload)
    await _run_job((await _post(logged_in, plan_day=day)).json()["job_id"])
    router._payload = json.dumps({"decision": "revise", "reason": "", "items": [{
        "op": "reserve_time", "based_on": [], "kind": "leisure", "title": "整理相册",
        "detail": "先挑两张旧照片", "window": [_iso(day, 960, TZ), _iso(day, 990, TZ)],
    }]})
    await _run_job((await _post(logged_in, plan_day=day, force=True)).json()["job_id"])
    response = await logged_in.client.get("/v1/life/timeline", params={"date": day.isoformat()})
    details = {s["detail"] for s in response.json()["segments"] if s.get("detail")}
    assert details == {"接着写上次没写完的函数", "先挑两张旧照片"}


@pytest.mark.parametrize("next_first", [False, True])
async def test_one_night_across_both_daily_plans(logged_in, monkeypatch, next_first):  # noqa: F811
    from ling.domains.agenda import timeline
    from ling.domains.dream.service import night_window

    router, reader = _install_interfaces(logged_in, monkeypatch=monkeypatch)
    day = TARGET_DAY
    later = day + timedelta(days=1)
    night = [_iso(day, 22 * 60 + 15, TZ), _iso(later, 8 * 60 + 30, TZ)]

    async def plan_next():
        router._payload = _valid_outline(later, TZ)
        async with session_scope() as session:
            result = await timeline.ensure_day_plan(
                session, actor_id=ACTOR, plan_day=later, now=FIXED_NOW, timezone=TZ,
                router=router, config_reader=reader,
            )
            assert result.state == "ready"

    if next_first:
        await plan_next()
    router._payload = json.dumps({**json.loads(_valid_outline(day, TZ)), "night": night})
    first = (await _post(logged_in, plan_day=day)).json()
    await _run_job(first["job_id"])
    planned = await _plan(day)
    assert planned.night, planned.last_error_code
    if not next_first:
        assert await _plan(later) is None
        await plan_next()

    async def read(d):
        response = await logged_in.client.get("/v1/life/timeline", params={"date": d.isoformat()})
        assert response.json()["state"] == "ready"
        return [s for s in response.json()["segments"] if s["anchor_kind"] == "sleep"]

    a, b = await read(day), await read(later)
    assert len(a) == len(b) == 2
    assert a[1]["continues_next_day"] and b[0]["continues_from_previous_day"]
    assert a[1]["segment_id"] == b[0]["segment_id"]
    assert datetime.fromisoformat(b[0]["end_at"]) == datetime.fromisoformat(night[1])
    async with session_scope() as session:
        view = await timeline.boundary_view(session, actor_id=ACTOR, now=datetime.fromisoformat(_iso(later, 60, TZ)))
        assert view.sleep and view.sleep.segment_id == b[0]["segment_id"]
        window = await night_window(session, actor_id=ACTOR, sleep_date=later)
        assert window.bed_at == datetime.fromisoformat(night[0]) and window.wake_at == datetime.fromisoformat(night[1])
    router._payload = json.dumps({"decision": "revise", "items": [], "reason": "",
                                  "night": [_iso(later, 70, TZ), _iso(later, 480, TZ)]})
    job = (await _post(logged_in, plan_day=day, force=True)).json()
    await _run_job(job["job_id"])
    receipt = (await logged_in.client.get("/v1/life/outline-jobs/" + job["job_id"])).json()
    assert receipt["reason_code"] == "revised", receipt
    a, b = await read(day), await read(later)
    assert len(a) == 1 and len(b) == 2
    assert datetime.fromisoformat(b[0]["start_at"]) == datetime.fromisoformat(_iso(later, 70, TZ))


@pytest.mark.parametrize("mode", ["open", "configured", "conflict"])
async def test_night_review_respects_settings_and_next_day(logged_in, monkeypatch, mode):  # noqa: F811
    from ling.domains.agenda import nights, timeline
    from ling.domains.dream.service import night_window

    if mode == "configured":
        await _seed_routine()  # Interpreting the same clock times as "no setting" would be wrong.
    router, reader = _install_interfaces(logged_in, monkeypatch=monkeypatch)
    day, later = TARGET_DAY, TARGET_DAY + timedelta(days=1)
    first = (await _post(logged_in, plan_day=day)).json()["job_id"]
    await _run_job(first)
    generated = (await logged_in.client.get(f"/v1/life/outline-jobs/{first}")).json()
    assert generated["state"] == "ready" and generated["revision"] == 1, generated
    router._payload = _valid_outline(later, TZ)
    async with session_scope() as db:
        initial = await timeline.ensure_day_plan(
            db, actor_id=ACTOR, plan_day=later, now=FIXED_NOW, timezone=TZ,
            router=router, config_reader=reader,
        )
        assert initial.state == "ready"
    # An overlapping wake time must reject even the otherwise legal new activity.
    router._payload = json.dumps({
        "decision": "revise", "reason": "",
        "items": [{"op": "reserve_time", "based_on": [], "kind": "leisure", "title": "看展览",
                   "window": [_iso(day, 960, TZ), _iso(day, 990, TZ)]}],
        "night": [_iso(day, 22 * 60, TZ), _iso(later, 570, TZ)] if mode == "conflict" else "open",
    })
    job = (await _post(logged_in, plan_day=day, force=True)).json()["job_id"]
    await _run_job(job)
    receipt = (await logged_in.client.get("/v1/life/outline-jobs/" + job)).json()
    changed = mode == "open"
    assert receipt["reason_code"] == ("revised" if changed else "invalid"), receipt
    assert (await _plan(day)).revision == 1 + int(changed)
    assert (await _plan(later)).revision == initial.revision + int(changed)
    assert any(s.title == "看展览" and s.status == "current" for s in await _leaves(day)) == changed
    async with session_scope() as db:
        wake = (await nights.windows(db, ACTOR, later, TZ)).wake_minute
        assert wake == (None if changed else 480)
        assert (await night_window(db, actor_id=ACTOR, sleep_date=later) is None) == changed
        for instant in [_iso(day, 23 * 60, TZ), _iso(later, 180, TZ)]:
            view = await timeline.boundary_view(db, actor_id=ACTOR, now=datetime.fromisoformat(instant))
            assert (view.sleep is None) == changed


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("interruption", ["permission", "rest", "pause"])
async def test_page_plan_rechecks_access_and_rest_during_call(
    logged_in, monkeypatch, review, interruption,  # noqa: F811
):
    from ling.infra.models import AgendaObservationControlRow, PresenceState, User

    router, _ = _install_interfaces(logged_in, monkeypatch=monkeypatch)
    day = TARGET_DAY
    if review:
        await _run_job((await _post(logged_in, plan_day=day)).json()["job_id"])
        router._payload = json.dumps({"decision": "revise", "items": [{
            "op": "reserve_time", "based_on": [], "kind": "leisure", "title": "看画",
            "window": [_iso(day, 960, TZ), _iso(day, 990, TZ)],
        }]})
    job = (await _post(logged_in, plan_day=day, force=review)).json()["job_id"]
    original = router.stream

    async def changed(*args, **kwargs):
        async with session_scope() as concurrent:
            if interruption == "permission":
                owner = await concurrent.scalar(select(User).where(User.role == "owner"))
                owner.disabled = True
            elif interruption == "rest":
                state = await concurrent.get(PresenceState, ACTOR)
                if not state:
                    state = PresenceState(actor_id=ACTOR, settled_at=FIXED_NOW)
                    concurrent.add(state)
                state.body = {"mode": "sleep", "generation": 1, "since": FIXED_NOW.isoformat(),
                              "until": (FIXED_NOW + timedelta(hours=8)).isoformat()}
            else:
                concurrent.add(AgendaObservationControlRow(actor_id=ACTOR, autonomous_paused=True, autonomous_epoch=1))
        async for chunk in original(*args, **kwargs):
            yield chunk

    monkeypatch.setattr(router, "stream", changed)
    await _run_job(job)
    assert router.calls == 1 + int(review)
    async with session_scope() as db:
        receipt = (await db.get_one(OutboxEvent, job)).payload["result"]
        assert receipt["state"] == "failed", receipt
        assert receipt["reason_code"] in {"stale", "stale_revision", "stale_observation"}
    assert (await _plan(day)).revision == int(review)


async def test_review_adds_a_next_step_between_meals_via_page_action(logged_in, monkeypatch):  # noqa: F811
    """Exercise the default observation protocol and inspect what actually reached life.plan."""
    router, _ = _install_interfaces(logged_in, monkeypatch=monkeypatch)
    day = TARGET_DAY
    original = router.stream
    inputs = []

    async def capture(*args, **kwargs):
        inputs.append("\n".join(m.content for m in kwargs["messages"]))
        async for chunk in original(*args, **kwargs):
            yield chunk

    monkeypatch.setattr(router, "stream", capture)

    def slot(kind, title, at):
        return {"op": "reserve_time", "kind": kind, "title": title, "based_on": [],
                "window": [_iso(day, at, TZ), _iso(day, at + 45, TZ)]}

    meals = [slot("meal", name, at) for at, name in [(480, "早餐"), (720, "午饭"), (1080, "晚饭")]]
    router._payload = json.dumps({"decision": "revise", "items": meals})
    await _run_job((await _post(logged_in, plan_day=day)).json()["job_id"])
    assert len(inputs) == 1 and "night=" in inputs[0] and "detail" in inputs[0]
    meals_before = {s.id for s in await _leaves(day) if s.kind == "meal"}
    assert len(meals_before) == 3
    response = (await logged_in.client.get("/v1/life/timeline")).json()
    display_tomorrow = date.fromisoformat(response["display_date"]) + timedelta(days=1)
    panel = (await logged_in.client.get("/v1/life/timeline", params={"date": display_tomorrow.isoformat()})).json()
    action = panel["action"]
    assert action["intent"] == "review" and action["plan_day"] == day.isoformat()
    router._payload = json.dumps({"decision": "revise", "items": [
        {**slot("leisure", "去桥边试着拍逆光", 960), "detail": "如果下雨就先挑一挑旧照片"},
    ]})
    request = dict(plan_day=action["plan_day"], intent=action["intent"], expected_revision=action["revision"],
                   expected_timezone=panel["actor_timezone"], request_id="one-more")
    url = "/v1/life/outline-jobs"
    job = (await logged_in.client.post(url, json=request)).json()
    assert job["state"] == "queued" and len(inputs) == 1
    await _run_job(job["job_id"])
    receipt = (await logged_in.client.get(url + "/" + job["job_id"])).json()
    assert receipt["reason_code"] == "revised", receipt
    assert len(inputs) == 2 and all(name in inputs[1] for name in ("早餐", "午饭", "晚饭"))
    refreshed = (await logged_in.client.get("/v1/life/timeline", params={"date": day.isoformat()})).json()
    assert meals_before <= {s["segment_id"] for s in refreshed["segments"]}
    assert [s["detail"] for s in refreshed["segments"] if s.get("detail")] == ["如果下雨就先挑一挑旧照片"]
    assert refreshed["unplanned"]["periods"]
