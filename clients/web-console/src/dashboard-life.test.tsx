/**
 * 总览新增两块摘要（`today_outline` / `intent_teaser`）的回归测试。
 *
 * 为什么单独一个文件：`dashboard.test.ts` 盯的是"哪条路由渲染哪个页面"与
 * 旧卡片（日程/承诺），这两块是新契约（docs/API-WEB-V1.md §11.9），要钉的是
 * 三条新行为：
 *
 * 1. `relation` 三值（now / next / anchor）各有各的中文，**不能合并**；
 * 2. 两块各有自己的 `status`，一块坏不影响另一块（后端 `_guard` 逐块兜底）；
 * 3. 空态要分状态：没安排 / 还没生成 / 读不到，不能都说成"没内容"。
 *
 * 与仓库其它测试一样用 SSR 断言结构；375/1440 的横向溢出交给
 * `life-timeline.browser.test.tsx`。
 */
import { createElement as h } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  DashboardBody, TodayOutlineBody,
  intentTeaserSourceLabel,
  intentTeaserStateLabel,
  outlineStateLabel,
  relationLabel,
  RELATION_LABEL,
} from './components/DashboardPage';
import type { DashboardResponse, DashboardSection, IntentTeaserOut, TodayOutlineOut } from './types';

/* ------------------------------------------------------------------ 夹具 */

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-11-08T00:30:00Z'));
});
afterEach(() => { vi.useRealTimers(); });

const TODAY: TodayOutlineOut = {
  schema_version: 'v1',
  state: 'ready',
  display_date: '2026-11-08',
  display_timezone: 'Asia/Shanghai',
  plan_day: '2026-11-07',
  actor_timezone: 'America/New_York',
  items: [
    {
      schema_version: 'v1',
      segment_id: 'seg-now',
      relation: 'now',
      title: '整理邮件',
      start_at: '2026-11-08T00:00:00Z',
      end_at: '2026-11-08T01:00:00Z',
    },
    {
      schema_version: 'v1',
      segment_id: 'seg-next',
      relation: 'next',
      title: '出门散步',
      start_at: '2026-11-08T02:00:00Z',
      end_at: '2026-11-08T03:00:00Z',
    },
    {
      schema_version: 'v1',
      segment_id: 'seg-anchor',
      relation: 'anchor',
      title: '约定通话',
      start_at: '2026-11-08T04:00:00Z',
      end_at: '2026-11-08T05:00:00Z',
    },
  ],
  note: null,
};

const INTENT: IntentTeaserOut = {
  schema_version: 'v1',
  horizon_unplanned: true,
  items: [
    {
      schema_version: 'v1',
      intention_id: 'intent-1',
      title: '想去看海',
      target_start_day: '2026-11-09',
      target_end_day: '2026-11-09',
      state: 'planned',
      source_kind: 'user',
    },
    {
      schema_version: 'v1',
      intention_id: 'intent-2',
      title: '整理旧照片',
      target_start_day: '2026-11-10',
      target_end_day: '2026-11-12',
      state: 'confirmed',
      source_kind: 'recurrence',
    },
  ],
  note: null,
};

function section(
  status: DashboardSection['status'],
  data: unknown,
): DashboardSection {
  return {
    status,
    as_of: '2026-11-08T00:10:00Z',
    data: data as Record<string, unknown> | null,
  };
}

/**
 * 12 个分段都给同一份"有内容"的载荷，只把两块生活摘要换成测试指定的状态。
 *
 * 用整个网格渲染而不是只渲染两张卡：区块顺序与"一块坏不影响别块"都是
 * **整页**的性质，只渲染局部就测不到它们（§5 的验收要求是整页口径）。
 */
const FILLER = {
  status: 'ok' as const,
  as_of: '2026-11-08T00:10:00Z',
  data: {},
};

function dashboardFixture(today: DashboardSection, intent: DashboardSection): DashboardResponse {
  return {
    schema_version: 'v1',
    generated_at: '2026-11-08T00:12:00Z',
    timezone: 'Asia/Shanghai',
    sections: {
      activity: { status: 'ok', as_of: FILLER.as_of, data: { state: 'running', kind: 'reading', origin: 'simulated' } },
      affect: { status: 'ok', as_of: FILLER.as_of, data: { emotion: 'calm', intensity: 0.4 } },
      presence: { status: 'ok', as_of: FILLER.as_of, data: { availability: 'available', energy: 80, social_load: 10 } },
      proactive: { status: 'ok', as_of: FILLER.as_of, data: { pending_count: 0, delivery_enabled: true } },
      agenda: { status: 'empty', as_of: FILLER.as_of, data: { plans: [], commitments: [], goals: [] } },
      memories: { status: 'ok', as_of: FILLER.as_of, data: { items: [] } },
      timeline: { status: 'ok', as_of: FILLER.as_of, data: { items: [] } },
      relationship: { status: 'ok', as_of: FILLER.as_of, data: { familiarity: 0.5, trust: 0.5 } },
      connectivity: { status: 'ok', as_of: FILLER.as_of, data: { channels: [], bound_model_roles: ['dialogue.fast'] } },
      phone: FILLER,
      today_outline: today,
      intent_teaser: intent,
    },
  };
}

function renderCards(
  today: DashboardSection,
  intent: DashboardSection,
  agenda?: DashboardSection,
): string {
  const data = dashboardFixture(today, intent);
  if (agenda) data.sections.agenda = agenda;
  return renderToStaticMarkup(
    h(DashboardBody, {
      data,
      onOpenNow: () => undefined,
      onOpenChat: () => undefined,
      onOpenSettings: () => undefined,
      onRetry: () => undefined,
    }),
  );
}

/** 取出某张卡片（`data-testid="dash-<title>"`）的 HTML 片段。 */
function card(html: string, title: string): string {
  const marker = `data-testid="dash-${title}"`;
  const at = html.indexOf(marker);
  expect(at, `找不到卡片 ${title}`).toBeGreaterThanOrEqual(0);
  const start = html.lastIndexOf('<section', at);
  const end = html.indexOf('</section>', at);
  expect(end).toBeGreaterThan(start);
  return html.slice(start, end + '</section>'.length);
}

/* ------------------------------------------------------------------ 测试 */

describe('today_outline：relation 文案', () => {
  it('now / next / anchor 三种关系分别有中文，且不合并', () => {
    expect(RELATION_LABEL.now).toBe('当前计划');
    expect(RELATION_LABEL.next).toBe('接下来');
    expect(RELATION_LABEL.anchor).toBe('已约定');
    expect(relationLabel('now')).toBe('当前计划');
    expect(relationLabel('next')).toBe('接下来');
    expect(relationLabel('anchor')).toBe('已约定');
    // 未知值原样显示，不静默吞成"未知"。
    expect(relationLabel('later')).toBe('later');
  });

  it('每条摘要按自己的 relation 渲染标签，并带 data-relation', () => {
    const html = card(renderCards(section('ok', TODAY), section('ok', INTENT)), '今天的安排');
    expect(html).toContain('data-relation="now"');
    expect(html).toContain('data-relation="next"');
    expect(html).toContain('data-relation="anchor"');
    expect(html).toContain('当前计划');
    expect(html).toContain('接下来');
    expect(html).toContain('已约定');
    expect(html).toContain('整理邮件');
    expect(html).toContain('出门散步');
  });

  it('时间按区块自带的 display_timezone 显示（不是浏览器时区）', () => {
    const html = card(renderCards(section('ok', TODAY), section('ok', INTENT)), '今天的安排');
    // 00:00Z -> 上海 08:00；02:00Z -> 10:00。
    expect(html).toContain('08:00–09:00');
    expect(html).toContain('10:00–11:00');
  });

  it('两侧日期不同时给出解释，两个日期都显示', () => {
    const html = card(renderCards(section('ok', TODAY), section('ok', INTENT)), '今天的安排');
    expect(html).toContain('你的今天 2026-11-08');
    expect(html).toContain('她的计划日 2026-11-07');
    expect(html).toContain(TODAY.display_timezone);
    expect(html).toContain(TODAY.actor_timezone);
  });

  it('可用的空态只显示一次"暂无日程"，不是"读不到"', () => {
    const emptyToday: TodayOutlineOut = {
      ...TODAY,
      state: 'empty',
      items: [],
      note: '这一天还没有安排',
    };
    const html = card(renderCards(section('empty', emptyToday), section('ok', INTENT)), '今天的安排');
    expect(html.match(/暂无日程/g)).toHaveLength(1);
    expect(html).not.toContain('这一天还没有安排');
    expect(html).not.toContain('暂时读不到这块数据');
  });

  it('没有日程时仍能看到单独登记的约定，起止时间按总览时区显示', () => {
    const pending = section('ok', { ...TODAY, state: 'pending', display_timezone: 'UTC', items: [] });
    const html = renderCards(pending, section('ok', INTENT), section('ok', {
      appointments: [{
        plan_id: 'manual', title: '取书', start_at: '2026-11-08T00:20:00Z', end_at: '2026-11-08T01:05:00Z',
      }],
    }));
    const agenda = card(html, '单独登记');
    expect(agenda).toContain('08:20–09:05');
    expect(agenda).toContain('>已约定<');
    expect(agenda).toContain('取书');
    expect(card(html, '今天的安排')).toContain('等待生成');
    expect(card(html, '今天的安排')).not.toMatch(/已生成|取书/);
    expect(renderCards(pending, section('ok', INTENT))).not.toContain('单独登记');
  });

  it('已生成且摘要为空与等待、失败、按作息规则安排分别显示', () => {
    const body = (state: TodayOutlineOut['state']) => card(renderCards(
      section('ok', { ...TODAY, state, items: [], note: '旧说明' }), section('ok', INTENT),
    ), '今天的安排');
    expect(body('ready')).toContain('日程已生成，接下来暂无安排');
    expect(body('pending')).toContain('等待生成');
    expect(body('failed')).toContain('生成失败');
    expect(body('degraded')).toContain('按作息规则安排');
    expect(body('ready')).not.toMatch(/旧说明|暂无日程/);
    const later = card(renderCards(section('ok', {
      ...TODAY, items: TODAY.items.slice(1),
    }), section('ok', INTENT)), '今天的安排');
    expect(later).toContain('当前时段暂无安排');
    expect(later).toContain('出门散步');
    expect(later).not.toContain('接下来暂无安排');
  });
});

describe('intent_teaser：未来意向', () => {
  it('展示意向与来源，不根据兼容字段断言未来日期尚未生成', () => {
    const html = card(renderCards(section('ok', TODAY), section('ok', INTENT)), '未来意向');
    expect(html).not.toMatch(/未生成大纲|未安排/);
    expect(html).toContain('你提的');
    expect(html).toContain('想去看海');
    expect(html).toContain('整理旧照片');
    expect(html).toContain('2026-11-10 → 2026-11-12');
  });

  it('confirmed 只表示确认了目标/日期，不说「已约好」', () => {
    expect(intentTeaserStateLabel('proposed')).toBe('候选');
    expect(intentTeaserStateLabel('planned')).toBe('考虑中');
    expect(intentTeaserStateLabel('confirmed')).toBe(
      '日期已选，时段待定',
    );
    const html = card(renderCards(section('ok', TODAY), section('ok', INTENT)), '未来意向');
    expect(html).not.toContain('已约好');
    expect(intentTeaserSourceLabel('recurrence')).toBe('按周期');
  });

  it('空态只显示一次，忽略旧版额外说明', () => {
    const emptyIntent: IntentTeaserOut = {
      ...INTENT,
      items: [],
      note: '未来 7 天还没有有来源的意向',
    };
    const html = card(renderCards(section('ok', TODAY), section('empty', emptyIntent)), '未来意向');
    expect(html.match(/未来 7 天暂无新打算/g)).toHaveLength(1);
    expect(html).not.toMatch(/未生成大纲|未安排|有来源的意向/);
  });
});

describe('两块各自的 status（一块坏不影响整页）', () => {
  it('today_outline 坏 → 只有它显示"读不到"，未来意向照常显示', () => {
    const html = renderCards(section('unavailable', null), section('ok', INTENT));
    const today = card(html, '今天的安排');
    const intent = card(html, '未来意向');
    expect(today).toContain('暂时读不到这块数据');
    expect(intent).not.toContain('暂时读不到这块数据');
    expect(intent).toContain('想去看海');
    // 读不到的卡片不能带"更新时间"（没有可信时刻）。
    expect(today).not.toContain('更新于');
  });

  it('intent_teaser 坏 → 只有它显示"读不到"，今天的安排照常显示', () => {
    const html = renderCards(section('ok', TODAY), section('unavailable', null));
    const today = card(html, '今天的安排');
    const intent = card(html, '未来意向');
    expect(intent).toContain('暂时读不到这块数据');
    expect(today).not.toContain('暂时读不到这块数据');
    expect(today).toContain('整理邮件');
  });

  it('两块都坏也不炸：各自显示读不到', () => {
    const html = renderCards(section('unavailable', null), section('unavailable', null));
    expect(html.match(/暂时读不到这块数据/g)?.length).toBe(2);
  });

  it('空态是"查到了但没有"，不会显示成"读不到"', () => {
    const emptyIntent: IntentTeaserOut = { ...INTENT, items: [], note: null };
    const html = renderCards(section('ok', TODAY), section('empty', emptyIntent));
    expect(html).not.toContain('暂时读不到这块数据');
    expect(html.match(/未来 7 天暂无新打算/g)).toHaveLength(1);
  });
});

describe('查看世界入口', () => {
  it('首屏操作区提供唯一的「查看世界」按钮', () => {
    const html = renderCards(section('ok', TODAY), section('ok', INTENT));
    const actions = html.slice(html.indexOf('aria-label="接下来"'), html.indexOf('data-testid="dash-今天的安排"'));
    expect(actions).toMatch(/<button[^>]*>查看世界<\/button>/);
    expect(html.match(/>查看世界<\/button>/g)).toHaveLength(1);
  });

  it('状态文案六值各有中文', () => {
    expect(outlineStateLabel('ready')).toBe('已生成');
    expect(outlineStateLabel('degraded')).toBe('按作息规则安排');
    expect(outlineStateLabel('failed')).toBe('生成失败');
    expect(outlineStateLabel('pending')).toBe('等待生成');
    expect(outlineStateLabel('empty')).toBe('暂无日程');
    expect(outlineStateLabel('unavailable')).toBe('暂时无法读取日程');
  });
});

it('今日摘要按授权展示实际起止，过期后不再把休息计划说成正在进行', () => {
  const item = {...TODAY.items[0]!, title:'预计休息', anchor_kind:'sleep', rest_periods:[
    {kind:'sleep', started_at:'2026-11-07T15:43:00Z', ended_at:null, valid_until:'2026-11-08T00:40:00Z', interrupted:false},
  ]};
  const read = (owner:boolean) => renderToStaticMarkup(h(TodayOutlineBody,{owner,data:{...TODAY,items:[item]}}));
  vi.setSystemTime(new Date('2026-11-08T00:01:00Z'));
  expect(read(true)).toContain('正在睡觉');
  expect(read(true)).toContain('前一天 23:43 起 · 计划至 08:40');
  expect(read(true)).not.toMatch(/当前计划|08:00–09:00|预计/);
  expect(read(false)).toContain('休息时段');
  expect(read(false)).not.toMatch(/23:43|08:40|正在睡觉|预计/);
  vi.setSystemTime(new Date('2026-11-08T00:40:00Z'));
  expect(read(true)).toContain('结束时间未记录');
  expect(read(true)).not.toMatch(/正在睡觉|08:40|预计/);
});

it('停留在日常时，已经过去的计划、刚开始的下一项与未到的约定分别展示', () => {
  const read = () => renderToStaticMarkup(h(TodayOutlineBody,{data:{...TODAY}}));
  vi.setSystemTime(new Date('2026-11-08T02:15:00Z'));
  const during = read();
  expect(during).toContain('原计划');
  expect(during).toContain('当前计划');
  expect(during).toContain('已约定');
  expect(during).not.toMatch(/当前时段暂无安排|接下来/);
  vi.setSystemTime(new Date('2026-11-08T05:00:00Z'));
  expect(read()).toContain('原约定');
  expect(read()).not.toMatch(/当前计划|已完成|已约定|预计/);
});

it('日常摘要只替换系统默认睡眠标题，保留自填标题和失效提示', () => {
  const read = (title: string, source?: string) => renderToStaticMarkup(h(TodayOutlineBody, {data:{
    ...TODAY, items:[{...TODAY.items[0]!, title, anchor_kind:'sleep', source}],
  }}));
  expect(read('预计睡眠','rule')).toContain('休息时段');
  expect(read('预计睡眠','user')).toContain('预计睡眠');
  expect(read('来源已失效的安排','rule')).toContain('来源已失效的安排');
  expect(read('睡觉')).toContain('休息时段');
});
