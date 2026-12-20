"""完成证据的**机器可判种类**（P0.5「事实入口封堵」）。

证据标签和单行判据由 evidence_kinds 统一提供。本模块保留原有接口，
并在事实查询时核对当前来源与可用范围。

## 为什么需要这一层

项目硬规则是「计划不是事实，完成必须有证据」。但"有证据"以前只检查
``completion_evidence`` 非空——于是 ``life.tick`` 里"计划时段到了"这种**纯时钟
推断**也能被写成"她做过"，再被日程大纲、控制台事实层、梦境候选、记忆检索当成
真实经历读出来。

本模块把"证据是哪一种"做成**机器可判**的，并给所有读侧一把共同的闸：
:func:`is_fact_eligible`。

## 三种证据

- ``clock_only``：证据只来自时钟/计划边界（"时段结束了"）。**不是事实**——
  它证明的是"时间到了"，不是"她做了什么"。
- ``observed``：有真实观测/工具回执支撑（``activities.origin=tool_receipt``）。
- ``user_confirmed``：用户明确确认过（``activities.origin=user_stated``）。

只有后两种能进"事实"读侧（:data:`FACT_KINDS`）。

## 存储约定（不加列、不加迁移）

``activities`` 没有放结构化证据的列，``migrations/**`` 也不归本任务，所以种类
先编码在**现有** ``completion_evidence`` 的前缀里::

    kind=observed;笔记已写入 notes.md
    ^^^^^^^^^^^^^ 机器可判段（ASCII），分号之后是人读文本

- 只解析**字符串最开头**的 ``kind=<token>;``，**绝不**按中文子串猜语义
  （"非真实经历"这种措辞改一个字就会失效）。
- 写侧（``ActivityService.transition``）自己决定种类并**总是重写**前缀：
  调用方传进来的文本即使带 ``kind=`` 也不会被采信（HTTP 请求体不能自封事实）。

## 历史值兼容（只读、保守）

改造前写入的 ``completion_evidence`` 没有前缀，**无法从证据文本本身判定**。
保守规则：

- ``origin`` 这个结构化列明确是 ``tool_receipt`` / ``user_stated`` 时，
  分别按 ``observed`` / ``user_confirmed``；
- 其余（``simulated``、空、未知）一律 ``clock_only``。

于是 ``life.tick`` 收尾的模拟活动（``origin=simulated``）和所有旧记录都被读侧
排除。**这是读侧策略，不是数据清洗**：历史行保留、不回填、不删除；补证据或
清理数据是另一件事（迁移任务）。

## ``self_experiences`` 怎么判

``self_experiences`` 也没有证据列。派生经历时把种类写进现有 JSON 列
``source_event_ids`` 的**结构化标签**里（与 ``schedule_segments`` 用
``reason:<code>`` 标签是同一种约定）::

    ["activity:act_x", "evidence:observed"]

没有 ``evidence:`` 标签的历史行 → ``clock_only`` → 读侧排除。
:func:`fact_eligible_experiences` 还会**回查来源活动**复核证据性质：只读派生行、
不复核来源，正是 P0.5 要堵的洞。

## P7 梦境候选怎么用

``DreamService`` 已经留了同步的 ``fact_filter`` 注入点（一个
``Callable[[SelfExperienceRow], bool]``）。**单行判定用** :func:`is_fact_eligible`
就能接上（它只看这一行自己的 ``evidence:`` 标签，足够挡住历史 clock_only 行）::

    from ling.domains.evidence import is_fact_eligible

    dream = DreamService(session, actor_id=actor_id, fact_filter=is_fact_eligible)

要**回查来源活动**（更严，异步）就用 :func:`fact_eligible_experiences`：它接受
一批已取出的行、批量复核来源活动、返回合格行。推荐先多取再过滤：

```python
from sqlalchemy import select

from ling.domains.evidence import fact_eligible_experiences
from ling.infra.models import SelfExperienceRow

rows = list(
    (
        await session.execute(
            select(SelfExperienceRow)
            .where(
                SelfExperienceRow.actor_id == actor_id,
                SelfExperienceRow.archived_at.is_(None),
                SelfExperienceRow.occurred_at >= since,
            )
            .order_by(SelfExperienceRow.occurred_at.desc())
            .limit(50)  # 先多取：被排除的行不能占满配额
        )
    ).scalars()
)
candidates = await fact_eligible_experiences(session, rows, limit=10)
```

**不要**换回 ``select(SelfExperienceRow.summary)`` 直接读——那正是本模块要关掉的
旧路径。
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.evidence_kinds import (
    COMPLETION_EVIDENCE_PREFIX,
    EVIDENCE_TAG_PREFIX,
    FACT_KINDS,
    EvidenceKind,
    activity_evidence_kind,
    activity_ids_of_experience,
    encode_completion_evidence,
    evidence_kind_from_origin,
    experience_evidence_kind,
    experience_source_event_ids,
    is_fact_eligible,
    parse_completion_evidence,
)
from ling.infra.models import ActivityRow, SelfExperienceRow

__all__ = [
    "COMPLETION_EVIDENCE_PREFIX",
    "EVIDENCE_TAG_PREFIX",
    "FACT_KINDS",
    "EvidenceKind",
    "activity_evidence_kind",
    "activity_ids_of_experience",
    "encode_completion_evidence",
    "evidence_kind_from_origin",
    "experience_evidence_kind",
    "experience_source_event_ids",
    "fact_eligible_experiences",
    "is_fact_eligible",
    "parse_completion_evidence",
]


async def fact_eligible_experiences(
    session: AsyncSession,
    rows: Iterable[SelfExperienceRow],
    *,
    limit: int | None = None,
) -> list[SelfExperienceRow]:
    """读侧统一过滤：只留下"事实可用"的自我经历，并**回查来源活动**复核。

    两步：

    1. 行自己带 ``evidence:observed|user_confirmed`` 标签；
    2. 来源活动（``activity:<id>``）必须存在且自己也合格——
       只读派生行、不复核来源，正是 P0.5 要堵的洞。

    没有 ``activity:`` 来源标签的行（未来 scene/milestone 之类）保守排除；
    要放进事实层，就得像活动派生一样把证据种类写进来并有意修改本规则。
    """
    from ling.domains.activity_sources import source_current, unbound

    candidates = [row for row in rows if experience_evidence_kind(row) in FACT_KINDS]
    if not candidates:
        return []
    wanted = sorted({aid for row in candidates for aid in activity_ids_of_experience(row)})
    sources: dict[str, ActivityRow] = {}
    if wanted:
        result = await session.execute(select(ActivityRow).where(ActivityRow.id.in_(wanted)))
        sources = {str(row.id): row for row in result.scalars()}
    eligible: list[SelfExperienceRow] = []
    for row in candidates:
        source_ids = activity_ids_of_experience(row)
        if not source_ids:
            continue
        if any(
            (source := sources.get(activity_id)) is None or not is_fact_eligible(source)
            for activity_id in source_ids
        ):
            continue
        if any(sources[aid].actor_id != row.actor_id or sources[aid].origin != row.origin
               or (row.visibility == "public" and sources[aid].visibility != "public")
               for aid in source_ids):
            continue
        if not all([await unbound(session, sources[aid]) and await source_current(session, sources[aid]) for aid in source_ids]):
            continue
        eligible.append(row)
        if limit is not None and len(eligible) >= limit:
            break
    return eligible
