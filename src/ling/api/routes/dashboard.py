"""仪表盘按需返回首屏、详情或完整快照。

保留原有 core 与 details 分组。Web 通过 layout=overview 选择较小的首屏，
只取当前事实、主动联系候选和近期生活，日程与其余面板由同布局的详情补齐。

## 为什么是一个聚合接口

首屏要显示六七块数据（她此刻在干嘛、情绪、有没有想找你、最近记住什么、
关系、渠道通不通）。如果每块各发一个请求，首屏就会被最慢的那块拖住，
而且任何一块失败都会让整页变成错误页。

所以这里一次返回，并且**每块单独标状态**：某块查失败只影响它自己。

## 分段结构

```json
{
  "schema_version": "v1",
  "generated_at": "...",
  "timezone": "Asia/Shanghai",
  "sections": {
    "activity":   {"status": "ok|empty|unavailable", "as_of": "...", "data": {...}},
    ...
  }
}
```

`status` 三态的意义：

- `ok`：查到了且非空
- `empty`：查到了，但确实没有内容（"她此刻没有登记中的活动"）
- `unavailable`：查询失败或无权读取，明确拒绝时附上 reason=forbidden

**空数据和查询失败不能混在一起**：前者是事实，后者是故障。混在一起会让
"她没在做什么"和"读不到她在做什么"长得一模一样，而这两件事的处理方式完全不同。

`as_of` 是这块数据的采集时刻，前端据此标注"最近更新于"，不要写成"实时"。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import TypeAdapter
from sqlalchemy import select

from ling.api.deps import ConfigDep, CurrentAuth, DbSession, SettingsDep
from ling.api.routes.life_timeline import (
    OUTLINE_MAX_ITEMS,
    TEASER_MAX_ITEMS,
    ActorDayView,
    intent_horizon,
    intent_teaser_items,
    load_actor_day,
    select_today_outline,
    state_note,
    viewer_is_owner,
    visible_to,
)
from ling.api.routes.memory_graph import disable_memory_read_jit
from ling.contracts.dashboard import (
    CoreSections,
    DashboardResponse,
    DetailSections,
    FullSections,
    OverviewSections,
    RemainingSections,
)
from ling.contracts.errors import LingError
from ling.contracts.v1 import (
    ErrorCode,
    FallbackNotice,
    IntentTeaserOut,
    TimelineState,
    TodayOutlineOut,
)
from ling.domains.activity.service import ActivityService
from ling.domains.activity_phrasing import simulation_category
from ling.domains.affect.service import AffectService
from ling.domains.agenda.calendar import CALENDAR_SOURCE
from ling.domains.agenda.intents import IntentService
from ling.domains.agenda.service import AgendaService, local_day_bounds, local_today
from ling.domains.agenda.timeline import COMMITMENT_ANCHOR, display_day_for, plan_day_for
from ling.domains.fallback import (
    UPSTREAM_READ_BUDGET_SECONDS,
    DependencyState,
    DependencyValue,
    read_within_budget,
)
from ling.domains.goals.service import GoalsService
from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.memory.service import MemoryService
from ling.domains.phone.service import PhoneService, schedule_dependency
from ling.domains.presence.service import PresenceService, SceneView
from ling.domains.proactive.service import ProactivityService
from ling.domains.relationship.service import RelationshipService
from ling.infra.models import ActivityRow, AgendaPlanRow
from ling.kernel.calendar_lineage import CalendarLineage
from ling.logging_setup import emit_event
from ling.ports.config import LifePolicy
from ling.settings.service import published_life_policy
from ling.settings.user_preferences import owner_subject_id

logger = logging.getLogger("ling.api.dashboard")

router = APIRouter(tags=["dashboard"])

# 首屏读日程的预算。单独命名是为了**可测**（测试把它调小来验证超时回退），
# 也为了让"首屏最多等多久"这件事有一个能 grep 到的常量。
SCHEDULE_READ_BUDGET_SECONDS = UPSTREAM_READ_BUDGET_SECONDS

# 首屏探测渠道连通性的紧超时预算：外部或配置探测慢时快速降级，不拖慢整页总览。
CONNECTIVITY_PROBE_TIMEOUT_SECONDS = 1.2

# 首屏只需要摘要，不需要整页数据
MEMORY_LIMIT = 3
SECTION_OK = "ok"
SECTION_EMPTY = "empty"
SECTION_UNAVAILABLE = "unavailable"

# 取数和校验用同一份分组，单块的无效响应在进入整页序列化前就地隔离。
_PANEL_ADAPTERS: dict[str, TypeAdapter[Any]] = {
    key: TypeAdapter(field.rebuild_annotation()) for key, field in FullSections.model_fields.items()
}


def _section(status: str, data: Any = None) -> dict:
    return {
        "status": status,
        "as_of": datetime.now(UTC).isoformat(),
        "data": data,
    }


def _degraded_connectivity_channels() -> list[dict[str, Any]]:
    """渠道连通性探测超时时返回的降级摘要，保持与正常响应一致的渠道字段形状。"""
    reason = "渠道连通性探测超时，已降级返回，请稍后刷新重试"
    return [
        {
            "channel": scope,
            "configured": False,
            "reason": reason,
            "proactive_ready": False,
            "proactive_reason": reason,
            "degraded": True,
        }
        for scope in ("qqbot", "onebot")
    ]


def _fallback_payload(notice: dict[str, object]) -> dict[str, object]:
    """用契约模型把标记定型（形状只有一份，测试也照着它断言）。"""
    return FallbackNotice.model_validate(notice).model_dump(mode="json")


def _scene_note(scene: SceneView, reason: str | None) -> str:
    """总览只展示场景事实，模型使用的第二人称提示词不出接口。"""
    if scene.state == "unknown":
        return reason or "暂无有效场景"
    if scene.is_schedule_simulation:
        return "模拟活动进行中"
    label = {"chat": "聊天中", "focus": "专注中", "rest": "休息中", "errand": "外出办事"}
    return label.get(scene.state, "场景未知") + ("（模拟）" if scene.origin == "simulated" else "")


async def _guard(name: str, coro: Any, session: Any) -> dict:
    """跑一个片段的查询；失败只标记这一块，不影响整页。

    **失败后必须 rollback**：所有片段共用同一个请求级 session，一条失败的
    查询会让它进入"需要回滚"状态，后面每一块都会跟着报错——表面上像
    "每块都读不到"，实际只坏了一块（实测在部署实例上：记忆那块的失败把
    会话搞脏，于是模型绑定也被读成空）。
    """
    try:
        result = await coro
        _PANEL_ADAPTERS[name].validate_python(result)
        return result
    except Exception as exc:  # noqa: BLE001 - 单块失败不能拖垮首屏
        # 校验异常可能包含原始数据，只记录片段名和异常类型。
        logger.warning("仪表盘片段 %s 读取失败（%s）", name, type(exc).__name__)
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001 - 回滚都失败就交给上层的请求生命周期
            logger.warning("仪表盘片段 %s 回滚失败", name)
        unavailable = _section(SECTION_UNAVAILABLE)
        if (
            isinstance(exc, LingError) and exc.code == ErrorCode.forbidden
        ) or (
            isinstance(exc, (HTTPException, LingError)) and exc.status_code == 403
        ):
            unavailable["reason"] = "forbidden"
        return unavailable


@router.get("/dashboard", response_model=DashboardResponse, response_model_exclude_unset=True)
async def get_dashboard(
    request: Request,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
    config: ConfigDep,
    scope: Literal["all", "core", "details"] = "all",
    layout: Literal["overview"] | None = None,
) -> dict:
    actor_id = settings.actor_id
    subject_id = auth.user.subject_id
    allow_actor_private = auth.user.role == "owner"
    # "今天"按**用户配置的本地时区**算，而不是 UTC 或服务器时区：
    # 响应顶层的 `timezone` 已经是这个值，日程的日界必须与它一致，
    # 否则东八区 00:00-08:00 的"今天"会退回前一天。
    #
    # 时区**只从这里取**：`ling/settings/user_preferences.py`（DB 偏好 > env
    # > Asia/Shanghai）。原来这里 `or "UTC"`，于是设置里根本没有时区却按 UTC
    # 划日界——用户看到的"今天"和她的勿扰时段是两个时区算出来的。
    from ling.settings.user_preferences import load_user_timezone

    user_timezone, timezone_source = await load_user_timezone(
        session, subject_id=subject_id, env=settings.user_timezone
    )

    # 请求级共享查询缓存：同一轮总览里多个片段共用的查询只打一次库，
    # 同时保留惰性求值，让各片段继续享有 `_guard` 的故障隔离（单块失败不拖垮整页）。
    cached_actor_timezone: str | None = None
    cached_actor_day: DependencyValue[ActorDayView] | None = None
    snapshot_moment = datetime.now(UTC)
    cached_life_policy: LifePolicy | None = None
    cached_purge_open: bool | None = None
    cached_owner_subject_loaded = False
    cached_owner_subject: str | None = None
    member_lineage = CalendarLineage(session, actor_id, member_subject_id=subject_id, now=snapshot_moment)

    async def get_actor_timezone() -> str:
        nonlocal cached_actor_timezone
        if cached_actor_timezone is None:
            owner = await get_owner_subject()
            if owner == subject_id:
                cached_actor_timezone = user_timezone
            else:
                cached_actor_timezone, _ = await load_user_timezone(
                    session, subject_id=owner, env=settings.user_timezone
                )
        return cached_actor_timezone

    async def can_view_calendar() -> bool:
        return viewer_is_owner(
            role=auth.user.role,
            subject_id=subject_id,
            owner_subject=None if allow_actor_private else await get_owner_subject(),
        )

    async def visible_day(moment: datetime, timezone: str) -> ActorDayView:
        day = await load_actor_day(session, actor_id=actor_id, now=moment, actor_timezone=timezone)
        return await day.for_viewer(
            session, actor_id=actor_id, subject_id=subject_id, is_owner=await can_view_calendar(),
            now=moment, include_body=allow_actor_private,
        )

    async def get_actor_day() -> DependencyValue[ActorDayView]:
        # Share the bounded result (including timeout) across the outline and phone
        # cards. A post-hoc duration check cannot release the HTTP response.
        nonlocal cached_actor_day
        if cached_actor_day is None:
            actor_timezone = await get_actor_timezone()
            cached_actor_day = await read_within_budget(
                visible_day(snapshot_moment, actor_timezone),
                upstream="schedule",
                budget=SCHEDULE_READ_BUDGET_SECONDS,
            )
            if cached_actor_day.state is not DependencyState.ready:
                # SQL cancellation or failure may leave the shared transaction aborted.
                await session.rollback()
                logger.info("仪表盘日程读取降级：%s", cached_actor_day.reason)
        return cached_actor_day

    async def get_purge_open() -> bool:
        nonlocal cached_purge_open
        if cached_purge_open is None:
            cached_purge_open = await has_open_purge(session, subject_id=subject_id)
        return cached_purge_open

    async def get_owner_subject() -> str | None:
        nonlocal cached_owner_subject_loaded, cached_owner_subject
        if not cached_owner_subject_loaded:
            cached_owner_subject = await owner_subject_id(session)
            cached_owner_subject_loaded = True
        return cached_owner_subject

    async def activity() -> dict:
        current = await ActivityService(session, actor_id=actor_id).current(
            visibility=None if allow_actor_private else "public",
        )
        if current is None:
            return _section(SECTION_EMPTY)
        if not await can_view_calendar() and await member_lineage.activity(
            await session.get(ActivityRow, current.activity_id)
        ):
            return _section(SECTION_EMPTY)
        return _section(
            SECTION_OK,
            {
                "activity_id": current.activity_id,
                "kind": current.kind,
                "state": current.state,
                "place_id": current.place_id,
                # 来源必须带上：simulated（她自己的生活模拟）与 tool_receipt
                # （真实回执）在界面上不能长得一样
                "origin": current.origin,
                "started_at": current.started_at.isoformat()
                if current.started_at
                else None,
            },
        )

    async def affect() -> dict:
        view = await AffectService(session, actor_id=actor_id).current()
        return _section(
            SECTION_OK,
            {
                "emotion": view.emotion,
                "intensity": view.intensity,
                "cause": view.cause,
                "tone_hint": view.tone_hint(),
                "updated_at": view.updated_at.isoformat() if view.updated_at else None,
            },
        )

    async def proactive() -> dict:
        from ling.kernel.proactive.preview import pending_previews

        service = ProactivityService(session, actor_id=actor_id)
        pending = await pending_previews(session, service, subject_id, config, operator=allow_actor_private)

        # **不能写死 delivery_enabled**：原来写死 False，于是门控永远说
        # "当前渠道不支持主动投递"，无论渠道配得多完整都不可能主动联系。
        delivery_enabled = False
        gate_reason = "未探测渠道能力"
        try:
            from ling.capabilities.channels import proactive_connector_status

            connector, reason = proactive_connector_status(request.app)
            delivery_enabled = connector is not None
            gate_reason = reason or ""
        except Exception as exc:  # noqa: BLE001 - 探测失败按不可投递
            gate_reason = f"渠道探测失败（{type(exc).__name__}）"

        if not pending:
            return _section(SECTION_EMPTY, {"delivery_enabled": delivery_enabled,
                                            "gate_reason": gate_reason})
        top = pending[0]
        return _section(
            SECTION_OK,
            {
                "pending_count": len(pending),
                "delivery_enabled": delivery_enabled,
                "gate_reason": gate_reason,
                # 候选不是"已经联系过"，文案必须区分
                "top": {
                    "opportunity_id": top.opportunity_id,
                    "kind": top.kind,
                    "reason": top.reason,
                    "state": top.state,
                    # None = 还没生成（不是"生成了空的"），前端要能区分
                    "draft_text": top.draft_text if top.output_modality != "voice" else "",
                    "output_modality": top.output_modality,
                    "expires_at": top.expires_at.isoformat(),
                },
            },
        )

    async def memories() -> dict:
        await disable_memory_read_jit(session)
        rows = await MemoryService(session).list_memories(
            subject_id, limit=MEMORY_LIMIT
        )
        live = [r for r in rows if not r.retracted]
        if not live:
            return _section(SECTION_EMPTY)
        return _section(
            SECTION_OK,
            {
                "items": [
                    {
                        "memory_id": r.id,
                        "kind": r.kind,
                        "text": r.text,
                        "origin": r.origin,
                        "confidence": r.confidence,
                    }
                    for r in live
                ]
            },
        )

    async def relationship() -> dict:
        service = RelationshipService(session, actor_id=actor_id)
        view = await service.current(subject_id)
        if view is None:
            return _section(SECTION_EMPTY)
        return _section(
            SECTION_OK,
            {
                "familiarity": view.familiarity,
                "trust": view.trust,
                "boundaries": view.boundaries,
                "last_interaction_at": view.last_interaction_at.isoformat()
                if view.last_interaction_at
                else None,
            },
        )

    async def presence() -> dict:
        """社交负担与当前可见的生活场景。"""
        policy = cached_life_policy or await published_life_policy(session)
        service = PresenceService(session, actor_id=actor_id, policy=policy)
        view = await service.snapshot()
        # 场景（她此刻在做什么）是有有效期的：过期就是**不知道**，不是"还在做"。
        # 这里用 presence 域的默认回退（`unknown`），并把"这次是不是回退"标出来，
        # 免得前端把 unknown 读成"她闲着"。见 `domains/fallback.py`。
        raw = await service.scene()
        owner = await can_view_calendar()
        if not owner and await member_lineage.scene(raw):
            raw = SceneView("unknown", None, None, "unknown", None, expired=False)
        # A walk and an errand use the same attention state. Name the actual
        # activity only when both it and its schedule can be read here.
        name = None
        if raw.is_schedule_simulation:
            row = await session.get(ActivityRow, raw.activity_id)
            if row and row.actor_id == actor_id and (owner or row.visibility == "public"):
                name = simulation_category(row)
            if not name:
                raw = SceneView("unknown", None, None, "unknown", None, expired=False)
        scene, scene_input = service.resolve_scene(raw)
        notice = FallbackNotice.model_validate(scene_input.notice())
        from ling.kernel.sleep_context import sleep_note

        sleep_summary = await sleep_note(
            session, actor_id, snapshot_moment, timezone=await get_actor_timezone(), owner=True,
        ) if allow_actor_private else None
        return _section(
            SECTION_OK,
            {
                "availability": view.availability,
                "social_load": view.social_load,
                "sleep_summary": sleep_summary or None,
                "scene": {
                    "state": scene.state,
                    "expired": scene.expired,
                    "origin": scene.origin if scene.state != "unknown" else "unknown",
                    "note": _scene_note(scene, notice.reason),
                    **({"simulation_name": name, "valid_until": scene.valid_until}
                       if name and scene.is_schedule_simulation else {}),
                },
                "fallback": notice.model_dump(mode="json"),
                # 兼容旧客户端的字符串字段。可用性已有 availability，不能泄露表达提示。
                "describe": "",
                "describe_note": "",
            },
        )

    # 手工约定在日程生成前就存在。只去掉本次摘要确实已展示的同源约定，
    # 保留同名、同一时段的其他约定，以及摘要条数上限之外的约定。
    outlined_appointments: set[str] = set()

    async def agenda() -> dict:
        """今天的安排。日程、承诺、目标**分开**给，不许互相冒充。

        合成一个"今天要做什么"的列表会让人以为计划等于承诺：计划是她
        "打算"做的事（tentative 甚至可能变），承诺是她答应了对方的事。

        **"今天"的边界**：按配置的用户本地时区（``user_timezone``）取当地
        日历日 ``[00:00, 次日 00:00)``，只返回 ``start_at`` 落在当天的日程。
        此前这里直接取 ``upcoming()`` 的前 5 条、不加任何时间窗，于是过期
        日程会一直留在"今天的安排"里（TASK84 §4.3 实测 10-31 返回 10-30）。

        承诺默认只给仍待履行的 ``active``；``cancelled`` / ``undeliverable``
        等历史状态不再混进来（见 ``GoalsService.list_commitments``）。

        响应里计划仍带 ``start_at``（ISO-8601、UTC 偏移）：前端用它显示
        日期并做"不是今天"的第二道兜底，字段名与语义都保持不变。
        """
        service = AgendaService(session, actor_id=actor_id)
        today = local_today(user_timezone)
        plans = await service.upcoming(limit=5, on_date=today, timezone=user_timezone)
        goals_service = GoalsService(session, actor_id=actor_id)
        commitments = await goals_service.list_commitments(subject_id)
        goals = await goals_service.list_goals(state="active") if allow_actor_private else []

        appointments = []
        if await can_view_calendar():
            moment = snapshot_moment
            _, end = local_day_bounds(display_day_for(moment, user_timezone), user_timezone)
            stmt = select(AgendaPlanRow).where(
                AgendaPlanRow.actor_id == actor_id,
                AgendaPlanRow.calendar_title.is_not(None),
                AgendaPlanRow.commitment_level == "confirmed",
                AgendaPlanRow.state.in_(("planned", "active")),
                AgendaPlanRow.start_at < end,
                AgendaPlanRow.end_at > moment,
                AgendaPlanRow.id.not_in(outlined_appointments),
            ).order_by(AgendaPlanRow.start_at, AgendaPlanRow.id).limit(5)
            async with asyncio.timeout(SCHEDULE_READ_BUDGET_SECONDS):
                appointments = [
                    {
                        "plan_id": row.id,
                        "title": row.calendar_title,
                        "start_at": row.start_at.isoformat(),
                        "end_at": row.end_at.isoformat(),
                    }
                    for row in await session.scalars(stmt)
                ]

        if not plans and not appointments and not commitments and not goals:
            return _section(SECTION_EMPTY)
        return _section(
            SECTION_OK,
            {
                "appointments": appointments,
                "plans": [
                    {
                        "plan_id": v.plan_id,
                        "title": v.title,
                        "start_at": v.start_at.isoformat(),
                        "end_at": v.end_at.isoformat(),
                        "commitment_level": v.commitment_level,
                        "state": v.state,
                    }
                    for v in plans
                ],
                "commitments": [
                    {
                        "commitment_id": c.commitment_id,
                        "text": c.text,
                        "due_at": c.due_at.isoformat(),
                        "duration_minutes": c.duration_minutes,
                        "state": c.state,
                    }
                    for c in commitments[:5]
                ],
                "goals": [
                    {"goal_id": g.goal_id, "title": g.title, "state": g.state}
                    for g in goals[:5]
                ],
            },
        )

    async def today_outline() -> dict:
        """「今天她可能做什么」：时间轴上的 2–3 条摘要。

        与旧的 ``agenda`` **并列、互不改义**：``agenda`` 是"最多几件小事"
        （计划/承诺/目标），这里回答的是"她这一天的时间轴现在到哪儿了"。

        ## 为什么不是"当前活动"

        `activity` 那块说的是**已发生**的模拟活动进程；这块说的是**计划**。
        两者可以同时为空、也可以互相矛盾（计划 14:00 看书，实际在聊天），
        所以必须分开显示——把计划时段说成"正在做"是本项目明令禁止的
        事实伪造（设计 §1）。``relation`` 字段（now/next/anchor）就是这个
        区分的载体：``next`` 是"可能"，不是"在做"。

        ## 为什么给两个日期

        ``display_date`` 是**你**的今天（展示时区），``plan_day`` 是**她**的
        今天（角色规范时区）。两套时区不同时它们可以不是同一天，前端不许
        用浏览器本地时区再算一次。
        """
        moment = snapshot_moment
        actor_timezone = await get_actor_timezone()
        read = await get_actor_day()
        view = read.value
        if read.state is not DependencyState.ready or view is None:
            return _section(SECTION_UNAVAILABLE)
        items = select_today_outline(
            view.segments, now=moment, limit=OUTLINE_MAX_ITEMS, rest_periods=view.rest_periods,
        )
        data = TodayOutlineOut(
            state=view.state,
            display_date=display_day_for(moment, user_timezone),
            display_timezone=user_timezone,
            plan_day=view.plan_day,
            actor_timezone=actor_timezone,
            items=list(items),
            note=state_note(view.state),
        )
        shown = {item.segment_id for item in items}
        outlined_appointments.update(
            ref.removeprefix("agenda_plan:")
            for row in view.segments
            if row.id in shown and row.anchor_kind == COMMITMENT_ANCHOR
            for ref in row.source_event_ids or ()
            if isinstance(ref, str) and ref.startswith("agenda_plan:")
        )
        status = SECTION_EMPTY if not items else SECTION_OK
        if not items and view.state is not TimelineState.empty:
            # 有计划行却没有可展示的段（还没排、或全被替代）：这不是"没安排"，
            # 而是"今天暂时没什么特别安排"——状态由 data.state 说清。
            status = SECTION_OK
        return _section(status, data.model_dump(mode="json"))

    async def intent_teaser() -> dict:
        """未来意向的 1–2 条预告，独立于具体日期的生成状态。

        为什么只给有来源的：``schedule_intentions`` 里 ``proposed`` 是模型猜的
        候选；把没有来源的候选放到首屏，等于把"可能"包装成"安排"。这里只取
        `source_ref` 非空的条目，并把 ``source_kind`` 一起给出，用户能看出
        是谁提的。
        """
        moment = snapshot_moment
        actor_timezone = await get_actor_timezone()
        plan_day = plan_day_for(moment, actor_timezone)
        start_day, end_day = intent_horizon(plan_day)
        is_owner = await can_view_calendar()
        views = await IntentService(session, actor_id=actor_id).list_active(
            start_day=start_day, end_day=end_day,
        )
        visible = [
            view for view in views
            if visible_to(view.visibility, is_owner=is_owner)
            and (is_owner or not view.source_ref.startswith(f"{CALENDAR_SOURCE}:"))
        ]
        items = intent_teaser_items(visible, limit=TEASER_MAX_ITEMS)
        data = IntentTeaserOut(items=list(items))
        return _section(SECTION_OK if items else SECTION_EMPTY, data.model_dump(mode="json"))

    async def timeline() -> dict:
        """Use the same evidence and reader checks as the memory library."""
        if await get_purge_open():
            return _section(SECTION_EMPTY)
        service = SelfTimelineService(session, actor_id=actor_id)
        events = await service.library_records(
            allow_actor_private=allow_actor_private, since=snapshot_moment - timedelta(days=3),
            limit=5,
        )
        if not events:
            return _section(SECTION_EMPTY)
        return _section(
            SECTION_OK,
            {
                "items": [
                    {
                        "experience_id": e.id,
                        "kind": e.kind,
                        "summary": e.summary,
                        "origin": e.origin,
                        "occurred_at": e.occurred_at.isoformat(),
                    }
                    for e, _ in events
                ]
            },
        )

    async def connectivity() -> dict:
        from ling.capabilities.channels import channel_connectivity

        # 让分段 guard 报出读取失败，不能把它误报成「未配置模型」。
        # 先读本地模型绑定，避免外部/慢速渠道探测超时时顺带丢掉 bound_model_roles。
        nonlocal cached_life_policy
        effective = await config.effective()
        cached_life_policy = effective.life
        bound = [name for name, binding in effective.profiles.items() if binding.provider_id]

        try:
            channels = await asyncio.wait_for(
                channel_connectivity(session, settings=settings, app=request.app),
                timeout=CONNECTIVITY_PROBE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "仪表盘渠道连通性探测超时（>%.2fs），返回降级摘要",
                CONNECTIVITY_PROBE_TIMEOUT_SECONDS,
            )
            try:
                await session.rollback()
            except Exception:  # noqa: BLE001 - 取消后回滚失败不影响降级返回
                logger.warning("仪表盘渠道连通性超时后回滚失败")
            return _section(
                SECTION_OK,
                {
                    "channels": _degraded_connectivity_channels(),
                    "bound_model_roles": sorted(bound),
                    "degraded": True,
                },
            )

        return _section(
            SECTION_OK,
            {"channels": channels, "bound_model_roles": sorted(bound)},
        )

    async def phone() -> dict:
        """她此刻跟手机的关系（在不在看、看什么、下次什么时候看）。

        为什么要单列一块：她的状态不只是"在做什么活动"，还有一层更日常的
        ——**她是不是正在低头看手机**。真人一天解锁几十上百次，那段"在忙别的"
        的时间里她不回消息，不是因为不想理人。把这件事显式画出来，用户才不会
        把"没秒回"读成"装死"。

        空态与故障必须分开：从没看过手机（没有记录）是**事实**，返回 empty；
        读取出错由 `_guard` 标成 unavailable。两者在界面上长得不一样。
        """
        from ling.kernel.attention_state import AttentionNow, current_attention

        service = PhoneService(session, actor_id=actor_id)
        view = await service.current()
        # 只有主人可用完整占用推算间隔。其他受众仅从可见计划推算，空态也一样。
        schedule = await get_actor_day()
        dependency = schedule_dependency(schedule.value, now=snapshot_moment)
        if schedule.state is not DependencyState.ready:
            dependency = DependencyValue(
                state=schedule.state, upstream="schedule", reason=schedule.reason,
            )
        is_owner = await can_view_calendar()
        attention = await current_attention(session, actor_id, snapshot_moment) if is_owner else AttentionNow()
        interval = attention.phone_interval(service, dependency)
        fallback = _fallback_payload(interval.notice())
        # 已登记的下一次时间可能由私密日程推导，手机状态表不存该决定的来源。
        # 非主人只能看到按自己可见时段推算的间隔，空态也不能透露是否存在私密排程。
        next_look_at = view.next_look_at if is_owner else None
        never_looked = (
            view.last_looked_at is None
            and next_look_at is None
            and view.watching_since is None
        )
        if never_looked:
            # 从没看过手机是**事实**（empty），但"下次该隔多久"是**参数**：
            # 它照样有值（默认节奏或日程给的），不该跟着状态一起消失——
            # 否则用户在最常见的空态里反而看不到回退说明。
            # **不放 `state`**：从没看过就是"没有状态"，编一个 idle 会把
            # "她没拿过手机"说成"她此刻闲置"。只放参数与它的来源。
            data: dict[str, object] = {
                "next_look_interval_minutes": interval.minutes,
                "fallback": fallback,
            }
            return _section(SECTION_EMPTY, data)
        return _section(
            SECTION_OK,
            {
                "state": view.state,
                # 上游给出的节奏（或本域默认值）与它的来源。**这是参数，不是事实**：
                # 它只说"她大概多久看一眼手机"，不说她此刻在做什么。
                "next_look_interval_minutes": interval.minutes,
                "fallback": fallback,
                "watching_app": view.watching_app,
                "watching_since": (
                    view.watching_since.isoformat() if view.watching_since else None
                ),
                "last_looked_at": (
                    view.last_looked_at.isoformat() if view.last_looked_at else None
                ),
                "next_look_at": next_look_at.isoformat() if next_look_at else None,
                "last_result": view.last_result if is_owner else None,
                # **不**投影 `last_context`：它是 128 字符的自由文本，可能是
                # "群里在聊……" 这类会带出聊天内容的东西。首屏只需要知道
                # "她在看/看什么 app/下次什么时候看"，不需要那一段。
            },
        )

    def _iso_or_none(value: object) -> str | None:
        """把可选的时间戳转成 ISO 串；不是 datetime 就返回 None。

        槽位那一层返回的是 `dict[str, object]`（它不该依赖本文件的类型），
        所以这里必须自己收窄——直接 `.isoformat()` 会在 mypy 上炸，
        也会在"槽位返回了别的形状"时抛 AttributeError 把整页拖垮。
        """
        from datetime import datetime as _dt

        return value.isoformat() if isinstance(value, _dt) else None

    async def media() -> dict:
        """她此刻是不是正在看/刷媒体（全局唯一槽位）。

        ## 为什么单独一块，不塞进 `phone`

        用户原话：「他在忙，可以给他变成他的真实活动状态，放到"正在看手机"
        那里，显示当前的状态」。

        「正在看手机」讲的是**手机**这件事（解锁、刷 app、放下）；
        「正在看视频/刷流」讲的是**媒体注意力**。两者可以同时成立，也常常
        不同时成立——她完全可能在看 B 站而根本没在"看手机"。把后者塞进前者，
        就会把"她在看手机"这个具体事实，变成"她可能在做任何耗时的媒体动作"
        这样一句更弱、更含糊的话。

        所以并列成一块：`phone` 说手机，`media` 说媒体。界面上可以连着渲染，
        但语义不混。

        ## 受众：别的会话只能知道"忙"，不能知道"在看什么"

        槽位是全局的，但**细节不能跨会话泄漏**。当前观看若发生在别人窗口，
        本窗口只该知道"她此刻正忙着媒体动作"——不该知道她在看哪个视频、
        谁的窗口、哪个 subject。这与记忆的受众边界是同一条原则。

        自己的窗口则可以看到完整信息（在做什么、从什么时候开始）。
        """
        from ling.domains.media import slot as slot_mod

        holder = await slot_mod.current_holder(session)
        if holder is None:
            # 没有有效占用就是**没有这件事**，不编一个 idle 状态出来。
            return _section(SECTION_EMPTY, {})
        # 首屏是**全局**视图，不属于任何单个窗口，所以判据只能是主体：
        # 观看发生在"我这个人"的某个窗口里 → 可以说细节；发生在别人那里 →
        # 只能说"她正忙着"。**不投影 `window_id`**：窗口 id 本身就是别人的
        # 会话标识，透出去等于告诉用户"她在跟谁说话"。
        same_subject = str(holder.get("subject_id") or "") == str(subject_id)
        data: dict[str, object] = {
            "kind": holder.get("kind") if same_subject or allow_actor_private else "busy",
            "started_at": _iso_or_none(holder.get("started_at")) if same_subject else None,
            # 是否发生在"我这个人"的会话里：前端据此决定能不能说
            # "她正在看那个视频"。false 时只能说"她正忙着"。
            "in_my_session": same_subject,
        }
        if same_subject:
            data["activity_id"] = holder.get("activity_id")
        return _section(SECTION_OK, data)

    selected = FullSections.model_fields
    if scope == "core":
        selected = (OverviewSections if layout == "overview" else CoreSections).model_fields
    elif scope == "details":
        selected = (RemainingSections if layout == "overview" else DetailSections).model_fields
    readers = {
        "activity": activity,
        "affect": affect,
        "proactive": proactive,
        "memories": memories,
        "relationship": relationship,
        # 同时请求这两块时，复用已读的配置快照。
        "connectivity": connectivity,
        "presence": presence,
        # 服务共享同一份时段快照，agenda 按摘要展示过的约定来源去重。
        "today_outline": today_outline,
        "phone": phone,
        "agenda": agenda,
        "intent_teaser": intent_teaser,
        "timeline": timeline,
        "media": media,
    }
    sections = {}
    timings = {}
    for name, read in readers.items():
        if name not in selected:
            continue
        started = time.perf_counter()
        sections[name] = await _guard(name, read(), session)
        timings[name] = round((time.perf_counter() - started) * 1000, 2)
    # The access log intentionally omits query strings. Only report this
    # validated scope and fixed section names, never the underlying records.
    emit_event(
        logger, logging.INFO, event_name="dashboard_sections_read",
        message="总览分区读取完成", attributes={"scope": scope, "section_ms": timings},
    )

    return {
        "schema_version": "v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "timezone": user_timezone,
        # 这个时区是用户自己设的、环境变量给的，还是默认值？界面上的
        # "今天"就按它算，用户有权知道它从哪来（分不清时就以为是自己的设置）。
        "timezone_source": timezone_source.value,
        "sections": sections,
        **({"scope": scope} if scope != "all" else {}),
        **({"layout": layout} if scope != "all" and layout else {}),
    }
