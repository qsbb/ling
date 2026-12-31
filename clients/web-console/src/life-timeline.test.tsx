/**
 * 生活时间轴（P8）的回归测试。
 *
 * 没有 DOM 测试库（与 `dashboard.test.ts` / `memory.test.ts` 同样的取舍）：
 * 用 `react-dom/server` 把组件渲染成字符串，对**结构、类名与文案**做断言。
 * 375 / 1440 的横向溢出由 `life-timeline.browser.test.tsx` 在真 Chromium 里量。
 *
 * 这一组测试盯的是契约里最容易做错的几条（docs/API-WEB-V1.md §11）：
 * - 两套日期/时区都要显示，不同时**解释**而不是抹平；
 * - 计划（虚线）与事实（实心）在类名与证据措辞上分开；
 * - `state` 六值各有文案，`unavailable` 有重试且不能说成"没安排"；
 * - 梦的三态不能合并；`hidden_*` 计数与空数组不是一回事；
 * - 尚未开始的睡眠锚点说"预计休息"；只有 confirmed+commitment 才能说"已约好"。
 */
import { readFileSync } from 'node:fs';
import { createElement as h } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import {
  buildSegmentTree,
  commitmentTag,
  createOutlineScheduler,
  DreamCardView,
  dreamView,
  evidenceLabel,
  formatInZone,
  GenerateScheduleButton,
  LifeTimeline,
  LifeTimelinePanel,
  outlineButtonLabel,
  OUTLINE_FORCE_PROMPT,
  outlineViewFromError,
  outlineViewFromJob,
  type OutlineJobApi,
  type OutlineJobView,
  type TimelinePanelApi,
  scheduleActionFor,
  submitFailureCopy,
  segmentEmptyText,
  segmentHeightPx,
  segmentPhase,
  TIMELINE_STATE_COPY,
  timezoneGapNote,
  TimelineTrack,
} from './components/LifeTimeline';
import { ApiError } from './api';
import type {
  DayIntentSummary,
  DreamCard,
  LifeTimelineFact,
  LifeTimelineOut,
  LifeTimelineSegment,
  OutlineJobOut,
  TimelineState,
} from './types';

/* ------------------------------------------------------------------ 夹具 */

const DISPLAY_TZ = 'Asia/Shanghai';
const ACTOR_TZ = 'America/New_York';

function segment(
  segmentId: string,
  overrides: Partial<LifeTimelineSegment> = {},
): LifeTimelineSegment {
  return {
    schema_version: 'v1',
    segment_id: segmentId,
    plan_id: 'plan-1',
    plan_day: '2026-11-07',
    parent_id: null,
    layer: 'block',
    is_leaf: true,
    status: 'current',
    revision: 3,
    source: 'model',
    anchor_kind: '',
    commitment_level: 'tentative',
    place_id: null,
    title: `段 ${segmentId}`,
    start_at: '2026-11-08T00:00:00Z',
    end_at: '2026-11-08T01:00:00Z',
    display_start_at: '2026-11-08T00:00:00Z',
    display_end_at: '2026-11-08T01:00:00Z',
    continues_from_previous_day: false,
    continues_next_day: false,
    ...overrides,
  };
}

function fact(
  activityId: string,
  overrides: Partial<LifeTimelineFact> = {},
): LifeTimelineFact {
  return {
    schema_version: 'v1',
    activity_id: activityId,
    state: 'completed',
    origin: 'simulated',
    evidence_kind: 'observed',
    scene_valid_until: null,
    started_at: '2026-11-08T00:05:00Z',
    ended_at: '2026-11-08T00:40:00Z',
    place_id: null,
    ...overrides,
  };
}

function intent(
  intentionId: string,
  overrides: Partial<DayIntentSummary> = {},
): DayIntentSummary {
  return {
    schema_version: 'v1',
    intention_id: intentionId,
    target_start_day: '2026-11-09',
    target_end_day: '2026-11-09',
    state: 'proposed',
    source_kind: 'model',
    visibility: 'actor_private',
    priority: 50,
    ...overrides,
  };
}

/** 一天：她的计划日（11-07，纽约）比你的今天（11-08，上海）早一天。 */
const SEGMENTS: LifeTimelineSegment[] = [
  // 21:00–06:00 上海 → 展开展示日窗口后只画 00:00–06:00，段首标「← 前一天」。
  segment('seg-night', {
    title: '睡觉',
    anchor_kind: 'sleep',
    start_at: '2026-11-07T13:00:00Z',
    end_at: '2026-11-07T22:00:00Z',
    display_start_at: '2026-11-07T16:00:00Z',
    display_end_at: '2026-11-07T22:00:00Z',
    continues_from_previous_day: true,
  }),
  // 08:00–12:00：父段（大块），下面挂小时段与分钟段。
  segment('seg-block', {
    title: '上午的工作块',
    is_leaf: false,
    start_at: '2026-11-08T00:00:00Z',
    end_at: '2026-11-08T04:00:00Z',
    display_start_at: '2026-11-08T00:00:00Z',
    display_end_at: '2026-11-08T04:00:00Z',
  }),
  segment('seg-hour', {
    title: '整理邮件',
    parent_id: 'seg-block',
    layer: 'hour',
    start_at: '2026-11-08T00:00:00Z',
    end_at: '2026-11-08T01:00:00Z',
    display_start_at: '2026-11-08T00:00:00Z',
    display_end_at: '2026-11-08T01:00:00Z',
  }),
  segment('seg-minute', {
    title: '回一封急件',
    parent_id: 'seg-hour',
    layer: 'minute',
    start_at: '2026-11-08T00:15:00Z',
    end_at: '2026-11-08T00:30:00Z',
    display_start_at: '2026-11-08T00:15:00Z',
    display_end_at: '2026-11-08T00:30:00Z',
  }),
  // 10:00–11:00：已确认的承诺锚点。
  segment('seg-commit', {
    title: '约定通话',
    layer: 'hour',
    anchor_kind: 'commitment',
    commitment_level: 'confirmed',
    start_at: '2026-11-08T02:00:00Z',
    end_at: '2026-11-08T03:00:00Z',
    display_start_at: '2026-11-08T02:00:00Z',
    display_end_at: '2026-11-08T03:00:00Z',
  }),
  // 23:30–次日 01:00 上海 → 展示日只画到 24:00，段尾标「→ 次日」。归属她的 11-08。
  segment('seg-midnight', {
    title: '夜间整理',
    layer: 'hour',
    plan_day: '2026-11-08',
    start_at: '2026-11-08T15:30:00Z',
    end_at: '2026-11-08T17:00:00Z',
    display_start_at: '2026-11-08T15:30:00Z',
    display_end_at: '2026-11-08T16:00:00Z',
    continues_next_day: true,
  }),
];

const FACTS: LifeTimelineFact[] = [
  fact('fact-clock', {
    evidence_kind: 'clock_only',
    state: 'completed',
    started_at: '2026-11-08T00:00:00Z',
    ended_at: '2026-11-08T00:10:00Z',
  }),
  fact('fact-observed', {
    evidence_kind: 'observed',
    schedule_segment_id: 'seg-block',
    started_at: '2026-11-08T00:15:00Z',
    ended_at: '2026-11-08T00:30:00Z',
  }),
];

const INTENTS: DayIntentSummary[] = [
  intent('intent-proposed', { state: 'proposed', source_kind: 'model', target_start_day: '2026-11-09', target_end_day: '2026-11-09' }),
  intent('intent-planned', { state: 'planned', source_kind: 'user', target_start_day: '2026-11-10', target_end_day: '2026-11-10' }),
  intent('intent-confirmed', { state: 'confirmed', source_kind: 'recurrence', target_start_day: '2026-11-11', target_end_day: '2026-11-13' }),
];

function timeline(overrides: Partial<LifeTimelineOut> = {}): LifeTimelineOut {
  return {
    schema_version: 'v1',
    state: 'ready',
    plan_state: 'ready',
    revision: 3,
    last_error_code: null,
    display_date: '2026-11-08',
    display_timezone: DISPLAY_TZ,
    display_timezone_source: 'preference',
    display_window_start_at: '2026-11-07T16:00:00Z',
    display_window_end_at: '2026-11-08T16:00:00Z',
    actor_timezone: ACTOR_TZ,
    actor_timezone_source: 'preference',
    plan_day: '2026-11-07',
    plan_window_start_at: '2026-11-07T05:00:00Z',
    plan_window_end_at: '2026-11-08T05:00:00Z',
    outline_due_at: '2026-11-07T02:00:00Z',
    timezone_source: 'preference',
    generated_at: '2026-11-07T13:45:00Z',
    segments: SEGMENTS,
    facts: FACTS,
    intents: INTENTS,
    horizon_unplanned: true,
    dream: {
      schema_version: 'v1',
      status: 'ready',
      origin: 'simulated',
      visibility: 'actor_private',
      title: '一条很长的走廊',
      narrative: '她在走廊里走了很久。',
      restricted: false,
    },
    superseded_segment_count: 2,
    hidden_segment_count: 0,
    hidden_fact_count: 0,
    hidden_intent_count: 0,
    has_private_content: false,
    note: null,
    ...overrides,
  };
}

const NOW = new Date('2026-11-08T00:10:00Z');

function renderTimeline(overrides: Partial<LifeTimelineOut> = {}, props: { defaultCollapsed?: string[]; onRetry?: () => void } = {}): string {
  return renderToStaticMarkup(
    h(LifeTimeline, { timeline: timeline(overrides), now: NOW, ...props }),
  );
}

/** 取某个 `data-testid` 开头的元素片段（到下一个同类标签结束），用于定位断言。 */
function sliceByTestId(html: string, testId: string, tag = 'li'): string {
  const at = html.indexOf(`data-testid="${testId}"`);
  expect(at, `找不到 data-testid=${testId}`).toBeGreaterThanOrEqual(0);
  const start = html.lastIndexOf(`<${tag}`, at);
  const end = html.indexOf(`</${tag}>`, at);
  expect(end).toBeGreaterThan(start);
  return html.slice(start, end + tag.length + 3);
}

const CSS = readFileSync(new URL('./timeline.css', import.meta.url), 'utf8');

/* -------------------------------------------------------------- 顶部与状态 */

describe('时间轴顶部：两套日期 / 时区 / 时间戳', () => {
  it('同时显示「你的今天」与「她的计划日」，日期不同时给出解释', () => {
    const html = renderTimeline();
    expect(html).toContain('你的今天（展示日）');
    expect(html).toContain('2026-11-08');
    expect(html).toContain(DISPLAY_TZ);
    expect(html).toContain('她的计划日');
    expect(html).toContain('2026-11-07');
    expect(html).toContain(ACTOR_TZ);
    // 不是同一个日期 -> 必须解释，而不是只写"今天"。
    const note = sliceByTestId(html, 'tl-tz-note', 'p');
    expect(note).toContain('她的计划日 2026-11-07');
    expect(note).toContain(DISPLAY_TZ);
    expect(note).toContain(ACTOR_TZ);
  });

  it('计划最近变更与生成到期分开显示', () => {
    const html = renderTimeline();
    expect(html).toContain('生成到期');
    expect(html).toContain('计划最近变更');
    // outline_due_at = 11-07T02:00Z -> 上海 10:00；generated_at 13:45Z -> 上海 21:45。
    expect(sliceByTestId(html, 'tl-due-at', 'dd')).toContain('11-07 10:00');
    expect(sliceByTestId(html, 'tl-generated-at', 'dd')).toContain('11-07 21:45');
    expect(html).not.toMatch(/更新于[^<]*<[^>]*>[^<]*生成到期/);
  });

  it('两侧时区相同、日期相同则不需要解释句', () => {
    expect(
      timezoneGapNote({
        display_date: '2026-11-08',
        display_timezone: 'Asia/Shanghai',
        plan_day: '2026-11-08',
        actor_timezone: 'Asia/Shanghai',
      }),
    ).toBeNull();
  });
});

describe('state 六值文案', () => {
  const allowed: TimelineState[] = ['ready', 'degraded', 'failed', 'pending', 'empty', 'unavailable'];

  it('每个状态都有自己的标签（不共用一句"没有安排"）', () => {
    const labels = allowed.map((state) => TIMELINE_STATE_COPY[state].label);
    expect(new Set(labels).size).toBe(allowed.length);
    for (const state of allowed) {
      const html = renderTimeline({ state, segments: [], facts: [], intents: [] });
      expect(html).toContain(`data-state="${state}"`);
      expect(html).toContain(TIMELINE_STATE_COPY[state].label);
    }
  });

  it('degraded / failed 把 last_error_code 当原因码原样展示', () => {
    const degraded = renderTimeline({ state: 'degraded', last_error_code: 'degraded_late' });
    expect(degraded).toContain('原因码：degraded_late');
    expect(degraded).toContain('按作息规则安排');

    const failed = renderTimeline({ state: 'failed', last_error_code: 'model_timeout' });
    expect(failed).toContain('原因码：model_timeout');
    expect(failed).toContain('生成失败');
    // 原因码不是给人看的中文解释，不能被替换成"出错了"。
    expect(failed).not.toContain('出错了');
  });

  it('ready / empty 不显示原因码', () => {
    expect(renderTimeline({ state: 'ready' })).not.toContain('原因码：');
    expect(renderTimeline({ state: 'empty', segments: [], facts: [], intents: [] })).not.toContain('原因码：');
  });

  it('展示服务端解释与确切的模型成功时间', () => {
    const html = renderTimeline({
      state: 'degraded',
      last_error_code: 'model_timeout',
      reason_explanation: '生成日程时模型请求超时。',
      last_model_outline_at: '2025-12-31T23:05:00Z',
    });
    expect(sliceByTestId(html, 'tl-reason', 'p')).toContain('生成日程时模型请求超时。');
    expect(sliceByTestId(html, 'tl-last-model', 'p')).toContain('2026-01-01 07:05');
    const unknown = renderTimeline({ state: 'failed', reason_explanation: null, last_model_outline_at: null });
    expect(sliceByTestId(unknown, 'tl-reason', 'p')).toContain('具体原因暂不明确');
    expect(sliceByTestId(unknown, 'tl-last-model', 'p')).toContain('未知');
  });

  it('只展示服务端可判断的未安排时段', () => {
    const missing = renderTimeline({ unplanned: null });
    expect(missing).not.toContain('data-testid="tl-unplanned"');
    const covered = renderTimeline({
      unplanned: {
        scope_start_at: '2026-11-07T16:00:00Z',
        scope_end_at: '2026-11-08T16:00:00Z',
        periods: [],
      },
    });
    expect(sliceByTestId(covered, 'tl-unplanned', 'section')).toContain('覆盖全部时段');
    const gap = renderTimeline({
      unplanned: {
        scope_start_at: '2026-11-07T16:00:00Z',
        scope_end_at: '2026-11-08T16:00:00Z',
        periods: [{ start_at: '2026-11-08T00:00:00Z', end_at: '2026-11-08T02:00:00Z' }],
      },
    });
    const section = sliceByTestId(gap, 'tl-unplanned', 'section');
    expect(section).toContain('11-08 08:00');
    expect(section).toContain('11-08 10:00');
    expect(section).not.toContain('覆盖全部时段');
  });

  it('夏令时回拨产生相同钟点时标出两端不同的偏移', () => {
    const html = renderTimeline({
      display_timezone: 'America/New_York',
      unplanned: {
        scope_start_at: '2026-11-01T04:00:00Z',
        scope_end_at: '2026-11-02T05:00:00Z',
        periods: [{ start_at: '2026-11-01T05:30:00Z', end_at: '2026-11-01T06:30:00Z' }],
      },
    });
    const section = sliceByTestId(html, 'tl-unplanned', 'section');
    expect(section).toContain('11-01 01:30 (GMT-4)–11-01 01:30 (GMT-5)');
    expect(section).toContain('11-01 00:00 (GMT-4)–11-02 00:00 (GMT-5)');
  });

  it('unavailable 给「重试」，且绝不显示成「今天没安排」', () => {
    const html = renderTimeline({
      state: 'unavailable',
      segments: [],
      facts: [],
      intents: [],
      generated_at: null,
    }, { onRetry: () => {} });
    expect(html).toContain('暂时无法读取');
    expect(html).toMatch(/<button[^>]*>[^<]*<svg.*<\/svg>\s*重试<\/button>/);
    expect(renderTimeline({ state: 'unavailable' })).not.toContain('重试');
    expect(html.match(/暂时无法读取日程/g)).toHaveLength(1);
    expect(html).not.toContain('暂无日程');
    // 空态/空事实/空意向的措辞一个都不能出现。
    expect(html).not.toContain('这一天还没有安排');
    expect(html).not.toContain('这一天没有计划段');
    expect(html).not.toContain('还没有带证据的活动记录');
  });

  it('empty / pending / failed 的空白文案各不相同', () => {
    const empty = renderTimeline({ state: 'empty', segments: [] });
    const pending = renderTimeline({ state: 'pending', segments: [] });
    const failed = renderTimeline({ state: 'failed', segments: [] });
    expect(empty).toContain('暂无日程');
    expect(pending).toContain('等待生成日程');
    expect(failed).toContain('日程生成失败');
    expect(new Set([
      segmentEmptyText({ state: 'empty', hidden_segment_count: 0 }),
      segmentEmptyText({ state: 'pending', hidden_segment_count: 0 }),
      segmentEmptyText({ state: 'failed', hidden_segment_count: 0 }),
    ]).size).toBe(3);
  });
});

/* ------------------------------------------------------------ 计划 vs 事实 */

describe('计划层与事实层分开', () => {
  it('计划是虚线/浅色的 .tl-seg--plan，事实是实心的 .tl-fact--solid', () => {
    const html = renderTimeline();
    expect(html).toContain('tl-seg--plan');
    expect(html).toContain('tl-fact--solid');
    // CSS 里确实用了虚线（类名不是唯一证据）。
    expect(CSS).toMatch(/\.tl-seg\s*\{[^}]*border: 1px dashed/);
    expect(CSS).toMatch(/\.tl-fact--solid\s*\{[^}]*border: 1px solid/);
  });

  it('clock_only 只写「时间到了」；observed / user_confirmed 才写「做过」', () => {
    expect(evidenceLabel('clock_only')).toBe('时间到了');
    expect(evidenceLabel('observed')).toBe('做过');
    expect(evidenceLabel('user_confirmed')).toContain('做过');

    const html = renderTimeline();
    expect(html).toContain('data-evidence="clock_only"');
    expect(html).toContain('时间到了');
    expect(html).toContain('data-evidence="observed"');
    expect(html).toContain('做过');
  });

  it('同一事实只出现一次：有证据的挂段内，clock_only 只进时间检查', () => {
    const html = renderTimeline();
    // clock_only 不再是时间线上的一条记录——它只出现在「时间检查」里。
    expect(html.split('data-testid="tl-check-fact-clock"').length - 1).toBe(1);
    expect(html.split('data-testid="tl-fact-fact-clock"').length - 1).toBe(0);
    // observed 挂在段内恰好一次；右列那份全量清单已经删掉，不会再有第二处。
    expect(html.split('data-testid="tl-fact-fact-observed"').length - 1).toBe(1);
    expect(html).not.toContain('data-testid="tl-fact-lane-fact-observed"');
  });

  /**
   * 有效期是判断"此刻"的唯一依据。
   *
   * 两条输入的差别**只在** `scene_valid_until`（相对 `NOW` 之前/之后），
   * 所以两条断言合起来才叫"按有效期判"：只看 state=running 的实现会让第二条绿、
   * 第一条也绿；只看"有没有结束时间"的实现两条都会绿。
   */
  it('有效期未过才标注「情景有效至」，过期后措辞退回「记录在此停下」', () => {
    const valid = renderTimeline({
      facts: [fact('fact-valid', {
        state: 'running',
        started_at: '2026-11-07T23:00:00Z',      // NOW=00:10Z，未结束
        scene_valid_until: '2026-11-08T09:00:00Z', // 比 NOW 晚 → 有效
      })],
    });
    expect(valid).toContain('情景有效至');
    expect(valid).toContain('进行中');

    const expired = renderTimeline({
      facts: [fact('fact-expired', {
        state: 'running',
        started_at: '2026-11-07T23:00:00Z',
        scene_valid_until: '2026-11-08T00:01:00Z', // 比 NOW 早 → 过期
      })],
    });
    expect(expired).not.toContain('情景有效至');
    expect(expired).not.toContain('进行中');
    expect(expired).toContain('记录在此停下');
  });
});

/* ------------------------------------------------------------ 跨天与悬停 */

describe('跨午夜标记与真实起止', () => {
  it('段首标「← 前一天」、段尾标「→ 次日」', () => {
    const html = renderTimeline();
    expect(html).toContain('← 前一天');
    expect(html).toContain('→ 次日');
  });

  it('tooltip 用真实 start_at/end_at，画位置用 display_*', () => {
    const html = renderTimeline();
    // 睡觉：真实 21:00（11-07）→ 06:00（11-08），展示日只画 00:00–06:00。
    expect(html).toContain('计划起止 11-07 21:00–11-08 06:00');
    expect(html).toContain('min-height:');
    // 绘制时间轴上它从 00:00 起（裁剪值），与真实起点不同。
    const night = sliceByTestId(html, 'tl-continues-from', 'span');
    expect(night).toContain('← 前一天');
    expect(html).toContain('00:00');
  });
});

/* ---------------------------------------------------------------- 层级 */

describe('层级折叠（parent_id）', () => {
  it('buildSegmentTree 把小时/分钟挂到父段下', () => {
    const tree = buildSegmentTree(SEGMENTS);
    const block = tree.find((node) => node.segment.segment_id === 'seg-block');
    expect(block).toBeDefined();
    expect(block?.children.map((child) => child.segment.segment_id)).toEqual(['seg-hour']);
    expect(block?.children[0]?.children.map((child) => child.segment.segment_id)).toEqual([
      'seg-minute',
    ]);
  });

  it('父段默认收起，展开后可见下属步骤', () => {
    const expanded = renderTimeline({}, { defaultCollapsed: [] });
    const toggle = sliceByTestId(expanded, 'tl-toggle-seg-block', 'button');
    expect(toggle).toContain('aria-expanded="true"');
    expect(expanded).toContain('data-testid="tl-seg-seg-hour"');
    expect(expanded).toContain('data-testid="tl-seg-seg-minute"');

    const collapsed = renderTimeline();
    const collapsedToggle = sliceByTestId(collapsed, 'tl-toggle-seg-block', 'button');
    expect(collapsedToggle).toContain('aria-expanded="false"');
    expect(collapsed).not.toContain('data-testid="tl-seg-seg-hour"');
    expect(collapsed).not.toContain('data-testid="tl-seg-seg-minute"');
  });

  it('折叠的主活动只预告下一步，明确略过后不再建议继续', () => {
    const parent = segment('feature', {is_leaf: false});
    const upcoming = segment('next', {parent_id: parent.segment_id, display_start_at: '2026-11-08T00:11:00Z', title: '录音'});
    expect(renderTimeline({segments: [parent, upcoming]})).toContain('计划下一步 · 08:11 录音');
    const skipped = fact('skip', {schedule_segment_id: parent.segment_id, schedule_outcome: 'skipped'});
    expect(renderTimeline({segments: [parent, upcoming], facts: [skipped]})).not.toContain('计划下一步');
  });

  it('block / hour / minute 用不同的层级类名（缩进与字号在 CSS 里）', () => {
    const html = renderTimeline({}, {defaultCollapsed: []});
    expect(html).toContain('tl-seg--layer-block');
    expect(html).toContain('tl-seg--layer-hour');
    expect(html).toContain('tl-seg--layer-minute');
    expect(CSS).toMatch(/\.tl-seg--layer-hour\s*\{[^}]*margin-left/);
    expect(CSS).toMatch(/\.tl-seg--layer-minute\s*\{[^}]*margin-left/);
    expect(CSS).toMatch(/\.tl-seg--layer-minute\s*\{[^}]*font-size/);
  });

  it('段高按时间比例，且有下限与上限', () => {
    // 长时段保留轻微高度差，同时避免休息段占满首屏。
    expect(segmentHeightPx(SEGMENTS.find((s) => s.segment_id === 'seg-night')!)).toBe(72);
    // 4 小时按紧凑比例折算，使用可读高度下限。
    expect(segmentHeightPx(SEGMENTS.find((s) => s.segment_id === 'seg-block')!)).toBe(56);
    // 短时段同样保证可读高度。
    expect(segmentHeightPx(SEGMENTS.find((s) => s.segment_id === 'seg-minute')!)).toBe(56);
    const html = renderTimeline();
    expect(html).toContain('min-height:56px');
    expect(html).toContain('min-height:56px');
  });
});

/* ---------------------------------------------------------------- 三态 */

describe('已过去 / 此刻 / 未到', () => {
  it('按展示区间与参照时刻判三态', () => {
    const byId = (id: string) => SEGMENTS.find((s) => s.segment_id === id)!;
    expect(segmentPhase(byId('seg-night'), NOW)).toBe('past');
    expect(segmentPhase(byId('seg-block'), NOW)).toBe('now');
    expect(segmentPhase(byId('seg-midnight'), NOW)).toBe('upcoming');

    const html = renderTimeline();
    expect(html).toContain('data-phase="past"');
    expect(html).toContain('data-phase="now"');
    expect(html).toContain('data-phase="upcoming"');
    expect(renderTimeline({facts:[]})).toContain('当前计划');
    expect(html).not.toContain('当前计划');
  });
});

/* ------------------------------------------------------------ 锚点与承诺 */

describe('锚点措辞', () => {
  it('已过的睡眠计划未附记录时，只展示休息时段，不推断已经入睡', () => {
    const html = renderTimeline();
    const sleep = sliceByTestId(html, 'tl-seg-seg-night', 'li');
    expect(sleep).toContain('休息时段');
    expect(sleep).not.toContain('预计休息');
    expect(html).not.toContain('睡着了');
    const sleepSegment = SEGMENTS.find((s) => s.segment_id === 'seg-night')!;
    expect(commitmentTag(sleepSegment)).toBeNull();
  });

  it('只有 commitment+confirmed 才是「已约好」', () => {
    const confirmedCommitment = segment('seg', {
      anchor_kind: 'commitment',
      commitment_level: 'confirmed',
    });
    expect(commitmentTag(confirmedCommitment)).toBe('已约好');

    const tentativeCommitment = segment('seg', {
      anchor_kind: 'commitment',
      commitment_level: 'tentative',
    });
    expect(commitmentTag(tentativeCommitment)).not.toContain('约好');

    const confirmedVariable = segment('seg', {
      anchor_kind: '',
      commitment_level: 'confirmed',
    });
    expect(commitmentTag(confirmedVariable)).not.toContain('约好');

    // 渲染层面同样成立：tentative 的 commitment 段不会出现"已约好"。
    const html = renderTimeline({
      segments: [tentativeCommitment],
      facts: [],
    });
    expect(html).not.toContain('已约好');
    expect(html).toContain('固定时段（未确认）');
  });

  it('已确认的承诺锚点渲染出「已约好」', () => {
    const html = renderTimeline();
    const commit = sliceByTestId(html, 'tl-seg-seg-commit', 'li');
    expect(commit).toContain('已约好');
  });
});

/* ---------------------------------------------------------------- 梦三态 */

describe('梦卡片三态', () => {
  it('dream=null → 暂无梦境记录（不是"看不到"）', () => {
    expect(dreamView(null)).toBe('none');
    const html = renderToStaticMarkup(h(DreamCardView, { dream: null }));
    expect(html).toContain('暂无梦境记录');
    expect(html).not.toContain('私有');
  });

  it('没有留下梦境片段时，不推断当晚是否做过梦', () => {
    const html = renderToStaticMarkup(h(DreamCardView, {
      dream: { schema_version: 'v1', status: 'no_dream', origin: 'simulated', visibility: 'actor_private',
        title: null, narrative: null, restricted: false },
    }));
    expect(html).toContain('当晚没有留下梦境片段');
    expect(html).not.toMatch(/当晚没有梦|未记录正文/);
  });

  it('restricted=true → 有记录但你看不到正文（不是"没有记录"）', () => {
    const restricted: DreamCard = {
      schema_version: 'v1',
      status: 'ready',
      origin: 'simulated',
      visibility: 'actor_private',
      title: null,
      narrative: null,
      restricted: true,
    };
    expect(dreamView(restricted)).toBe('restricted');
    const html = renderToStaticMarkup(h(DreamCardView, { dream: restricted }));
    expect(html).toContain('私密梦境，正文已隐藏');
    expect(html).not.toContain('暂无梦境记录');
  });

  it('看得到时标「模拟梦景」并给出正文', () => {
    const html = renderToStaticMarkup(
      h(DreamCardView, {
        dream: {
          schema_version: 'v1',
          status: 'ready',
          origin: 'simulated',
          visibility: 'actor_private',
          title: '一条很长的走廊',
          narrative: '她在走廊里走了很久。',
          restricted: false,
        },
      }),
    );
    expect(dreamView({ restricted: false } as DreamCard)).toBe('content');
    expect(html).toContain('模拟梦景');
    expect(html).toContain('一条很长的走廊');
    expect(html).toContain('她在走廊里走了很久。');
  });
});

/* ---------------------------------------------------------------- 意向 */

describe('未来意向区', () => {
  it('意向独立展示，不推断未来日程状态', () => {
    const html = renderTimeline();
    expect(html).toContain('data-testid="tl-intents"');
    expect(html).toContain('未来 7 天的意向');
    expect(html).not.toMatch(/未来日还未生成大纲|D\+1/);
  });

  it('三种 state 的措辞：候选 / 想·考虑 / 已确认目标但时段待定', () => {
    const html = renderTimeline();
    expect(html).toContain('候选');
    expect(html).toContain('考虑中');
    expect(html).toContain('日期已选，时段待定');
    // confirmed 也**不能**说"已约好"。
    const intents = sliceByTestId(html, 'tl-intents', 'section');
    expect(intents).not.toContain('已约好');
    expect(intents).not.toContain('约好');
  });

  it('只有可见意向参与展示，隐藏条数不改变空态', () => {
    const empty = renderTimeline({ intents: [] });
    const hidden = renderTimeline({ intents: [], hidden_intent_count: 2, has_private_content: true });
    expect(empty).toContain('暂无可见意向');
    expect(hidden).not.toContain('意向 2 条');
    expect(sliceByTestId(hidden, 'tl-intents', 'section')).toBe(sliceByTestId(empty, 'tl-intents', 'section'));
  });
});

describe('私密内容与空数组', () => {
  it('即使旧服务给出了隐藏计数，也不展示私密条数或据此推算空档', () => {
    const html = renderTimeline({
      segments: [], facts: [], intents: [],
      hidden_segment_count: 3, hidden_fact_count: 2, hidden_intent_count: 1, has_private_content: true,
      unplanned: {
        scope_start_at: '2026-11-07T16:00:00Z', scope_end_at: '2026-11-08T16:00:00Z',
        periods: [{ start_at: '2026-11-08T00:30:00Z', end_at: '2026-11-08T01:00:00Z' }],
      },
    });
    expect(html).not.toMatch(/已隐藏私密内容|计划段 3 条|活动 2 条|意向 1 条|已替换|tl-unplanned/);
  });
});

/* ---------------------------------------------------------------- 时区 */

describe('时区换算', () => {
  it('同一 UTC 瞬时按给定 IANA 时区显示，不读浏览器时区', () => {
    expect(formatInZone('2026-11-07T16:00:00Z', 'Asia/Shanghai')).toBe('00:00');
    expect(formatInZone('2026-11-07T16:00:00Z', 'America/New_York')).toBe('11:00');
    expect(formatInZone('2026-11-07T16:00:00Z', 'UTC')).toBe('16:00');
  });

  it('非法时区退回 UTC，而不是浏览器本地时区', () => {
    expect(formatInZone('2026-11-07T16:00:00Z', 'Not/AZone')).toBe('16:00');
  });
});

/* -------------------------------------------------------- 直接渲染子轨道 */

describe('TimelineTrack 单独渲染', () => {
  it('只有子段、父段缺失时，子段被当成根段画出来（不静默吞掉）', () => {
    const orphan = segment('seg-orphan', { parent_id: 'missing-parent' });
    const html = renderToStaticMarkup(
      h(TimelineTrack, {
        segments: [orphan],
        bySegment: new Map(),
        timeZone: DISPLAY_TZ,
        timeline: timeline(),
        now: NOW,
      }),
    );
    expect(html).toContain('data-testid="tl-seg-seg-orphan"');
  });
});

/* ------------------------------------------------------ 手动生成日程 */

function job(overrides: Partial<OutlineJobOut> = {}): OutlineJobOut {
  return {
    schema_version: 'v1',
    job_id: 'job-1',
    plan_day: '2026-11-07',
    state: 'queued',
    note: '已经排上队了，她正在准备，稍等一下再看',
    revision: 1,
    plan_state: 'pending',
    reason_code: null,
    enqueued: true,
    ...overrides,
  };
}

/** 假时钟：`sleep` 只推进时间，不真的等。 */
function fakeClock() {
  let t = 0;
  return {
    now: () => t,
    sleep: async (ms: number) => {
      t += ms;
    },
    elapsed: () => t,
  };
}

describe('生成日程：按钮该出现什么、点下去会怎样', () => {
  it('空态/无计划行 → 「生成今天的日程」；ready/degraded → 「重新生成」（要 force）', () => {
    expect(scheduleActionFor(null, 'empty')).toBe('generate');
    expect(scheduleActionFor('pending', 'pending')).toBe('generate');
    expect(scheduleActionFor('failed', 'failed')).toBe('generate');
    expect(scheduleActionFor('ready', 'ready')).toBe('regenerate');
    expect(scheduleActionFor('degraded', 'degraded')).toBe('regenerate');
    // 读不到 ≠ 没生成：不给按钮，免得重复请求模型。
    expect(scheduleActionFor('ready', 'unavailable')).toBe('none');
    expect(scheduleActionFor('whatever', 'ready')).toBe('none');
  });

  it('按钮文案：生成中说「已提交，正在生成…」，空闲时按状态给「生成/重新生成」', () => {
    expect(outlineButtonLabel('generate', false)).toBe('生成日程');
    expect(outlineButtonLabel('regenerate', false)).toBe('刷新日程');
    expect(outlineButtonLabel('generate', true)).toBe('已提交，正在生成…');
  });

  it('作业状态 → 界面状态：queued/running 只能是"正在生成"，unknown 不猜成功', () => {
    expect(outlineViewFromJob(job({ state: 'queued' })).phase).toBe('polling');
    expect(outlineViewFromJob(job({ state: 'running', note: '她正在排这一天的日程' })).note).toBe(
      '她正在排这一天的日程',
    );
    expect(outlineViewFromJob(job({ state: 'ready', note: '这一天的日程已经排好了' })).phase).toBe(
      'ready',
    );
    expect(outlineViewFromJob(job({ state: 'degraded', note: '已按规则铺了一版' })).phase).toBe(
      'degraded',
    );
    expect(outlineViewFromJob(job({ state: 'unchanged', note: '今天已经生成过，没有重新生成' })).phase).toBe(
      'unchanged',
    );
    expect(outlineViewFromJob(job({ state: 'failed', note: '没排出来' })).phase).toBe('failed');
    expect(outlineViewFromJob(job({ state: 'blocked', note: '上次规划未完成，可以重新尝试。' })).phase).toBe('failed');
    expect(outlineViewFromJob(job({ state: '猜不到的状态', note: '' })).phase).toBe('failed');
  });

  it('reason_code 不进界面文案（只给日志与测试）', () => {
    const view = outlineViewFromJob(
      job({ state: 'failed', note: '这一天的日程没排出来，可以再试一次', reason_code: 'budget_exhausted' }),
    );
    expect(view.note).not.toContain('budget_exhausted');
    expect(JSON.stringify(view)).not.toContain('budget_exhausted');
  });

  it('409 用后端的人话；429 固定文案；网络/5xx 可重试，409 不可', () => {
    expect(
      submitFailureCopy(new ApiError(409, 'conflict', '自主生活已暂停，日程未更改')),
    ).toBe('自主生活已暂停，日程未更改');
    expect(submitFailureCopy(new ApiError(429, 'rate_limited', '点得太快了，稍等一下再试'))).toBe(
      '请求暂时受限，请稍后再试',
    );
    expect(submitFailureCopy(new ApiError(422, 'invalid_request', '只能生成 2026-11-08 或 2026-11-09 的日程'))).toBe(
      '只能生成今天或明天的日程，刷新页面后再试',
    );
    expect(submitFailureCopy(new ApiError(403, 'forbidden', '只有主人可以触发日程生成'))).toContain('只有主人');

    expect(outlineViewFromError(new ApiError(0, 'network_error', '无法连接服务端')).retryable).toBe(true);
    expect(outlineViewFromError(new ApiError(500, 'internal', '服务端内部错误')).retryable).toBe(true);
    expect(outlineViewFromError(new ApiError(409, 'conflict', '上次规划未完成，可以重新尝试。')).retryable).toBe(false);
  });

  it('提交 202 → 轮询 running → ready：只发一次、按钮/状态跟着变、终态后刷新时间轴', async () => {
    const creates: { plan_day: string; force: boolean; request_id: string }[] = [];
    const polls: string[] = [];
    const changes: OutlineJobView[] = [];
    let settled = 0;
    const states = ['running', 'ready'];
    const api: OutlineJobApi = {
      async createOutlineJob(body) {
        creates.push(body);
        return job({ state: 'queued', note: '已经排上队了，她正在准备，稍等一下再看' });
      },
      async outlineJob(jobId) {
        polls.push(jobId);
        const state = states.shift() ?? 'ready';
        return job({
          state,
          note: state === 'ready' ? '这一天的日程已经排好了' : '她正在排这一天的日程',
        });
      },
    };
    const clock = fakeClock();
    const scheduler = createOutlineScheduler({
      api,
      onChange: (next) => changes.push(next),
      onSettled: () => {
        settled += 1;
      },
      sleep: clock.sleep,
      now: clock.now,
      makeRequestId: () => 'rid-fixed',
    });

    const view = await scheduler.submit('2026-11-07', false);

    expect(creates).toEqual([{ plan_day: '2026-11-07', force: false, request_id: 'rid-fixed' }]);
    expect(polls).toEqual(['job-1', 'job-1']);
    expect(changes.map((item) => item.phase)).toEqual(['polling', 'polling', 'ready']);
    expect(changes[0]?.note).toBe('已经排上队了，她正在准备，稍等一下再看');
    expect(view.phase).toBe('ready');
    expect(settled).toBe(1);
  });

  it('双重点击只提交一次，两次用同一个 request_id', async () => {
    const creates: { plan_day: string; force: boolean; request_id: string }[] = [];
    let ids = 0;
    const api: OutlineJobApi = {
      async createOutlineJob(body) {
        creates.push(body);
        return job({ state: 'unchanged', note: '今天已经生成过，没有重新生成' });
      },
      async outlineJob() {
        return job({ state: 'ready' });
      },
    };
    const clock = fakeClock();
    const scheduler = createOutlineScheduler({
      api,
      onChange: () => undefined,
      sleep: clock.sleep,
      now: clock.now,
      makeRequestId: () => `rid-${++ids}`,
    });

    const [first, second] = await Promise.all([
      scheduler.submit('2026-11-07', false),
      scheduler.submit('2026-11-07', false),
    ]);

    expect(creates).toHaveLength(1);
    expect(creates[0]?.request_id).toBe('rid-1');
    expect(ids).toBe(1);
    expect(first).toBe(second);
    expect(first.phase).toBe('unchanged');
  });

  it('网络失败后重试复用同一个 request_id（后端据此幂等）', async () => {
    const creates: string[] = [];
    let attempt = 0;
    const api: OutlineJobApi = {
      async createOutlineJob(body) {
        creates.push(body.request_id);
        attempt += 1;
        if (attempt === 1) throw new ApiError(0, 'network_error', '无法连接服务端');
        return job({ state: 'unchanged', note: '今天已经生成过，没有重新生成' });
      },
      async outlineJob() {
        return job({ state: 'ready' });
      },
    };
    let ids = 0;
    const clock = fakeClock();
    const scheduler = createOutlineScheduler({
      api,
      onChange: () => undefined,
      sleep: clock.sleep,
      now: clock.now,
      makeRequestId: () => `rid-${++ids}`,
    });

    const failed = await scheduler.submit('2026-11-07', false);
    expect(failed.phase).toBe('error');
    expect(failed.retryable).toBe(true);
    expect(scheduler.pendingRequestId).toBe('rid-1');

    const view = await scheduler.retry();
    expect(creates).toEqual(['rid-1', 'rid-1']);
    expect(view?.phase).toBe('unchanged');
    expect(ids).toBe(1);
  });

  it('60 秒还没到终态 → 只能说"还在生成"，绝不说成功', async () => {
    const api: OutlineJobApi = {
      async createOutlineJob() {
        return job({ state: 'queued' });
      },
      async outlineJob() {
        return job({ state: 'running', note: '她正在排这一天的日程' });
      },
    };
    const clock = fakeClock();
    let settled = 0;
    const scheduler = createOutlineScheduler({
      api,
      onChange: () => undefined,
      onSettled: () => {
        settled += 1;
      },
      sleep: clock.sleep,
      now: clock.now,
      pollMs: 1500,
      maxMs: 60_000,
      makeRequestId: () => 'rid-timeout',
    });

    const view = await scheduler.submit('2026-11-07', false);

    expect(view.phase).toBe('timeout');
    expect(view.note).toBe('还在生成，可以稍后刷新看看');
    expect(view.note).not.toContain('成功');
    expect(clock.elapsed()).toBeGreaterThanOrEqual(60_000);
    expect(settled).toBe(1);
  });

  it('force=true 真的进请求体（重排）；unchanged 不轮询也不说重新生成', async () => {
    const creates: { plan_day: string; force: boolean; request_id: string }[] = [];
    let polls = 0;
    const api: OutlineJobApi = {
      async createOutlineJob(body) {
        creates.push(body);
        return job({ state: 'unchanged', note: '今天已经生成过，没有重新生成' });
      },
      async outlineJob() {
        polls += 1;
        return job({ state: 'ready' });
      },
    };
    const clock = fakeClock();
    const scheduler = createOutlineScheduler({
      api,
      onChange: () => undefined,
      sleep: clock.sleep,
      now: clock.now,
      makeRequestId: () => 'rid-force',
    });

    const view = await scheduler.submit('2026-11-07', true);

    expect(creates[0]?.force).toBe(true);
    expect(polls).toBe(0);
    expect(view.phase).toBe('unchanged');
    expect(view.note).toBe('今天已经生成过，没有重新生成');
  });

  it('409 直接显示后端 note，不轮询作业', async () => {
    let polls = 0;
    const api: OutlineJobApi = {
      async createOutlineJob() {
        throw new ApiError(
          409,
          'conflict',
          '自主生活已暂停，日程未更改',
          false,
          '计划日 2026-11-07 的手动生成没有开始。',
        );
      },
      async outlineJob() {
        polls += 1;
        return job({ state: 'ready' });
      },
    };
    const clock = fakeClock();
    const changes: OutlineJobView[] = [];
    const scheduler = createOutlineScheduler({
      api,
      onChange: (next) => changes.push(next),
      sleep: clock.sleep,
      now: clock.now,
    });

    const view = await scheduler.submit('2026-11-07', false);

    expect(view.phase).toBe('error');
    expect(view.note).toBe('自主生活已暂停，日程未更改');
    expect(view.retryable).toBe(false);
    expect(polls).toBe(0);
    expect(JSON.stringify(changes)).not.toContain('budget_exhausted');
  });
});

describe('生成日程：无障碍与禁用态（SSR）', () => {
  it('生成中：按钮禁用、aria-busy、文案与状态都更新，状态区 aria-live=polite', () => {
    const html = renderToStaticMarkup(
      h(GenerateScheduleButton, {
        planDay: '2026-11-07',
        action: 'generate',
        busy: true,
        status: '已经排上队了，她正在准备，稍等一下再看',
        statusTone: 'info',
        onGenerate: () => undefined,
        forcePrompt: OUTLINE_FORCE_PROMPT,
      }),
    );
    expect(html).toContain('已提交，正在生成…');
    expect(html).toMatch(/data-testid="tl-generate-button"[^>]*disabled/);
    expect(html).toContain('aria-busy="true"');
    expect(html).toContain('aria-live="polite"');
    expect(html).toContain('已经排上队了，她正在准备');
    expect(html).toContain('2026-11-07');
  });

  it('ready 后可以刷新日程，确认文案说明只考虑未开始的段', () => {
    const html = renderToStaticMarkup(
      h(GenerateScheduleButton, {
        planDay: '2026-11-07',
        action: 'regenerate',
        busy: false,
        status: '这一天的日程已经排好了',
        statusTone: 'info',
        onGenerate: () => undefined,
        forcePrompt: OUTLINE_FORCE_PROMPT,
      }),
    );
    expect(html).toContain('刷新日程');
    expect(html).not.toContain('disabled');
    expect(OUTLINE_FORCE_PROMPT).toContain('尚未开始的计划');
    expect(OUTLINE_FORCE_PROMPT).toContain('确认的约定将保留');
  });

  it('409 的 note 显示在状态区，且整段 HTML 不含 reason_code', () => {
    const view = outlineViewFromError(
      new ApiError(409, 'conflict', '自主生活已暂停，日程未更改'),
    );
    const html = renderToStaticMarkup(
      h(GenerateScheduleButton, {
        planDay: '2026-11-07',
        action: 'generate',
        busy: false,
        status: view.note,
        statusTone: 'error',
        onGenerate: () => undefined,
        forcePrompt: OUTLINE_FORCE_PROMPT,
      }),
    );
    expect(html).toContain('自主生活已暂停，日程未更改');
    expect(html).not.toContain('budget_exhausted');
    expect(html).toContain('data-tone="error"');
  });
});

/* ------------------------------------------- 面板：目标日只听时间轴的 */

/**
 * 面板在 SSR 下停在加载态（effect 里的取数还没跑），所以这里测的是**按钮的
 * 取值规则**本身：目标日永远来自时间轴的 `plan_day`。点下去的完整流程
 * （提交→轮询→ready→重新生成）由 `life-timeline.browser.test.tsx` 在真浏览器里测。
 */
describe('生成按钮的目标日只取时间轴的 plan_day（不按浏览器时区算）', () => {
  it('display_date 与 plan_day 不同时，按钮带的是 plan_day', () => {
    const html = renderToStaticMarkup(
      h(GenerateScheduleButton, {
        // 夹具里 display_date=11-08（你的今天），plan_day=11-07（她的计划日）
        planDay: '2026-11-07',
        action: 'generate',
        busy: false,
        status: null,
        statusTone: 'info',
        onGenerate: () => undefined,
        forcePrompt: OUTLINE_FORCE_PROMPT,
      }),
    );
    expect(html).toContain('data-target-day="2026-11-07"');
    expect(html).not.toContain('2026-11-08');
  });

  it('面板没有注入 client 时用真实 api（类型契约仍在）', () => {
    // 只要类型成立即可：面板默认 client = api，注入后走假实现。
    const client: TimelinePanelApi = {
      async lifeTimeline() {
        return timeline();
      },
      async createOutlineJob() {
        return job();
      },
      async outlineJob() {
        return job();
      },
    };
    expect(typeof client.lifeTimeline).toBe('function');
    // 组件存在且可被渲染成元素（SSR 下是加载态，不取数）。
    const html = renderToStaticMarkup(h(LifeTimelinePanel, {}));
    expect(html).toContain('data-testid="life-timeline-panel"');
  });
});

describe('轮询失败 vs 超时', () => {
  it('轮询中途报错：显示错误，不许被"还在生成"覆盖', async () => {
    const api: OutlineJobApi = {
      async createOutlineJob() {
        return job({ state: 'queued', note: '已提交' });
      },
      async outlineJob() {
        throw new ApiError(503, 'internal', '服务端内部错误');
      },
    };
    const views: OutlineJobView[] = [];
    const view = await createOutlineScheduler({
      api,
      pollMs: 1,
      maxMs: 50,
      sleep: async () => {},
      onChange: (v) => views.push(v),
    }).submit('2026-11-07', false);

    expect(view.phase).toBe('error');
    expect(view.retryable).toBe(true);
    expect(views.map((v) => v.phase)).not.toContain('timeout');
  });
});
