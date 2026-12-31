"""只读生活时间轴：`GET /v1/life/timeline`（设计 §7、§9 阶段 5）。

## 这个端点只读

不建表、不落行、不触发模型：它把**已经存在**的 `day_plans` /
`schedule_segments` / `schedule_intentions` / `activities` / `scene_commits` /
`dream_reports` 投影成一份可解释的视图。写入方仍然是 `AgendaService` /
`ActivityService` / `DreamService`，这里一个 `add()` 都没有。

## 三个容易做错的地方，这里各自单独处理

### 1) 双时区：展示日按**用户**，计划日按**角色**

`display_*` 用当前登录者的有效时区（`settings/user_preferences.py` 的
`load_user_timezone`：DB 偏好 > env > `Asia/Shanghai`），`plan_*` 与
`actor_timezone` 用角色规范时区（owner subject 的同一套解析）。
**时区一律服务端解析**：前端不许用浏览器本地时区再判一次"今天"，
否则同一个请求在两台机器上会落到两个日期。

### 2) 裁剪：按**相交**取段，按相交区间裁剪

段表里存的是 UTC 瞬时区间。展示日窗口通常与计划日窗口对齐，但两套时区
不同、或段跨过午夜时就不对齐——所以查询条件是 `start_at < window_end AND
end_at > window_start`（相交），**不是**"按 start_at 归到某一天"。跨午夜的段
在两天各自被裁剪，并用 `continues_from_previous_day` / `continues_next_day`
说明"还有另一半"。父子段都返回，前端才能折叠层级。

### 3) 计划不是事实

`segments` 是"打算/可能"，`facts` 是 `activities` 里已发生的进程。计划时段
到点结束**不会**把段改名成"已做"——那需要非 `clock_only` 的完成证据，属于
事实层，写在 `facts` 里（含 `evidence_kind`）。两层字段不共用，别合并。

## 受众裁决

库里 `visibility='actor_private'` 的段/活动/意向与梦只对 owner 返回正文：
非 owner 不接收正文、计数、私有计划版本、空档或记录存在性。`visibility` 为 `NULL` 的旧段
**不猜**来源，按可见处理（与 `ScheduleSegmentRow.visibility` 的注释一致）。

## 四态可区分

`state` 的取值见 :class:`ling.contracts.v1.TimelineState`：`empty`（没有计划行）/
`degraded`（规则兜底）/ `failed`（生成失败，带 `last_error_code`）/
`unavailable`（读取出错）。**不要**把它们压成"没有安排"——这四种的下一步
完全不同（等生成 / 接受兜底 / 查原因码 / 查故障）。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.api.deps import ConfigDep, CurrentAuth, DbSession, RouterDep, SettingsDep
from ling.api.errors import LingError
from ling.api.timeline_rest import RestPeriods, load_body_actions, load_rest_periods
from ling.contracts.v1 import (
    DayIntentSummary,
    DreamCard,
    ErrorCode,
    IntentTeaserItem,
    LifeTimelineFact,
    LifeTimelineOut,
    LifeTimelineSegment,
    LifeTimelineUnplanned,
    LifeTimelineUnplannedPeriod,
    OutlineRelation,
    ScheduleAction,
    TimelineState,
    TodayOutlineItem,
    VideoActivityLink,
)
from ling.domains.activity_phrasing import simulation_category
from ling.domains.agenda import revisit
from ling.domains.agenda.calendar import CALENDAR_SOURCE, calendar_source_refs
from ling.domains.agenda.contacts import contact_cue, fixed_contact_window
from ling.domains.agenda.day_context import read_day_heading
from ling.domains.agenda.intents import IntentService, IntentView
from ling.domains.agenda.original_expression import invitation_need, opportunity_source
from ling.domains.agenda.state_replan import (
    edit_future_segment,
    editable_branches,
    ordinary_segment,
)
from ling.domains.agenda.timeline import (
    COMMITMENT_ANCHOR,
    SLEEP_ANCHOR,
    display_day_for,
    display_day_window,
    effective_occurrence,
    outline_due_at,
    plan_day_for,
    plan_day_window,
)
from ling.domains.evidence import activity_evidence_kind
from ling.domains.evidence_kinds import schedule_outcome, schedule_sources
from ling.domains.identity.service import normalize_display_name
from ling.domains.presence.service import PresenceService
from ling.domains.proactive.sources import REASON_SCHEDULE_CONTACT
from ling.infra.agenda_source_refs import stale_schedule_observations
from ling.infra.models import (
    ActivityRow,
    DayPlanRow,
    DesktopTaskRow,
    DreamReportRow,
    IntentRow,
    OutboxEvent,
    PresenceState,
    ProactiveOpportunity,
    ScheduleSegmentRow,
    WorkEvent,
    WorkRow,
)
from ling.kernel.schedule_visibility import (
    excluded_commitments,
    private_calendar_ids,
    private_segment_ids,
    visible_segments,
    visible_to,
)
from ling.kernel.scheduled_contact import original_contact_basis_available, planned_target
from ling.settings.user_preferences import load_user_timezone, owner_subject_id

logger = logging.getLogger("ling.api.life_timeline")

router = APIRouter(tags=["life"])

#: 展望窗口：角色计划日 D+1 … D+7（设计 §3A）。窗口与日程的生成状态无关。
INTENT_HORIZON_DAYS = 7

#: 仪表盘摘要最多几条（设计 §7「2–3 条最有信息量的」：当前段 + 下一条 + 锚点）。
OUTLINE_MAX_ITEMS = 3
#: 意向预告：最多 2 条。
TEASER_MAX_ITEMS = 2

#: 事实层只取"真的发生过"的活动状态。`proposed` 还没发生，`cancelled` 是撤销。
FACT_STATES: tuple[str, ...] = ("running", "paused", "completed", "failed")
#: 单次请求最多返回多少条事实（一天里正常不会有这么多活动）。
FACTS_LIMIT = 50

#: 观众可见性：非 owner 看不到 `actor_private` 的正文。
PRIVATE_VISIBILITY = "actor_private"

# 给人看的状态说明（纯文本，前端直接进 JSX）。
NOTE_EMPTY = "这一天还没有安排"
NOTE_PENDING = "这一天的安排还没生成"
NOTE_DEGRADED = "这一天的安排来自规则兜底"
NOTE_FAILED = "这一天的安排生成失败"
NOTE_UNAVAILABLE = "暂时无法读取时间轴"
NOTE_DREAM_RESTRICTED = "梦是角色私有内容，你看不到正文"

REASON_EXPLANATIONS = {
    "model_unavailable": "请到模型设置检查「生活规划」跟随的模型，或为它单独指定可用的模型。",
    "model_timeout": "生成日程时模型请求超时。",
    "model_error": "生成日程时模型调用发生错误。",
    "outline_invalid": "模型生成的日程未通过校验。",
    "agenda_observation_incomplete": "她还缺少作安排所需的信息，已保留确定的约定。",
    "observation_budget_exhausted": "这次无法完整读到必要信息，已保留确定的约定。",
    "budget_exhausted": "上次规划未完成，可以重新尝试。",
    "degraded_late": "计划日已经开始，系统只补排了确定的安排。",
    "needs_review": "部分安排存在冲突，需要检查。",
    "sleep_boundary_conflict": "跨日睡眠时段存在冲突，需要检查。",
    "stale_revision": "另一次修改先完成了，这次生成未提交。",
    "lease_busy": "已有日程生成任务正在进行。",
}
REVIEW_REASONS = frozenset({"needs_review", "sleep_boundary_conflict"})


# ---------------------------------------------------------------- 纯函数
#
# 这一段不碰数据库、不读全局：裁剪、双时区换算、摘要选条都直接打表
# （tests/unit/test_life_timeline.py）。


def _aware(moment: datetime) -> datetime:
    """统一成 UTC aware；naive 输入按 UTC 解释（与 agenda.timeline 同规则）。"""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def clip_to_window(
    start_at: datetime,
    end_at: datetime,
    window_start: datetime,
    window_end: datetime,
) -> tuple[datetime, datetime] | None:
    """把 ``[start_at, end_at)`` 裁到窗口内；完全不相交返回 ``None``。

    返回的是**相交区间**，不是段的真实起止：跨午夜的段在两天各自得到不同的
    裁剪结果，前端不要把裁剪值当成"她 00:00 才开始做这件事"。
    """
    start = max(_aware(start_at), _aware(window_start))
    end = min(_aware(end_at), _aware(window_end))
    if start >= end:
        return None
    return start, end


def continues_flags(
    start_at: datetime, end_at: datetime, window_start: datetime, window_end: datetime
) -> tuple[bool, bool]:
    """``(continues_from_previous_day, continues_next_day)``。

    判据是**真实区间**与窗口比较（不是裁剪后的值）：裁剪后两端必然落在窗口内，
    拿它比永远得到 False。
    """
    return _aware(start_at) < _aware(window_start), _aware(end_at) > _aware(window_end)


def viewer_is_owner(
    *, role: str, subject_id: str, owner_subject: str | None
) -> bool:
    """当前登录者是不是这个角色的主人。

    两条判据都要认：``role=owner`` 的账号，以及绑在 owner subject 上的账号
    ——个人部署里"同一个人"可能有两个登录名，隐私判断该按人（subject）而不是
    按账号名。两条都不满足才算非 owner。
    """
    if str(role) == "owner":
        return True
    return owner_subject is not None and str(subject_id) == str(owner_subject)


@dataclass(frozen=True)
class DualWindow:
    """展示日窗口与角色计划日窗口（两套时区各自换算成 UTC 瞬时）。"""

    display_date: date
    display_timezone: str
    display_start_at: datetime
    display_end_at: datetime
    plan_day: date
    plan_start_at: datetime
    plan_end_at: datetime


def resolve_dual_window(
    display_day: date, display_timezone: str, actor_timezone: str
) -> DualWindow:
    """把"用户看到的这一天"换算成两套 UTC 半开区间。

    - 展示窗口：``[D 00:00, D+1 00:00)`` 在**用户**时区；
    - 计划日：包含展示窗口**起点**的那个**角色**计划日（`plan_day_for`），
      窗口同样是角色本地午夜到午夜。

    两套时区不同时这两个窗口可以只部分重叠，甚至落在不同的日期上——这正是
    "用户看到的今天"与"她的今天"必须分开返回的原因，不是数据错误。
    DST 的 23/25 小时由 `display_day_window` / `plan_day_window` 处理（本地墙钟
    组合再转 UTC，不做 ``+24h`` 算术）。
    """
    display_start, display_end = display_day_window(display_day, display_timezone)
    plan_day = plan_day_for(display_start, actor_timezone)
    plan_start, plan_end = plan_day_window(plan_day, actor_timezone)
    return DualWindow(
        display_date=display_day,
        display_timezone=display_timezone,
        display_start_at=display_start,
        display_end_at=display_end,
        plan_day=plan_day,
        plan_start_at=plan_start,
        plan_end_at=plan_end,
    )


def derive_state(plan: DayPlanRow | None) -> TimelineState:
    """把计划行投影成对外状态（四态 + ready/pending）。

    ``failed`` 的定义是"这一版**没生成出来**"：行还在 `pending`（没有被任何
    版本提交过），但已经记下了失败原因码。`degraded` 不算失败——规则兜底
    **成功**了，内容可读，只是来源是 rule 而不是模型；原因码照样放
    `last_error_code` 里供界面标"降级/待复核"。
    """
    if plan is None:
        return TimelineState.empty
    state = str(plan.state)
    if state == "degraded":
        return TimelineState.degraded
    if state == "ready":
        return TimelineState.ready
    # 剩下的只可能是 pending：有原因码 = 生成失败，没有 = 还没到期/还没跑。
    if str(plan.last_error_code or "").strip():
        return TimelineState.failed
    return TimelineState.pending


@dataclass(frozen=True)
class SegmentProjection:
    """一次段投影的结果（当前段 + 被隐藏数 + 已替代数）。"""

    segments: tuple[LifeTimelineSegment, ...] = ()
    hidden_count: int = 0
    superseded_count: int = 0


def _segment_title(row: ScheduleSegmentRow, now: datetime | None) -> str:
    # 只有系统生成的睡眠时段使用相对时态。保留角色或用户写的原文。
    if (
        now is not None and row.anchor_kind == SLEEP_ANCHOR
        and row.title in ("预计休息", "预计睡眠") and getattr(row, "source", "") != "user"
        and _aware(row.start_at) <= _aware(now)
    ):
        return "休息时段"
    return str(row.title)


def project_segments(
    rows: Sequence[tuple[ScheduleSegmentRow, date]],
    *,
    window_start: datetime,
    window_end: datetime,
    is_owner: bool,
    contact_titles: dict[str, str] | None = None,
    now: datetime | None = None,
    rest_periods: RestPeriods | None = None,
) -> SegmentProjection:
    """裁剪、过滤受众、算出 ``continues_*``；当前段与已替代段分开计数。

    ``rows`` 是 ``(段行, 该段所属计划日)``：计划日由 join 拿到，不从
    `start_at` 反推（两套时区不一时反推会算错日期）。
    """
    visible: list[LifeTimelineSegment] = []
    hidden = 0
    superseded = 0
    # Hidden calendar records (including any child drafts) do not increase
    # either the hidden-content count or the historical revision count.
    segments = [row for row, _day in rows]
    private_calendar = private_calendar_ids(segments)
    private = private_segment_ids(segments) if not is_owner else set()
    for row, plan_day in rows:
        if not is_owner and row.id in private_calendar:
            continue
        clipped = clip_to_window(
            row.start_at, row.end_at, window_start, window_end
        )
        if clipped is None:
            continue
        if row.id in private:
            # 私有段：当前段计入"存在私有内容"，历史段既不返回也不计数
            # （它已经不是可见时间轴的一部分，多算一个数字只会误导）。
            if str(row.status) == "current":
                hidden += 1
            continue
        if str(row.status) != "current":
            # 已替代的段不进时间轴（会与当前段在时间上重叠），只计数：
            # 前端据此标"计划改动过"，而不是把两版都画出来。
            superseded += 1
            continue
        from_previous, to_next = continues_flags(
            row.start_at, row.end_at, window_start, window_end
        )
        title = _segment_title(row, now)
        visible.append(
            LifeTimelineSegment(
                segment_id=row.id,
                plan_id=row.plan_id,
                plan_day=plan_day,
                parent_id=row.parent_id,
                managed_by=(
                    "calendar" if row.id in private_calendar else "contact" if contact_cue(row) else None
                ) if is_owner else None,
                layer=row.layer,
                is_leaf=bool(row.is_leaf),
                status=str(row.status),
                revision=int(row.revision_created or 0) if is_owner else 0,
                source=str(row.source),
                anchor_kind=str(row.anchor_kind or ""),
                commitment_level=str(row.commitment_level),
                place_id=row.place_id,
                title=contact_titles.get(row.id, title) if is_owner and contact_titles else title,
                rest_periods=(rest_periods or {}).get(row.id, []) if is_owner else [],
                detail=row.detail if is_owner and row.id not in (contact_titles or {}) else None,
                start_at=_aware(row.start_at),
                end_at=_aware(row.end_at),
                display_start_at=clipped[0],
                display_end_at=clipped[1],
                continues_from_previous_day=from_previous,
                continues_next_day=to_next,
            )
        )
    ids = {item.segment_id for item in visible}
    visible = [
        item.model_copy(update={"parent_id": None}) if item.parent_id and item.parent_id not in ids else item
        for item in visible
    ]
    visible.sort(key=lambda s: (s.display_start_at, s.display_end_at, s.segment_id))
    return SegmentProjection(
        segments=tuple(visible),
        hidden_count=hidden,
        superseded_count=superseded,
    )


def is_confirmed_anchor(segment: object) -> bool:
    """这一条段是不是"已确认的不可移动锚点"。

    `anchor_kind='commitment'` 来自已确认约定/周期规则；`commitment_level=
    confirmed` 的可变段也算（用户拍板过）。**预计睡眠不算**——它只是"预计休息
    窗"，不能当承诺展示（设计 §2）。
    """
    anchor_kind = str(getattr(segment, "anchor_kind", "") or "")
    if anchor_kind == COMMITMENT_ANCHOR:
        return True
    return anchor_kind == "" and str(getattr(segment, "commitment_level", "")) == "confirmed"


def select_today_outline(
    segments: Sequence[ScheduleSegmentRow],
    *,
    now: datetime,
    limit: int = OUTLINE_MAX_ITEMS,
    rest_periods: RestPeriods | None = None,
) -> tuple[TodayOutlineItem, ...]:
    """从**角色当天**的段里挑 2–3 条最有信息量的摘要（当前段 + 下一条 + 锚点）。

    选条是确定性的代码规则，不是模型判断（设计 §7：仪表盘只做投影）：

    1. ``now``：覆盖此刻的叶段或固定时段（正在进行的计划）。没有就是没有——不拿
       最近结束的那条冒充"正在做"；
    2. ``next``：此刻之后最近开始、且**不是**已确认锚点的叶段或预计睡眠（"接下来可能
       做什么"）；
    3. ``anchor``：此刻之后最近的已确认锚点（见 :func:`is_confirmed_anchor`）。

    ``next`` 与 ``anchor`` 分开选，而不是先到先得：一条已确认约定既是最早的
    未来段、又是唯一的硬锚点，若只按时间取，``anchor`` 永远被去重掉——
    界面上就再也看不出"这条是约好的"。

    三者按需去重（同一段只出现一次），最多 ``limit`` 条；数量不足就是不足，
    **不**用已过去的段填满——那会让"下午还没定"看起来像"安排满了"。
    """
    moment = _aware(now)
    # is_leaf 只约束可启动的活动。规则生成的约定与睡眠本身就是完整时段。
    candidates = [
        seg for seg in segments
        if seg.status == "current"
        and (seg.is_leaf or seg.anchor_kind == SLEEP_ANCHOR or is_confirmed_anchor(seg))
    ]
    candidates.sort(key=lambda seg: (_aware(seg.start_at), _aware(seg.end_at), str(seg.id)))

    picks: list[TodayOutlineItem] = []
    used: set[str] = set()

    def _add(segment: ScheduleSegmentRow, relation: OutlineRelation) -> None:
        segment_id = str(segment.id)
        if segment_id in used or len(picks) >= limit:
            return
        used.add(segment_id)
        picks.append(
            TodayOutlineItem(
                segment_id=segment_id,
                relation=relation,
                anchor_kind=str(segment.anchor_kind or ""),
                source=str(getattr(segment, "source", "") or ""),
                rest_periods=(rest_periods or {}).get(segment_id, []),
                title=_segment_title(segment, moment),
                start_at=_aware(segment.start_at),
                end_at=_aware(segment.end_at),
            )
        )

    current = next(
        (
            seg
            for seg in candidates
            if _aware(seg.start_at) <= moment < _aware(seg.end_at)
        ),
        None,
    )
    if current is not None:
        _add(current, OutlineRelation.now)

    upcoming = [
        seg
        for seg in candidates
        if _aware(seg.start_at) > moment and not is_confirmed_anchor(seg)
    ]
    if upcoming:
        _add(upcoming[0], OutlineRelation.next)

    anchors = [
        seg
        for seg in candidates
        if is_confirmed_anchor(seg) and _aware(seg.start_at) > moment
    ]
    if anchors:
        _add(anchors[0], OutlineRelation.anchor)

    return tuple(picks)


def intent_teaser_items(
    intents: Sequence[IntentView], *, limit: int = TEASER_MAX_ITEMS
) -> tuple[IntentTeaserItem, ...]:
    """未来意向的预告条目：**只给有来源的**（``source_ref`` 为空的一律不出现）。

    已经按 `IntentService.list_active` 的展望顺序排好（状态优先、再比 priority、
    目标日、id），这里只做截断，不重排。
    """
    items: list[IntentTeaserItem] = []
    for view in intents:
        if not str(view.source_ref or "").strip():
            continue
        items.append(
            IntentTeaserItem(
                intention_id=view.intention_id,
                title=view.title,
                target_start_day=view.target_start_day,
                target_end_day=view.target_end_day,
                state=view.state,
                source_kind=view.source_kind,
            )
        )
        if len(items) >= limit:
            break
    return tuple(items)


# ---------------------------------------------------------------- 时区解析


@dataclass(frozen=True)
class TimezonePair:
    """展示侧（用户）与角色侧的时区解析结果，含来源。"""

    display_timezone: str
    display_timezone_source: str
    actor_timezone: str
    actor_timezone_source: str


async def resolve_timezones(
    session: AsyncSession, *, subject_id: str | None, env: str | None
) -> TimezonePair:
    """一次解析两套时区：登录者的（展示）与角色的（计划）。

    两套都走 `settings/user_preferences.py`：DB 偏好 > env > 默认。角色的取
    owner subject 的偏好——单角色部署里这就是那一个人；多用户共享角色时，
    非 owner 的展示时区**不改变**角色计划（设计 §2）。
    """
    display_name, display_source = await load_user_timezone(
        session, subject_id=subject_id, env=env
    )
    owner = await owner_subject_id(session)
    actor_name, actor_source = await load_user_timezone(
        session, subject_id=owner, env=env
    )
    return TimezonePair(
        display_timezone=display_name,
        display_timezone_source=display_source.value,
        actor_timezone=actor_name,
        actor_timezone_source=actor_source.value,
    )


async def resolve_actor_timezone(
    session: AsyncSession, *, env: str | None
) -> tuple[str, str]:
    """只要角色规范时区 ``(IANA 名, 来源)``（仪表盘用：它已单独解析过展示时区）。"""
    owner = await owner_subject_id(session)
    name, source = await load_user_timezone(session, subject_id=owner, env=env)
    return name, source.value


# ---------------------------------------------------------------- 只读查询


async def _load_plan(
    session: AsyncSession, *, actor_id: str, plan_day: date
) -> DayPlanRow | None:
    """这一计划日的版本头；没有行返回 ``None``（空态，不是故障）。"""
    return (
        await session.execute(
            select(DayPlanRow).where(
                DayPlanRow.actor_id == actor_id, DayPlanRow.plan_day == plan_day
            )
        )
    ).scalar_one_or_none()


async def _load_last_model_outline_at(
    session: AsyncSession, *, actor_id: str
) -> datetime | None:
    """取本角色有事务提交证据的最新模型大纲时间。"""
    return (
        await session.execute(
            select(func.max(DayPlanRow.last_model_outline_at)).where(
                DayPlanRow.actor_id == actor_id
            )
        )
    ).scalar_one_or_none()


async def _load_segment_rows(
    session: AsyncSession, *, actor_id: str, window_start: datetime, window_end: datetime
) -> list[tuple[ScheduleSegmentRow, date]]:
    """与窗口**相交**的段（含已替代段——它们只用于计数）。

    条件写成 ``start_at < window_end AND end_at > window_start`` 而不是按
    ``start_at`` 归日：跨午夜的段要在两天都出现，各自裁剪。
    """
    stmt = (
        select(ScheduleSegmentRow, DayPlanRow.plan_day)
        .join(DayPlanRow, ScheduleSegmentRow.plan_id == DayPlanRow.id)
        .where(
            ScheduleSegmentRow.actor_id == actor_id,
            ScheduleSegmentRow.status.in_(("current", "superseded")),
            ScheduleSegmentRow.start_at < window_end,
            ScheduleSegmentRow.end_at > window_start,
        )
        .order_by(ScheduleSegmentRow.start_at, ScheduleSegmentRow.end_at, ScheduleSegmentRow.id)
    )
    result = await session.execute(stmt)
    return [(row, plan_day) for row, plan_day in result.all()]


def _private_timeline_ids(rows: Sequence[ScheduleSegmentRow]) -> set[str]:
    hidden = private_segment_ids(rows) | private_calendar_ids(rows)
    hidden.update(row.id for row in rows if not visible_to(row.visibility, is_owner=False))
    for _ in range(2):  # at most three legal layers
        hidden.update(row.id for row in rows if row.parent_id in hidden)
    return hidden


async def _revoked_agenda_segments(
    session: AsyncSession, rows: Sequence[ScheduleSegmentRow], *, actor_id: str, now: datetime,
) -> set[str]:
    return set(await stale_schedule_observations(session, actor_id=actor_id, rows=rows, now=now))


async def _receipt_segments(
    session: AsyncSession, actor_id: str, rows: Sequence[ActivityRow],
) -> dict[str, str]:
    """Link only explicit handoffs. Coincident titles, dates and locations say nothing."""
    intent_ids = [row.intent_id for row in rows if row.intent_id]
    refs = {
        intent.id: intent.source_ref.removeprefix("segment:")
        for intent in await session.scalars(select(IntentRow).where(
            IntentRow.actor_id == actor_id, IntentRow.kind == "act", IntentRow.source_kind == "self",
            IntentRow.id.in_(intent_ids), IntentRow.source_ref.startswith("segment:"),
        )) if intent.source_ref
    } if intent_ids else {}
    result = {row.id: refs[row.intent_id] for row in rows if row.intent_id and row.intent_id in refs}
    receipt_ids = [row.id for row in rows if row.origin == "tool_receipt" and not row.schedule_segment_id]
    if receipt_ids:
        for key, source in await session.execute(
            select(WorkEvent.activity_id, WorkRow.source["segment"].as_string())
            .join(WorkRow, WorkRow.id == WorkEvent.work_id)
            .where(
                WorkRow.actor_id == actor_id, WorkEvent.activity_id.in_(receipt_ids),
                WorkRow.source["kind"].as_string() == "life",
            )
        ):
            if key and isinstance(source, str) and source.startswith("segment:"):
                result[key] = source.removeprefix("segment:")
        for key, source in await session.execute(select(
            DesktopTaskRow.activity_id, DesktopTaskRow.source_segment_id,
        ).where(
            DesktopTaskRow.actor_id == actor_id, DesktopTaskRow.activity_id.in_(receipt_ids),
            DesktopTaskRow.source == "life", DesktopTaskRow.source_segment_id.is_not(None),
        )):
            if key and source:
                result[key] = source
    return result


async def _load_facts(
    session: AsyncSession,
    *,
    actor_id: str,
    window_start: datetime,
    window_end: datetime,
    now: datetime,
    is_owner: bool,
    segments: Sequence[ScheduleSegmentRow] = (),
    include_body: bool = False,
    video_subject: str | None = None,
) -> tuple[tuple[LifeTimelineFact, ...], int]:
    """已发生活动的投影 + 被受众隐藏的条数。

    除活动外，主人能看到已投递的日程机会及其处置。时钟和提议不构成活动证据。
    `scene_valid_until` 只在情景和来源仍有效时给出。
    """
    scene = await PresenceService(session, actor_id=actor_id).scene(now=now)
    scene_activity = scene.activity_id
    scene_until = scene.valid_until if window_start <= now < window_end else None

    activity_start = func.coalesce(
        ActivityRow.started_at,
        case((ActivityRow.schedule_segment_id.is_not(None), ActivityRow.created_at)),
        ActivityRow.ended_at, ActivityRow.created_at,
    )
    # 缺结束时刻的旧记录只归属开始日。有效情景能证明当前活动仍在继续。
    reaches_window = or_(activity_start >= window_start, ActivityRow.ended_at > window_start)
    if scene_until is not None and scene_activity is not None:
        reaches_window = or_(reaches_window, and_(
            ActivityRow.id == scene_activity,
            ActivityRow.state == "running",
            ActivityRow.ended_at.is_(None),
        ))

    stmt = (
        select(ActivityRow)
        .where(
            ActivityRow.actor_id == actor_id,
            or_(
                ActivityRow.state.in_(FACT_STATES),
                and_(
                    ActivityRow.state.in_(("cancelled", "proposed") if is_owner else ("cancelled",)),
                    ActivityRow.schedule_segment_id.is_not(None),
                ),
            ),
            activity_start < window_end,
            reaches_window,
        )
        .order_by(activity_start, ActivityRow.id)
    )
    if is_owner:
        rows = list((await session.execute(stmt.limit(FACTS_LIMIT))).scalars())
    else:
        # Refinement only writes a parent reference; activities may get only
        # that immediate leaf's references. Check all three legal levels,
        # including superseded ancestors and ancestors outside the view window.
        leaf = aliased(ScheduleSegmentRow)
        parent = aliased(ScheduleSegmentRow)
        root = aliased(ScheduleSegmentRow)
        lineage = (
            stmt.add_columns(leaf.id, leaf.source_event_ids, parent.source_event_ids, root.source_event_ids,
                             leaf.visibility, parent.visibility, root.visibility)
            .outerjoin(leaf, and_(leaf.id == ActivityRow.schedule_segment_id, leaf.actor_id == actor_id))
            .outerjoin(parent, and_(parent.id == leaf.parent_id, parent.plan_id == leaf.plan_id))
            .outerjoin(root, and_(root.id == parent.parent_id, root.plan_id == parent.plan_id))
        )
        rows = []
        # Stop after the same public cap, not after FACTS_LIMIT raw rows:
        # otherwise private facts can displace public facts and reveal existence.
        stream = await session.stream(lineage.execution_options(yield_per=FACTS_LIMIT))
        try:
            async for activity, leaf_id, leaf_refs, parent_refs, root_refs, *ancestry in stream:
                if (
                    (activity.schedule_segment_id and leaf_id is None)
                    or (activity.plan_id and activity.plan_id.startswith("lcal_"))
                    or any(calendar_source_refs(refs) for refs in (
                        activity.source_event_ids, leaf_refs, parent_refs, root_refs,
                    ))
                ):
                    continue
                if not all(visible_to(v, is_owner=False) for v in (activity.visibility, *ancestry)):
                    continue
                rows.append(activity)
                if len(rows) >= FACTS_LIMIT:
                    break
        finally:
            await stream.close()
    facts: list[LifeTimelineFact] = []
    hidden = 0
    visible = {s.id: s for s in segments if s.status == "current"}
    fixed = {
        ref: item.id for item in visible.values() for ref in item.source_event_ids or ()
        if is_owner and item.anchor_kind == COMMITMENT_ANCHOR and isinstance(ref, str) and ref.startswith("recurrence:")
    }
    revoked = await stale_schedule_observations(
        session, actor_id=actor_id, now=now,
        segment_ids=[key for row in rows for key in schedule_sources(row)],
    )
    handoffs = await _receipt_segments(session, actor_id, rows) if is_owner else {}
    from ling.domains.media.library import activity_links

    videos = await activity_links(
        session, actor=actor_id, subject=video_subject, activities=[
            row.id for row in rows if row.kind in {"independent", "video_browse"}
        ],
    ) if is_owner and video_subject else {}
    actions = await load_body_actions(
        session, rows, actor_id=actor_id, visible=visible, now=now,
        window_start=window_start, window_end=window_end,
    ) if is_owner and include_body else {}
    for row in rows:
        if not visible_to(row.visibility, is_owner=is_owner):
            hidden += 1
            continue
        scope = (row.checkpoint or {}).get("video_session")
        if scope and (not isinstance(scope, dict) or scope.get("subject") != video_subject or not video_subject):
            continue
        stale = bool(revoked.intersection(schedule_sources(row)))
        if not is_owner and (stale or any(key not in visible for key in schedule_sources(row))):
            continue
        outcome = schedule_outcome(row)
        linked = row.schedule_segment_id or handoffs.get(row.id)
        if linked not in visible and is_owner:
            linked = next((fixed[ref] for ref in row.source_event_ids or () if isinstance(ref, str) and ref in fixed), None)
        if not row.schedule_segment_id and linked:
            from ling.domains.activity_sources import source_current

            stale = not await source_current(session, row, now=now)
        if stale and outcome:
            outcome = "unverified"
        if scene_until and scene_activity == row.id and outcome == "simulating":
            for source in row.source_event_ids or ():
                if isinstance(source, str) and source.startswith("recurrence:"):
                    live = await effective_occurrence(session, actor_id=actor_id, source_id=source, now=now)
                    scene_until = min(scene_until, live.end_at) if live else None
                    break
        # 单次喝水、吃了部分等只对主人按实际时间列出。不能从时段类别推断吃过饭。
        facts.append(
            LifeTimelineFact(
                activity_id=row.id,
                schedule_segment_id=linked if not stale and linked in visible else None,
                simulation_name=None if stale else simulation_category(row),
                body_actions=actions.get(row.id, []) if not stale else [],
                video_items=[VideoActivityLink.model_validate(v) for v in videos.get(row.id, [])] if not stale else [],
                schedule_outcome=outcome,
                kind=row.kind,
                state=str(row.state),
                origin=str(row.origin),
                evidence_kind=activity_evidence_kind(row).value,
                scene_valid_until=scene_until
                if scene_activity == row.id and not stale and outcome in {None, "simulating"}
                else None,
                started_at=_aware(row.started_at) if row.started_at else None,
                ended_at=_aware(row.ended_at) if row.ended_at else None,
                place_id=row.place_id,
            )
        )
    return tuple(facts), hidden


async def _load_dream_report(
    session: AsyncSession, *, actor_id: str, sleep_date: date
) -> DreamReportRow | None:
    """苏醒日对应的梦（唯一键 ``(actor_id, sleep_date)``，至多一行）。"""
    return (
        await session.execute(
            select(DreamReportRow).where(
                DreamReportRow.actor_id == actor_id,
                DreamReportRow.sleep_date == sleep_date,
            )
        )
    ).scalar_one_or_none()


def dream_card(report: DreamReportRow | None, *, is_owner: bool) -> DreamCard | None:
    """梦的受众裁决：非 owner 只拿状态与来源，正文一律不返回。

    `dream=null` 表示"没有记录"；返回卡片但 `restricted=true` 表示"有记录但
    你看不到"。两者不能合并——前者是事实，后者是权限。
    """
    if report is None:
        return None
    if not is_owner:
        return DreamCard(
            status=str(report.status),
            origin=str(report.origin),
            visibility=str(report.visibility),
            title=None,
            narrative=None,
            restricted=True,
        )
    return DreamCard(
        status=str(report.status),
        origin=str(report.origin),
        visibility=str(report.visibility),
        title=report.title,
        narrative=report.narrative,
        restricted=False,
    )


def _intent_summary(view: IntentView) -> DayIntentSummary:
    return DayIntentSummary(
        intention_id=view.intention_id,
        target_start_day=view.target_start_day,
        target_end_day=view.target_end_day,
        state=view.state,
        source_kind=view.source_kind,
        visibility=view.visibility,
        priority=int(view.priority or 0),
    )


def intent_horizon(plan_day: date) -> tuple[date, date]:
    """展望的日窗口：角色计划日 **D+1 … D+7**（闭区间）。

    只界定意向检索范围。每天的计划状态由对应的时间轴提供。
    """
    return plan_day + timedelta(days=1), plan_day + timedelta(days=INTENT_HORIZON_DAYS)


async def _load_intents(
    session: AsyncSession, *, actor_id: str, plan_day: date, is_owner: bool
) -> tuple[tuple[DayIntentSummary, ...], int]:
    view = IntentService(session, actor_id=actor_id)
    start_day, end_day = intent_horizon(plan_day)
    items = await view.list_active(
        start_day=start_day, end_day=end_day
    )
    visible: list[DayIntentSummary] = []
    hidden = 0
    filtered = [
        item for item in items
        if is_owner or not item.source_ref.startswith(f"{CALENDAR_SOURCE}:")
    ]
    for item in filtered:
        if not visible_to(item.visibility, is_owner=is_owner):
            hidden += 1
            continue
        visible.append(_intent_summary(item))
    return tuple(visible), hidden


# ---------------------------------------------------------------- 装配


@dataclass(frozen=True)
class TimelineInputs:
    """装配一份时间轴投影所需的全部输入（都由只读查询/纯换算得到）。"""

    display_day: date
    display_timezone: str
    display_timezone_source: str
    actor_timezone: str
    actor_timezone_source: str
    is_owner: bool = False
    plan: DayPlanRow | None = None
    day_focus: str | None = None
    revisit_note: str | None = None
    last_model_outline_at: datetime | None = None
    segment_rows: tuple[tuple[ScheduleSegmentRow, date], ...] = ()
    facts: tuple[LifeTimelineFact, ...] = ()
    hidden_fact_count: int = 0
    intents: tuple[DayIntentSummary, ...] = ()
    hidden_intent_count: int = 0
    dream: DreamCard | None = None
    note: str | None = None
    contact_titles: dict[str, str] = field(default_factory=dict)
    rest_periods: RestPeriods = field(default_factory=dict)
    now: datetime | None = None


def state_note(state: TimelineState, *, dream: DreamCard | None = None) -> str | None:
    """每种状态说一句人话。空态/降级/失败/不可用必须给不同的句子。"""
    if state is TimelineState.empty:
        return NOTE_EMPTY
    if state is TimelineState.pending:
        return NOTE_PENDING
    if state is TimelineState.degraded:
        return NOTE_DEGRADED
    if state is TimelineState.failed:
        return NOTE_FAILED
    if state is TimelineState.unavailable:
        return NOTE_UNAVAILABLE
    if dream is not None and dream.restricted:
        return NOTE_DREAM_RESTRICTED
    return None


def reason_explanation(state: TimelineState, code: str | None) -> str | None:
    """将计划行记录的原因翻译为可展示的说明。"""
    reason = str(code or "").strip()
    if state not in (TimelineState.degraded, TimelineState.failed) and not (
        state is TimelineState.ready and reason in REVIEW_REASONS
    ):
        return None
    return REASON_EXPLANATIONS.get(reason, "具体原因暂不明确。")


def unplanned_periods(
    inputs: TimelineInputs, *, window: DualWindow, state: TimelineState
) -> LifeTimelineUnplanned | None:
    """求实际计划窗口内未被当前计划段覆盖的区间。

    未生成、读取失败或受众看不到私密段时返回未知。父段本身也是计划，不能只
    依赖叶段；相邻和重叠段先合并，旧版 superseded 段不计入。
    """
    plan = inputs.plan
    if (
        not inputs.is_owner or plan is None
        or state not in (TimelineState.ready, TimelineState.degraded)
        or int(plan.revision or 0) <= 0
    ):
        return None
    scope = clip_to_window(
        plan.window_start_at, plan.window_end_at, window.display_start_at, window.display_end_at
    )
    if scope is None:
        return None

    occupied: list[tuple[datetime, datetime]] = []
    for row, _plan_day in inputs.segment_rows:
        if str(row.status) != "current":
            continue
        clipped = clip_to_window(row.start_at, row.end_at, *scope)
        if clipped is None:
            continue
        if not visible_to(row.visibility, is_owner=inputs.is_owner):
            return None
        occupied.append(clipped)

    periods: list[LifeTimelineUnplannedPeriod] = []
    cursor = scope[0]
    for start, end in sorted(occupied):
        if start > cursor:
            periods.append(LifeTimelineUnplannedPeriod(start_at=cursor, end_at=start))
        cursor = max(cursor, end)
    if cursor < scope[1]:
        periods.append(LifeTimelineUnplannedPeriod(start_at=cursor, end_at=scope[1]))
    return LifeTimelineUnplanned(scope_start_at=scope[0], scope_end_at=scope[1], periods=periods)


def build_timeline(
    inputs: TimelineInputs, *, state: TimelineState | None = None
) -> LifeTimelineOut:
    """把输入装配成契约对象（本函数无 IO，单测可只喂内存行）。

    ``state`` 只给"读取出错"这一种情况覆盖用（:func:`unavailable_timeline`）；
    正常情况下由计划行推导（:func:`derive_state`）。
    """
    window = resolve_dual_window(
        inputs.display_day, inputs.display_timezone, inputs.actor_timezone
    )
    projection = project_segments(
        inputs.segment_rows,
        window_start=window.display_start_at,
        window_end=window.display_end_at,
        is_owner=inputs.is_owner,
        contact_titles=inputs.contact_titles,
        now=inputs.now,
        rest_periods=inputs.rest_periods,
    )
    state = state or derive_state(inputs.plan)
    plan = inputs.plan if inputs.is_owner else None
    has_private = inputs.is_owner and bool(
        projection.hidden_count
        or inputs.hidden_fact_count
        or inputs.hidden_intent_count
        or (inputs.dream is not None and inputs.dream.restricted)
    )
    return LifeTimelineOut(
        state=state,
        day_focus=inputs.day_focus if inputs.is_owner else None,
        revisit_note=inputs.revisit_note if inputs.is_owner else None,
        plan_state=str(plan.state) if plan is not None else None,
        revision=int(plan.revision or 0) if plan is not None and inputs.is_owner else 0,
        last_error_code=str(plan.last_error_code) if plan is not None and plan.last_error_code else None,
        reason_explanation=reason_explanation(state, plan.last_error_code if plan is not None else None),
        display_date=window.display_date,
        display_timezone=inputs.display_timezone,
        display_timezone_source=inputs.display_timezone_source,
        display_window_start_at=window.display_start_at,
        display_window_end_at=window.display_end_at,
        actor_timezone=inputs.actor_timezone,
        actor_timezone_source=inputs.actor_timezone_source,
        plan_day=window.plan_day,
        plan_window_start_at=window.plan_start_at,
        plan_window_end_at=window.plan_end_at,
        outline_due_at=outline_due_at(window.plan_day, inputs.actor_timezone),
        timezone_source=str(plan.timezone_source)
        if plan is not None
        else inputs.actor_timezone_source,
        generated_at=_aware(plan.updated_at) if plan is not None and plan.updated_at and inputs.is_owner else None,
        last_model_outline_at=_aware(inputs.last_model_outline_at)
        if inputs.last_model_outline_at is not None and inputs.is_owner
        else None,
        segments=list(projection.segments),
        unplanned=unplanned_periods(inputs, window=window, state=state),
        facts=list(inputs.facts),
        intents=list(inputs.intents),
        dream=inputs.dream,
        superseded_segment_count=projection.superseded_count if inputs.is_owner else 0,
        hidden_segment_count=projection.hidden_count if inputs.is_owner else 0,
        hidden_fact_count=inputs.hidden_fact_count if inputs.is_owner else 0,
        hidden_intent_count=inputs.hidden_intent_count if inputs.is_owner else 0,
        has_private_content=has_private,
        note=state_note(state, dream=inputs.dream) or inputs.note,
    )


def unavailable_timeline(
    *, display_day: date, display_timezone: str, display_timezone_source: str,
    actor_timezone: str, actor_timezone_source: str,
) -> LifeTimelineOut:
    """读取出错时的投影：**保留双时区换算结果**，只把数据部分标成不可用。

    为什么不是 500：界面要能区分"这一天没安排"和"这次读不到"。时区是纯换算，
    与数据库无关，所以它照常给出——否则前端连"看的是哪一天"都显示不出来。
    """
    return build_timeline(
        TimelineInputs(
            display_day=display_day,
            display_timezone=display_timezone,
            display_timezone_source=display_timezone_source,
            actor_timezone=actor_timezone,
            actor_timezone_source=actor_timezone_source,
        ),
        state=TimelineState.unavailable,
    )


# ---------------------------------------------------------------- 仪表盘用


@dataclass(frozen=True)
class ActorDayView:
    """角色**今天**（角色时区）的计划头与段：仪表盘摘要的输入。"""

    plan_day: date
    state: TimelineState
    plan: DayPlanRow | None = None
    segments: tuple[ScheduleSegmentRow, ...] = field(default_factory=tuple)
    rest_periods: RestPeriods = field(default_factory=dict)

    async def for_viewer(
        self, session: AsyncSession, *, actor_id: str, subject_id: str, is_owner: bool,
        now: datetime | None = None, include_body: bool = False,
    ) -> ActorDayView:
        """总览与设备预期使用同一份受众投影，先过滤，再选择当前或下一段。"""
        segments = await visible_segments(
            session, actor_id, self.segments, subject_id=subject_id, is_owner=is_owner,
        )
        moment = now or datetime.now(UTC)
        if is_owner:
            hidden = await _revoked_agenda_segments(
                session, segments, actor_id=actor_id, now=moment,
            )
        else:
            hidden = _private_timeline_ids(segments)
        segments = tuple(row for row in segments if row.id not in hidden and not contact_cue(row))
        return ActorDayView(
            plan_day=self.plan_day,
            state=self.state if is_owner else (TimelineState.ready if segments else TimelineState.empty),
            plan=self.plan if is_owner else None,
            segments=segments,
            rest_periods=await load_rest_periods(
                session, [row for row in segments if row.end_at > moment],
                actor_id=actor_id, subject_id=subject_id, now=moment,
            ) if is_owner and include_body else {},
        )


async def load_actor_day(
    session: AsyncSession, *, actor_id: str, now: datetime, actor_timezone: str
) -> ActorDayView:
    """只读：角色当天（``now`` 落在哪个计划日）的计划与段。"""
    plan_day = plan_day_for(now, actor_timezone)
    window_start, window_end = plan_day_window(plan_day, actor_timezone)
    plan = await _load_plan(session, actor_id=actor_id, plan_day=plan_day)
    rows = await _load_segment_rows(
        session, actor_id=actor_id, window_start=window_start, window_end=window_end
    )
    segments = tuple(row for row, _day in rows if str(row.status) == "current")
    return ActorDayView(
        plan_day=plan_day,
        state=derive_state(plan),
        plan=plan,
        segments=segments,
    )


# ---------------------------------------------------------------- 路由


@router.get("/life/timeline", response_model=LifeTimelineOut)
async def get_life_timeline(
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
    config: ConfigDep,
    day: date | None = Query(
        default=None,
        alias="date",
        description="展示日（YYYY-MM-DD）；不传 = 当前登录者时区的今天",
    ),
) -> LifeTimelineOut:
    """一天的只读时间轴：双时区、段、事实、未来意向、梦卡片。"""
    actor_id = settings.actor_id

    pair = await resolve_timezones(
        session, subject_id=auth.user.subject_id, env=settings.user_timezone
    )
    owner_subject = await owner_subject_id(session)
    is_owner = viewer_is_owner(
        role=auth.user.role,
        subject_id=auth.user.subject_id,
        owner_subject=owner_subject,
    )
    try:
        # 先取版本再取时钟，避免唤醒后把早于中断的时间配给新版本。
        body_generation = None
        if auth.user.role == "owner":
            body_generation = await session.scalar(
                select(PresenceState.body["generation"].as_integer()).where(PresenceState.actor_id == actor_id)
            ) or 0
        now = datetime.now(UTC)
        display_day = day or display_day_for(now, pair.display_timezone)
        window = resolve_dual_window(display_day, pair.display_timezone, pair.actor_timezone)
        plan = await _load_plan(session, actor_id=actor_id, plan_day=window.plan_day) if is_owner else None
        question = None
        if is_owner and plan and (pending := revisit.pending(plan)) and not pending.get("deferred"):
            offered = await revisit.offer(session, actor_id, config, enabled=settings.agenda_observation_enabled)
            question = await revisit.read(
                session, plan, actor_id=actor_id, now=now, timezone=pair.actor_timezone, offered=offered,
            )
        revisit_note = question.note if question else None
        heading = await read_day_heading(
            session, plan, actor_id=actor_id, now=now, is_owner=is_owner,
            verified_revisit=question.request_id if question else None,
        )
        focus = heading.focus if heading else None
        outline_note = None
        if heading and heading.choice == "leave_open":
            outline_note = "这次决定把剩下的时间留空。"
        elif heading and heading.choice == "keep":
            outline_note = "这次决定沿用已有安排。"
        action = None
        if is_owner:
            from ling.domains.agenda.outline_jobs import (
                current_plan_day,
                day_job_snapshot,
                has_editable_plan,
            )

            offset = (display_day - display_day_for(now, pair.display_timezone)).days
            if offset in (0, 1):
                target = current_plan_day(pair.actor_timezone) + timedelta(days=offset)
                task = await day_job_snapshot(session, actor_id=actor_id, plan_day=target)
                action = ScheduleAction(
                    plan_day=target, position="today" if offset == 0 else "tomorrow",
                    intent="review" if await has_editable_plan(session, actor_id, target) else "generate",
                    revision=task.plan_revision, job_id=task.inflight_job_id,
                )
        last_model_outline_at = await _load_last_model_outline_at(session, actor_id=actor_id) if is_owner else None
        segment_rows = await _load_segment_rows(
            session,
            actor_id=actor_id,
            window_start=window.display_start_at,
            window_end=window.display_end_at,
        )
        excluded = await excluded_commitments(
            session, [row for row, _day in segment_rows],
            actor_id=actor_id, subject_id=auth.user.subject_id,
        )
        segment_rows = [(row, day) for row, day in segment_rows if row.id not in excluded]
        private_rows = [row for row, _ in segment_rows]
        hidden = _private_timeline_ids(private_rows) if not is_owner else set()
        segment_rows = [(row, d) for row, d in segment_rows if not contact_cue(row) and row.id not in hidden
                        and visible_to(row.visibility, is_owner=is_owner)]
        hidden = await _revoked_agenda_segments(
            session, [row for row, _ in segment_rows], actor_id=actor_id, now=now,
        )
        if not is_owner:
            segment_rows = [(row, day) for row, day in segment_rows if row.id not in hidden]
        contact_titles = {key: "来源已失效的安排" for key in hidden} if is_owner else {}
        available = [item for item, _ in segment_rows if item.id not in hidden]
        facts, hidden_facts = await _load_facts(
            session,
            actor_id=actor_id,
            window_start=window.display_start_at,
            window_end=window.display_end_at,
            now=now,
            is_owner=is_owner,
            segments=available,
            include_body=auth.user.role == "owner",
            video_subject=auth.user.subject_id if auth.user.role == "owner" else None,
        )
        periods = await load_rest_periods(
            session, available, actor_id=actor_id, subject_id=auth.user.subject_id, now=now,
            linked_activities={fact.activity_id: fact.schedule_segment_id for fact in facts},
        ) if auth.user.role == "owner" else {}
        report = await _load_dream_report(
            session, actor_id=actor_id, sleep_date=window.plan_day
        ) if is_owner else None
        intents, hidden_intents = await _load_intents(
            session, actor_id=actor_id, plan_day=window.plan_day, is_owner=is_owner
        )
    except Exception as exc:  # noqa: BLE001 - 读失败要能被界面区分，不是 500
        display_day = day or display_day_for(datetime.now(UTC), pair.display_timezone)
        logger.warning(
            "生活时间轴读取失败（actor=%s day=%s）：%s",
            actor_id,
            display_day,
            type(exc).__name__,
        )
        try:
            # 一条失败的查询会让请求级 session 进入"需回滚"状态；
            # 不回滚的话后续请求会一起报错（仪表盘踩过同一个坑）。
            await session.rollback()
        except Exception:  # noqa: BLE001 - 回滚失败交给请求生命周期
            logger.warning("生活时间轴回滚失败")
        return unavailable_timeline(
            display_day=display_day,
            display_timezone=pair.display_timezone,
            display_timezone_source=pair.display_timezone_source,
            actor_timezone=pair.actor_timezone,
            actor_timezone_source=pair.actor_timezone_source,
        )

    return build_timeline(
        TimelineInputs(
            display_day=display_day,
            display_timezone=pair.display_timezone,
            display_timezone_source=pair.display_timezone_source,
            actor_timezone=pair.actor_timezone,
            actor_timezone_source=pair.actor_timezone_source,
            is_owner=is_owner,
            plan=plan,
            day_focus=focus,
            revisit_note=revisit_note,
            note=outline_note,
            last_model_outline_at=last_model_outline_at,
            segment_rows=tuple(segment_rows),
            contact_titles=contact_titles,
            now=now,
            rest_periods=periods,
            facts=facts,
            hidden_fact_count=hidden_facts if is_owner else 0,
            intents=intents,
            hidden_intent_count=hidden_intents if is_owner else 0,
            dream=dream_card(report, is_owner=is_owner),
        ),
        state=None if is_owner else (TimelineState.ready if segment_rows else TimelineState.empty),
    ).model_copy(update={"action": action, "body_generation": body_generation})


class AgendaEdit(BaseModel):
    model_config = {"extra": "forbid"}

    operation: Literal["move", "correct", "cancel"]
    start: datetime | None = None
    end: datetime | None = None
    title: str | None = Field(default=None, min_length=1, max_length=120)
    revision: int | None = Field(default=None, ge=0)
    previous_start: datetime | None = None
    previous_end: datetime | None = None


async def _agenda_owner(session: AsyncSession, auth: object) -> None:
    if not _outline_owner_only(auth, await owner_subject_id(session)):
        raise LingError(ErrorCode.not_found, "没有这个入口", status_code=404)


def _edit_conflict() -> LingError:
    return LingError(ErrorCode.conflict, "这项安排已变化或不可修改，请刷新", status_code=409)


@router.get("/life/agenda-controls")
async def get_agenda_controls(
    auth: CurrentAuth, session: DbSession, settings: SettingsDep, day: date | None = Query(default=None, alias="date"),
) -> dict:
    """Separate private control plane; the public timeline never loads it."""
    await _agenda_owner(session, auth)
    now = datetime.now(UTC)
    pair = await resolve_timezones(session, subject_id=auth.user.subject_id, env=settings.user_timezone)
    day = day or display_day_for(now, pair.display_timezone)
    window = resolve_dual_window(day, pair.display_timezone, pair.actor_timezone)
    action_rows = await session.scalars(select(ProactiveOpportunity).where(
        ProactiveOpportunity.actor_id == settings.actor_id,
        ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
        ProactiveOpportunity.not_before < window.display_end_at,
        ProactiveOpportunity.expires_at > window.display_start_at,
    ).order_by(ProactiveOpportunity.not_before, ProactiveOpportunity.id).limit(100))
    opportunities = []
    for row in action_rows:
        receipt = row.delivery_state
        state = "unknown" if row.state == "uncertain" or receipt in ("unknown", "uncertain") else (
            "delivered" if receipt == "delivered" else "sent" if row.state == "sent" else
            "failed" if row.state == "failed" else "closed" if row.state in ("rejected", "expired", "cancelled") or
            _aware(row.expires_at) <= now else "consider"
        )
        if state in {"consider", "closed", "failed"} and not await original_contact_basis_available(
            session, row, now,
        ):
            continue
        target = await planned_target(session, row, now)
        if not target and state != "unknown":
            continue
        new = (row.source_event_id or "").startswith("agenda-plan:")
        reference = opportunity_source(row)
        opportunities.append({
            "id": row.id, "state": state, "start": row.not_before, "end": row.expires_at,
            "label": (normalize_display_name(target[1].display_name) or "私聊对象") if target else "私聊机会",
            "source": "作品邀请" if invitation_need(reference) else "自主日程" if new else "旧日程",
            "fixed_window": fixed_contact_window(reference),
            "editable": bool(new and target and state == "consider" and row.state in ("candidate", "bound_candidate")
                             and row.not_before is not None and _aware(row.not_before) > now),
        })
    segment_rows = await _load_segment_rows(
        session, actor_id=settings.actor_id, window_start=window.display_start_at, window_end=window.display_end_at,
    )
    plans = {p.id: p for p in await session.scalars(select(DayPlanRow).where(
        DayPlanRow.actor_id == settings.actor_id,
        DayPlanRow.id.in_({row.plan_id for row, _ in segment_rows}),
    ))}
    hidden = await _revoked_agenda_segments(
        session, [row for row, _ in segment_rows], actor_id=settings.actor_id, now=now,
    )
    rows = {row.id: row for row, _ in segment_rows}
    editable = [{
        "parent_id": row.parent_id,
        "parent_title": rows[row.parent_id].title if row.parent_id else None,
        "id": row.id, "title": row.title, "start": row.start_at, "end": row.end_at,
        "revision": plans[row.plan_id].revision,
        "source": "含作者授权状态" if any(
            isinstance(ref, str) and ref.startswith("agenda_fact:authored:") for ref in row.source_event_ids or []
        ) else {"model": "角色计划", "rule": "规则保底", "user": "主人调整"}.get(row.source, "原日程"),
    } for row in editable_branches(rows.values(), now, owner=True, hidden=hidden).values() if row.plan_id in plans]
    return {"opportunities": opportunities, "editable_segments": editable}


def _agenda_editable(row: ScheduleSegmentRow, now: datetime) -> bool:
    return row.parent_id is None and ordinary_segment(row) and _aware(row.start_at) > now


def _move_window(body: AgendaEdit, now: datetime) -> tuple[datetime, datetime]:
    start, end = body.start, body.end
    if not start or not end or start.utcoffset() is None or end.utcoffset() is None or not now < start < end:
        raise LingError(ErrorCode.invalid_request, "请输入带时区的未来起止时间", status_code=422)
    return start, end


@router.patch("/life/agenda-controls/opportunities/{action_id}")
async def edit_agenda_opportunity(
    action_id: str, body: AgendaEdit, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    await _agenda_owner(session, auth)
    from ling.kernel.scheduled_contact import edit_planned_window

    now = datetime.now(UTC)
    row = await session.scalar(select(ProactiveOpportunity).where(
        ProactiveOpportunity.id == action_id, ProactiveOpportunity.actor_id == settings.actor_id,
        ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
    ).with_for_update().execution_options(populate_existing=True))
    if row is None or not await planned_target(session, row, now):
        raise _edit_conflict()
    if body.previous_start is None or body.previous_end is None:
        raise _edit_conflict()
    if body.operation == "cancel":
        start = end = None
    elif body.operation == "move":
        start, end = _move_window(body, now)
    else:
        raise _edit_conflict()
    if not await edit_planned_window(session, actor_id=settings.actor_id, action_id=action_id,
                                     now=now, start=start, end=end,
                                     expected_window=(body.previous_start, body.previous_end)):
        raise _edit_conflict()
    return {"updated": True}


@router.patch("/life/agenda-controls/segments/{segment_id}")
async def edit_agenda_segment(
    segment_id: str, body: AgendaEdit, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    await _agenda_owner(session, auth)
    segment = await session.get(ScheduleSegmentRow, segment_id)
    if not segment or segment.actor_id != settings.actor_id or not ordinary_segment(segment):
        raise _edit_conflict()
    plan = await session.scalar(select(DayPlanRow).where(
        DayPlanRow.id == segment.plan_id, DayPlanRow.actor_id == settings.actor_id,
    ).with_for_update().execution_options(populate_existing=True))
    if plan is None or body.revision != plan.revision:
        raise _edit_conflict()
    await session.refresh(segment)
    now = datetime.now(UTC)
    if not segment.parent_id and not _agenda_editable(segment, now):
        raise _edit_conflict()
    start, end = segment.start_at, segment.end_at
    title = segment.title
    if body.operation == "move":
        start, end = _move_window(body, now)
    elif body.operation == "correct":
        title = " ".join((body.title or "").split())
        if not title:
            raise _edit_conflict()
    if not await edit_future_segment(
        session, plan=plan, row=segment, now=now, operation=body.operation,
        title=title, start=start, end=end,
    ):
        raise _edit_conflict()
    return {"updated": True, "revision": plan.revision}


# ---------------------------------------------------------------- 手动生成日程


class OutlineJobBody(BaseModel):
    """`POST /v1/life/outline-jobs` 的请求体。

    - ``plan_day``：**角色计划日**（不是用户看到的展示日）。前端从
      `GET /v1/life/timeline` 的 ``plan_day`` 拿，不要自己按浏览器时区算。
    - ``force``：兼容旧入口，有有效安排时走局部复看。保留幂等检查。
    - ``request_id``：同一次点击的幂等键（可选）。前端超时重发时带上它，
      后端就知道"这还是那一次点击"，不会再排一版。
    """

    plan_day: date
    force: bool = False
    intent: Literal["generate", "review"] | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    expected_timezone: str | None = Field(default=None, max_length=64)
    request_id: str | None = Field(default=None, max_length=64)


#: "已生成过、这次没有重新生成"。与作业状态分开命名，因为它不是作业状态：
#: 它表示**这次点击**什么都没做。
JOB_UNCHANGED_LOCAL = "unchanged"


async def _remember_request(session: AsyncSession, job_id: str, body: OutlineJobBody) -> None:
    if not body.intent or not body.request_id:
        return
    event = await session.get(OutboxEvent, job_id, with_for_update=True, populate_existing=True)
    if not event:
        raise _edit_conflict()
    aliases = dict(event.payload.get("requests", {}))
    signature = [body.intent, body.expected_revision, body.expected_timezone]
    if body.request_id in aliases:
        if aliases[body.request_id] != signature:
            raise _edit_conflict()
        return
    aliases[body.request_id] = signature
    event.payload = {**event.payload, "requests": aliases}


def note_for_unchanged() -> str:
    return "这一天的日程已经生成过，原安排保持不变。"


def _outline_owner_only(auth: object, owner_subject: str | None) -> bool:
    """只有主人能触发生成（非 owner 可以读已有内容，但不能让她花钱）。"""
    return viewer_is_owner(
        role=str(getattr(getattr(auth, "user", None), "role", "")),
        subject_id=str(getattr(getattr(auth, "user", None), "subject_id", "")),
        owner_subject=owner_subject,
    )


@router.post("/life/outline-jobs")
async def create_outline_job(
    body: OutlineJobBody,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
    config: ConfigDep,
    model_router: RouterDep,
    response: Response,
) -> dict:
    """手动生成某一天的日程（owner only）。**只入队，不声称已经生成。**

    状态码与含义（前端据此决定按钮与提示）：

    - ``202`` 已入队：``state=queued``（或 ``running``——那一天已经有作业在跑）；
    - ``200`` 已经生成过、这次没有重新生成：``state=unchanged``；
    - ``409`` 版本冲突、自主生活已暂停或模型不可用：**不会**静默降级成"生成成功"；
    - ``422`` 日期不在允许范围（角色本地今天、明天）；

    与 21:00 自动生成**共用**同一条 ``schedule.outline`` 链路：
    同一天的自动事件正在跑时，这里直接返回那条作业（不重复投）。
    """
    from ling.domains.agenda.outline_jobs import (
        ACTION_REUSE,
        ACTION_UNCHANGED,
        allowed_plan_days,
        current_plan_day,
        enqueue_manual_outline,
        failure_note,
        has_editable_plan,
        job_state,
        load_job,
        lock_day_admission,
        plan_manual_outline,
    )
    from ling.domains.agenda.timeline import behavior_model_ready, resolve_plan_timezone

    owner_subject = await owner_subject_id(session)
    if not _outline_owner_only(auth, owner_subject):
        raise LingError(ErrorCode.forbidden, "只有主人可以触发日程生成", status_code=403)

    actor_id = settings.actor_id
    timezone, timezone_source = await resolve_plan_timezone(session)
    today = current_plan_day(timezone)
    first, last = allowed_plan_days(today=today)
    if not (first <= body.plan_day <= last):
        raise LingError(
            ErrorCode.invalid_request,
            f"只能生成 {first.isoformat()} 或 {last.isoformat()} 的日程",
            detail=(
                "计划日按角色本地时区算（当前 "
                f"{timezone}/{timezone_source}），过去的窗口已经结束，"
                "更远的日期会自动排。"
            ),
            status_code=422,
        )

    if body.intent and (not body.request_id or body.expected_revision is None):
        raise LingError(ErrorCode.invalid_request, "请重新读取日程后再操作", status_code=422)
    # Serialize the short admission step only, never the model call.
    await lock_day_admission(session, actor_id, body.plan_day)

    plan = await plan_manual_outline(
        session,
        actor_id=actor_id,
        plan_day=body.plan_day,
        force=body.force or body.intent in {"generate", "review"},
        request_id=body.request_id,
    )
    logger.debug(
        "手动生成决策：action=%s planned=%s revision=%s",
        plan.action,
        plan.already_planned,
        plan.plan_revision,
    )
    if plan.action in (ACTION_REUSE, ACTION_UNCHANGED) and plan.job_id:
        if plan.action == ACTION_REUSE:
            await _remember_request(session, plan.job_id, body)
            await session.commit()
        job = await load_job(session, job_id=plan.job_id)
        if job is not None:
            payload = job.to_payload()
            payload["enqueued"] = False
            state = str(payload["state"])
            if plan.action == ACTION_UNCHANGED:
                payload["state"] = JOB_UNCHANGED_LOCAL
                payload["note"] = note_for_unchanged()
                response.status_code = 200
            else:
                response.status_code = 202 if state in {"queued", "running"} else 200
            return payload
    if plan.action == ACTION_UNCHANGED:
        # 已生成过但找不到作业事件（例如计划行是别的途径写的）：照样 200，
        # 不投递、不增 revision。
        response.status_code = 200
        return {
            "schema_version": "v1",
            "job_id": None,
            "plan_day": body.plan_day.isoformat(),
            "state": JOB_UNCHANGED_LOCAL,
            "note": note_for_unchanged(),
            "revision": plan.plan_revision,
            "plan_state": plan.plan_state,
            "reason_code": None,
            "enqueued": False,
        }

    from ling.domains.agenda.observation_sources import autonomous_life_paused

    if await autonomous_life_paused(session, actor_id):
        raise LingError(ErrorCode.conflict, "自主生活已暂停，日程未更改", status_code=409)
    review = await has_editable_plan(session, actor_id, body.plan_day)
    intent = "review" if review else "generate"
    if ((body.expected_revision is not None and body.expected_revision != plan.plan_revision)
            or (body.expected_timezone and body.expected_timezone != timezone)
            or (body.intent and body.intent != intent)):
        raise _edit_conflict()
    if not await behavior_model_ready(model_router, config):
        raise LingError(
            ErrorCode.conflict,
            failure_note("model_unavailable"),
            detail=f"计划日 {body.plan_day.isoformat()} 的手动生成没有开始。",
            status_code=409,
        )

    result = await enqueue_manual_outline(
        session,
        actor_id=actor_id,
        plan_day=body.plan_day,
        force=bool(plan.plan_revision) and not review,
        intent=intent, expected_revision=plan.plan_revision, timezone=timezone, requester=auth.user.id,
        request_id=body.request_id,
    )
    await _remember_request(session, result.job_id, body)
    await session.commit()
    response.status_code = 202
    job = await load_job(session, job_id=result.job_id)
    if job is not None:
        payload = job.to_payload()
        payload["enqueued"] = result.enqueued
        payload["state"] = job_state(
            outbox_state="pending" if result.enqueued else "in_flight",
            plan_state=job.plan_state,
            plan_revision=job.revision,
        )
        payload["note"] = result.note
        return payload
    return {
        "schema_version": "v1",
        "job_id": result.job_id,
        "plan_day": body.plan_day.isoformat(),
        "state": result.state,
        "note": result.note,
        "revision": plan.plan_revision,
        "plan_state": plan.plan_state,
        "reason_code": None,
        "enqueued": result.enqueued,
    }


@router.get("/life/outline-jobs/{job_id}")
async def get_outline_job(
    job_id: str,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
) -> dict:
    """按作业 id 查生成进度（owner only）。

    ``state``：``queued`` / ``running`` / ``ready`` / ``degraded`` / ``failed``，
    外加 ``unchanged``（已生成过、这次没重排）与旧回执的 ``blocked``。
    前端轮询到终态后重新读一次时间轴即可。`note` 是人话，**不要把
    `reason_code` 显示给用户**。
    """
    from ling.domains.agenda.outline_jobs import load_job

    owner_subject = await owner_subject_id(session)
    if not _outline_owner_only(auth, owner_subject):
        raise LingError(
            ErrorCode.forbidden, "只有主人可以查看日程生成进度", status_code=403
        )
    job = await load_job(session, job_id=job_id, actor_id=settings.actor_id)
    if job is None:
        raise LingError(ErrorCode.not_found, "没有这个生成作业", status_code=404)
    return job.to_payload()


__all__ = [
    "OutlineJobBody",
    "FACTS_LIMIT",
    "INTENT_HORIZON_DAYS",
    "OUTLINE_MAX_ITEMS",
    "TEASER_MAX_ITEMS",
    "ActorDayView",
    "DualWindow",
    "SegmentProjection",
    "TimelineInputs",
    "TimezonePair",
    "build_timeline",
    "clip_to_window",
    "continues_flags",
    "derive_state",
    "dream_card",
    "intent_horizon",
    "intent_teaser_items",
    "is_confirmed_anchor",
    "load_actor_day",
    "project_segments",
    "resolve_actor_timezone",
    "resolve_dual_window",
    "resolve_timezones",
    "router",
    "select_today_outline",
    "state_note",
    "unavailable_timeline",
    "viewer_is_owner",
    "visible_to",
]
