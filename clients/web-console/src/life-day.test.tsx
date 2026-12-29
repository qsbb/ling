import { createElement as h } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { LifeDay, futureSegments } from './components/LifeDay';
import { LifeTimeline } from './components/LifeTimeline';
import { activityName, factOriginLabel, formatRecordRange, mergeDayTimeline, visibleRange } from './components/LifeTimeline';
import type { ActivityRecord, LifeTimelineFact, LifeTimelineOut, LifeTimelineSegment } from './types';

vi.useFakeTimers();
vi.setSystemTime(new Date('2026-11-08T00:10:00Z'));

const DAY = '2026-11-08';

const TIMELINE: LifeTimelineOut = {
  schema_version: 'v1', state: 'ready', plan_state: 'ready', revision: 1,
  last_error_code: null, display_date: DAY, display_timezone: 'Asia/Shanghai',
  display_timezone_source: 'preference', display_window_start_at: '2026-11-07T16:00:00Z',
  display_window_end_at: '2026-11-08T16:00:00Z', actor_timezone: 'Asia/Shanghai',
  actor_timezone_source: 'preference', plan_day: DAY,
  plan_window_start_at: '2026-11-07T16:00:00Z', plan_window_end_at: '2026-11-08T16:00:00Z',
  outline_due_at: '', timezone_source: 'preference', generated_at: null,
  segments: [{
    schema_version: 'v1', segment_id: 'reading', plan_id: 'p1', plan_day: DAY,
    parent_id: null, layer: 'minute', is_leaf: true, status: 'current', revision: 1,
    source: 'model', anchor_kind: '', commitment_level: 'tentative', place_id: null,
    title: '读一会儿书', start_at: '2026-11-08T00:20:00Z', end_at: '2026-11-08T01:20:00Z',
    display_start_at: '2026-11-08T00:20:00Z', display_end_at: '2026-11-08T01:20:00Z',
    continues_from_previous_day: false, continues_next_day: false,
  }], facts: [], intents: [], horizon_unplanned: false, dream: null,
  superseded_segment_count: 0, hidden_segment_count: 0, hidden_fact_count: 0,
  hidden_intent_count: 0, has_private_content: false, note: null,
};

function fact(overrides: Partial<LifeTimelineFact> & Pick<LifeTimelineFact, 'activity_id'>): LifeTimelineFact {
  return {
    schema_version: 'v1', kind: null, state: 'completed', origin: 'tool_receipt',
    evidence_kind: 'observed', scene_valid_until: null,
    started_at: null, ended_at: null, place_id: null, ...overrides,
  };
}

function segment(overrides: Partial<LifeTimelineSegment> & Pick<LifeTimelineSegment, 'segment_id'>): LifeTimelineSegment {
  const base = TIMELINE.segments[0]!;
  return { ...base, ...overrides };
}

describe('生活首屏', () => {
  it('时间轴不可读时，只把确实在进行的活动当作此刻', () => {
    const current: ActivityRecord = {
      activity_id:'a', kind:'reading', state:'running', origin:'simulated',
      started_at:'2026-11-08T00:08:00Z', ended_at:null, completion_evidence:null,
    };
    const show = (change: Partial<ActivityRecord>, fallbackValidUntil?: string | null) => renderToStaticMarkup(h(LifeDay, {
      timeline:null, timelineFailed:true, fallbackCurrent:{...current, ...change}, fallbackValidUntil,
      now:new Date('2026-11-08T00:10:00Z'),
    }));
    for (const schedule_outcome of ['unverified','pending','elapsed','skipped','simulated','delegated'] as const) {
      expect(show({schedule_outcome})).toContain('暂时无法确认当前活动');
    }
    expect(show({ended_at:'2026-11-08T00:10:00Z'})).not.toContain('正在读书');
    expect(show({started_at:'2026-11-08T00:11:00Z'})).not.toContain('正在读书');
    expect(show({schedule_outcome:'simulating'})).toContain('正在读书');
    const meal = show({schedule_outcome:'simulating', kind:'meal', simulation_name:'日常活动'});
    expect(meal).toContain('正在进行日常活动');
    expect(meal).not.toContain('正在吃饭');
    expect(show({origin:'tool_receipt'})).toContain('正在读书');
    expect(show({origin:'tool_receipt'}, null)).toContain('正在读书');
    expect(show({schedule_outcome:'simulating'}, null)).toContain('暂时无法确认当前活动');
    expect(show({schedule_outcome:'simulating'}, '2026-11-08T00:07:00Z')).toContain('正在读书');
  });

  /**
   * 没有 running 情景时必须是"未知"。
   *
   * 三种输入各一条，因为三种**错误的实现**会让它们分别出错：
   * - 无事实 → 有的实现会拿计划时段当"她正在做"；
   * - 有 completed 事实 → 有的实现会把"刚做完"当成"正在做"；
   * - running 但情景已过期 → 有的实现只看 state、不看有效期。
   * 只测其中一种，另外两种错误照样绿。
   */
  it('没有有效情景时保持未知，不从计划或已结束的活动推断', () => {
    const expired = fact({
      activity_id: 'expired', kind: 'reading', state: 'running',
      started_at: '2026-11-08T00:00:00Z', scene_valid_until: '2026-11-08T00:05:00Z',
    });
    const completed = fact({
      activity_id: 'done', kind: 'reading', state: 'completed',
      started_at: '2026-11-08T00:00:00Z', ended_at: '2026-11-08T00:05:00Z',
    });
    for (const facts of [[], [completed], [expired]]) {
      const html = renderToStaticMarkup(h(LifeDay, {
        timeline: { ...TIMELINE, facts },
        now: new Date('2026-11-08T00:10:00Z'),
      }));
      expect(html).toContain('data-activity="unknown"');
      expect(html).toContain('暂无当前活动记录');
      expect(html).not.toContain('正在读书');
    }
  });

  it('有效情景才说"正在做"，并给出开始时刻与有效期', () => {
    const live = fact({
      activity_id: 'live', kind: 'reading', state: 'running',
      started_at: '2026-11-08T00:05:00Z', scene_valid_until: '2026-11-08T00:35:00Z',
    });
    const html = renderToStaticMarkup(h(LifeDay, {
      timeline: { ...TIMELINE, facts: [live] },
      now: new Date('2026-11-08T00:10:00Z'),
    }));
    expect(html).toContain('data-activity="running"');
    expect(html).toContain('正在读书');
    expect(html).toContain('08:05 起');
    expect(html).toContain('情景有效至 08:35');
  });

  /**
   * 「接下来」只指**还没开始**的那一段。
   *
   * 这里把 now 放在段落中间：此时 00:20–01:20 这一段正在进行。
   * 正确的实现不该把它列进「接下来」（此刻那一块已经承担了它），
   * 而错误实现（只按 end > now 过滤）会把它重现一次。
   */
  it('接下来只列尚未开始的时段，不重复正在进行的那一段', () => {
    const now = new Date('2026-11-08T00:40:00Z');   // 落在 00:20–01:20 之内
    const live = fact({
      activity_id: 'live', kind: 'reading', state: 'running',
      started_at: '2026-11-08T00:30:00Z', scene_valid_until: '2026-11-08T01:00:00Z',
    });
    const later = segment({
      segment_id: 'later', title: '晚饭',
      display_start_at: '2026-11-08T02:00:00Z', display_end_at: '2026-11-08T03:00:00Z',
    });
    const html = renderToStaticMarkup(h(LifeDay, {
      timeline: { ...TIMELINE, segments: [...TIMELINE.segments, later], facts: [live] },
      now,
    }));
    expect(html).toContain('data-testid="life-next"');
    expect(html).toContain('晚饭');
    // 正在进行的那一段不应出现在「接下来」里。
    const nextBlock = html.slice(html.indexOf('data-testid="life-next"'));
    expect(nextBlock.slice(0, nextBlock.indexOf('</section>'))).not.toContain('读一会儿书');
  });

  it('一晚跨过午夜时，两侧显示同一段的起止，计划不能充当入睡记录', () => {
    const night = segment({
      segment_id: 'night', anchor_kind: 'sleep', is_leaf: false, title: '预计休息',
      start_at: '2026-11-08T14:15:00Z', end_at: '2026-11-09T00:30:00Z',
      display_start_at: '2026-11-08T14:15:00Z', display_end_at: TIMELINE.display_window_end_at,
      continues_next_day: true,
    });
    const timeline = { ...TIMELINE, segments: [night] };
    const html = renderToStaticMarkup(h(LifeDay, {timeline}));
    expect(html).toContain('至次日 08:30');
    expect(html).not.toContain('正在睡觉');
    const track = renderToStaticMarkup(h(LifeTimeline, {timeline}));
    expect(track.match(/>预计休息</g)).toHaveLength(1);
    const morning = {...night, continues_next_day: false, continues_from_previous_day: true,
      display_start_at: TIMELINE.display_window_end_at, display_end_at: night.end_at};
    const next = renderToStaticMarkup(h(LifeDay, {timeline: {...timeline, segments: [morning]}}));
    expect(next).toMatch(/前一天.*22:15/);
    expect(next).toContain('至 08:30');
  });

  it('非叶的休息和约定也显示，但普通大段不能代替子项', () => {
    const sleep = segment({ segment_id: 'sleep', anchor_kind: 'sleep', is_leaf: false, title: '预计休息' });
    const meeting = segment({ segment_id: 'meeting', anchor_kind: 'commitment', is_leaf: false, title: '约好散步' });
    const parent = segment({ segment_id: 'hidden', is_leaf: false, title: '普通大段' });
    const timeline = { ...TIMELINE, segments: [parent, sleep, meeting] };
    const html = renderToStaticMarkup(h(LifeDay, { timeline }));
    expect(html).toContain('data-testid="life-plan-sleep"');
    expect(html).toContain('data-testid="life-plan-meeting"');
    expect(html).toContain('data-testid="life-next"');
    expect(html).not.toMatch(/普通大段|已经过期|正在休息/);
    expect(futureSegments(timeline)).toEqual([sleep, meeting]);
  });

  it('只有到时记录，即使状态仍在运行、场景尚未过期也不算当前活动', () => {
    const record = fact({ activity_id: 'alarm', evidence_kind: 'clock_only', kind: 'reading',
      state: 'running', scene_valid_until: '2026-11-08T00:50:00Z' });
    const html = renderToStaticMarkup(h(LifeDay, { timeline: { ...TIMELINE, facts: [record] } }));
    expect(html).toContain('暂无当前活动记录');
    expect(html).not.toMatch(/正在读书|情景已经过期/);
  });

  it('空列表区分正常生成、生成失败、未开始、无权查看', () => {
    const display = (data: Partial<LifeTimelineOut>) => renderToStaticMarkup(h(LifeDay, {
      timeline: { ...TIMELINE, segments: [], ...data },
    }));
    expect(display({ state: 'ready' })).toContain('日程已生成，暂无可见时段');
    expect(display({ state: 'failed' })).toContain('日程生成失败');
    expect(display({ state: 'pending' })).toContain('等待生成日程');
    expect(display({ state: 'empty' })).toContain('暂无日程');
    expect(display({ hidden_segment_count: 1 })).not.toContain('暂无日程');
  });

  it('今天排除父层、过期与非当前计划', () => {
    const seg = TIMELINE.segments[0]!;
    const filtered = futureSegments({ ...TIMELINE, segments: [seg,
      { ...seg, segment_id: 'past', display_end_at: '2026-11-08T00:00:00Z' },
      { ...seg, segment_id: 'parent', is_leaf: false },
      { ...seg, segment_id: 'cancelled', status: 'cancelled' },
    ] }, new Date('2026-11-08T00:10:00Z'));
    expect(filtered.map((item) => item.segment_id)).toEqual(['reading']);
  });
});

describe('活动名字只来自 facts[].kind', () => {
  it('已知类型给中文名', () => {
    expect(activityName('writing')).toBe('写作');
    expect(activityName('reading')).toBe('读书');
  });

  /**
   * 三条"说不出名字"的输入必须都落到「活动记录」。
   * 只测空串会让"把 null 拼成 'null'"这种实现照样通过。
   */
  it('缺失、空串、无法映射都显示「活动记录」', () => {
    expect(activityName(undefined)).toBe('活动记录');
    expect(activityName(null)).toBe('活动记录');
    expect(activityName('')).toBe('活动记录');
    expect(activityName('   ')).toBe('活动记录');
  });

  /**
   * 未知类型**不**原样露出。
   *
   * `kind` 在后端是自由字符串；把 `wood_working` 这种内部代码摆到界面上，
   * 读者看到的不是"她做了什么"，而是我们的字段名。说不出就回落到「活动记录」。
   */
  it('未知类型回落到「活动记录」，不把内部代码摆到界面上', () => {
    expect(activityName('wood_working')).toBe('活动记录');
    expect(activityName('some_future_kind')).toBe('活动记录');
  });

  it('常见类型给中文名（含接电话这类非"做"的动词）', () => {
    expect(activityName('call')).toBe('接电话');
    expect(activityName('cooking')).toBe('做饭');
    expect(activityName('nap')).toBe('小睡');
  });

  /**
   * 首屏不再读 `/v1/life/activity`：给一条 kind=null 的事实，
   * 界面必须显示「活动记录」，而不是拿 history 里的名字补上。
   */
  it('首屏不靠 history 补名字', () => {
    const unknown = fact({
      activity_id: 'unknown-kind', kind: null, state: 'completed',
      started_at: '2026-11-08T00:01:00Z', ended_at: '2026-11-08T00:05:00Z',
    });
    const html = renderToStaticMarkup(h(LifeDay, {
      timeline: { ...TIMELINE, facts: [unknown] },
      now: new Date('2026-11-08T00:10:00Z'),
    }));
    expect(html).toContain('活动记录');
    expect(html).not.toContain('写作');
  });
});

describe('合并视图：每条活动只出现一次', () => {
  /**
   * 横跨两个**兄弟叶段**的记录。
   *
   * 这是原来那套 `factsForSegment()` 漏掉的情形：它只排除父子重复，
   * 两个兄弟段各挂一次。错误实现下 `bySegment` 里会出现两条。
   */
  it('横跨两个兄弟时段只归属一个', () => {
    const left = segment({
      segment_id: 'left', title: '午饭',
      display_start_at: '2026-11-08T00:00:00Z', display_end_at: '2026-11-08T01:00:00Z',
    });
    const right = segment({
      segment_id: 'right', title: '休息',
      display_start_at: '2026-11-08T01:00:00Z', display_end_at: '2026-11-08T02:00:00Z',
    });
    const straddle = fact({
      activity_id: 'straddle', schedule_segment_id: 'right', kind: 'meal', started_at: '2026-11-08T00:50:00Z',
      ended_at: '2026-11-08T01:10:00Z',
    });
    const merged = mergeDayTimeline({ segments: [left, right], facts: [straddle] });
    expect(merged.records).toHaveLength(1);
    // 开始时刻落在 left，只有 right 与记录有明确关联。
    expect(merged.bySegment.get('right')?.map((r) => r.fact.activity_id)).toEqual(['straddle']);
    expect(merged.bySegment.get('left')).toBeUndefined();
  });

  /**
   * `clock_only` 不进时间线主体。
   *
   * 错误实现（不过滤 evidence_kind）会把它当成一条记录归属到段里，
   * 于是"时间到了"被读成"她做了"。
   */
  it('clock_only 只进时间检查，不参与归属', () => {
    const seg = segment({
      segment_id: 'seg', title: '起床',
      display_start_at: '2026-11-08T00:00:00Z', display_end_at: '2026-11-08T02:00:00Z',
    });
    const clock = fact({
      activity_id: 'clock', kind: 'sleep', evidence_kind: 'clock_only',
      started_at: '2026-11-08T00:00:00Z', ended_at: '2026-11-08T00:30:00Z',
    });
    const merged = mergeDayTimeline({ segments: [seg], facts: [clock] });
    expect(merged.records).toHaveLength(0);
    expect(merged.checks.map((f) => f.activity_id)).toEqual(['clock']);
    expect(merged.bySegment.size).toBe(0);
  });

  /**
   * 没有宿主的记录保留自己的开始时间，不被塞进任何段。
   * 错误实现（"落到最近的一段"）会让它出现在段里，时间被段的边界改写。
   */
  it('找不到宿主时独立出现并保留开始时间', () => {
    const seg = segment({
      segment_id: 'seg', title: '上午',
      display_start_at: '2026-11-08T00:00:00Z', display_end_at: '2026-11-08T00:30:00Z',
    });
    const outside = fact({
      activity_id: 'outside', kind: 'walking',
      started_at: '2026-11-08T05:00:00Z', ended_at: '2026-11-08T05:20:00Z',
    });
    const merged = mergeDayTimeline({ segments: [seg], facts: [outside] });
    expect(merged.loose.map((r) => r.fact.activity_id)).toEqual(['outside']);
    expect(merged.loose[0]!.fact.started_at).toBe('2026-11-08T05:00:00Z');
    expect(merged.bySegment.size).toBe(0);
  });

  /**
   * 同一批事实里同一条**只**出现一次：这是整个合并层的不变量。
   * 用"每个 id 的出现次数都等于 1"来表达，而不是只断言总数。
   */
  it('每条记录在合并结果里恰好出现一次', () => {
    const seg = segment({
      segment_id: 'seg', title: '上午',
      display_start_at: '2026-11-08T00:00:00Z', display_end_at: '2026-11-08T04:00:00Z',
    });
    const facts = [
      fact({ activity_id: 'a', kind: 'writing', started_at: '2026-11-08T00:10:00Z', ended_at: '2026-11-08T00:40:00Z' }),
      fact({ activity_id: 'b', kind: 'reading', started_at: '2026-11-08T01:10:00Z', ended_at: '2026-11-08T01:40:00Z' }),
      fact({ activity_id: 'c', kind: 'resting', started_at: '2026-11-08T06:10:00Z' }),
    ];
    const merged = mergeDayTimeline({ segments: [seg], facts });
    // 按**渲染归属**统计，而不是只看 records 数组：多归属的实现会让
    // records 仍是 3 条，但同一个 id 在 bySegment 里出现两次。
    const rendered = [
      ...[...merged.bySegment.values()].flat().map((r) => r.fact.activity_id),
      ...merged.loose.map((r) => r.fact.activity_id),
      ...merged.checks.map((f) => f.activity_id),
    ];
    expect(new Set(rendered).size).toBe(rendered.length);
    for (const id of ['a', 'b', 'c']) {
      expect(rendered.filter((x) => x === id)).toHaveLength(1);
    }
  });

  /**
   * 兄弟段重叠 + 只有一个宿主：用**两段都完全覆盖**这条记录的情形，
   * 专门盯住"多归属"这个错误实现（records 数量不变，归属却多了一份）。
   */
  it('被两个兄弟段同时覆盖时，归属表里也只有一份', () => {
    const left = segment({
      segment_id: 'left2', title: 'A',
      display_start_at: '2026-11-08T00:00:00Z', display_end_at: '2026-11-08T02:00:00Z',
    });
    const right = segment({
      segment_id: 'right2', title: 'B',
      display_start_at: '2026-11-08T00:30:00Z', display_end_at: '2026-11-08T03:00:00Z',
    });
    const inside = fact({
      activity_id: 'inside', schedule_segment_id: 'left2', kind: 'writing',
      started_at: '2026-11-08T00:40:00Z', ended_at: '2026-11-08T00:50:00Z',
    });
    const merged = mergeDayTimeline({ segments: [left, right], facts: [inside] });
    const holders = [...merged.bySegment.entries()].filter(([, rs]) =>
      rs.some((r) => r.fact.activity_id === 'inside'));
    expect(holders.map(([id]) => id)).toEqual(['left2']);
  });
});

describe('跨午夜按展示窗口裁剪', () => {
  const timeline = TIMELINE;

  /**
   * 23:30 起、次日 01:30 止：今天这一侧必须裁到午夜，并且**用 24:00 表达**
   * （不是 23:59——那会被读成"提前结束"）。区间不能回绕成 23:30–01:30。
   */
  it('往前跨的区间裁到 24:00，真实起止保留在另一行', () => {
    const crossed = fact({
      activity_id: 'night', kind: 'reading',
      started_at: '2026-11-08T15:30:00Z',   // 上海 23:30
      ended_at: '2026-11-08T17:30:00Z',     // 上海次日 01:30
    });
    const visible = visibleRange(crossed, timeline);
    expect(visible.crossesForward).toBe(true);
    expect(formatRecordRange(visible, 'Asia/Shanghai')).toBe('23:30–24:00');

    // 完整区间在**时间线**里（首屏那一行只给一个时刻，不给区间）。
    const html = renderToStaticMarkup(h(LifeTimeline, {
      timeline: { ...TIMELINE, facts: [crossed] },
      now: new Date('2026-11-08T16:00:00Z'),
    }));
    expect(html).toContain('23:30–24:00');
    expect(html).toContain('跨到次日');
    // 真实起止带日期，不能只剩钟点。
    expect(html).toContain('11-08 23:30');
    expect(html).toContain('11-09 01:30');
    // 首屏不再列具体时刻（只报条数），所以整页都不该出现 23:59 这种回绕读数。
    const hero = renderToStaticMarkup(h(LifeDay, {
      timeline: { ...TIMELINE, facts: [crossed] },
      now: new Date('2026-11-08T16:00:00Z'),
    }));
    expect(hero).not.toContain('23:59');
    expect(hero).toContain('今日活动记录 1 条');
  });

  /**
   * 从前一天延续进来的部分：这一侧从 00:00 起算。
   * 错误实现会画出 23:30–01:30 这种回绕读数，或者把开始时刻原样显示成 23:30。
   */
  it('从前一天延续的区间从 00:00 起算', () => {
    const carried = fact({
      activity_id: 'carried', kind: 'sleep',
      started_at: '2026-11-07T15:30:00Z',   // 上海 11-07 23:30
      ended_at: '2026-11-07T17:30:00Z',     // 上海 11-08 01:30
    });
    const visible = visibleRange(carried, timeline);
    expect(visible.crossesBackward).toBe(true);
    expect(formatRecordRange(visible, 'Asia/Shanghai')).toBe('00:00–01:30');
  });

  it('跨过展示窗口两端时用 API 给出的起止，兼容夏令时切换日', () => {
    const visible = visibleRange({
      started_at: '2026-03-08T04:30:00Z',
      ended_at: '2026-03-09T05:30:00Z',
    }, {
      display_window_start_at: '2026-03-08T05:00:00Z',
      display_window_end_at: '2026-03-09T04:00:00Z',
    });
    expect(visible.crossesBackward).toBe(true);
    expect(visible.crossesForward).toBe(true);
    expect(formatRecordRange(visible, 'America/New_York')).toBe('00:00–24:00');
  });

  it('恰好在午夜结束时显示 24:00，不标为跨到次日', () => {
    const visible = visibleRange({
      started_at: '2026-11-08T15:30:00Z',
      ended_at: TIMELINE.display_window_end_at,
    }, timeline);
    expect(visible.crossesForward).toBe(false);
    expect(formatRecordRange(visible, 'Asia/Shanghai')).toBe('23:30–24:00');
  });

  /**
   * 没有结束时间 = 时间点。它不参与跨天裁剪，也不该被写成区间。
   * 这一条单独存在，因为"用 started_at 和缺失的 ended_at 比日期"正好会让它出错。
   */
  it('没有结束时刻的记录只是时间点', () => {
    const point = fact({
      activity_id: 'point', kind: 'resting',
      started_at: '2026-11-08T08:00:00Z',
    });
    const visible = visibleRange(point, timeline);
    expect(visible).toEqual({
      start: '2026-11-08T08:00:00Z', end: null,
      crossesForward: false, crossesBackward: false, endsAtWindowEnd: false,
    });
    expect(formatRecordRange(visible, 'Asia/Shanghai')).toBe('16:00–—');
  });
});

describe('来源与类型都不露内部代码', () => {
  /**
   * `origin` 在后端是自由字符串，真实值是 `user_stated`（不是 `user_statement`）。
   * 漏一个拼法，界面上就会直接出现 `user_stated` 这种字段值。
   */
  it('user_stated 显示为「你说的」', () => {
    expect(factOriginLabel('user_stated')).toBe('你说的');
    expect(factOriginLabel('user_statement')).toBe('你说的');
    expect(factOriginLabel('simulated')).toBe('模拟日常');
    expect(factOriginLabel('tool_receipt')).toBe('工具回执');
  });

  it('未知来源显示「其他来源」而不是原值', () => {
    expect(factOriginLabel('weird_origin')).toBe('其他来源');
    expect(factOriginLabel('')).toBe('来源未标注');
  });
});

describe('每日日程按事情聚合', () => {
  const root = segment({ segment_id: 'story', title: '改纸船', is_leaf: false,
    detail: '只改开头，保留结尾。', layer: 'block' });
  const step = segment({ segment_id: 'step', parent_id: 'story', title: '打开前一版',
    display_start_at: '2026-11-08T00:35:00Z' });
  const other = segment({ segment_id: 'second', title: '改纸船',
    display_start_at: '2026-11-08T02:00:00Z', display_end_at: '2026-11-08T02:30:00Z' });
  const timeline = { ...TIMELINE, segments: [step, other, root] };
  const now = new Date('2026-11-08T00:30:00Z');

  it('父段有独立标题与原计划，后续步骤不抢占接下来，同名事项保留', () => {
    const html = renderToStaticMarkup(h(LifeDay, { timeline, now }));
    expect(html).toContain('只改开头，保留结尾。');
    expect(html).not.toContain('打开前一版');
    expect(html).toContain('10:00 起');
    expect(html.match(/data-testid="life-plan-(story|second)"/g)).toHaveLength(2);
    expect(futureSegments(timeline, now)).toEqual([root, other]);
  });

  it('重叠和不可见引用均不作关联，重复事实只保留一次', () => {
    const chat = fact({activity_id: 'a', kind: 'chatting', started_at: '2026-11-08T00:39:00Z'});
    const unknown = fact({...chat, activity_id: 'b', schedule_segment_id: 'gone'});
    const linked = fact({...chat, activity_id: 'c', schedule_segment_id: 'story'});
    const merged = mergeDayTimeline({...timeline, facts: [chat, unknown, linked, linked]});
    expect(merged.loose.map(r => r.fact.activity_id)).toEqual(['a', 'b']);
    expect(merged.bySegment.get('story')?.map(r => r.fact.activity_id)).toEqual(['c']);
    expect(merged.bySegment.has('step')).toBe(false);
    expect(merged.records).toHaveLength(3);
  });

  it.each([
    ['elapsed', '时段已过'], ['pending', '等待选择'], ['delegated', '另选了行动'],
    ['skipped', '本次已略过'], ['unverified', '进度待核实'],
  ] as const)('%s 没有活动依据，不按开始和结束字段宣称做过', (schedule_outcome, label) => {
    const item = fact({ activity_id: 'a', schedule_outcome, schedule_segment_id: 'story',
      kind: 'writing', state: 'running', evidence_kind: 'simulated_outcome',
      started_at: '2026-11-08T00:23:00Z', scene_valid_until: '2026-11-08T00:50:00Z' });
    const day = {...timeline, facts: [item]};
    const html = renderToStaticMarkup(h(LifeDay, { timeline: day, now }));
    expect(html).toContain(label);
    expect(html).not.toMatch(/正在写作|活动记录 1 条|模拟活动已结束/);
    const track = renderToStaticMarkup(h(LifeTimeline, {timeline: day, now}));
    expect(track).toContain(label);
    expect(track).not.toMatch(/08:23|模拟活动已结束/);
  });

  it('下一步尚未选择时，今天保留已有的实际进展', () => {
    const recorded = fact({activity_id:'saved', schedule_segment_id:'story', kind:'writing',
      started_at:'2026-11-08T00:23:00Z', ended_at:'2026-11-08T00:28:00Z'});
    const pending = fact({activity_id:'future', schedule_segment_id:'step', kind:'writing',
      schedule_outcome:'pending', evidence_kind:'clock_only'});
    for (const facts of [[recorded, pending], [pending, recorded]]) {
      const day = {...timeline, facts};
      const html = renderToStaticMarkup(h(LifeDay, {timeline:day, now}));
      expect(html).toContain('做过');
      expect(html).not.toContain('等待选择');
      expect(html).toContain('今日活动记录 1 条');
    }
  });

  it('仅有模拟行动依据和有效情景时显示正在模拟，过期不再宣称正在进行', () => {
    const item = fact({ activity_id: 'a', schedule_outcome: 'simulating', schedule_segment_id: 'step',
      state: 'running', kind: 'writing', origin: 'simulated', evidence_kind: 'clock_only',
      started_at: '2026-11-08T00:23:00Z', scene_valid_until: '2026-11-08T00:50:00Z' });
    const day = {...timeline, facts: [item]};
    const html = renderToStaticMarkup(h(LifeDay, {timeline: day, now, onInspect: () => {}}));
    expect(html).toContain('正在写作');
    expect(html).toContain('模拟日常');
    expect(html).toContain('查看关联安排 · 改纸船');
    expect(renderToStaticMarkup(h(LifeDay, {timeline: day, now: new Date(item.scene_valid_until!)})))
      .not.toContain('正在写作');
  });
});

it('今天只在主人看到有效大纲时保留原句，不重复标签或空间', () => {
  const focus = '留出傍晚，把相册的最后一页做完。';
  const render = (day_focus: string | null | undefined, owner: boolean) => renderToStaticMarkup(h(LifeDay, {
    timeline: { ...TIMELINE, day_focus }, owner,
  }));
  const view = render(focus, true);
  expect(view.split(focus)).toHaveLength(2);
  expect(view.indexOf('life-today-title')).toBeLessThan(view.indexOf(focus));
  expect(view.indexOf(focus)).toBeLessThan(view.indexOf('life-plan-list'));
  expect(render(focus, false)).not.toContain(focus);
  for (const empty of [null, undefined, '  ']) {
    expect(render(empty, true)).not.toContain('life-day-focus');
  }
});

it('稍后再想只向主人展示一行，不进入当前活动、接下来或安排列表', () => {
  const focus = '今天想把旧画翻出来。';
  const note = '吃过再看看要不要去湖边。';
  const view = (revisit_note: string | null | undefined, owner = true, timelineFailed = false) =>
    renderToStaticMarkup(h(LifeDay, {timeline: { ...TIMELINE, day_focus: focus, revisit_note }, owner, timelineFailed}));
  const owner = view(note);
  expect(owner.split(note)).toHaveLength(2);
  expect(owner.indexOf(note)).toBeGreaterThan(owner.indexOf(focus));
  expect(owner.indexOf(note)).toBeLessThan(owner.indexOf('life-plan-list'));
  expect(view(note, false)).not.toContain(note);
  expect(view(note, true, true)).not.toContain(note);
  expect(view(focus).split(focus)).toHaveLength(2);
  for (const absent of [null, undefined, '   ']) expect(view(absent)).not.toContain('life-day-revisit');
});

describe('休息事实和原计划', () => {
  const now = new Date('2026-11-08T00:10:00Z');
  const slept = {kind:'sleep' as const, started_at:'2026-11-07T15:33:00Z', ended_at:'2026-11-07T22:46:00Z',
    valid_until:null, interrupted:false};
  const nap = {kind:'rest' as const, started_at:'2026-11-08T00:03:00Z', ended_at:null,
    valid_until:'2026-11-08T00:17:00Z', interrupted:false};
  const night = segment({segment_id:'night', anchor_kind:'sleep', title:'预计休息', detail:'预计休息到早上',
    start_at:'2026-11-07T14:15:00Z', end_at:'2026-11-08T01:00:00Z',
    display_start_at:TIMELINE.display_window_start_at, display_end_at:'2026-11-08T01:00:00Z',
    continues_from_previous_day:true});
  function render(segments: LifeTimelineSegment[], at=now, owner=true, facts: LifeTimelineFact[] = []) {
    const props = {owner, timeline:{...TIMELINE, segments, facts}, now:at};
    return [renderToStaticMarkup(h(LifeDay,props)), renderToStaticMarkup(h(LifeTimeline,props))] as const;
  }

  it('只有未来睡眠锚点才写预计，历史记录的详情、标签和悬停不重复原文', () => {
    for (const at of [now, new Date(night.end_at)]) {
      for (const html of render([night],at)) {
        expect(html).toContain('休息时段');
        expect(html).toContain('暂无休息记录');
        expect(html).not.toMatch(/预计|未睡|已睡|正在睡|当前计划/);
      }
    }
    const upcoming = segment({segment_id:'later', anchor_kind:'sleep', title:'睡觉'});
    for (const html of render([upcoming])) expect(html).toContain('预计休息');
    const user = {...night, segment_id:'personal', anchor_kind:'', source:'user', title:'预计休息前整理便签'};
    for (const html of render([user])) expect(html).toContain(user.title);
  });

  it('保留自定的睡眠标题和失效提示，实际睡眠单列', () => {
    const custom = {...night, source:'user', title:'预计休息', detail:'合上手账', rest_periods:[slept]};
    for (const html of render([custom])) {
      expect(html).toContain('预计休息');
      expect(html).toContain('合上手账');
      expect(html).toContain('睡眠已结束');
    }
    for (const title of ['来源已失效的安排', '今晚把手账留在桌上']) {
      for (const html of render([{...night,title,detail:null}])) {
        expect(html).toContain(title);
        expect(html).not.toMatch(/预计休息|暂无休息记录/);
      }
    }
  });

  it('跨夜两段引用同一次入睡只记一次，主视图使用实际起止，时间轴另标原定区间', () => {
    const first = {...night, title:'睡觉', rest_periods:[slept]};
    const [today,track] = render([first,{...first, segment_id:'another'}]);
    for (const html of [today,track]) {
      expect(html.match(/睡眠已结束/g)).toHaveLength(1);
      expect(html).toContain('前一天 23:33');
      expect(html).toContain('06:46');
      expect(html).not.toMatch(/预计|暂无休息记录|正在睡觉/);
    }
    expect(today.split('life-plan-another')[0]).not.toContain('22:15');
    expect(track).toContain('原定 11-07 22:15–11-08 09:00');
  });

  it('多次入睡与中途小休按记录展示，失效不会把有效期直接写成实际结束', () => {
    const item = {...night, rest_periods:[nap, {...slept, interrupted:true}]};
    for (const html of render([item])) {
      expect(html).toContain('正在小休');
      expect(html).toContain('睡眠已中断');
      expect(html).toContain('前一天 23:33–06:46');
      expect(html).toContain('08:03');
      expect(html).toContain('计划至 08:17');
      expect(html).not.toMatch(/预计|正在睡觉|当前计划/);
    }
    for (const html of render([item],new Date(nap.valid_until))) {
      expect(html).toContain('结束时间未记录');
      expect(html).not.toMatch(/正在小休|小休已结束|08:17|预计/);
    }
  });

  it('中途小休保留活动标题，不从小休推断完成原计划，成员看不到私人记录', () => {
    const plan = segment({segment_id:'studio', title:'装订手账', rest_periods:[nap]});
    for (const html of render([plan])) {
      expect(html).toContain('装订手账');
      expect(html).toContain('正在小休');
      expect(html).not.toMatch(/已完成|做过|当前计划/);
    }
    for (const html of render([plan, {...night,rest_periods:[slept]}],now,false)) {
      expect(html).toContain('装订手账');
      expect(html).not.toMatch(/23:33|正在小休|睡眠已结束|08:03|08:17|暂无休息记录/);
    }
  });

  it('实际散步和原先想看水鸟分开，隐藏早先的意愿不会改写原题', () => {
    const plan = {...night, title:'打算沿河堤慢走看水鸟', anchor_kind:'', detail:'可能走到桥边'};
    const done = fact({activity_id:'walk', schedule_segment_id:plan.segment_id, schedule_outcome:'simulated',
      kind:'walk', state:'completed', origin:'simulated', evidence_kind:'simulated_outcome', simulation_name:'散步',
      started_at:'2026-11-08T00:02:00Z', ended_at:'2026-11-08T00:09:00Z'});
    const [today, track] = render([plan],now,true,[done]);
    expect(today).toContain('<strong>散步</strong>');
    expect(today).not.toMatch(/打算|水鸟|桥边|已完成/);
    expect(track).toContain(plan.title);
    expect(track).toContain(plan.detail);
    for (const page of [today,track]) {
      expect(page).toContain('模拟活动已结束');
      expect(page).not.toContain('看到了水鸟');
    }
  });

  it('原定吃早餐，实际只喝了水，不能把动作延续到时段结束或写成吃完了', () => {
    const plan = {...night, title:'打算吃早餐', detail:null, anchor_kind:''};
    const water = {description:'喝了水', occurred_at:'2026-11-08T00:05:00Z'};
    const food = {description:'吃了一部分', occurred_at:'2026-11-08T00:08:00Z'};
    const active = fact({activity_id:'b', schedule_segment_id:plan.segment_id, schedule_outcome:'simulating',
      kind:'meal', state:'running', origin:'simulated', evidence_kind:'clock_only', simulation_name:'日常活动',
      started_at:'2026-11-08T00:02:00Z', ended_at:null, scene_valid_until:'2026-11-08T00:15:00Z',
      body_actions:[water]});
    const [today, track] = render([plan],now,true,[active]);
    for (const html of [today, track]) {
      expect(html).toContain('喝了水');
      expect(html).toContain('08:05');
      expect(html).not.toMatch(/正在吃饭|正在喝水|吃了一部分|吃完|已完成/);
    }
    expect(today).not.toContain('<strong>打算吃早餐</strong>');
    expect(today).toContain('模拟记录');
    expect(today).not.toContain('进行中');
    expect(today).toContain('今日活动记录 1 条');
    for (const [state, status] of [['paused', '已暂停'], ['cancelled', '已取消'], ['failed', '未完成']] as const) {
      const stopped = {...active, state, schedule_outcome:'unverified' as const, scene_valid_until:null,
        simulation_name:null, ended_at:state === 'paused' ? null : '2026-11-08T00:08:00Z'};
      const [day, history] = render([plan],now,true,[stopped]);
      for (const html of [day, history]) {
        expect(html).toContain('喝了水');
        expect(html).toContain('08:05');
        expect(html).not.toMatch(/正在吃饭|正在喝水|已完成|模拟活动已结束/);
      }
      expect(day).toContain('今日活动记录 1 条');
      expect(history).toContain(status);
      for (const html of render([plan],now,false,[stopped])) expect(html).not.toMatch(/喝了水|08:05|今日活动记录/);
      for (const html of render([plan],now,true,[{...stopped,body_actions:[]}])) {
        expect(html).not.toMatch(/喝了水|08:05|今日活动记录/);
      }
    }
    const done = {...active, state:'completed', schedule_outcome:'simulated' as const, scene_valid_until:null,
      ended_at:'2026-11-08T00:09:00Z', evidence_kind:'simulated_outcome', body_actions:[water,food]};
    const recorded = render([plan],now,true,[done]);
    expect(recorded[0]).toContain('<time>08:08</time>');
    expect(recorded[0]).toContain('今日活动记录 2 条');
    expect(recorded[1]).toContain('模拟活动已结束');
    for (const html of recorded) {
      expect(html).toContain('喝了水');
      expect(html).toContain('吃了一部分');
      expect(html).toContain('08:08');
      expect(html).not.toMatch(/吃过早餐|正在吃饭|吃完|已完成/);
    }
    for (const html of render([plan],now,false,[done])) expect(html).not.toMatch(/喝了水|吃了一部分|08:05|08:08/);
    for (const html of render([plan],now,true,[{...done, schedule_outcome:'unverified'}])) {
      expect(html).not.toMatch(/喝了水|吃了一部分|模拟活动已结束/);
    }
  });

  it('休息按实际发生的次数统计，同一段内其他独立回执仍要保留', () => {
    const finished = {...nap, activity_id:'nap', ended_at:'2026-11-08T00:07:00Z', valid_until:null};
    const plan = {...night, title:'打算看完一本书', anchor_kind:'', detail:null, rest_periods:[finished]};
    const napRecord = fact({activity_id:'nap', schedule_segment_id:plan.segment_id, kind:'reading',
      state:'completed', origin:'simulated', schedule_outcome:'simulated', simulation_name:'日常活动',
      started_at:'2026-11-08T00:02:00Z', ended_at:'2026-11-08T00:09:00Z', evidence_kind:'simulated_outcome'});
    const [today, track] = render([plan],now,true,[napRecord]);
    expect(today).toContain('今日活动记录 1 条');
    for (const html of [today,track]) {
      expect(html).toContain('小休已结束');
      expect(html).toContain('原计划');
      expect(html).not.toMatch(/模拟活动已结束|已经读完|正在读书/);
    }
    const tool = fact({activity_id:'tool', schedule_segment_id:plan.segment_id, kind:'writing',
      state:'completed',origin:'tool_receipt',evidence_kind:'observed',
      started_at:'2026-11-08T00:01:00Z',ended_at:'2026-11-08T00:02:00Z'});
    const [both, full] = render([plan],now,true,[napRecord, tool]);
    expect(both).toContain('今日活动记录 2 条');
    expect(full).toContain('写作');
    expect(full).toContain('小休已结束');
    const water = {occurred_at:'2026-11-08T00:02:00Z',description:'喝了水'};
    const [mixed, details] = render([plan],now,true,[{...napRecord,body_actions:[water]}]);
    expect(mixed).toContain('今日活动记录 2 条');
    for (const html of [mixed,details]) {
      expect(html).toContain('小休已结束');
      expect(html).toContain('喝了水');
    }
    for (const html of render([plan],now,false,[napRecord])) expect(html).not.toContain('小休已结束');
  });

  it('新旧模拟结果只标一次来源，保留真实起止', () => {
    const item = {...night, title:'校对短篇', anchor_kind:'', detail:null};
    for (const schedule_outcome of [null, 'simulated'] as const) {
      const finished = fact({activity_id:'sim', schedule_segment_id:item.segment_id, schedule_outcome,
        kind:'writing', state:'completed', origin:'simulated', evidence_kind:'simulated_outcome',
        started_at:'2026-11-08T00:02:00Z', ended_at:'2026-11-08T00:09:00Z'});
      for (const html of render([item],now,true,[finished])) {
        expect(html).toContain('模拟活动已结束');
        expect(html).not.toMatch(/模拟 · |模拟日常|当前计划/);
        expect(html).toContain('08:02');
        expect(html).toContain('08:09');
      }
    }
  });

  it('时段已过不再催选择，真实暂停记录优先于过期的等待状态', () => {
    const past = new Date(night.end_at);
    const item = {...night, title:'试写合唱段落', anchor_kind:'', detail:null};
    const status = fact({activity_id:'waiting', schedule_segment_id:item.segment_id,
      evidence_kind:'clock_only', schedule_outcome:'pending'});
    for (const html of render([item],past,true,[status])) {
      expect(html).toContain('时段已过，执行未确认');
      expect(html).not.toMatch(/等待选择|做过|已完成/);
    }
    const written = fact({activity_id:'written', schedule_segment_id:item.segment_id, kind:'writing',
      state:'paused', started_at:'2026-11-07T20:00:00Z'});
    for (const html of render([item],past,true,[status,written])) {
      expect(html).toContain('已暂停');
      expect(html).not.toMatch(/等待选择|当前计划|执行未确认|已完成/);
    }
  });
});
