/**
 * 生活时间轴 + 总览两块摘要的**真实浏览器**验证。
 *
 * 仓库没有 jsdom：SSR 只能断言"画出来是什么"，量不到布局。这里用 playwright
 * 起一个真的 Vite 开发服务器 + 真 Chromium，`/v1/**` 全部由 `page.route` 模拟
 * （不碰真后端、不写库），在 1440 与 375 两个视口下量横向溢出。
 *
 * 断言的口径与 `prompt.browser.test.tsx` 一致：
 * `documentElement.scrollWidth <= clientWidth`、`body` 同理，再加上时间轴
 * 根节点自己的 `scrollWidth <= clientWidth`（内部 grid 没有撑破）。
 *
 * 没有 playwright 浏览器时这一组标成 skipped（不是静默 passed），
 * `pnpm vitest run` 在没装浏览器的机器上仍然全绿，但不会假装测过。
 */
import { fileURLToPath } from 'node:url';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const NOW = new Date().toISOString();
const TIMEOUT = 60_000;

let browser: Browser | null = null;
let server: ViteDevServer | null = null;
let baseUrl = '';
let launchError: string | null = null;
const contexts: BrowserContext[] = [];

beforeAll(async () => {
  try {
    server = await createServer({
      configFile: false,
      root: ROOT,
      plugins: [react()],
      logLevel: 'silent',
      server: { host: '127.0.0.1', port: 0 },
    });
    await server.listen();
    const address = server.httpServer?.address();
    if (!address || typeof address === 'string') {
      throw new Error('Vite 没有给出可用的监听地址');
    }
    baseUrl = `http://127.0.0.1:${address.port}`;
    browser = await chromium.launch();
  } catch (error) {
    launchError = error instanceof Error ? error.message : String(error);
  }
}, 120_000);

afterEach(async () => {
  while (contexts.length > 0) {
    await contexts.pop()?.close();
  }
});

afterAll(async () => {
  await browser?.close();
  await server?.close();
});

function skip(ctx: { skip: () => void }): boolean {
  if (!launchError) return false;
  console.warn(`[life-timeline.browser] 跳过：${launchError}`);
  ctx.skip();
  return true;
}

/* ------------------------------------------------------------ 模拟数据 */

const USER = {
  id: 'user-1',
  username: 'demo-user',
  role: 'owner',
  subject_id: 'subject-owner',
  display_name: '主人',
  must_change_password: false,
};

/** 长时间轴：够多段、父子、跨午夜、事实、意向、梦，用来压 375px 的宽度。 */
const TIMELINE = {
  schema_version: 'v1',
  state: 'ready',
  plan_state: 'ready',
  revision: 7,
  last_error_code: null,
  display_date: '2026-11-08',
  display_timezone: 'Asia/Shanghai',
  display_timezone_source: 'preference',
  display_window_start_at: '2026-11-07T16:00:00Z',
  display_window_end_at: '2026-11-08T16:00:00Z',
  actor_timezone: 'America/New_York',
  actor_timezone_source: 'preference',
  plan_day: '2026-11-07',
  plan_window_start_at: '2026-11-07T05:00:00Z',
  plan_window_end_at: '2026-11-08T05:00:00Z',
  outline_due_at: '2026-11-07T02:00:00Z',
  timezone_source: 'preference',
  generated_at: '2026-11-07T13:45:00Z',
  last_model_outline_at: '2026-11-07T13:45:00Z',
  reason_explanation: null,
  unplanned: {
    scope_start_at: '2026-11-07T16:00:00Z',
    scope_end_at: '2026-11-08T05:00:00Z',
    periods: [{ start_at: '2026-11-07T22:00:00Z', end_at: '2026-11-07T23:00:00Z' }],
  },
  segments: [
    {
      schema_version: 'v1',
      segment_id: 'seg-night',
      plan_id: 'plan-1',
      plan_day: '2026-11-07',
      parent_id: null,
      layer: 'block',
      is_leaf: true,
      status: 'current',
      revision: 7,
      source: 'model',
      anchor_kind: 'sleep',
      commitment_level: 'tentative',
      place_id: null,
      title: '睡觉',
      start_at: '2026-11-07T13:00:00Z',
      end_at: '2026-11-07T22:00:00Z',
      display_start_at: '2026-11-07T16:00:00Z',
      display_end_at: '2026-11-07T22:00:00Z',
      continues_from_previous_day: true,
      continues_next_day: false,
    },
    {
      schema_version: 'v1',
      segment_id: 'seg-block',
      plan_id: 'plan-1',
      plan_day: '2026-11-07',
      parent_id: null,
      layer: 'block',
      is_leaf: false,
      status: 'current',
      revision: 7,
      source: 'model',
      anchor_kind: '',
      commitment_level: 'tentative',
      place_id: null,
      title: '上午的工作块（一个很长的标题，用来验证 375px 下不会把卡片撑破）',
      start_at: '2026-11-08T00:00:00Z',
      end_at: '2026-11-08T04:00:00Z',
      display_start_at: '2026-11-08T00:00:00Z',
      display_end_at: '2026-11-08T04:00:00Z',
      continues_from_previous_day: false,
      continues_next_day: false,
    },
    {
      schema_version: 'v1',
      segment_id: 'seg-hour',
      plan_id: 'plan-1',
      plan_day: '2026-11-07',
      parent_id: 'seg-block',
      layer: 'hour',
      is_leaf: true,
      status: 'current',
      revision: 7,
      source: 'model',
      anchor_kind: '',
      commitment_level: 'tentative',
      place_id: null,
      title: '整理邮件',
      start_at: '2026-11-08T00:00:00Z',
      end_at: '2026-11-08T01:00:00Z',
      display_start_at: '2026-11-08T00:00:00Z',
      display_end_at: '2026-11-08T01:00:00Z',
      continues_from_previous_day: false,
      continues_next_day: false,
    },
    {
      schema_version: 'v1',
      segment_id: 'seg-minute',
      plan_id: 'plan-1',
      plan_day: '2026-11-07',
      parent_id: 'seg-hour',
      layer: 'minute',
      is_leaf: true,
      status: 'current',
      revision: 7,
      source: 'model',
      anchor_kind: '',
      commitment_level: 'tentative',
      place_id: null,
      title: '回一封急件',
      start_at: '2026-11-08T00:15:00Z',
      end_at: '2026-11-08T00:30:00Z',
      display_start_at: '2026-11-08T00:15:00Z',
      display_end_at: '2026-11-08T00:30:00Z',
      continues_from_previous_day: false,
      continues_next_day: false,
    },
    {
      schema_version: 'v1',
      segment_id: 'seg-commit',
      plan_id: 'plan-1',
      plan_day: '2026-11-07',
      parent_id: null,
      layer: 'hour',
      is_leaf: true,
      status: 'current',
      revision: 7,
      source: 'user',
      anchor_kind: 'commitment',
      commitment_level: 'confirmed',
      place_id: null,
      title: '约定通话',
      start_at: '2026-11-08T02:00:00Z',
      end_at: '2026-11-08T03:00:00Z',
      display_start_at: '2026-11-08T02:00:00Z',
      display_end_at: '2026-11-08T03:00:00Z',
      continues_from_previous_day: false,
      continues_next_day: false,
    },
    {
      schema_version: 'v1',
      segment_id: 'seg-midnight',
      plan_id: 'plan-1',
      plan_day: '2026-11-08',
      parent_id: null,
      layer: 'hour',
      is_leaf: true,
      status: 'current',
      revision: 7,
      source: 'model',
      anchor_kind: '',
      commitment_level: 'tentative',
      place_id: null,
      title: '夜间整理',
      start_at: '2026-11-08T15:30:00Z',
      end_at: '2026-11-08T17:00:00Z',
      display_start_at: '2026-11-08T15:30:00Z',
      display_end_at: '2026-11-08T16:00:00Z',
      continues_from_previous_day: false,
      continues_next_day: true,
    },
  ],
  facts: [
    {
      schema_version: 'v1',
      activity_id: 'fact-clock',
      state: 'completed',
      origin: 'simulated',
      evidence_kind: 'clock_only',
      scene_valid_until: null,
      started_at: '2026-11-08T00:00:00Z',
      ended_at: '2026-11-08T00:10:00Z',
      place_id: null,
    },
    {
      schema_version: 'v1',
      activity_id: 'fact-observed',
      state: 'completed',
      origin: 'simulated',
      evidence_kind: 'observed',
      scene_valid_until: null,
      started_at: '2026-11-08T00:15:00Z',
      ended_at: '2026-11-08T00:30:00Z',
      place_id: null,
    },
  ],
  intents: [
    {
      schema_version: 'v1',
      intention_id: 'intent-1',
      target_start_day: '2026-11-09',
      target_end_day: '2026-11-09',
      state: 'planned',
      source_kind: 'user',
      visibility: 'actor_private',
      priority: 50,
    },
    {
      schema_version: 'v1',
      intention_id: 'intent-2',
      target_start_day: '2026-11-10',
      target_end_day: '2026-11-13',
      state: 'confirmed',
      source_kind: 'recurrence',
      visibility: 'actor_private',
      priority: 40,
    },
  ],
  horizon_unplanned: true,
  dream: {
    schema_version: 'v1',
    status: 'ready',
    origin: 'simulated',
    visibility: 'actor_private',
    title: '一条很长的走廊',
    narrative: '她在走廊里走了很久，尽头是一扇没有把手的门。',
    restricted: false,
  },
  superseded_segment_count: 2,
  hidden_segment_count: 0,
  hidden_fact_count: 0,
  hidden_intent_count: 0,
  has_private_content: false,
  note: null,
};

const TODAY_OUTLINE = {
  schema_version: 'v1',
  state: 'ready',
  display_date: '2026-11-08',
  display_timezone: 'Asia/Shanghai',
  plan_day: '2026-11-07',
  actor_timezone: 'America/New_York',
  items: [
    {
      schema_version: 'v1',
      segment_id: 'seg-hour',
      relation: 'now',
      title: '整理邮件（一条很长的摘要，用来验证 375px 下不横向溢出）',
      start_at: '2026-11-08T00:00:00Z',
      end_at: '2026-11-08T01:00:00Z',
    },
    {
      schema_version: 'v1',
      segment_id: 'seg-commit',
      relation: 'anchor',
      title: '约定通话',
      start_at: '2026-11-08T02:00:00Z',
      end_at: '2026-11-08T03:00:00Z',
    },
  ],
  note: null,
};

const INTENT_TEASER = {
  schema_version: 'v1',
  horizon_unplanned: true,
  items: [
    {
      schema_version: 'v1',
      intention_id: 'intent-1',
      title: '想去看海（候选，不是已经约好）',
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
  note: '未来日尚未生成大纲；这里是意向，不是那一天的安排',
};

const EMPTY_SECTION = { status: 'ok', as_of: NOW, data: {} };

const DASHBOARD = {
  schema_version: 'v1',
  generated_at: NOW,
  timezone: 'Asia/Shanghai',
  sections: {
    activity: EMPTY_SECTION,
    affect: EMPTY_SECTION,
    presence: EMPTY_SECTION,
    proactive: EMPTY_SECTION,
    agenda: EMPTY_SECTION,
    memories: EMPTY_SECTION,
    timeline: EMPTY_SECTION,
    relationship: EMPTY_SECTION,
    connectivity: EMPTY_SECTION,
    phone: EMPTY_SECTION,
    today_outline: { status: 'ok', as_of: NOW, data: TODAY_OUTLINE },
    intent_teaser: { status: 'ok', as_of: NOW, data: INTENT_TEASER },
  },
};

function json(body: unknown, status = 200): { status: number; contentType: string; body: string } {
  return { status, contentType: 'application/json', body: JSON.stringify(body) };
}

/* -------------------------------------------------- 手动生成日程的模拟 */

export interface OutlineRequest {
  plan_day: string;
  force: boolean;
  request_id: string;
}

export interface ScheduleCalls {
  posts: OutlineRequest[];
  polls: string[];
  timelineReads: number;
}

export interface ScheduleMock {
  /** 第 n 次读时间轴（1 起）返回什么；默认一直是 TIMELINE。 */
  timeline: (read: number) => unknown;
  /** POST 的响应；`call` 从 1 起。默认 202 queued。 */
  create: (body: OutlineRequest, call: number) => { status: number; body: unknown };
  /** GET 作业的响应；`call` 从 1 起。默认先 running 再 ready。 */
  poll: (jobId: string, call: number) => { status: number; body: unknown };
  calls: ScheduleCalls;
}

export function jobPayload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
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

export function scheduleMock(
  overrides: Omit<Partial<ScheduleMock>, 'calls'> = {},
): ScheduleMock {
  return {
    timeline: overrides.timeline ?? (() => TIMELINE),
    create: overrides.create ?? (() => ({ status: 202, body: jobPayload() })),
    poll: overrides.poll ?? ((_jobId, call) => ({
      status: 200,
      body: jobPayload({
        state: call >= 2 ? 'ready' : 'running',
        note: call >= 2 ? '这一天的日程已经排好了' : '她正在排这一天的日程',
        plan_state: call >= 2 ? 'ready' : 'pending',
      }),
    })),
    calls: { posts: [], polls: [], timelineReads: 0 },
  };
}

/** 空计划（plan_state=null）：这是按钮**最主要**的使用场景。 */
const EMPTY_TIMELINE = {
  ...TIMELINE,
  state: 'empty',
  plan_state: null,
  revision: 0,
  generated_at: null,
  last_model_outline_at: null,
  unplanned: null,
  segments: [],
  facts: [],
  intents: [],
  dream: null,
};

/* ------------------------------------------------------------ 打开页面 */

async function openRoute(
  path: string,
  viewport: { width: number; height: number },
  waitTestId: string,
  schedule?: ScheduleMock,
): Promise<Page> {
  if (!browser || launchError) throw new Error(launchError ?? '浏览器未启动');
  const context = await browser.newContext({ viewport, reducedMotion: 'reduce' });
  contexts.push(context);
  const page = await context.newPage();

  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    const pathname = url.pathname;
    if (pathname === '/v1/auth/me') {
      return route.fulfill(
        json({
          schema_version: 'v1',
          user: USER,
          config_revision: 1,
          test_mode: false,
          csrf_token: 'csrf',
        }),
      );
    }
    if (pathname === '/v1/version') return route.fulfill(json({ current: '0.0.3' }));
    if (pathname === '/v1/persona') return route.fulfill(json({ name: '灵', display_name: '灵' }));
    if (pathname === '/v1/sessions') return route.fulfill(json({ sessions: [] }));
    if (pathname === '/v1/dashboard') return route.fulfill(json(DASHBOARD));
    if (pathname === '/v1/settings/config') return route.fulfill(json({
      life: { scene_ttl_minutes: 45, max_live_plans: 4,
        social_load_per_turn: 1, social_load_decay_per_hour: 1.5 },
    }));
    if (pathname === '/v1/life/timeline') {
      if (schedule) {
        schedule.calls.timelineReads += 1;
        const result = schedule.timeline(schedule.calls.timelineReads) as typeof TIMELINE | typeof EMPTY_TIMELINE;
        return route.fulfill(json({...result, action: {
          plan_day: '2026-11-07', position: 'today', revision: result.revision,
          intent: result.plan_state === 'ready' ? 'review' : 'generate',
        }}));
      }
      return route.fulfill(json(TIMELINE));
    }
    if (pathname === '/v1/life/outline-jobs' && route.request().method() === 'POST') {
      if (!schedule) return route.fulfill(json({ error: { code: 'not_found', message: 'no mock' } }, 404));
      const body = JSON.parse(route.request().postData() ?? '{}') as OutlineRequest;
      schedule.calls.posts.push(body);
      const response = schedule.create(body, schedule.calls.posts.length);
      return route.fulfill(json(response.body, response.status));
    }
    if (pathname.startsWith('/v1/life/outline-jobs/')) {
      const jobId = decodeURIComponent(pathname.slice('/v1/life/outline-jobs/'.length));
      if (!schedule) return route.fulfill(json({ error: { code: 'not_found', message: jobId } }, 404));
      schedule.calls.polls.push(jobId);
      const response = schedule.poll(jobId, schedule.calls.polls.length);
      return route.fulfill(json(response.body, response.status));
    }
    if (pathname === '/v1/activity') {
      return route.fulfill(json({ current: null, history: [], note: '' }));
    }
    if (pathname === '/v1/goals') return route.fulfill(json({ goals: [] }));
    if (pathname === '/v1/proactive') {
      return route.fulfill(json({ pending: [], gate: false, gate_reasons: [] }));
    }
    if (pathname.startsWith('/v1/')) {
      return route.fulfill(json({ error: { code: 'not_found', message: pathname } }, 404));
    }
    return route.continue();
  });

  await page.goto(`${baseUrl}${path}`, { waitUntil: 'domcontentloaded' });
  if (path === '/dashboard') await page.getByRole('button', { name: '查看今天' }).click();
  if (waitTestId === 'life-timeline') {
    await page.locator('[data-testid="life-full-schedule"]').evaluate((element) => {
      (element as HTMLDetailsElement).open = true;
    });
  }
  await page.locator(`[data-testid="${waitTestId}"]`).waitFor();
  return page;
}

interface Widths {
  client: number;
  scroll: number;
}

async function measure(page: Page): Promise<Record<string, Widths>> {
  return page.evaluate(() => {
    const widths = (element: Element | null): { client: number; scroll: number } => {
      if (!element) return { client: 0, scroll: 0 };
      const html = element as HTMLElement;
      return { client: html.clientWidth, scroll: html.scrollWidth };
    };
    return {
      documentElement: widths(document.documentElement),
      body: widths(document.body),
      page: widths(document.querySelector('.app-main .page')),
      timeline: widths(document.querySelector('[data-testid="life-timeline"]')),
      generate: widths(document.querySelector('[data-testid="tl-generate"]')),
      overview: widths(document.querySelector('.dash__grid')),
    };
  });
}

function report(label: string, widths: Record<string, Widths>): void {
  const parts = Object.entries(widths)
    .filter(([, value]) => value.client > 0 || value.scroll > 0)
    .map(([key, value]) => `${key} ${value.scroll}/${value.client}`);
  console.info(`[life-timeline.browser] ${label}: ${parts.join(', ')}`);
}

async function assertNoHorizontalOverflow(
  page: Page,
  label: string,
  selectors: string[],
): Promise<Record<string, Widths>> {
  const widths = await measure(page);
  report(label, widths);
  expect(widths.documentElement?.scroll).toBeLessThanOrEqual(widths.documentElement?.client ?? 0);
  expect(widths.body?.scroll).toBeLessThanOrEqual(widths.body?.client ?? 0);
  for (const selector of selectors) {
    const value = widths[selector];
    expect(value, `量不到 ${selector}`).toBeDefined();
    expect(value?.scroll, `${label} ${selector} 横向溢出`).toBeLessThanOrEqual(value?.client ?? 0);
  }
  return widths;
}

it('1920：生活页在主栏内居中，状态标题保持单行', async (ctx) => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 1920, height: 1080 }, 'life-presence');
  const layout = await page.getByTestId('life-presence').evaluate((card) => {
    const main = card.closest('main')!.getBoundingClientRect();
    const bounds = card.getBoundingClientRect();
    const title = document.createRange();
    title.selectNodeContents(card.querySelector('[data-testid="life-now-headline"]')!);
    return {
      width: bounds.width,
      left: bounds.left - main.left,
      right: main.right - bounds.right,
      lines: new Set(Array.from(title.getClientRects(), (rect) => rect.top)).size,
    };
  });
  expect(layout.width).toBeGreaterThanOrEqual(960);
  expect(layout.width).toBeLessThanOrEqual(980);
  expect(Math.abs(layout.left - layout.right)).toBeLessThan(20);
  expect(layout.lines).toBe(1);
  await assertNoHorizontalOverflow(page, 'life 1920', ['page']);
}, TIMEOUT);

it('私聊晚点再考虑只列一次，保留已放下的决定和真实回执', async (ctx) => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 812 }, 'life-presence');
  const wish = {
    opportunity_id: 'later', state: 'candidate', kind: 'reach_out', reason: '',
    has_source: true, reason_code: 'intent_due', created_at: NOW,
    gate: { allowed: false, reasons: ['角色选择稍后再考虑联系'], checked_at: NOW },
  };
  await page.route('**/v1/relationship/preferences', route => route.fulfill(json({
    share_pause: { paused: false, until: null }, preferences: [],
  })));
  await page.route('**/v1/proactive', (route) => route.fulfill(json({
    gate: true, gate_reasons: [],
    pending: [{
      ...wish, draft_text: null, draft_available: false,
      expires_at: new Date(Date.now() + 3_600_000).toISOString(),
      reconsider_at: new Date(Date.now() + 1_200_000).toISOString(),
    }],
    recent: [
      wish,
      { ...wish, opportunity_id: 'pass', state: 'rejected', terminal_reason: '角色选择这次不联系',
        gate: { allowed: null, reasons: [], checked_at: null } },
      { ...wish, opportunity_id: 'delivered', state: 'sent', reason: '书铺的事',
        gate: { allowed: true, reasons: [], checked_at: NOW },
        receipt: { state: 'delivered', channel: 'fake', observed_at: NOW } },
    ],
  })));
  await page.reload();
  const preview = page.getByTestId('life-proactive-summary');
  const history = page.getByTestId('life-delivery-outcomes');
  await history.getByText('确认送达', { exact: true }).waitFor();
  expect(await history.locator('li').count()).toBe(2);
  expect(await history.innerText()).toContain('角色选择这次不联系');
  expect(await history.getByText('已跳过', { exact: true }).count()).toBe(1);
  expect(await preview.innerText()).toContain('再考虑');
  expect(await preview.innerText()).not.toContain('开场白还没生成');
  await preview.getByRole('button', { name: '管理话题边界与查看全部记录' }).click();
  const records = page.locator('.life-records-disclosure');
  await page.getByTestId('proactive-history').waitFor();
  await expect.poll(() => page.evaluate(() => document.activeElement?.id)).toBe('life-contact-records');
  expect(await records.innerText()).toContain('最早');
  expect(await records.innerText()).not.toMatch(/reach_out|缘由：[ \t]*\n/);
  await assertNoHorizontalOverflow(page, '待联系和历史', ['page']);
}, TIMEOUT);

async function setVisibility(page: Page, state: 'hidden' | 'visible') {
  await page.evaluate(value => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value });
    document.dispatchEvent(new Event('visibilitychange'));
  }, state);
}

it('到再次考虑的时间刷新待处理项，不把时间当成送达', async (ctx) => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 812 }, 'life-presence');
  await page.clock.install();
  let checks = 0;
  let ready = false;
  await page.route('**/v1/proactive', route => {
    checks++;
    return route.fulfill(json({
      gate: true, gate_reasons: [], pending: [{
        opportunity_id: 'review', kind: 'reach_out', reason: '',
        draft_text: ready ? '要来听听今天的趣事吗？' : null,
        reconsider_at: ready ? null : new Date(Date.now() + 20_000).toISOString(),
        expires_at: new Date(Date.now() + 1_800_000).toISOString(),
      }],
    }));
  });
  await page.reload();
  const section = page.getByTestId('life-proactive-summary');
  await section.getByText('稍后再想').waitFor({ timeout: 5000 });
  expect(checks).toBe(1);
  ready = true;
  await page.clock.fastForward(25_000);
  await section.getByTestId('proactive-draft').waitFor({ timeout: 5000 });
  expect(checks).toBe(2);
  expect(await section.innerText()).not.toMatch(/再考虑|写入会话|确认送达/);
}, TIMEOUT);

for (const width of [375, 1440]) {
  it('话题边界标出主动提起和始终避开的区别，宽度 ' + width, async (ctx) => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 900 }, 'life-presence');
    await page.route('**/v1/relationship/preferences', route => route.fulfill(json({
      share_pause: { paused: false, until: null },
      preferences: [
        { id: 'one', kind: 'boundary', scope: 'private', state: 'active', text: '考试', proactive_only: true },
        { id: 'two', kind: 'boundary', scope: 'private', state: 'active', text: '旧事' },
      ],
    })));
    await page.reload();
    await page.getByRole('button', { name: '管理话题边界与查看全部记录' }).click();
    const controls = page.getByRole('region', { name: '联系与表达设置' });
    await controls.getByText('考试', { exact: true }).waitFor();
    for (const theme of ['light', 'dark']) {
      await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
      expect(await controls.locator('li').filter({ hasText: '考试' }).innerText()).toContain('不主动提起');
      expect(await controls.locator('li').filter({ hasText: '旧事' }).innerText()).toContain('始终避开');
      expect(await controls.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    }
  }, TIMEOUT);
}

for (const width of [320, 1440]) {
  it('话题设置分清主动和回应，保存失败可原样修正，宽度 ' + width, async (ctx) => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 900 }, 'life-presence');
    const prefs: Record<string, unknown>[] = [
      { id: 'one', kind: 'boundary', scope: 'group1', state: 'active', text: '旧事', proactive_only: false },
      { id: 'two', kind: 'expression', scope: 'private', state: 'pending', text: '晚上好' },
    ];
    const writes: unknown[] = [];
    let collision = true;
    await page.route('**/v1/relationship/preferences', route => route.fulfill(json({
      share_pause: { paused: false, until: null }, preferences: prefs,
    })));
    await page.route('**/v1/relationship/preferences/boundary', route => {
      const data = route.request().postDataJSON();
      writes.push(data);
      prefs.push({ id: 'three', kind: 'boundary', scope: 'private', state: 'active', ...data });
      return route.fulfill(json(prefs[2]));
    });
    await page.route('**/v1/relationship/preferences/one', route => {
      const data = route.request().postDataJSON();
      writes.push(data);
      if (collision) return route.fulfill(json({ error: { code: 'conflict', message: '这个话题已有设置' } }, 409));
      prefs[0] = { ...prefs[0], ...data };
      return route.fulfill(json(prefs[0]));
    });
    await page.reload();
    await page.getByRole('button', { name: '管理话题边界与查看全部记录' }).click();
    const controls = page.getByRole('region', { name: '联系与表达设置' });
    const add = controls.locator('form.life-controls__form');
    const item = controls.locator('li').filter({ hasText: '来源群聊' });
    const expression = controls.locator('li').filter({ hasText: '表达习惯' });
    const edit = item.getByRole('button', { name: '修改' });
    const save = item.getByRole('button', { name: '保存' });
    await edit.waitFor();
    for (const theme of ['light', 'dark']) {
      await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
      await edit.click();
      const all = item.getByRole('radio', { name: '始终避开' });
      expect(await all.isChecked()).toBe(true);
      await all.press('ArrowRight');
      expect(await item.getByRole('radio', { name: '不主动提起' }).isChecked()).toBe(true);
      expect(await controls.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
      await item.getByRole('button', { name: '取消' }).click();
    }
    await expression.getByRole('button', { name: '修改' }).click();
    expect(await expression.getByRole('radio').count()).toBe(0);
    await expression.getByRole('button', { name: '取消' }).click();
    await page.getByLabel('不希望提起的话题').fill('考试');
    const opening = add.getByRole('radio', { name: '不主动提起' });
    expect(await opening.isChecked()).toBe(true);
    await add.getByRole('radio', { name: '始终避开' }).click();
    await opening.click();
    expect(writes).toEqual([]);
    await add.getByRole('button', { name: '添加边界' }).click();
    await controls.getByText('考试', { exact: true }).waitFor();
    expect(writes).toEqual([{ text: '考试', proactive_only: true }]);
    await edit.click();
    await item.getByRole('radio', { name: '不主动提起' }).click();
    const input = item.getByLabel('修改内容');
    await input.fill('同一话题');
    await save.click();
    await controls.getByRole('alert').waitFor();
    expect(await input.inputValue()).toBe('同一话题');
    expect(await item.getByRole('radio', { name: '不主动提起' }).isChecked()).toBe(true);
    collision = false;
    await input.fill('新学校');
    await save.click();
    await item.getByText('新学校', { exact: true }).waitFor();
    await edit.waitFor();
    expect(await item.innerText()).toContain('不主动提起');
    expect(writes.at(-1)).toEqual({ state: 'active', text: '新学校', proactive_only: true });
    await item.getByRole('button', { name: '停用' }).click();
    await item.getByRole('button', { name: '启用' }).waitFor();
    expect(writes.at(-1)).toEqual({ state: 'disabled' });
  }, TIMEOUT);
}

it('回到世界页先收起失效的草稿，保留正在写的话题边界且分享开关只有一处', async (ctx) => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 1440, height: 900 }, 'life-presence');
  const draft = '老街的灯画好了吗？';
  let refresh = false;
  await page.route('**/v1/relationship/preferences', route => route.fulfill(json({
    share_pause: { paused: false, until: null }, preferences: [],
  })));
  await page.route('**/v1/proactive', route => route.fulfill(json({
    gate: true, gate_reasons: [], recent: [],
    pending: refresh ? [] : [{
      opportunity_id: 'lamp', kind: 'reach_out', reason: '', draft_text: draft,
      expires_at: new Date(Date.now() + 3_600_000).toISOString(),
    }],
  })));
  await page.reload();
  await page.getByTestId('proactive-draft').waitFor();
  await page.getByRole('button', { name: '管理话题边界与查看全部记录' }).click();
  const edit = page.getByLabel('不希望提起的话题');
  await edit.fill('稍后再说涂色');
  refresh = true;
  await setVisibility(page, 'hidden');
  await expect.poll(() => page.getByTestId('proactive-draft').count()).toBe(0);
  await setVisibility(page, 'visible');
  await page.getByText('目前没有可以预览的主动联系。', { exact: true }).waitFor();
  expect(await page.getByTestId('proactive-draft').count()).toBe(0);
  expect(await edit.inputValue()).toBe('稍后再说涂色');
  expect(await page.getByRole('button', { name: '暂停主动分享', exact: true }).count()).toBe(1);
  const changes: string[] = [];
  let paused = false;
  await page.route('**/v1/relationship/preferences', route => route.fulfill(json({
    share_pause: { paused, until: null },
    preferences: changes.map(text => ({ id: 'color', text, kind: 'boundary', scope: 'private', state: 'active' })),
  })));
  await page.route('**/v1/relationship/preferences/pause', route => {
    paused = route.request().postDataJSON().paused;
    return route.fulfill(json({ paused, until: null }));
  });
  await page.route('**/v1/relationship/preferences/boundary', route => {
    changes.push(route.request().postDataJSON().text);
    return route.fulfill(json({ id: 'color' }));
  });
  await page.getByTestId('life-share-toggle').click();
  await page.getByRole('button', { name: '恢复主动分享' }).waitFor();
  expect(await edit.inputValue()).toBe('稍后再说涂色');
  await page.getByRole('button', { name: '添加边界' }).click();
  await page.getByText('稍后再说涂色', { exact: true }).waitFor();
  expect(changes).toEqual(['稍后再说涂色']);
  expect(await edit.inputValue()).toBe('');
  expect(await page.getByTestId('proactive-draft').count()).toBe(0);
}, TIMEOUT);

it('返回总览时收起未重新核对的草稿，刷新失败仍保留日程', async (ctx) => {
  if (skip(ctx)) return;
  const page = await openRoute('/dashboard', { width: 375, height: 812 }, 'dash-今天的安排');
  const draft = '你最近读到哪篇了？';
  let fail = false;
  await page.route('**/v1/dashboard**', route => route.fulfill(fail
    ? json({ error: { code: 'offline', message: 'fixture unavailable' } }, 503)
    : json({ ...DASHBOARD, sections: {
      ...DASHBOARD.sections,
      proactive: { ...EMPTY_SECTION, data: { pending_count: 1, delivery_enabled: true, top: { draft_text: draft } } },
    } })));
  await page.reload();
  await page.getByRole('button', { name: '查看今天' }).click();
  const quote = page.getByText(draft, { exact: false });
  await quote.waitFor({ state: 'attached', timeout: 5000 });
  fail = true;
  await setVisibility(page, 'hidden');
  await expect.poll(() => quote.count()).toBe(0);
  const failed = page.waitForResponse(r => r.url().includes('/v1/dashboard') && r.status() === 503);
  await setVisibility(page, 'visible');
  await failed;
  expect(await quote.count()).toBe(0);
  expect(await page.getByTestId('dash-今天的安排').count()).toBe(1);
}, TIMEOUT);

it('分享状态读取失败时保留投递历史，并区分暂停和可用状态', async (ctx) => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 812 }, 'life-presence');
  let sharePauseFromHistory: { paused: boolean; until: null } | undefined;
  await page.route('**/v1/proactive', (route) => route.fulfill(json({
    gate: false, gate_reasons: [], pending: [],
    share_pause: sharePauseFromHistory,
    recent: [{
      opportunity_id: 'preview-history', state: 'sent', reason: '合成旧记录',
      has_source: true, reason_code: 'activity_done', created_at: NOW,
      receipt: { state: 'delivered', channel: 'fake', observed_at: NOW },
    }],
  })));
  let paused: boolean | undefined;
  await page.route('**/v1/relationship/preferences', (route) => route.fulfill(
    paused === undefined
      ? json({ error: { code: 'offline', message: 'fixture unavailable' } }, 503)
      : json({ share_pause: { paused, until: null }, preferences: [] }),
  ));
  const status = page.getByTestId('life-share-status');
  const toggle = page.getByTestId('life-share-toggle');
  await page.reload();
  await page.getByTestId('life-delivery-outcomes').getByText('确认送达', { exact: true }).waitFor();
  expect(await status.innerText()).toBe('分享状态暂不可用');
  expect(await toggle.count()).toBe(0);

  sharePauseFromHistory = { paused: true, until: null };
  await page.reload();
  expect(await status.innerText()).toBe('主动分享已暂停');
  expect(await toggle.count()).toBe(0);

  paused = true;
  await page.reload();
  expect(await status.innerText()).toBe('主动分享已暂停');
  expect(await toggle.innerText()).toBe('恢复主动分享');

  paused = false;
  await page.reload();
  expect(await status.innerText()).toBe('主动分享未暂停');
  expect(await toggle.innerText()).toBe('暂停主动分享');
}, TIMEOUT);

  it(
    '此刻首屏默认收起完整安排；生活节奏保留 query，并支持刷新和前进后退',
    async (ctx) => {
      if (skip(ctx)) return;
      const page = await openRoute('/world?from=test', { width: 375, height: 667 }, 'life-presence');
      expect(await page.locator('[data-testid="life-full-schedule"]').getAttribute('open')).toBeNull();
      expect(await page.getByRole('heading', { name: '主动联系' }).isVisible()).toBe(false);
      await page.screenshot({ path: '/tmp/ling-life-now-mobile.png', fullPage: true });
      await assertNoHorizontalOverflow(page, 'life 375 默认首屏', ['page']);
      await page.getByText('更多生活记录', { exact: true }).click();
      await page.getByRole('heading', { name: '活动记录', exact: true }).waitFor();
      await page.getByRole('heading', { name: '主动联系', exact: true }).waitFor();
      await page.getByRole('heading', { name: '方向', exact: true }).waitFor();
      await assertNoHorizontalOverflow(page, 'life 375 更多记录', ['page']);
      await page.getByRole('tab', { name: '生活节奏' }).click();
      await page.getByRole('spinbutton', { name: '场景有效期（分钟）' }).waitFor();
      const rhythm = new URL(page.url());
      expect(rhythm.pathname + rhythm.search).toBe('/world?from=test&tab=rhythm');
      await page.reload({ waitUntil: 'domcontentloaded' });
      const ttl = page.getByRole('spinbutton', { name: '场景有效期（分钟）' });
      expect(await ttl.inputValue()).toBe('45');
      await ttl.fill('60');
      await page.getByRole('tab', { name: '此刻与日程' }).click();
      await page.locator('[data-testid="life-presence"]').waitFor();
      expect(new URL(page.url()).search).toBe('?from=test');
      await page.goBack();
      expect(await ttl.inputValue()).toBe('60');
      await page.getByRole('button', { name: '放弃修改' }).click();
      expect(await ttl.inputValue()).toBe('45');
      await page.goForward();
      await page.locator('[data-testid="life-presence"]').waitFor();
      expect(new URL(page.url()).search).toBe('?from=test');
    },
    TIMEOUT,
  );

  it(
    '时间轴失败仍展示已确认的 running 活动，不把计划当此刻',
    async (ctx) => {
      if (skip(ctx)) return;
      const page = await openRoute('/world', { width: 1440, height: 900 }, 'life-presence');
      await page.route('**/v1/**', async (route) => {
        const pathname = new URL(route.request().url()).pathname;
        if (pathname === '/v1/activity') {
          return route.fulfill(json({ current: {
            activity_id: 'a', kind: 'reading', state: 'running', origin: 'simulated',
            started_at: '2026-11-08T00:05:00Z', ended_at: null,
            completion_evidence: null, note: '窗边有点风。',
          }, history: [], note: '' }));
        }
        if (pathname === '/v1/life/timeline') {
          return route.fulfill(json({ error: { code: 'offline', message: 'timeline offline' } }, 503));
        }
        return route.fallback();
      });
      await page.getByRole('tab', { name: '生活节奏' }).click();
      await page.getByRole('spinbutton', { name: '场景有效期（分钟）' }).waitFor();
      await page.getByRole('tab', { name: '此刻与日程' }).click();
      await expect.poll(() => page.locator('[data-testid="life-presence"]').innerText()).toContain('正在读书');
      await expect.poll(() => page.locator('[data-testid="life-presence"]').innerText()).toContain('窗边有点风。');
      await expect.poll(() => page.getByRole('alert').innerText()).toContain('timeline offline');
      expect(await page.getByRole('alert').getByRole('button', { name: '重试' }).isVisible()).toBe(true);
      expect(await page.locator('[data-testid="life-full-schedule"]').count()).toBe(0);
      expect(await page.locator('[data-testid="life-presence"]').innerText()).toContain('模拟日常');
    },
    TIMEOUT,
  );

/* ------------------------------------------------------------ 测试 */

describe('真实浏览器：生活时间轴与总览两块', () => {
  it(
    '375：夏令时回拨的空档显示不同偏移',
    async (ctx) => {
      if (skip(ctx)) return;
      const mock = scheduleMock({
        timeline: () => ({
          ...TIMELINE,
          display_date: '2026-11-01',
          display_timezone: 'America/New_York',
          plan_day: '2026-11-01',
          actor_timezone: 'America/New_York',
          unplanned: {
            scope_start_at: '2026-11-01T04:00:00Z',
            scope_end_at: '2026-11-02T05:00:00Z',
            periods: [{ start_at: '2026-11-01T05:30:00Z', end_at: '2026-11-01T06:30:00Z' }],
          },
        }),
      });
      const page = await openRoute('/world', { width: 375, height: 667 }, 'life-timeline', mock);
      const unplanned = page.locator('[data-testid="tl-unplanned"]');
      await unplanned.waitFor();
      expect(await unplanned.innerText()).toContain('11-01 01:30 (GMT-4)–11-01 01:30 (GMT-5)');
      await assertNoHorizontalOverflow(page, 'life 375 夏令时回拨', ['page', 'timeline']);
    },
    TIMEOUT,
  );

  it(
    '1440：时间轴 / 总览都没有横向溢出',
    async (ctx) => {
      if (skip(ctx)) return;
      const life = await openRoute('/world', { width: 1440, height: 900 }, 'life-timeline');
      expect(await life.getByTestId('tl-toggle-seg-block').getAttribute('aria-expanded')).toBe('false');
      await life.getByTestId('tl-toggle-seg-block').click();
      await life.locator('[data-testid="tl-seg-seg-hour"]').waitFor();
      await assertNoHorizontalOverflow(life, 'life 1440', ['page', 'timeline']);
      const diagnostics = life.locator('[data-testid="tl-diagnostics"]');
      expect(await diagnostics.getAttribute('open')).toBeNull();
      expect(await life.locator('[data-testid="tl-generated-at"]').isVisible()).toBe(false);
      expect(await life.locator('[data-testid="tl-state"]').isVisible()).toBe(true);
      expect(await life.locator('[data-testid="tl-last-model"]').isVisible()).toBe(false);
      expect(await life.locator('[data-testid="tl-unplanned"]').innerText()).toContain('11-08 06:00');
      await diagnostics.locator('summary').click();
      expect(await life.locator('[data-testid="tl-generated-at"]').isVisible()).toBe(true);
      const lastModel = life.locator('[data-testid="tl-last-model"]');
      expect(await lastModel.isVisible()).toBe(true);
      expect(await lastModel.innerText()).toContain('所有日期');
      expect(await lastModel.innerText()).toContain('2026-11-07 21:45');
      await diagnostics.locator('summary').click();
      await life.screenshot({ path: `${process.env.SHOTS_DIR ?? '/tmp'}/ling-life-redesign-desktop.png`, fullPage: true });

      // 反复展开收起时仍可查看对应步骤
      const toggle = life.locator('[data-testid="tl-toggle-seg-block"]');
      expect(await toggle.getAttribute('aria-expanded')).toBe('true');
      await toggle.click();
      expect(await life.locator('[data-testid="tl-seg-seg-minute"]').count()).toBe(0);
      await toggle.click();
      expect(await life.locator('[data-testid="tl-seg-seg-minute"]').count()).toBe(1);

      const dash = await openRoute('/dashboard', { width: 1440, height: 900 }, 'dash-今天的安排');
      await dash.locator('[data-testid="dash-outline-list"]').waitFor();
      await assertNoHorizontalOverflow(dash, 'dashboard 1440', ['page', 'overview']);
      expect(await dash.getByText('查看世界').count()).toBeGreaterThan(0);
    },
    TIMEOUT,
  );

  it(
    '375：时间轴 / 总览都没有横向溢出（数字见 stdout）',
    async (ctx) => {
      if (skip(ctx)) return;
      const life = await openRoute('/world', { width: 375, height: 667 }, 'life-timeline');
      expect(await life.getByTestId('tl-toggle-seg-block').getAttribute('aria-expanded')).toBe('false');
      await life.getByTestId('tl-toggle-seg-block').click();
      await life.locator('[data-testid="tl-seg-seg-hour"]').waitFor();
      expect(await life.locator('[data-testid="tl-unplanned"]').innerText()).toContain('11-08 07:00');
      const widths = await assertNoHorizontalOverflow(life, 'life 375', ['page', 'timeline']);
      await life.locator('[data-testid="tl-diagnostics"] summary').click();
      await assertNoHorizontalOverflow(life, 'life 375 expanded details', ['page', 'timeline']);
      await life.screenshot({ path: `${process.env.SHOTS_DIR ?? '/tmp'}/ling-life-redesign-mobile.png`, fullPage: true });

      // 375 下时间列折进段内，标题允许换行：段本身没有被裁掉。
      expect(await life.locator('[data-testid="tl-seg-seg-block"]').count()).toBe(1);
      expect((widths.timeline?.client ?? 0)).toBeLessThanOrEqual(375);

      const dash = await openRoute('/dashboard', { width: 375, height: 667 }, 'dash-今天的安排');
      await dash.clock.setFixedTime(new Date('2026-11-08T00:30:00Z'));
      await dash.reload();
      await dash.getByRole('button', {name:'查看今天'}).click();
      await dash.locator('[data-testid="dash-outline-list"]').waitFor();
      const dashWidths = await assertNoHorizontalOverflow(dash, 'dashboard 375', ['page', 'overview']);
      expect(dashWidths.overview?.client ?? 0).toBeLessThanOrEqual(375);
      // relation 标签没有被省略成"此…"：innerText 完整可读。
      expect(await dash.getByText('当前计划').count()).toBeGreaterThan(0);
    },
    TIMEOUT,
  );
});

/**
 * 手动生成日程：真浏览器里点一遍。
 *
 * SSR 测不到的是"点了之后真发了几次请求、轮询几次、按钮什么时候变"。
 * 这里 `page.route` 记下每一次 POST/GET，断言：
 * 1. 空计划下按钮就是「生成今天的日程」，目标是时间轴给的 `plan_day`
 *    （**不是**浏览器今天：夹具里 display_date=11-08、plan_day=11-07）；
 * 2. 双重点击只 POST 一次；
 * 3. ready 之后按钮变「刷新日程」，点了要先确认（force 只在确认后发）；
 * 4. 生成条在 375 / 1440 下都不横向溢出。
 */
describe('真实浏览器：手动生成日程', () => {
  it(
    '1440：空计划 → 点一次 → 正在生成 → ready → 按钮变刷新日程（含确认与只发一次）',
    async (ctx) => {
      if (skip(ctx)) return;
      // 提交之前一律是空计划（按钮 = 生成）；提交之后（终态重读）是 ready 的计划。
      // 不用"第 n 次读取"计数：React 严格模式下开发环境会读两次。
      const posted = { value: false };
      const generated = {
        ...TIMELINE, revision: 1,
        segments: [...TIMELINE.segments, {
          ...TIMELINE.segments[3]!,
          segment_id: 'generated-reading', parent_id: null, revision: 1, detail: '接着读上次标记的章节。',
          title: '读一会儿书',
          display_end_at: new Date(Date.now() + 60 * 60 * 1000).toISOString(),
        }],
      };
      const mock = scheduleMock({
        timeline: () => (posted.value ? generated : EMPTY_TIMELINE),
        create: () => {
          posted.value = true;
          return { status: 202, body: jobPayload() };
        },
      });
      const page = await openRoute('/world', { width: 1440, height: 900 }, 'life-timeline', mock);

      const button = page.locator('[data-testid="tl-generate-button"]');
      await button.waitFor();
      expect(await button.getAttribute('data-action')).toBe('generate');
      expect((await button.innerText()).trim()).toContain('生成日程');
      // 目标日是**她的计划日**（夹具的 display_date 是 11-08，故意不同）。
      expect(await button.getAttribute('data-target-day')).toBe('2026-11-07');
      await assertNoHorizontalOverflow(page, 'life 1440 生成条', ['page', 'timeline', 'generate']);

      // 双重点击：第二次点在禁用态上，不能变成第二次 POST。
      expect(await page.locator('.life-today [data-testid="tl-generate-button"]').count()).toBe(1);
      expect(await button.count()).toBe(1);
      await button.click();
      await page.keyboard.press('Escape');
      expect(await page.locator('[data-testid="tl-generate-confirm"]').count()).toBe(0);
      expect(mock.calls.posts.length).toBe(0);
      await button.click();
      await page.locator('[data-testid="tl-generate-confirm-ok"]').click();
      await button.click({ force: true });
      // 202 之后按钮立刻进"已提交，正在生成…"并禁用（不是等轮询完才变）。
      await expect
        .poll(() => button.innerText(), { timeout: 5000 })
        .toContain('正在规划');
      expect(await button.isDisabled()).toBe(true);
      await expect
        .poll(() => mock.calls.posts.length, { timeout: 5000 })
        .toBe(1);
      expect(mock.calls.posts[0]).toEqual({
        plan_day: '2026-11-07',
        force: false, intent: 'generate', expected_revision: EMPTY_TIMELINE.revision,
        expected_timezone: EMPTY_TIMELINE.actor_timezone,
        request_id: expect.any(String),
      });

      // 轮询到 ready → 按钮变「刷新日程」，状态是人话。
      await expect
        .poll(() => button.getAttribute('data-action'), { timeout: 15_000 })
        .toBe('regenerate');
      expect((await button.innerText()).trim()).toContain('刷新日程');
      expect(await page.locator('[data-testid="tl-generate-status"]').innerText()).toContain(
        '这一天的日程已经排好了',
      );
      expect(mock.calls.polls.length).toBeGreaterThanOrEqual(2);
      expect(mock.calls.timelineReads).toBeGreaterThanOrEqual(2); // 终态后重读了时间轴
      await expect.poll(() => page.locator('.life-today').innerText()).toContain('读一会儿书');
      await expect.poll(() => page.locator('.life-today').innerText()).toContain('接着读上次标记的章节。');

      const changes = page.locator('.life-today:has([data-current="true"]) li[data-latest="true"]');
      expect(await changes.count()).toBe(1);
      expect(await changes.innerText()).toContain('读一会儿书');
      await page.getByRole('button', {name: '收起结果'}).click();
      expect(await changes.count()).toBe(0);

      // 重排：点一下先出确认条，**没确认之前不发请求**。
      const before = mock.calls.posts.length;
      await button.click();
      const confirmation = page.locator('[data-testid="tl-generate-confirm"]');
      await confirmation.waitFor();
      expect(await confirmation.innerText()).toContain('可能调用生活规划模型');
      expect(await confirmation.innerText()).not.toContain('额度');
      expect(mock.calls.posts.length).toBe(before);
      await page.locator('[data-testid="tl-generate-confirm-ok"]').click();
      await expect.poll(() => mock.calls.posts.length, { timeout: 5000 }).toBe(before + 1);
      expect(mock.calls.posts[before]?.force).toBe(true);
      await assertNoHorizontalOverflow(page, 'life 1440 重排后', ['page', 'timeline', 'generate']);
    },
    TIMEOUT,
  );

  it(
    '375：生成条（含状态与确认条）不横向溢出',
    async (ctx) => {
      if (skip(ctx)) return;
      const mock = scheduleMock({
        timeline: () => EMPTY_TIMELINE,
        create: () => ({
          status: 409,
          body: {
            error: {
              code: 'conflict',
              message: '自主生活已暂停，日程未更改',
              detail: '计划日 2026-11-07 的手动生成没有开始。',
            },
          },
        }),
      });
      const page = await openRoute('/world', { width: 375, height: 667 }, 'life-timeline', mock);
      const button = page.locator('[data-testid="tl-generate-button"]');
      await button.waitFor();
      await assertNoHorizontalOverflow(page, 'life 375 生成条', ['page', 'timeline', 'generate']);

      await button.click();
      await page.locator('[data-testid="tl-generate-confirm-ok"]').click();
      const status = page.locator('[data-testid="tl-generate-status"]');
      await expect
        .poll(() => status.innerText(), { timeout: 10_000 })
        .toContain('自主生活已暂停，日程未更改');
      // 不显示原因码，也不说成功。
      expect(await page.content()).not.toContain('budget_exhausted');
      await assertNoHorizontalOverflow(page, 'life 375 409 状态', ['page', 'timeline', 'generate']);
      expect(await button.innerText()).toContain('重新读取');
      const beforeRead = mock.calls.timelineReads;
      await button.click();
      await expect.poll(() => mock.calls.timelineReads).toBeGreaterThan(beforeRead);
      expect(mock.calls.posts).toHaveLength(1);
    },
    TIMEOUT,
  );
});

it('自主浏览的来源、实际阅读范围和采样帧在桌面与窄屏均可展开', async (ctx) => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 1440, height: 900 }, 'life-presence');
  await page.route('**/v1/relationship/preferences', route => route.fulfill(json({
    share_pause: { paused: false, until: null }, preferences: [],
  })));
  await page.route('**/v1/activity', route => route.fulfill(json({
    can_manage: true, current: null, history: [{
      activity_id: 'reading-demo', kind: 'independent', state: 'paused', origin: 'model_inference',
      started_at: '2026-11-08T01:30:00Z', ended_at: null, completion_evidence: null,
      checkpoint: { goal: '了解纸桥的结构', public_searches: [
        { receipt_ref: 's', source: 'browser', status: 'succeeded', count: 3 },
        { receipt_ref: 'r', source: 'browser', status: 'succeeded', reading: {
          kind: 'text', hit: 'https://example.org/articles/paper-bridge', start: 0, end: 742,
          note: '折成槽形的纸桥比平纸更能承重。', quote: '让纸沿着桥面两侧向上折起。',
        } },
        { receipt_ref: 'v', source: 'bilibili', status: 'succeeded', count: 1 },
        { receipt_ref: 'f', source: 'bilibili', status: 'succeeded', reading: {
          kind: 'frames', hit: 'https://www.bilibili.com/video/BV1aB2cD3eF4',
          seen_ms: [0, 2000, 4000, 6000], note: '纸桥横跨两本书，桥面上放着几枚硬币。',
        } },
      ] },
    }],
  })));
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.getByText('更多生活记录', { exact: true }).click();
  const panel = page.locator('.life-reading');
  await page.getByText('自主活动', { exact: true }).waitFor();
  await panel.getByText('浏览记录 · 已理解 4 帧画面').click();
  await panel.getByText('网页 · 已读正文第 1–742 字').waitFor();
  await panel.getByText('B 站 · 理解了 0、2、4、6 秒的采样帧，未连续播放').waitFor();
  expect(await panel.locator('a').count()).toBe(0);
  for (const width of [1440, 375]) {
    await page.setViewportSize({ width, height: 900 });
    await assertNoHorizontalOverflow(page, '浏览记录 ' + width, ['page']);
    expect(await panel.evaluate(node => node.clientWidth > 0 && node.scrollWidth <= node.clientWidth)).toBe(true);
    await panel.evaluate(node => node.scrollIntoView({block: 'center'}));
    const dir = process.env.LING_MEMORY_SHOTS_DIR;
    if (dir) {
      await page.screenshot({ path: `${dir}/public-reading-${width}.png`, fullPage: true });
      const height = await panel.evaluate(node => {
        let total = 0;
        for (let p = node.parentElement; p; p = p.parentElement) {
          total = Math.max(total, p.scrollHeight);
          p.scrollTop = 0;
        }
        return total + 100;
      });
      await page.setViewportSize({ width, height });
      await page.screenshot({ path: `${dir}/public-reading-full-${width}.png`, fullPage: true });
    }
  }
}, TIMEOUT);

for (const width of [375, 1440]) {
  it(`持续事项在 ${width} 可登记、核对待外送内容并暂停`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 880 }, 'life-presence');
    page.setDefaultTimeout(6000);
    let created = false;
    let paused = false;
    let key = '';
    const item = { id: 'w1', version: 3, revision: 1, source: 'owner', objective: '夜班电车的故事',
      note: '已读回第一稿', delivery: { mode: 'none', state: 'none' }, latest: 2, budget: 12, spent: 2 };
    await page.route('**/v1/work**', async route => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      const result = { ...item, state: paused ? 'paused' : 'ready', version: paused ? 4 : 3 };
      if (path === '/v1/work-sources') return route.fulfill(json([{ ref: 'media:sample', state: 'running', at: NOW, window_id: 'win1' }]));
      if (path === '/v1/work' && req.method() === 'POST') {
        created = req.postDataJSON().objective === item.objective && req.postDataJSON().window_id === 'win1' && req.postDataJSON().job === 'media:sample';
        key = req.headers()['idempotency-key'] ?? '';
        return route.fulfill(json(result, 202));
      }
      if (path === '/v1/work') return route.fulfill(json(created ? [result] : []));
      if (path.endsWith('/events')) return route.fulfill(json([
        { seq: 1, kind: 'priority', revision: 1, at: NOW },
        { seq: 2, kind: 'priority_expired', revision: 1, at: NOW },
      ]));
      if (path.endsWith('/artifacts/2')) return route.fulfill(json({ body: '<script>document.title="bad"</script>末班车' }));
      if (path.endsWith('/commands')) {
        paused = req.postDataJSON().action === 'pause' && req.postDataJSON().expected === 3;
        return route.fulfill(json(result));
      }
      return route.fulfill(json({ ...result, requirements: '保留结尾', plan: [], attempts: paused ? [] : [{
        id: 'job', runner: 'codex', state: 'approval', expires_at: NOW, receipt: {},
        proposal: { task: '排版', input: '只交出许可摘录', ticket: {
          destination: '演示', model: 'fixture', network: 'none',
          probe: width === 1440 ? { version: '1.2.3', handshake: true } : undefined,
        } },
      }] }));
    });
    await page.getByText('持续事项', { exact: true }).click();
    await page.getByRole('button', { name: '新建事项' }).click();
    await page.getByLabel('想交给她的事').fill(item.objective);
    await page.getByLabel('关联作业').selectOption('media:sample');
    await page.getByRole('button', { name: '登记事项' }).click();
    await page.getByRole('button', { name: /夜班电车的故事/ }).click();
    expect(key.length).toBeGreaterThan(10);
    await page.getByText(/只交出许可摘录/).waitFor();
    const decision = await page.locator('.work-panel').textContent();
    expect(decision).toContain(width === 1440 ? '工作进程 1.2.3 · 握手成功' : '尚未取得工作进程的探测回执');
    expect(decision).not.toContain(width === 1440 ? '尚未取得工作进程的探测回执' : '握手成功');
    await page.locator('.work-panel').getByText('执行记录', { exact: true }).click();
    await page.getByText(/选为下一件事/).waitFor();
    await page.getByText(/取消优先顺序/).waitFor();
    await page.getByRole('button', { name: '查看作品' }).click();
    await page.getByText(/末班车/).waitFor();
    expect(await page.title()).not.toBe('bad');
    expect(await page.locator('.work-panel').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.getByRole('button', { name: '暂停工作' }).click();
    await page.getByRole('button', { name: '继续工作' }).waitFor();
    expect(paused).toBe(true);
  }, TIMEOUT);
}


it('助手设置读取失败可以重试，跨分区保留草稿，放弃时不发送更改', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/extensions?tab=capabilities', { width: 320, height: 680 }, 'extensions-page');
  page.setDefaultTimeout(5000);
  let offline = true;
  const calls: string[] = [];
  await page.route('**/v1/agent-runners**', route => {
    calls.push(route.request().method());
    if (offline) return route.fulfill(json({ error: { code: 'offline', message: '读取失败' } }, 503));
    return route.fulfill(json({ revision: 3, options: { enabled: true, internal: false, runners: [], budget: 32 }, bindings: {} }));
  });
  const agents = page.getByRole('button', { name: /^持续事项，/ });
  await agents.click();
  const retry = page.locator('.section-editor').getByRole('button', { name: '重试' });
  await retry.waitFor();
  offline = false;
  await retry.click();
  const budget = page.getByRole('spinbutton', { name: '每份新事项的调用额度' });
  await budget.fill('513');
  const reads = calls.length;
  expect(await page.getByRole('button', { name: '保存设置' }).isDisabled()).toBe(true);
  await budget.fill('120');
  await page.getByRole('button', { name: /^视频筛选，/ }).click();
  await page.getByRole('heading', { name: '按当前人设选视频' }).waitFor();
  expect(await agents.getAttribute('data-pending')).toBe('true');
  await page.getByTestId('ext-tab-qq').click();
  await page.getByRole('tab', { name: '工具活动，有未保存修改' }).click();
  await agents.click();
  expect(await budget.inputValue()).toBe('120');
  await page.getByRole('button', { name: '放弃修改' }).click();
  expect(await budget.inputValue()).toBe('32');
  await expect.poll(() => agents.getAttribute('data-pending')).toBe('false');
  expect(calls).toHaveLength(reads);
  expect(new Set(calls)).toEqual(new Set(['GET']));
  await assertNoHorizontalOverflow(page, '工具设置 320', ['page']);
}, TIMEOUT);

it('通用能力页区分未绑定和可探测的助手，保存时带原设置版本', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/extensions?tab=capabilities', { width: 1024, height: 800 }, 'extensions-page');
  page.setDefaultTimeout(6000);
  let saved = false;
  await page.route('**/v1/agent-runners**', async route => {
    const req = route.request();
    if (req.url().endsWith('/probe')) return route.fulfill(json({ available: true, handshake: true, version: 'example' }));
    if (req.method() === 'PUT') {
      saved = req.url().endsWith('?expected=3') && req.postDataJSON().internal === true &&
        req.postDataJSON().runners.join() === 'pi' && req.postDataJSON().background_tools?.join() === 'http,desktop,video';
      return route.fulfill(json({ revision: 4, options: req.postDataJSON() }));
    }
    return route.fulfill(json({ revision: 3, options: { enabled: true, internal: false, runners: [], budget: 32 },
      bindings: { pi: { provider: 'demo', model: 'fixture', protocol: 'RPC', network: 'none', image: 'example' } } }));
  });
  await page.getByRole('button', { name: /^持续事项，/ }).click();
  expect(await page.getByLabel(/Codex · 未绑定/).isDisabled()).toBe(true);
  await page.getByRole('button', { name: '探测连接' }).click();
  await page.getByText(/握手成功/).waitFor();
  await page.getByRole('radiogroup', { name: '内部助手' }).getByRole('radio', { name: '允许', exact: true }).check();
  await page.getByRole('heading', { name: '允许申请调用外部工具' }).waitFor();
  expect(await page.locator('.work-settings').getByLabel('MCP 工具').isChecked()).toBe(false);
  await page.locator('.work-settings').getByLabel('HTTP 插件').check();
  await page.locator('.work-settings').getByLabel('记事本写入').check();
  await page.locator('.work-settings').getByLabel('视频读取').check();
  await page.getByLabel('Pi Coding Agent').check();
  await page.locator('.work-settings').getByRole('button', { name: '保存设置' }).click();
  await page.getByText('设置已保存').waitFor();
  expect(saved).toBe(true);
}, TIMEOUT);

it('持续事项在刷新时撤掉过时预览，资料变更后可重新核对', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 880 }, 'life-presence');
  page.setDefaultTimeout(5000);
  let phase = 0;
  let refreshed = false;
  await page.route('**/v1/work**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const stale = phase === 2;
    const result = { id: 'w1', version: phase === 0 ? 5 : 6, revision: 1, state: 'input',
      source: 'owner', objective: stale ? '引用资料已变动' : '游记', sources_changed: stale,
      question_id: stale ? null : 'ask', question: stale ? null : '蓝站牌要画吗？',
      delivery: { mode: 'none', state: 'none' }, latest: stale ? null : phase === 0 ? 4 : 3,
      budget: 12, spent: 2, plan: [], attempts: [] };
    if (path === '/v1/work') return route.fulfill(json([result]));
    if (path.endsWith('/events')) return route.fulfill(json(stale ? [] : [
      { seq: 4, revision: 1, at: NOW, kind: 'artifact', readable: phase === 0 },
    ]));
    if (path.endsWith('/artifacts/4')) return route.fulfill(json({ body: '已取消的网页' }));
    if (path.endsWith('/artifacts/3')) return route.fulfill(json({ body: '蓝站牌原稿' }));
    if (path.endsWith('/commands')) {
      refreshed = req.postDataJSON().action === 'refresh' && req.postDataJSON().expected === 6;
      phase = 3;
    }
    return route.fulfill(json(result));
  });
  await page.getByText('持续事项', { exact: true }).click();
  await page.getByRole('button', { name: /游记/ }).click();
  const panel = page.locator('.work-panel');
  const click = (name: string) => panel.getByRole('button', { name, exact: true }).click();
  await click('查看作品');
  await panel.getByText('已取消的网页').waitFor();
  phase = 1;
  await click('刷新');
  await panel.getByText('已取消的网页').waitFor({ state: 'detached' });
  await panel.getByText('执行记录', { exact: true }).click();
  expect(await panel.getByRole('button', { name: '打开 #4' }).count()).toBe(0);
  await click('查看作品');
  await panel.getByText('蓝站牌原稿').waitFor();
  phase = 2;
  await click('刷新');
  await panel.getByText('重新核对资料', { exact: true }).waitFor();
  expect(await panel.textContent()).not.toContain('蓝站牌');
  expect(await panel.getByRole('button', { name: '提交回答' }).count()).toBe(0);
  await click('重新核对资料');
  await panel.getByText('游记', { exact: true }).waitFor();
  expect(refreshed).toBe(true);
}, TIMEOUT);

it('持续事项能区分本期通知、系列约定和实际发送授权', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 880 }, 'life-presence');
  page.setDefaultTimeout(5000);
  const commands: Record<string, unknown>[] = [];
  const result = { id: 'w1', version: 7, revision: 1, source: 'owner', state: 'completed',
    objective: '每日随笔', interval_days: 1, can_deliver: true, delivery: { mode: 'notify', state: 'queued' },
    latest: 5, budget: 16, spent: 4, plan: [], attempts: [] };
  await page.route('**/v1/work**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (path === '/v1/work') return route.fulfill(json([result]));
    if (path.endsWith('/events')) return route.fulfill(json([]));
    if (path.endsWith('/commands')) {
      const c = req.postDataJSON();
      commands.push(c);
      result.version++;
      if (c.action === 'cancel_notice') {
        result.state = 'ready';
        result.revision++;
        result.delivery.state = 'pending';
      }
      if (c.action === 'change_delivery') result.delivery = { mode: c.delivery, state: 'permission' };
      if (c.action === 'allow_delivery') result.delivery.state = 'pending';
    }
    return route.fulfill(json(result));
  });
  await page.getByText('持续事项', { exact: true }).click();
  await page.getByRole('button', { name: /每日随笔/ }).click();
  const panel = page.locator('.work-panel');
  const click = (name: string) => panel.getByRole('button', { name, exact: true }).click();
  await panel.getByRole('button', { name: '停止整个系列' }).waitFor();
  await click('取消本期通知');
  await panel.getByText(/第 2 版/).waitFor();
  await panel.locator('summary').filter({ hasText: '更改交付约定' }).click();
  await panel.getByLabel('新的交付方式').selectOption('deliver');
  await click('确认从本期起更改');
  await panel.getByText('授权整个系列', { exact: true }).waitFor();
  expect(commands).toEqual([
    { action: 'cancel_notice', expected: 7 },
    { action: 'change_delivery', delivery: 'deliver', expected: 8 },
  ]);
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  await click('授权整个系列');
  await panel.getByText('授权整个系列', { exact: true }).waitFor({ state: 'detached' });
  await panel.getByRole('button', { name: '撤销发送许可', exact: true }).waitFor();
  expect(await panel.getByText('授权整个系列', { exact: true }).count()).toBe(0);
  expect(commands[2]).toEqual({ action: 'allow_delivery', text: 'deliver', series: true, expected: 9 });
}, TIMEOUT);

it('逐字验收只按本次保存的原文判断，用户可以修订条件', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 920 }, 'life-presence');
  page.setDefaultTimeout(5000);
  const calls: Record<string, unknown>[] = [];
  const item = { id: 'w-check', version: 2, revision: 1, source: 'owner', state: 'review',
    objective: '原文验收', delivery: { mode: 'none', state: 'none' }, latest: 2, budget: 16, spent: 3,
    plan: [], attempts: [], checks: [{ text: '石桥站', present: true }, { text: '内部注释', present: false }],
    check_results: [{ text: '石桥站', present: true, passed: false }, { text: '内部注释', present: false, passed: true }] };
  await page.route('**/v1/work**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (req.method() === 'POST') {
      calls.push(req.postDataJSON());
      return route.fulfill(json(item, path === '/v1/work' ? 202 : 200));
    }
    if (path === '/v1/work') return route.fulfill(json(calls.length ? [item] : []));
    if (path.endsWith('/events') || path.endsWith('sources')) return route.fulfill(json([]));
    return route.fulfill(json(item));
  });
  await page.getByText('持续事项', { exact: true }).click();
  const panel = page.locator('.work-panel');
  const click = (name: string) => panel.getByRole('button', { name, exact: true }).click();
  await click('新建事项');
  await page.getByLabel('想交给她的事').fill(item.objective);
  await panel.getByText('逐字验收', { exact: true }).click();
  await page.getByLabel('必须包含').fill('石桥站');
  await page.getByLabel('不得出现').fill('内部注释');
  await click('登记事项');
  await panel.getByRole('button', { name: /原文验收/ }).click();
  expect(calls[0]?.checks).toEqual(item.checks);
  await panel.getByText('缺少「石桥站」', { exact: true }).waitFor();
  await click('改约与控制');
  await panel.getByText('逐字验收', { exact: true }).click();
  await panel.getByLabel('修订要求和材料').fill('换站名');
  await page.getByLabel('必须包含').fill('东山站');
  await click('更新要求');
  await expect.poll(() => calls.length).toBe(2);
  expect(calls[1]?.checks).toEqual([{ text: '东山站', present: true }, { text: '内部注释', present: false }]);
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
}, TIMEOUT);

it('持续事项把本地工具记录与助手区分开，停止调用后可以继续', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 860 }, 'life-presence');
  page.setDefaultTimeout(4500);
  let stopped = false;
  await page.route('**/v1/work**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const item = { id: 'story', version: stopped ? 9 : 8, revision: 1, objective: '比对旅行册',
      state: stopped ? 'ready' : 'tool', delivery: { mode: 'none', state: 'none' }, budget: 12, spent: 4 };
    if (path === '/v1/work') return route.fulfill(json([item]));
    if (path.endsWith('/events')) return route.fulfill(json([]));
    if (path.endsWith('/commands')) {
      const data = req.postDataJSON();
      stopped = data.action === 'stop_tool' && data.target === 'clock' && data.expected === 8;
      return route.fulfill(json(item));
    }
    return route.fulfill(json({ ...item, requirements: '', plan: [], attempts: [
      { id: 'diff', runner: 'tool', tool: 'work.inspect', receipt: { tool: 'work.inspect', data: '正文保持原样', truncated: true }, state: 'succeeded' },
      { id: 'clock', runner: 'tool', tool: 'clock.now', receipt: {}, state: stopped ? 'cancelled' : 'prepared' },
    ] }));
  });
  await page.getByText('持续事项', { exact: true }).click();
  await page.getByRole('button', { name: /比对旅行册/ }).click();
  const panel = page.locator('.work-panel');
  await panel.getByText('查看工具结果').click();
  await panel.getByText('正文保持原样').waitFor();
  await panel.getByText(/仅显示部分结果/).waitFor();
  expect(await panel.getByText('停止此助手').count()).toBe(0);
  await panel.getByRole('button', { name: '停止调用' }).click();
  await panel.getByText(/查阅时间 · 已停止/).waitFor();
  expect(stopped).toBe(true);
}, TIMEOUT);

for (const valid of [true, false]) {
  it(`持续事项核对本次工具的参数和实际目的地 · 当前授权 ${valid}`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width: valid ? 1440 : 375, height: 860 }, 'life-presence');
    page.setDefaultTimeout(4500);
    let allowed = true;
    let confirmed = '';
    await page.route('**/v1/work**', async route => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      const item = { id: 'story', version: confirmed ? 12 : 11, revision: 1, objective: '核对站名',
        state: 'tool', delivery: { mode: 'none', state: 'none' }, budget: 12, spent: 4 };
      if (path === '/v1/work') return route.fulfill(json([item]));
      if (path.endsWith('/events')) return route.fulfill(json([]));
      if (path.endsWith('/commands')) {
        const data = req.postDataJSON();
        if (data.expected === 11 && data.target === 'station') confirmed = data.action;
        return route.fulfill(json(item));
      }
      return route.fulfill(json({ ...item, requirements: '', plan: [], attempts: [{
        id: 'station', runner: 'tool', tool: 'mcp_station', receipt: {}, state: confirmed ? (valid ? 'prepared' : 'cancelled') : 'approval', expires_at: NOW,
        tool_proposal: !confirmed && allowed ? { name: '站牌查询', kind: 'mcp', args: { keyword: '海棠路' }, destination: 'https://example.org' } : null,
      }] }));
    });
    await page.getByText('持续事项', { exact: true }).click();
    await page.getByRole('button', { name: /核对站名/ }).click();
    const panel = page.locator('.work-panel');
    await panel.getByText(/https:\/\/example.org/).waitFor();
    await panel.getByText(/海棠路/).waitFor();
    expect(await panel.getByText('停止此助手').count()).toBe(0);
    if (!valid) {
      allowed = false;
      await panel.getByRole('button', { name: '刷新', exact: true }).click();
      await panel.getByText(/调用条件已变化/).waitFor();
      expect(await panel.getByText(/海棠路/).count()).toBe(0);
      expect(await panel.getByRole('button', { name: '允许本次调用' }).count()).toBe(0);
      await panel.getByRole('button', { name: '拒绝调用' }).click();
    } else {
      await panel.getByRole('button', { name: '允许本次调用' }).click();
    }
    await panel.getByText(valid ? /mcp_station · 待执行/ : /mcp_station · 已停止/).waitFor();
    expect(confirmed).toBe(valid ? 'approve_tool' : 'stop_tool');
  }, TIMEOUT);
}


for (const width of [1440, 390]) {
  it('电脑事项核稿、关联授权版本并定向暂停，宽度 ' + width, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 900 }, 'life-presence');
    page.setDefaultTimeout(6500);
    const fromChat = width === 390;
    const sample = '东岸渡口 · 图例第三稿\n保留换行与两个  空格。';
    const field = { name: '渡口说明', ref: 'computer:field_a', state: 'available', revision: 3, at: NOW };
    const edits: Record<string, unknown>[] = [];
    const actions: Record<string, unknown>[] = [];
    const focused: (string | null)[] = [];
    let linked = false;
    let approved = false;
    await page.route('**/v1/work**', async route => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      if (path === '/v1/work-sources') return route.fulfill(json([field]));
      if (path === '/v1/work-windows' || path.endsWith('/events')) return route.fulfill(json([]));
      if (req.method() === 'POST') {
        const data = req.postDataJSON();
        edits.push(data);
        if (data.action === 'approve_tool') approved = true;
        else linked = true;
      }
      const item = {
        id: 'map', version: approved ? 14 : linked ? 13 : 5, revision: linked && fromChat ? 2 : 1,
        source: fromChat ? 'chat' : 'owner', objective: '填写渡口说明', state: linked ? 'tool' : 'ready',
        delivery: { mode: 'none', state: 'none' }, spent: 4, budget: 32,
      };
      if (req.method() === 'POST') return route.fulfill(json(item, path === '/v1/work' ? 202 : 200));
      if (path === '/v1/work') return route.fulfill(json(linked || fromChat ? [item] : []));
      return route.fulfill(json({ ...item, plan: [], requirements: '',
        computer_field: linked ? { name: field.name, revision: 3, ready: true } : undefined,
        job_check: linked ? { kind: 'computer', required: true, passed: false } : undefined,
        attempts: linked ? [{
          id: 'call_a', runner: 'tool', tool: 'computer.write', receipt: {}, expires_at: NOW,
          state: approved ? 'waiting_job' : 'approval', computer_run: approved ? 'run_a' : undefined,
          tool_proposal: approved ? null : { name: '替换选定编辑区', kind: 'computer', destination: field.name,
            args: { text: sample, ref: 7, revision: 3 } },
        }] : [],
      }));
    });
    const scope = { scope_ref: 'selected', kind: 'field', label: '渡口说明', actions: ['set_value'] };
    await page.route('**/v1/desktop**', async route => {
      const req = route.request();
      const url = new URL(req.url());
      if (url.pathname === '/v1/desktop/computer/attention') return route.fulfill(json(false));
      if (url.pathname === '/v1/desktop') return route.fulfill(json({ paused: false, tasks: [],
        device: { name: '演示电脑', state: 'ready', last_seen_at: NOW, notepad_ready: false } }));
      if (url.pathname === '/v1/desktop/autonomy') return route.fulfill(json({ enabled: false }));
      if (req.method() === 'POST') actions.push({ ...req.postDataJSON(), path: url.pathname });
      const runs = ['run_b', 'run_a'].map(id => ({
        id, goal: id === 'run_a' ? '事项稿件' : '另一项任务', source: 'work', check: 'value',
        state: id === 'run_a' && actions.length ? 'paused' : 'queued', scope: scope.label,
        grant_id: 'field_a', revision: 4, seq: 0, reason: '', outcome: '', decision: null,
        summary: '尚未取得可核实结果', created_at: NOW, updated_at: NOW,
      }));
      if (req.method() === 'POST') return route.fulfill(json(runs[1]));
      focused.push(url.searchParams.get('focus'));
      return route.fulfill(json({ connected: true, ready: true, taken: false, paused: false, scope, runs,
        action_model: { key: 'a', label: '动作模型' }, vision_model: null,
        grants: [{ id: 'field_a', revision: 3, purposes: ['work'], mode: 'field', available: true, scope }] }));
    });
    await page.getByText('持续事项', { exact: true }).click();
    const panel = page.locator('.work-panel');
    const press = (name: string) => panel.getByRole('button', { name, exact: true }).click();
    if (fromChat) {
      await panel.getByRole('button', { name: /填写渡口说明/ }).click();
      await press('改约与控制');
      await panel.getByLabel('修订要求和材料').fill('核对后写入编辑区');
      await panel.getByLabel('关联电脑编辑区').selectOption(field.ref);
      expect(await panel.getByLabel('最新稿写入并核验后才能完成').isChecked()).toBe(true);
      await press('更新要求');
      await expect.poll(() => edits[0]).toMatchObject({ action: 'revise', expected: 5,
        computer: { grant_id: 'field_a', revision: 3 }, require_job: true });
    } else {
      await press('新建事项');
      await panel.getByLabel('想交给她的事').fill('填写渡口说明');
      await panel.getByLabel('关联作业').selectOption(field.ref);
      expect(await panel.getByLabel('周期').isDisabled()).toBe(true);
      await press('登记事项');
      await expect.poll(() => edits[0]).toMatchObject({ job: field.ref, job_revision: 3, require_job: true });
      await panel.getByRole('button', { name: /填写渡口说明/ }).click();
    }
    await panel.getByText(/稿件 #7 · 授权第 3 版/).waitFor();
    expect(await panel.locator('pre').textContent()).toBe(sample);
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await press('确认替换并回读');
    await panel.getByText('替换选定编辑区 · 等待作业回执').waitFor();
    expect(edits[1]).toMatchObject({ expected: 13, action: 'approve_tool', target: 'call_a' });
    expect(await panel.getByText(/已核验写入/).count()).toBe(0);
    await press('查看电脑任务');
    const active = page.locator('.cu-run[aria-current="true"]');
    await active.getByText('事项稿件').waitFor();
    expect(focused[0]).toBe('run_a');
    expect(await active.innerText()).not.toContain(sample);
    await active.getByRole('button', { name: '暂停任务' }).click();
    await active.getByRole('button', { name: '继续任务' }).waitFor();
    expect(actions).toHaveLength(1);
    expect(actions[0]).toMatchObject({ kind: 'pause', path: '/v1/desktop/computer/runs/run_a/commands' });
    expect(await page.locator('.cu-run[data-state="queued"]').textContent()).toContain('另一项任务');
    expect(await active.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  }, TIMEOUT);
}

it('电脑事项使用独立设置，能力页只显示任务类型与结果', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/extensions?tab=capabilities', { width: 390, height: 860 }, 'extensions-page');
  page.setDefaultTimeout(6500);
  let saved: string[] = [];
  await page.route('**/v1/agent-runners**', async route => {
    const req = route.request();
    if (req.method() === 'PUT') {
      saved = req.postDataJSON().background_tools;
      return route.fulfill(json({ revision: 2, options: req.postDataJSON() }));
    }
    return route.fulfill(json({ revision: 1, options: { enabled: true, background_tools: ['desktop'],
      internal: false, runners: [], budget: 32 }, bindings: {} }));
  });
  await page.route('**/v1/settings/tool-activity', route => route.fulfill(json({
    revision: 1, limits: [], legacy: [], events: [{ id: 'run_a', computer: 'work', at: NOW, scope: null,
      steps: [{ tool: 'computer_use', status: 'already_satisfied' }] }],
  })));
  await page.getByLabel('刷新工具活动').click();
  await page.locator('.tool-event').getByText(/电脑操作/).first().click();
  await page.locator('.tool-event').getByText(/持续事项/).first().waitFor();
  await page.locator('.tool-event').getByText(/原本已满足/).first().waitFor();
  await page.locator('.tool-event').getByRole('button', { name: '查看电脑任务' }).waitFor();
  await page.getByRole('button', { name: /^持续事项，/ }).click();
  const settings = page.locator('.work-settings');
  expect(await settings.getByLabel('记事本写入').isChecked()).toBe(true);
  expect(await settings.getByLabel('固定编辑区写入').isChecked()).toBe(false);
  await settings.getByLabel('固定编辑区写入').check();
  await settings.getByRole('button', { name: '保存设置' }).click();
  await expect.poll(() => saved).toEqual(['desktop', 'computer']);
}, TIMEOUT);

it('持续事项选定配对电脑后必须可见原稿和设备，接收队列并不等于验证', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 840 }, 'life-presence');
  page.setDefaultTimeout(4000);
  let created = false;
  let allowed = false;
  let revised = false;
  const sample = '只在配对电脑上\n写一份夜车短文。';
  await page.route('**/v1/work**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (path === '/v1/work-sources') return route.fulfill(json([{ ref: 'notepad:paired', name: '演示电脑', state: 'available', at: NOW }]));
    const item = { id: 'note', version: revised ? 13 : allowed ? 12 : 11, revision: revised ? 2 : 1, objective: '手写草稿',
      state: 'tool', delivery: { mode: 'none', state: 'none' }, budget: 12, spent: 4 };
    if (path === '/v1/work' && req.method() === 'POST') {
      created = req.postDataJSON().job === 'notepad:paired' && req.postDataJSON().require_job === true && !req.postDataJSON().window_id;
      return route.fulfill(json(item, 202));
    }
    if (path === '/v1/work') return route.fulfill(json(created ? [item] : []));
    if (path.endsWith('/events')) return route.fulfill(json([]));
    if (path.endsWith('/commands')) {
      const data = req.postDataJSON();
      if (data.action === 'revise') {
        revised = data.require_job === false && data.text === '只需保存' && data.expected === 12;
        return route.fulfill(json(item));
      }
      allowed = data.action === 'approve_tool' && data.target === 'desk' && data.expected === 11;
      return route.fulfill(json(item));
    }
    return route.fulfill(json({ ...item, requirements: '', plan: [],
      job_check: { kind: 'notepad', required: !revised, passed: false },
      attempts: [{
      id: 'desk', runner: 'tool', tool: 'desktop.write', receipt: {}, state: allowed ? 'waiting_job' : 'approval', expires_at: NOW,
      tool_proposal: allowed ? null : { name: '写入记事本', kind: 'desktop', args: { text: sample }, destination: '演示电脑' },
    }] }));
  });
  await page.getByText('持续事项', { exact: true }).click();
  const panel = page.locator('.work-panel');
  await panel.getByRole('button', { name: '新建事项' }).click();
  await panel.getByLabel('想交给她的事').fill('手写草稿');
  await panel.getByLabel('关联作业').selectOption({ label: '写入记事本 · 演示电脑' });
  const requirement = panel.getByLabel('最新稿写入并核验后才能完成');
  expect(await requirement.isChecked()).toBe(false);
  await requirement.check();
  expect(await panel.getByLabel('周期').isDisabled()).toBe(true);
  await panel.getByRole('button', { name: '登记事项' }).click();
  await panel.getByRole('button', { name: /手写草稿/ }).click();
  await panel.getByText(/演示电脑/).waitFor();
  expect(await panel.locator('pre').textContent()).toEqual(sample);
  await panel.getByRole('button', { name: '允许本次写入' }).click();
  await panel.getByText(/写入记事本 · 等待作业回执/).waitFor();
  expect(await panel.getByText(/已核验写入/).count()).toBe(0);
  expect(allowed).toBe(true);
  await panel.getByText('最新稿写入 · 必须核验 · 待核验').waitFor();
  await panel.getByRole('button', { name: '改约与控制' }).click();
  expect(await requirement.isChecked()).toBe(true);
  await requirement.uncheck();
  await panel.getByLabel('修订要求和材料').fill('只需保存');
  await panel.getByRole('button', { name: '更新要求' }).click();
  await panel.getByText('最新稿写入 · 可选 · 待核验').waitFor();
  expect(revised).toBe(true);
}, TIMEOUT);

it('持续事项从原私聊视频发起读取，单次核准后区分推断与人工描述', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 840 }, 'life-presence');
  page.setDefaultTimeout(4000);
  let created = false;
  let allowed = false;
  let origin = 'model_inference';
  await page.route('**/v1/work**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (path === '/v1/work-sources') return route.fulfill(json([
      { ref: 'video:demo_video', window_id: 'seaside', state: 'available', at: NOW },
    ]));
    const item = { id: 'clip', version: allowed ? 5 : 4, revision: 1, objective: '海边随笔',
      state: allowed ? 'ready' : 'tool', delivery: { mode: 'none', state: 'none' }, budget: 12, spent: 4 };
    if (path === '/v1/work' && req.method() === 'POST') {
      created = req.postDataJSON().job === 'video:demo_video' && req.postDataJSON().window_id === 'seaside'
        && req.postDataJSON().require_job === false;
      return route.fulfill(json(item, 202));
    }
    if (path === '/v1/work') return route.fulfill(json(created ? [item] : []));
    if (path.endsWith('/events')) return route.fulfill(json([]));
    if (path.endsWith('/commands')) {
      const data = req.postDataJSON();
      allowed = data.action === 'approve_tool' && data.target === 'watch' && data.expected === 4;
      return route.fulfill(json(item));
    }
    return route.fulfill(json({ ...item, requirements: '', plan: [],
      job_check: { kind: 'video', required: false, passed: allowed },
      job_result: allowed ? { kind: 'media', state: 'succeeded', description: '取样画面以蓝色为主', origin } : null,
      attempts: [{
        id: 'watch', runner: 'tool', tool: 'media.watch_video', receipt: { verified: allowed },
        state: allowed ? 'succeeded' : 'approval', expires_at: NOW,
        tool_proposal: allowed ? null : { name: '读取视频', kind: 'video', args: { evidence_id: 'demo_video' },
          destination: '演示 / 本地视觉' },
      }] }));
  });
  await page.getByText('持续事项', { exact: true }).click();
  const panel = page.locator('.work-panel');
  await panel.getByRole('button', { name: '新建事项' }).click();
  await panel.getByLabel('想交给她的事').fill('海边随笔');
  await panel.getByLabel('关联作业').selectOption('video:demo_video');
  expect(await panel.getByLabel('取得有效视频描述后才能完成').isChecked()).toBe(false);
  expect(await panel.getByLabel('周期').isDisabled()).toBe(true);
  await panel.getByText(/读取前需核对/).waitFor();
  await panel.getByRole('button', { name: '登记事项' }).click();
  await panel.getByRole('button', { name: /海边随笔/ }).click();
  await panel.getByText(/演示 .* 本地视觉/).waitFor();
  await panel.getByText(/demo_video/).waitFor();
  await panel.getByText(/抽帧.*计费/).waitFor();
  expect(await panel.getByText(/取样画面/).count()).toBe(0);
  await panel.getByRole('button', { name: '允许本次读取' }).click();
  await panel.getByText('视频描述 · 可选 · 已通过').waitFor();
  await panel.getByText(/视频描述 · 模型推断/).click();
  await panel.getByText('取样画面以蓝色为主').waitFor();
  expect(allowed).toBe(true);
  origin = 'human';
  await panel.getByRole('button', { name: '刷新', exact: true }).click();
  await panel.getByText(/视频描述 · 人工描述/).waitFor();
  expect(await panel.getByText(/模型推断/).count()).toBe(0);
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
}, TIMEOUT);

it('持续事项同文另稿要提示再次写入并要求独立确认', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 840 }, 'life-presence');
  page.setDefaultTimeout(4000);
  let approved = false;
  await page.route('**/v1/work**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const item = { id: 'note', version: approved ? 25 : 24, revision: 2, objective: '第二次写入',
      state: 'tool', delivery: { mode: 'none', state: 'none' }, latest: 22, budget: 30, spent: 9 };
    if (path === '/v1/work') return route.fulfill(json([item]));
    if (path.endsWith('/events')) return route.fulfill(json([]));
    if (path.endsWith('/commands')) {
      const data = req.postDataJSON();
      approved = data.action === 'approve_rewrite' && data.expected === 24 && data.target === 'note2';
      return route.fulfill(json(item));
    }
    return route.fulfill(json({ ...item, requirements: '', plan: [], attempts: [{
      id: 'note2', runner: 'tool', tool: 'desktop.write', receipt: {}, state: approved ? 'prepared' : 'approval', expires_at: NOW,
      tool_proposal: approved ? null : { name: '写入记事本', kind: 'desktop', rewrite: true,
        args: { text: '保留这版' }, destination: '演示电脑' },
    }] }));
  });
  await page.getByText('持续事项', { exact: true }).click();
  const panel = page.locator('.work-panel');
  await panel.getByRole('button', { name: /第二次写入/ }).click();
  await panel.getByText(/相同文字此前已写入/).waitFor();
  expect(await panel.getByRole('button', { name: '允许本次写入' }).count()).toBe(0);
  expect(await panel.locator('pre').textContent()).toEqual('保留这版');
  await panel.getByRole('button', { name: '确认再次写入' }).click();
  await panel.getByText(/写入记事本 · 待执行/).waitFor();
  expect(approved).toBe(true);
}, TIMEOUT);

for (const width of [375, 1440]) {
  it(`持续事项长记录在 ${width} 按需加载最新变化与更早的可读稿号`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 880 }, 'life-presence');
    page.setDefaultTimeout(4000);
    const cursors: number[] = [];
    let denied = false;
    let version = 253;
    await page.route('**/v1/work**', async route => {
      const url = new URL(route.request().url());
      const item = { id: 'long', version, revision: 2, state: 'ready', source: 'owner',
        objective: '连载月刊', delivery: { mode: 'none', state: 'none' }, budget: 512, spent: 201 };
      if (url.pathname === '/v1/work') return route.fulfill(json([item]));
      if (url.pathname.endsWith('/events')) {
        const after = Number(url.searchParams.get('after'));
        cursors.push(after);
        if (denied) return route.fulfill(json({ error: { code: 'not_found', message: '记录不可用' } }, 404));
        const rows = Array.from({ length: 254 }, (_, i) => ({
          seq: i + 1, revision: i < 150 ? 1 : 2, at: NOW, kind: 'artifact',
          readable: [0, 129, 252, 253].includes(i), reason: '章节编号-' + (i + 1) + '-完',
        }));
        return route.fulfill(json(rows.filter(r => r.seq > after).slice(0, 200)));
      }
      if (url.pathname.endsWith('/artifacts/130')) return route.fulfill(json({ body: '保留的原始章节' }));
      return route.fulfill(json({ ...item, plan: [], attempts: [] }));
    });
    await page.getByText('持续事项', { exact: true }).click();
    const panel = page.locator('.work-panel');
    const button = (name: string) => panel.getByRole('button', { name, exact: true });
    await panel.getByRole('button', { name: /连载月刊/ }).click();
    await button('暂停工作').waitFor();
    expect(cursors).toEqual([]);
    await panel.getByText('执行记录', { exact: true }).click();
    await button('打开 #253').waitFor();
    expect(cursors[0]).toBeGreaterThan(0);
    expect(await panel.getByText(/章节编号-254-完/).count()).toBe(0);
    expect(await button('打开 #252').count()).toBe(0);
    for (let n = 0; n < 8 && cursors.at(-1) !== 0; n++) {
      await Promise.all([
        page.waitForResponse(r => new URL(r.url()).pathname.endsWith('/events')),
        button('更早记录').click(),
      ]);
      await panel.getByText(new RegExp('章节编号-' + (cursors.at(-1)! + 1) + '-完')).waitFor();
    }
    await button('打开 #1').waitFor();
    expect(cursors.at(-1)).toBe(0);
    expect(await panel.locator('.work-event').count()).toBe(253);
    expect(await button('更早记录').count()).toBe(0);
    await button('打开 #130').click();
    await panel.getByText('保留的原始章节').waitFor();
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    version++;
    denied = true;
    await button('刷新').click();
    await panel.getByText('保留的原始章节').waitFor({ state: 'detached' });
    await panel.getByText('执行记录', { exact: true }).click();
    await button('重试读取记录').waitFor();
    expect(await panel.locator('.work-event').count()).toBe(0);
    expect(await button('暂停工作').isEnabled()).toBe(true);
    expect(await button('停止工作').isEnabled()).toBe(true);
    denied = false;
    await button('重试读取记录').click();
    await button('打开 #254').waitFor();
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`持续事项在 ${width} 显示等待的事实和上限，可恢复条件或另行改期`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 866 }, 'life-presence');
    page.setDefaultTimeout(3000);
    const actions: string[] = [];
    const query = '春天花期' + 'lilac'.repeat(40);
    let state = 'knowledge_changed';
    let version = 5;
    await page.route('**/v1/work**', async route => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith('/commands')) {
        const data = route.request().postDataJSON();
        actions.push(data.action);
        version++;
        state = data.action === 'pause' ? 'paused' : data.action === 'resume' ? 'knowledge_changed' : 'ready';
      }
      const item = { id: 'watch', version, revision: 1, state, source: 'owner', objective: '花期日历',
        delivery: { mode: 'none', state: 'none' }, budget: 20, spent: 2, wake_at: '2030-03-01T03:20:00Z',
        waiting: state === 'ready' ? null : { condition: 'knowledge_changed', query, until: '2030-03-02T05:42:00Z' } };
      return route.fulfill(json(path === '/v1/work' ? [item] : { ...item, plan: [], attempts: [] }));
    });
    await page.getByText('持续事项', { exact: true }).click();
    const panel = page.locator('.work-panel');
    const button = (name: string) => panel.getByRole('button', { name, exact: true });
    await panel.getByRole('button', { name: /花期日历/ }).click();
    await panel.getByText('等待资料更新', { exact: false }).first().waitFor();
    await panel.getByText(query, { exact: false }).first().waitFor();
    await panel.getByText(/最晚等到/).waitFor();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await button('暂停工作').click();
    await button('继续工作').waitFor();
    await panel.getByText(/继续后仍等/).waitFor();
    await button('继续工作').click();
    await button('暂停工作').waitFor();
    await button('改约与控制').click();
    await panel.getByLabel('调整时间').fill('2031-03-01T00:00');
    await button('改为此时开始').click();
    await panel.getByText(/最晚等到/).waitFor({ state: 'detached' });
    await button('暂停工作').waitFor();
    expect(await panel.getByText(/最晚等到/).count()).toBe(0);
    expect(await panel.getByText(query, { exact: false }).count()).toBe(0);
    expect(actions).toEqual(['pause', 'resume', 'reschedule']);
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`本人资料在 ${width} 可以修订、撤回事项可用范围，导入不继承上一次选择`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 880 }, 'life-presence');
    page.setDefaultTimeout(3500);
    const original = { item_id: 'ferry', topic: '渡口', claim: '旧时刻', source_kind: 'user_statement',
      visibility: 'public', allow_work: true, editable: true, observed_at: NOW, updated_at: NOW, expired: false };
    const shared = { ...original, topic: '通用知识', claim: '共享记录', editable: false, item_id: 'shared' };
    const requests: Array<Record<string, unknown>> = [];
    let mine: typeof original | null = original;
    const deletions: Array<string | null> = [];
    let reject = false;
    await page.route('**/v1/knowledge**', async route => {
      const req = route.request();
      if (req.method() === 'GET') return route.fulfill(json({ items: mine ? [mine, shared] : [shared] }));
      if (req.method() === 'DELETE') {
        deletions.push(new URL(req.url()).searchParams.get('expected_updated_at'));
        if (reject) {
          mine = { ...original, claim: '新的船期', updated_at: '2031-04-01T12:00:00+00:00' };
          return route.fulfill(json({ error: { code: 'conflict', message: '条目已更新' } }, 409));
        }
        mine = null;
        return route.fulfill(json({ item_id: 'ferry', deleted: true }));
      }
      const body = req.postDataJSON();
      requests.push(body);
      if (req.method() === 'PATCH') {
        if (reject) return route.fulfill(json({ error: { code: 'conflict', message: '条目已更新' } }, 409));
        mine = { ...mine, ...body, updated_at: '2031-02-02T00:00:00Z' };
        return route.fulfill(json(mine!));
      }
      return route.fulfill(json(req.url().endsWith('import') ? { imported: 1, items: [] } : { ...original, ...body }));
    });
    await page.getByTestId('world-tab-lorebook').click();
    const kb = page.getByTestId('knowledge-workspace');
    const mineCard = kb.getByTestId('kb-item-ferry');
    const sharedCard = kb.getByTestId('kb-item-shared');
    const button = (name: string) => kb.getByRole('button', { name, exact: true });
    await mineCard.getByText('私聊和我的持续事项', { exact: true }).waitFor();
    await sharedCard.getByText('共享资料', { exact: true }).waitFor();
    expect(await sharedCard.getByRole('button').count()).toBe(0);
    await button('编辑').click();
    await mineCard.getByLabel('内容').fill('   ');
    await button('保存修改').click();
    await kb.getByText('主题和内容不能为空', { exact: true }).waitFor();
    expect(requests).toHaveLength(0);
    await mineCard.getByLabel('内容').fill('新时刻');
    await mineCard.getByLabel('可见范围').selectOption('subject_private');
    await button('保存修改').click();
    await mineCard.getByText('新时刻', { exact: true }).waitFor();
    await mineCard.getByText('仅私聊', { exact: true }).waitFor();
    expect(requests[0]).toMatchObject({ claim: '新时刻', visibility: 'subject_private', allow_work: false, expected_updated_at: NOW });
    expect(requests[0]).not.toHaveProperty('ttl_hours');
    reject = true;
    await button('编辑').click();
    await mineCard.getByLabel('内容').fill('迟到的版本');
    await button('保存修改').click();
    await kb.getByRole('alert').first().waitFor();
    expect(requests[1]!.expected_updated_at).toBe('2031-02-02T00:00:00Z');
    await button('取消编辑').click();
    await button('新建条目').click();
    await kb.getByTestId('kb-input-topic').fill('新建');
    await kb.getByTestId('kb-input-claim').fill('另一项');
    await kb.getByLabel('可见范围').selectOption('public');
    await kb.getByTestId('kb-submit-create').click();
    await button('新建条目').waitFor();
    expect(requests[2]).toMatchObject({ visibility: 'public', allow_work: true });
    await kb.getByTestId('kb-file-input').setInputFiles({ name: '随手记.txt', mimeType: 'text/plain', buffer: Buffer.from('落日') });
    await button('确认导入').waitFor();
    expect(requests.length).toBe(3);
    expect(await kb.getByLabel('可见范围').inputValue()).toBe('subject_private');
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await button('确认导入').click();
    await kb.getByText(/切片导入 1/).waitFor();
    expect(requests[3]).toMatchObject({ filename: '随手记.txt', content: '落日', visibility: 'subject_private', allow_work: false });
    await button('删除').click();
    await button('取消删除').click();
    expect(deletions).toEqual([]);
    await button('删除').click();
    await button('确认删除').click();
    await kb.getByText('条目已有更新，未删除。', { exact: true }).waitFor();
    await mineCard.getByText('新的船期', { exact: true }).waitFor();
    expect(deletions).toEqual(['2031-02-02T00:00:00Z']);
    reject = false;
    await button('删除').click();
    await button('确认删除').click();
    await mineCard.waitFor({ state: 'detached' });
    expect(deletions).toEqual(['2031-02-02T00:00:00Z', '2031-04-01T12:00:00+00:00']);
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`持续事项在 ${width} 展示分步依据，区分待核对和已经采用的报告`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 900 }, 'life-presence');
    page.setDefaultTimeout(3000);
    const requests: string[] = [];
    const objective = '核对渡口故事';
    const title = '结尾' + '渡口'.repeat(25);
    let stale = false;
    await page.route('**/v1/work**', async route => {
      const path = new URL(route.request().url()).pathname;
      const item = { id: 'branches', version: 9, revision: 1, state: 'ready', source: 'owner', objective,
        budget: 32, spent: 9, latest: stale ? null : 3, sources_changed: stale, delivery: { mode: 'none', state: 'none' } };
      if (path === '/v1/work') return route.fulfill(json([item]));
      if (path.endsWith('/events')) return route.fulfill(json([]));
      if (path.includes('/artifacts/')) {
        requests.push(path);
        return route.fulfill(json({ body: '小树靠着渡口。' }));
      }
      const plan = [
        { name: 'text', task: '开场', requires: [], any_of: [], optional: [], required: true },
        { name: 'audit', task: '核对树名', requires: ['text'], any_of: [], optional: [], required: true },
        { name: 'notes', task: '查找船期', requires: [], any_of: [], optional: [], required: false },
        { name: 'finish', task: title, requires: ['text'], any_of: ['audit', 'notes'], optional: [], required: true },
        { name: 'cover', task: '附录', requires: ['finish'], any_of: [], optional: ['notes'], required: false },
      ];
      const step_results = [
        { name: 'text', state: 'draft', ref: 3 }, { name: 'audit', state: 'accepted', ref: 'job1' },
        { name: 'notes', state: 'ready' }, { name: 'finish', state: 'ready' }, { name: 'cover', state: 'waiting' },
      ];
      const attempts = [
        { id: 'job1', runner: 'internal', task: '逐字查树名', step: 'audit', calls: 3, follow_ups: 1,
          state: 'accepted', receipt: { report: '确认是槐树', review: '已比对原文' } },
        { id: 'job2', runner: 'internal', task: '向资料查船期', step: 'notes', calls: 1, state: 'returned',
          receipt: { report: '船次未列出' } },
        { id: 'job3', runner: 'internal', task: '校对车次', calls: 1, state: 'question',
          receipt: { report: '周末也要查吗' } },
      ];
      return route.fulfill(json(stale ? { ...item, plan: [], attempts: [] } : { ...item, plan, step_results, attempts }));
    });
    const panel = page.locator('.work-panel');
    const show = async () => {
      await page.getByText('持续事项', { exact: true }).click();
      await panel.getByRole('button', { name: /核对渡口故事/ }).click();
    };
    await show();
    const steps = panel.getByRole('list', { name: '当前步骤' }).getByRole('listitem');
    await steps.first().waitFor();
    expect(await steps.count()).toBe(5);
    const draft = steps.nth(0).getByRole('button', { name: '查看稿件 #3' });
    await draft.click();
    await panel.getByText('小树靠着渡口。', { exact: true }).waitFor();
    const preview = panel.getByRole('region', { name: '稿件 #3' });
    await preview.waitFor();
    expect(await preview.evaluate(el => document.activeElement === el)).toBe(true);
    expect(await preview.evaluate(el => el.getBoundingClientRect().top < window.innerHeight)).toBe(true);
    await panel.getByRole('button', { name: '收起作品' }).click();
    expect(await draft.evaluate(el => document.activeElement === el)).toBe(true);
    expect(requests).toEqual(['/v1/work/branches/artifacts/3']);
    expect(await steps.nth(1).innerText()).toContain('已采纳报告');
    expect(await steps.nth(2).innerText()).toContain('待核对');
    expect(await steps.nth(2).innerText()).not.toContain('已采纳报告');
    expect(await steps.nth(2).innerText()).toContain('可选');
    expect(await steps.nth(3).innerText()).toContain('可继续');
    expect(await steps.nth(3).innerText()).toContain('任选其一 · 核对树名、查找船期');
    expect(await steps.nth(4).innerText()).toContain('等待前置');
    expect(await steps.nth(4).innerText()).toContain('参考 · 查找船期');
    const assistant = panel.locator('.work-branch').filter({ hasText: '逐字查树名' });
    await assistant.getByText('助手报告', { exact: true }).click();
    expect(await assistant.innerText()).toContain('调用 3 次 · 追问 1 次');
    expect(await assistant.innerText()).toContain('已比对原文');
    await panel.getByText('助手提问', { exact: true }).click();
    await panel.getByText('周末也要查吗', { exact: true }).waitFor();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await panel.getByRole('button', { name: '查看作品' }).click();
    await preview.waitFor();
    stale = true;
    await panel.getByRole('button', { name: '刷新' }).click();
    await panel.getByRole('button', { name: '重新核对资料' }).waitFor();
    expect(await steps.count()).toBe(0);
    expect(await panel.innerText()).not.toContain('逐字查树名');
    expect(await panel.innerText()).not.toContain('小树靠着渡口');
  }, TIMEOUT);
}

for (const late of [false, true]) {
  it(`持续事项在本期未换版时也撤下失效的上期稿 · ${late ? '迟到' : '已展开'}`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width: 375, height: 880 }, 'life-presence');
    page.setDefaultTimeout(5000);
    let valid = true;
    let release!: () => void;
    const reply = new Promise<void>(resolve => { release = resolve; });
    await page.route('**/v1/work**', async route => {
      const path = new URL(route.request().url()).pathname;
      const row = { id: 'story', version: 11, revision: 2, source: 'owner', state: 'ready',
        objective: '每日随笔', interval_days: 1, delivery: { mode: 'none', state: 'none' },
        latest: 10, last_cycle: valid ? 3 : null, budget: 16, spent: 4, plan: [], attempts: [] };
      if (path === '/v1/work') return route.fulfill(json([row]));
      if (path.endsWith('/artifacts/3')) {
        if (late) await reply;
        return route.fulfill(json({ body: '上周的渡口' }));
      }
      if (path.endsWith('/artifacts/10')) return route.fulfill(json({ body: '今天的渡口' }));
      return route.fulfill(json(row));
    });
    const panel = page.locator('.work-panel');
    const button = (name: string) => panel.getByRole('button', { name, exact: true });
    await page.getByText('持续事项', { exact: true }).click();
    await panel.getByRole('button', { name: /每日随笔/ }).click();
    const request = page.waitForRequest('**/artifacts/3');
    const response = page.waitForResponse('**/artifacts/3');
    await button('上期作品').click();
    await request;
    if (!late) await panel.getByText('上周的渡口').waitFor();
    valid = false;
    await button('刷新').click();
    await button('上期作品').waitFor({ state: 'detached' });
    release();
    await (await response).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    expect(await panel.innerText()).not.toContain('上周的渡口');
    await button('查看作品').click();
    await panel.getByText('今天的渡口').waitFor();
  }, TIMEOUT);
}

for (const legacy of [true, false]) {
  it(`曾标为公开的个人资料须另选持续事项 · ${legacy ? '旧响应' : '明确未授权'}`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width: legacy ? 375 : 1440, height: 810 }, 'life-presence');
    page.setDefaultTimeout(3000);
    let item = { item_id: 'old-note', topic: '来信', claim: '八号灯塔', source_kind: 'user_statement',
      visibility: 'public', editable: true, observed_at: NOW, updated_at: NOW, expired: false,
      ...(legacy ? {} : { allow_work: false }) };
    const requests: Array<Record<string, unknown>> = [];
    await page.route('**/v1/knowledge**', async route => {
      const req = route.request();
      if (req.method() === 'GET') return route.fulfill(json({ items: [item] }));
      const body = req.postDataJSON();
      requests.push(body);
      if (req.method() === 'PATCH') {
        item = { ...item, ...body };
        return route.fulfill(json(item));
      }
      return route.fulfill(json({ imported: 1, items: [] }));
    });
    await page.getByTestId('world-tab-lorebook').click();
    const kb = page.getByTestId('knowledge-workspace');
    const card = kb.getByTestId('kb-item-old-note');
    const button = (name: string) => kb.getByRole('button', { name, exact: true });
    await card.getByText('仅私聊', { exact: true }).waitFor();
    await button('编辑').click();
    expect(await card.getByLabel('可见范围').inputValue()).toBe('subject_private');
    await card.getByLabel('内容').fill('九号灯塔');
    await button('保存修改').click();
    await card.getByText('九号灯塔', { exact: true }).waitFor();
    expect(requests[0]).toMatchObject({ claim: '九号灯塔', allow_work: false });
    await button('编辑').click();
    await card.getByLabel('可见范围').selectOption('public');
    await button('保存修改').click();
    await card.getByText('私聊和我的持续事项', { exact: true }).waitFor();
    expect(requests[1]).toMatchObject({ visibility: 'public', allow_work: true, expected_updated_at: NOW });
    await kb.getByTestId('kb-file-input').setInputFiles({ name: '摘录.md', mimeType: 'text/markdown', buffer: Buffer.from('星斗') });
    await button('确认导入').waitFor();
    await kb.getByLabel('可见范围').selectOption('public');
    await button('确认导入').click();
    await kb.getByText(/切片导入 1/).waitFor();
    expect(requests[2]).toMatchObject({ filename: '摘录.md', visibility: 'public', allow_work: true });
  }, TIMEOUT);
}

it('按实际工作进程显示探测状态，等待期间保留编辑中的设置', async ctx => {
  if (skip(ctx)) return;
  for (const width of [375, 1440]) {
    const page = await openRoute('/extensions?tab=capabilities', { width, height: 830 }, 'extensions-page');
    page.setDefaultTimeout(6500);
    let stage = 0;
    const submissions: unknown[] = [];
    const pending = { id: 'job', state: 'queued', via: 'worker', available: false, requested_at: NOW };
    const completed = { ...pending, state: 'done', available: true, checked_at: NOW, version: '0.3.0-rc.2', handshake: false };
    const options = { enabled: true, internal: false, runners: [], budget: 32 };
    const bindings = { dsh: { engine: 'podman', provider: 'fixture', model: 'test', protocol: 'headless', network: 'edge', image: 'registry.example.test/assistant@sha256:' + 'a'.repeat(64) } };
    await page.route('**/v1/agent-runners**', async route => {
      const req = route.request();
      if (req.url().endsWith('/probe')) {
        submissions.push(req.postDataJSON());
        stage = 1;
        return route.fulfill(json(pending));
      }
      if (req.method() === 'PUT') {
        stage = 3;
        return route.fulfill(json({ revision: 4, options: req.postDataJSON() }));
      }
      const probes = stage === 0 || stage === 3 ? {} : { dsh: completed };
      if (stage === 1) stage = 2;
      return route.fulfill(json({ revision: stage === 3 ? 4 : 3, options, bindings, binding_issues: { codex: 'invalid', pi: 'unbound' }, probes }));
    });
    await page.getByRole('button', { name: /^持续事项，/ }).click();
    const form = page.locator('.work-settings');
    expect(await form.getByLabel(/Codex · 配置无效/).isDisabled()).toBe(true);
    expect(await form.getByLabel(/Pi Coding Agent · 未绑定/).isDisabled()).toBe(true);
    const button = form.getByRole('button', { name: '探测连接' });
    await form.getByRole('radiogroup', { name: '内部助手' }).getByRole('radio', { name: '允许', exact: true }).check();
    await button.click();
    await form.getByText(/等待工作进程/).waitFor();
    expect(await button.isDisabled()).toBe(true);
    await form.getByText(/仅版本/).waitFor();
    expect(await form.textContent()).toContain('0.3.0-rc.2');
    expect(await form.textContent()).not.toContain('握手成功');
    expect(await form.getByRole('radiogroup', { name: '内部助手' }).getByRole('radio', { name: '允许', exact: true }).isChecked()).toBe(true);
    expect(submissions).toEqual([{ via: 'worker', expected: 3 }]);
    await form.getByText('运行限制', { exact: true }).click();
    expect(await form.textContent()).toContain('/work/result.txt');
    expect(await form.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await form.getByRole('button', { name: '保存设置' }).click();
    await form.getByText('设置已保存').waitFor();
    expect(await form.textContent()).not.toContain('0.3.0-rc.2');
  }
}, TIMEOUT);

it('工作进程切换配置、缺运行时和缺凭据时不宣称可以执行', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/extensions?tab=capabilities', { width: 375, height: 850 }, 'extensions-page');
  page.setDefaultTimeout(5000);
  const spec = { provider: 'fixture', engine: 'docker', model: 'sample', protocol: 'dsh', network: 'none', image: 'example' };
  let badWorkspace = false;
  const failed = { via: 'worker', available: false, state: 'failed', checked_at: NOW };
  await page.route('**/v1/agent-runners**', route => route.fulfill(json({
    revision: 4, options: { enabled: true, internal: false, runners: [], budget: 56 },
    bindings: { dsh: spec, codex: { ...spec, protocol: 'codex' }, pi: { ...spec, protocol: 'pi' } },
    probes: { dsh: { ...failed, reason: 'binding_changed' }, codex: { ...failed, reason: badWorkspace ? 'workspace_unavailable' : 'engine_missing' },
      pi: { ...failed, reason: 'credentials_unavailable' } },
  })));
  await page.getByRole('button', { name: /^持续事项，/ }).click();
  const form = page.locator('.work-settings');
  await form.getByText(/工作进程与服务端的绑定不一致/).waitFor();
  expect(await form.textContent()).toContain('找不到容器运行时');
  expect(await form.textContent()).toContain('凭据文件不可用');
  expect(await form.textContent()).not.toContain('握手成功');
  badWorkspace = true;
  await form.getByRole('button', { name: '重新读取' }).click();
  await form.getByText(/助手工作目录不可用/).waitFor();
  expect(await form.textContent()).not.toContain('找不到容器运行时');
  expect(await form.textContent()).toContain('凭据文件不可用');
}, TIMEOUT);

for (const width of [375, 1440]) {
  it(`委派在 ${width} 只允许批准当前材料，失效后可单独结束`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 880 }, 'life-presence');
    page.setDefaultTimeout(5000);
    const calls: unknown[] = [];
    const item = { id: 'w4', revision: 2, source: 'owner', objective: '核实白帆号',
      state: 'children', delivery: { mode: 'none', state: 'none' }, budget: 15, spent: 2 };
    await page.route('**/v1/work**', async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path.endsWith('/commands')) calls.push(request.postDataJSON());
      const current = { ...item, version: 4 + calls.length };
      if (path === '/v1/work') return route.fulfill(json([current]));
      if (path.endsWith('/events') || path.endsWith('-sources')) return route.fulfill(json([]));
      const stage = calls.length;
      return route.fulfill(json({ ...current, requirements: '', plan: [], attempts: [{
        id: 'j1', runner: 'codex', state: stage > 0 ? 'cancelled' : 'approval',
        expires_at: NOW, receipt: {}, superseded: true,
      }, {
        id: 'j2', runner: 'pi', state: stage > 1 ? 'cancelled' : 'returned',
        expires_at: NOW, receipt: {}, superseded: true,
      }, {
        id: 'j3', runner: 'dsh', state: stage > 2 ? 'prepared' : 'approval',
        expires_at: NOW, receipt: {}, input_ref: 8,
        proposal: stage > 2 ? null : { task: '核对船名', input: '白帆号靠岸',
          ticket: { destination: '演示', model: 'fixture', network: 'none' } },
      }, {
        id: 'closed', runner: 'codex', state: 'unknown', local_stopped: true,
        expires_at: NOW, receipt: {}, superseded: true,
      }, {
        id: 'blocked', runner: 'dsh', state: 'cancelled', local_stopped: true, input_withheld: true,
        expires_at: NOW, receipt: {}, superseded: true,
      }, {
        id: 'unconfirmed', runner: 'dsh', state: 'stop_unconfirmed', local_stopped: false, input_withheld: true,
        expires_at: NOW, receipt: {}, superseded: true,
      }, {
        id: 'legacy', runner: 'pi', state: 'unknown', expires_at: NOW, receipt: {},
      }] }));
    });
    await page.getByText('持续事项', { exact: true }).click();
    await page.getByRole('button', { name: /核实白帆号/ }).click();
    const panel = page.locator('.work-panel');
    const end = panel.getByRole('button', { name: '结束失效委派' });
    const approve = panel.getByRole('button', { name: '允许本次外送' });
    await panel.getByText('白帆号靠岸', { exact: true }).waitFor();
    await panel.getByText('核对船名', { exact: true }).waitFor();
    await panel.getByText('外送材料 · 稿件 #8', { exact: true }).waitFor();
    const branches = panel.locator('.work-branch');
    const closed = branches.filter({ hasText: 'codex · 结果未知' });
    const uncertain = branches.filter({ hasText: 'dsh · 停止未确认' });
    const old = branches.filter({ hasText: 'pi · 结果未知' });
    const withheld = branches.filter({ hasText: 'dsh · 已停止' });
    expect(await withheld.textContent()).toContain('任务和材料未交出');
    expect(await withheld.textContent()).toContain('本机实例已退出');
    expect(await uncertain.textContent()).toContain('任务和材料未交出');
    expect(await closed.textContent()).not.toContain('任务和材料未交出');
    expect(await old.textContent()).not.toContain('任务和材料未交出');
    expect(await closed.textContent()).toContain('本机实例已退出');
    expect(await closed.textContent()).not.toContain('外部已删除');
    expect(await uncertain.textContent()).toContain('本机停止待核对');
    expect(await uncertain.textContent()).not.toContain('本机实例已退出');
    expect(await old.textContent()).not.toContain('本机实例已退出');
    expect(await old.textContent()).not.toContain('本机停止待核对');
    expect(await approve.count()).toBe(1);
    expect(await end.count()).toBe(2);
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await panel.locator('.work-branch').filter({ hasText: 'codex' }).getByRole('button', { name: '结束失效委派' }).click();
    await panel.getByText(/codex · 已停止/).waitFor();
    await end.click();
    await panel.getByText(/pi · 已停止/).waitFor();
    await approve.click();
    await panel.getByText(/dsh · 待执行/).waitFor();
    expect(await approve.count()).toBe(0);
    expect(await end.count()).toBe(0);
    expect(calls).toEqual([
      { action: 'stop_child', target: 'j1', expected: 4 },
      { action: 'stop_child', target: 'j2', expected: 5 },
      { action: 'approve', target: 'j3', expected: 6 },
    ]);
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`只保存作品时可选择本人私聊，发送前要重新选择目标 · ${width}`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 880 }, 'life-presence');
    page.setDefaultTimeout(4500);
    const original = { window_id: 'window-000011', title: '航线:group:手记', channel: 'web' };
    const incoming: Array<Record<string, unknown>> = [];
    const item = { id: 'w9', version: 1, revision: 1, source: 'owner', objective: '私人草稿',
      state: 'ready', delivery: { mode: 'none', state: 'none' }, can_deliver: true, budget: 32, spent: 0 };
    await page.route('**/v1/work**', async route => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      if (path === '/v1/work-windows') return route.fulfill(json([original]));
      if (path === '/v1/work-sources') return route.fulfill(json([
        { ref: 'video:sample', window_id: original.window_id, at: NOW, state: 'available' },
      ]));
      if (req.method() === 'POST') {
        incoming.push(req.postDataJSON());
        return route.fulfill(json(item, 202));
      }
      if (path === '/v1/work') return route.fulfill(json(incoming.length ? [item] : []));
      if (path.endsWith('/events')) return route.fulfill(json([]));
      return route.fulfill(json({ ...item, audience: original, requirements: '', plan: [], attempts: [] }));
    });
    await page.getByText('持续事项', { exact: true }).click();
    const panel = page.locator('.work-panel');
    await panel.getByRole('button', { name: '新建事项' }).click();
    await panel.getByLabel('想交给她的事').fill(item.objective);
    const origin = panel.getByLabel('关联私聊');
    await origin.waitFor();
    expect(await origin.inputValue()).toBe('');
    await origin.selectOption(original.window_id);
    expect(await origin.locator('option').count()).toBe(2);
    expect(await origin.innerText()).toContain(original.title);
    const mode = panel.getByRole('combobox', { name: '交付', exact: true });
    await mode.selectOption('deliver');
    const destination = panel.getByLabel('授权发送到');
    expect(await destination.inputValue()).toBe('');
    expect(await destination.evaluate(s => (s as HTMLSelectElement).required)).toBe(true);
    await destination.selectOption(original.window_id);
    await mode.selectOption('none');
    expect(await origin.inputValue()).toBe('');
    await panel.getByLabel('关联作业').selectOption('video:sample');
    expect(await origin.count()).toBe(0);
    await panel.getByText(/航线:group:手记.*读取前/).waitFor();
    await panel.getByLabel('关联作业').selectOption('');
    await origin.selectOption(original.window_id);
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await panel.getByRole('button', { name: '登记事项' }).click();
    await panel.getByRole('button', { name: /私人草稿/ }).click();
    await panel.getByText(/原私聊 · 航线:group:手记/).waitFor();
    expect(incoming).toHaveLength(1);
    expect(incoming[0]).toMatchObject({ window_id: original.window_id, delivery: 'none', job: null });
    expect(await panel.getByRole('button', { name: /授权交付|授权通知/ }).count()).toBe(0);
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`独立方向可在 ${width} 修订，保留冲突草稿并同步关联选择`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 880 }, 'life-presence');
    page.setDefaultTimeout(5000);
    const title = '黄昏的水彩';
    let goals: Record<string, string>[] = [];
    const keys: string[] = [];
    const edits: Record<string, string>[] = [];
    let work: Record<string, string> | undefined;
    await page.route('**/v1/work**', route => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      const item = { id: 'w1', version: 1, revision: 1, source: 'owner', objective: '继续调色',
        state: 'ready', delivery: { mode: 'none', state: 'none' }, budget: 12, spent: 0 };
      if (path === '/v1/work' && req.method() === 'POST') {
        work = req.postDataJSON();
        return route.fulfill(json(item, 202));
      }
      if (path === '/v1/work' && work) return route.fulfill(json([item]));
      if (path === '/v1/work/w1') {
        return route.fulfill(json({ ...item, requirements: '', direction: goals[0], plan: [], attempts: [] }));
      }
      return route.fulfill(json([]));
    });
    await page.route('**/v1/goals**', route => {
      const req = route.request();
      if (req.method() === 'GET') return route.fulfill(json({ goals }));
      const body = req.postDataJSON();
      if (req.method() === 'POST') {
        keys.push(req.headers()['idempotency-key'] ?? '');
        if (keys.length === 1) return route.abort();
        goals = [{ ...body, goal_id: 'g1', revision: 'one', state: 'active' }];
      } else {
        edits.push({ ...body, path: new URL(req.url()).pathname, method: req.method() });
        if (edits.length === 1) {
          goals = [{ ...goals[0], revision: 'two', note: '另一端的想法' }];
          return route.fulfill(json({ error: { code: 'conflict', message: '方向已更新' } }, 409));
        }
        goals = [{ ...goals[0], ...body, revision: 'v' + edits.length }];
      }
      return route.fulfill(json(goals[0]));
    });
    await page.getByText('持续事项', { exact: true }).click();
    await page.getByRole('button', { name: '新建事项' }).click();
    await page.getByLabel('想交给她的事').fill('继续调色');
    await page.getByText('更多生活记录', { exact: true }).click();
    const area = page.getByRole('region', { name: '方向', exact: true });
    const button = (name: string) => area.getByRole('button', { name, exact: true });
    await button('记一个方向').click();
    await area.getByLabel('方向名称').fill(title);
    await area.getByLabel('现在的想法').fill('在车站画晚霞');
    await button('保存方向').click();
    await area.getByRole('alert').waitFor();
    expect(await area.getByLabel('方向名称').inputValue()).toBe(title);
    await button('保存方向').click();
    await button('调整' + title).waitFor();
    expect(keys).toHaveLength(2);
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).toBe(keys[0]);
    expect(goals[0]).toMatchObject({ title, note: '在车站画晚霞', horizon: 'long' });
    await page.getByLabel('关联方向').selectOption('g1');
    await button('调整' + title).click();
    await area.getByLabel('现在的想法').fill('本地尚未保存');
    await button('保存方向').click();
    await area.getByText('另一端的想法', { exact: true }).first().waitFor();
    expect(await area.getByLabel('现在的想法').inputValue()).toBe('本地尚未保存');
    expect(await button('保存方向').isDisabled()).toBe(true);
    expect(edits).toHaveLength(1);
    await assertNoHorizontalOverflow(page, '方向冲突 ' + width, ['page']);
    await button('使用最新内容').click();
    expect(await area.getByLabel('现在的想法').inputValue()).toBe('另一端的想法');
    await area.getByLabel('当前打算').selectOption('dropped');
    await area.getByLabel('现在的想法').fill('留到春天再想');
    await button('保存方向').click();
    await area.getByRole('listitem').getByText('留到春天再想', { exact: true }).waitFor();
    expect(edits[1]).toMatchObject({ method: 'PATCH', path: '/v1/goals/g1', expected: 'two', state: 'dropped' });
    expect(await area.innerText()).toContain('已放下');
    expect(await area.innerText()).not.toMatch(/dropped|long|0%/);
    const submit = page.getByRole('button', { name: '登记事项', exact: true });
    await page.getByText('所选方向已变化，请重新选择。', { exact: true }).waitFor();
    expect(await submit.isDisabled()).toBe(true);
    await page.getByLabel('关联方向').selectOption('');
    expect(await page.getByLabel('想交给她的事').inputValue()).toBe('继续调色');
    expect(await submit.isDisabled()).toBe(false);
    await button('调整' + title).click();
    await area.getByLabel('当前打算').selectOption('active');
    await button('保存方向').click();
    await page.getByLabel('关联方向').selectOption('g1');
    expect(edits[2]).toMatchObject({ expected: 'v2', state: 'active' });
    await submit.click();
    await page.getByRole('button', { name: /继续调色/ }).click();
    expect(work).toMatchObject({ goal_id: 'g1', goal_revision: 'v3', objective: '继续调色' });
    await page.getByText('关联方向 · 黄昏的水彩 · 还想做', { exact: true }).waitFor();
    await page.locator('.work-detail').getByText('留到春天再想', { exact: true }).waitFor();
    await assertNoHorizontalOverflow(page, '方向列表 ' + width, ['page']);
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`在 ${width} 遗忘方向需要确认，另一端清除后收起仍在编辑的内容`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 880 }, 'life-presence');
    page.setDefaultTimeout(5000);
    const direction = { goal_id: 'only', title: '积雪的树枝', note: '要画一棵老松树',
      state: 'dropped', revision: 'alpha', horizon: 'long' };
    const another = { ...direction, goal_id: 'other', title: '昨夜的星光', note: '东南方的天空' };
    let goals = [direction, another];
    const writes: object[] = [];
    await page.route('**/v1/goals**', route => {
      const req = route.request();
      if (req.method() === 'GET') return route.fulfill(json({ goals }));
      writes.push({ method: req.method(), path: new URL(req.url()).pathname, body: req.postDataJSON() });
      goals = [another];
      return route.fulfill(json({ forgotten: true }));
    });
    await page.getByText('更多生活记录', { exact: true }).click();
    const area = page.getByRole('region', { name: '方向', exact: true });
    const click = async (name: string) => area.getByRole('button', { name, exact: true }).click();
    await click('调整' + direction.title);
    await click('遗忘方向');
    await assertNoHorizontalOverflow(page, '确认遗忘方向 ' + width, ['page']);
    await click('返回编辑');
    expect(writes).toHaveLength(0);
    await click('遗忘方向');
    await click('确认遗忘方向');
    await area.getByRole('button', { name: '记一个方向' }).waitFor();
    expect(writes).toEqual([{ method: 'POST', path: '/v1/goals/only/forget', body: { expected: 'alpha' } }]);
    expect(await area.innerText()).not.toContain(direction.note);
    expect(await area.innerText()).toContain(another.note);
    await click('调整' + another.title);
    expect(await area.getByLabel('现在的想法').inputValue()).toBe(another.note);
    goals = [];
    await click('刷新方向');
    await area.getByRole('button', { name: '记一个方向' }).waitFor();
    expect(await area.getByLabel('现在的想法').count()).toBe(0);
    expect(await area.innerText()).not.toContain(another.title);
    expect(writes).toHaveLength(1);
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`在 ${width} 分开展示助手交回的文件、说明和核对意见，旧记录不推断文件来源`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 880 }, 'life-presence');
    page.setDefaultTimeout(5000);
    const item = { id: 'paper', version: 4, revision: 1, state: 'ready', source: 'owner',
      objective: '核对故事的列车时刻', delivery: { mode: 'none', state: 'none' }, budget: 16, spent: 4 };
    const file = '<em>首班车 05:18</em>';
    const explanation = '声称首班车是 05:10';
    const updatedRequirement = '按最新时刻表复核';
    let superseded = false;
    let release!: () => void;
    const reply = new Promise<void>(resolve => { release = resolve; });
    await page.route('**/v1/work**', async route => {
      const path = new URL(route.request().url()).pathname;
      const version = superseded ? 5 : 4;
      if (path === '/v1/work') return route.fulfill(json([{ ...item, version }]));
      if (path === '/v1/work/paper' && superseded) await reply;
      const attempts = [
        { id: 'doc', runner: 'pi', state: 'accepted', superseded, receipt: {
          report: file, output_kind: 'file', file: true, assistant_reply: explanation, review: '按文件里的时间' } },
        { id: 'note', runner: 'codex', state: 'returned', receipt: {
          report: '只交回说明 · v' + version, output_kind: 'message', file: false } },
        { id: 'old', runner: 'dsh', state: 'accepted', receipt: { report: '旧回复 · v' + version, file: true } },
      ];
      return route.fulfill(json({ ...item, version, plan: [], attempts,
        requirements: superseded ? updatedRequirement : '' }));
    });
    await page.getByText('持续事项', { exact: true }).click();
    const panel = page.locator('.work-panel');
    await panel.getByRole('button', { name: /核对故事的列车时刻/ }).click();
    const doc = panel.locator('.work-branch').filter({ hasText: 'pi ·' });
    await doc.getByText('交回文件', { exact: true }).click();
    await doc.getByText(file, { exact: true }).waitFor();
    expect(await doc.locator('em').count()).toBe(0);
    expect(await doc.innerText()).not.toContain(explanation);
    await doc.getByText('助手说明', { exact: true }).click();
    expect(await doc.innerText()).toContain(explanation);
    expect(await doc.innerText()).toContain('核对意见 · 按文件里的时间');
    expect(await panel.getByText('交回文件', { exact: true }).count()).toBe(1);
    const checkReports = async (version: 4 | 5) => {
      expect(await panel.getByText('助手报告', { exact: true }).count()).toBe(2);
      for (const [runner, report] of [['codex', '只交回说明'], ['dsh', '旧回复']] as const) {
        const branch = panel.locator('.work-branch').filter({ hasText: runner + ' ·' });
        await branch.getByText('助手报告', { exact: true }).click();
        await branch.getByText(report + ' · v' + version, { exact: true }).waitFor();
        if (version === 5) expect(await branch.textContent()).not.toContain(report + ' · v4');
      }
    };
    const checkFileRemoved = async () => {
      const content = await panel.textContent();
      for (const removed of ['交回文件', '助手说明', file, explanation, '按文件里的时间']) {
        expect(content).not.toContain(removed);
      }
    };
    await checkReports(4);
    await assertNoHorizontalOverflow(page, '助手原文 ' + width, ['page']);

    // 列表先更新，旧详情已卸载时，新详情仍可能在路上。
    const updated = panel.getByText(updatedRequirement, { exact: true });
    superseded = true;
    try {
      await Promise.all([
        page.waitForRequest('**/v1/work/paper'),
        panel.getByRole('button', { name: '刷新', exact: true }).click(),
      ]);
      await doc.getByText('交回文件', { exact: true }).waitFor({ state: 'detached' });
      expect(await updated.count()).toBe(0);
      await checkFileRemoved();
    } finally {
      release();
    }
    await updated.waitFor();
    expect(await doc.count()).toBe(1);
    await checkFileRemoved();
    await checkReports(5);
  }, TIMEOUT);
}

it('工作进程未确认当前配置时暂停新委派，重新通过后再开放', async ctx => {
  if (skip(ctx)) return;
  for (const width of [375, 1440]) {
    const page = await openRoute('/extensions?tab=capabilities', { width, height: 830 }, 'extensions-page');
    page.setDefaultTimeout(6000);
    const options = { enabled: true, internal: false, runners: ['codex'], budget: 32 };
    const spec = { engine: 'podman', provider: 'fixture', model: 'test', protocol: 'codex', network: 'edge', image: 'registry.example.test/assistant' };
    const failed = { id: 'old', state: 'failed', via: 'worker', available: false, reason: 'probe_failed' };
    const done = { id: 'new', state: 'done', via: 'worker', available: true, checked_at: NOW, version: '1.2.3', handshake: true };
    const settings = { options, revision: 1, bindings: { codex: spec } };
    let saved = false;
    await page.route('**/v1/agent-runners**', async route => {
      const req = route.request();
      if (req.url().endsWith('/probe')) {
        expect(req.postDataJSON()).toEqual({ via: 'worker', expected: 2 });
        return route.fulfill(json(done));
      }
      if (req.method() === 'PUT') saved = true;
      return route.fulfill(json(saved
        ? { ...settings, revision: 2, probes: {}, binding_issues: { codex: 'probe_required' } }
        : { ...settings, probes: { codex: failed } }));
    });
    await page.getByRole('button', { name: /^持续事项，/ }).click();
    const form = page.locator('.work-settings');
    await form.getByText(/探测未通过/).waitFor();
    expect(await form.textContent()).toContain('新委派已暂停');
    expect(await form.getByLabel('Codex', { exact: true }).isChecked()).toBe(true);
    await form.getByRole('button', { name: '保存设置' }).click();
    await form.getByText(/设置已保存/).waitFor();
    expect(await form.textContent()).toContain('新委派已暂停');
    expect(await form.textContent()).toContain('请重新探测');
    expect(await form.textContent()).not.toContain('探测未通过');
    await form.getByRole('button', { name: '探测连接' }).click();
    await form.getByText(/握手成功/).waitFor();
    expect(await form.textContent()).not.toContain('新委派已暂停');
    expect(await form.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.close();
  }
});

for (const width of [375, 1440]) {
  it('撤销系列授权保留稿件与约定，已发送未确认的只查回执 · ' + width, async ctx => {
    if (skip(ctx)) return;
    for (const signal of ['queued', 'unknown', 'expired']) {
      const page = await openRoute('/world', { width, height: 915 }, 'life-presence');
      page.setDefaultTimeout(5000);
      const inflight = signal === 'unknown';
      const stale = signal === 'expired';
      const calls: Record<string, unknown>[] = [];
      const proof = { event: 8, revision: 2, at: NOW, series: true, mode: 'deliver' };
      const item = { id: 'w1', version: 11, revision: 3, source: 'owner', state: inflight ? 'receipt' : 'delivering',
        objective: '原窗的连载', interval_days: 1, can_deliver: true, series_authorized: !stale,
        delivery: { mode: 'deliver', state: inflight ? 'unknown' : 'queued' },
        delivery_authorization: stale ? null : proof, latest: 10, budget: 32, spent: 6,
        plan: [], attempts: [], audience: { title: '原私聊', window_id: 'win', channel: 'web' },
      };
      await page.route('**/v1/work**', async route => {
        const req = route.request();
        const path = new URL(req.url()).pathname;
        if (path === '/v1/work') return route.fulfill(json([item]));
        if (path.endsWith('/events')) return route.fulfill(json([]));
        if (path.endsWith('/commands')) {
          const c = req.postDataJSON();
          calls.push(c);
          item.version++;
          if (c.action === 'revoke_delivery') {
            item.series_authorized = false;
            item.delivery_authorization = null;
            if (!inflight) item.state = item.delivery.state = 'permission';
          }
        }
        return route.fulfill(json(item));
      });
      await page.getByText('持续事项', { exact: true }).click();
      await page.getByRole('button', { name: /原窗的连载/ }).click();
      const panel = page.locator('.work-panel');
      const btn = (name: string) => panel.getByRole('button', { name, exact: true });
      const revoke = btn(stale ? '撤销发送许可' : '撤销系列发送许可');
      await revoke.waitFor();
      expect(await panel.textContent()).toContain(stale ? '无法核实发送许可' : '第 2 版授权');
      expect(await panel.textContent()).not.toContain('第 3 版授权');
      expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
      await revoke.click();
      await revoke.waitFor({ state: 'detached' });
      // The refreshed list hides the old detail before the new detail arrives.
      await btn(inflight ? '核对回执' : '仅授权本期').waitFor();
      expect(calls).toEqual([{ action: 'revoke_delivery', expected: 11 }]);
      expect(await panel.textContent()).not.toContain('系列已授权');
      expect(await panel.textContent()).not.toContain('第 2 版授权');
      expect(await panel.textContent()).toContain('原私聊');
      if (inflight) {
        expect(await btn('核对回执').isVisible()).toBe(true);
        expect(await btn('仅授权本期').count()).toBe(0);
      } else {
        expect(await btn('仅授权本期').isVisible()).toBe(true);
        expect(await btn('授权整个系列').isVisible()).toBe(true);
      }
      await page.close();
    }
  }, TIMEOUT);
}

for (const width of [1440, 375]) {
  it(`自主日程在 ${width}px 分开待考虑与未知回执，只有可改项能修改`, async (ctx) => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 930 }, 'life-presence');
    const start = '2026-11-08T10:00:00+08:00';
    const end = '2026-11-08T11:00:00+08:00';
    let paused = false;
    const edits: unknown[] = [];
    await page.route('**/v1/life/agenda-controls**', route => route.fulfill(json({
      opportunities: [
        { id: 'open', label: '考虑找小雨谈谈', state: 'consider', source: '自主日程', start, end, editable: true },
        { id: 'invite', label: '小雨', state: 'consider', source: '作品邀请', start, end, editable: true, fixed_window: true },
        { id: 'unknown', label: '待查旧操作', state: 'unknown', source: '自主日程', start, end, editable: false },
      ],
      editable_segments: [{ id: 'seg', title: '旧安排', source: 'model', start, end, revision: 6 }],
    })));
    await page.route('**/v1/life/agenda-controls/segments/seg', async route => {
      edits.push(route.request().postDataJSON());
      await route.fulfill(json({ updated: true }));
    });
    await page.route('**/v1/life/observations', route => route.fulfill(json({ contact_paused: paused })));
    await page.route('**/v1/life/observations/contact-pause', async route => {
      paused = route.request().postDataJSON().paused as boolean;
      await route.fulfill(json({ updated: true }));
    });
    await page.reload();
    await page.locator('[data-testid="life-full-schedule"]').evaluate(el => { (el as HTMLDetailsElement).open = true; });
    const panel = page.getByTestId('agenda-controls');
    await panel.waitFor();
    expect(await panel.getByTestId('agenda-consider').getByRole('button', { name: '改期' }).count()).toBe(1);
    const invitation = panel.getByRole('listitem').filter({hasText: '作品邀请'});
    expect(await invitation.getByText('取消机会').count()).toBe(1);
    expect(await invitation.getByText('改期').count()).toBe(0);
    expect(await panel.getByTestId('agenda-unknown').getByRole('button').count()).toBe(0);
    await panel.getByRole('button', { name: '暂停日程主动联系' }).click();
    await panel.getByRole('button', { name: '恢复日程主动联系' }).waitFor();
    await panel.getByText('管理未来安排').click();
    await panel.getByRole('button', { name: '纠正标题' }).click();
    await panel.getByLabel('正确标题').fill('新的安排标题');
    await panel.getByRole('button', { name: '保存修改' }).click();
    await expect.poll(() => edits.length).toBe(1);
    expect(edits[0]).toEqual({ operation: 'correct', title: '新的安排标题', revision: 6 });
    const size = await panel.evaluate(el => ({ width: el.clientWidth, content: el.scrollWidth }));
    expect(size.content).toBeLessThanOrEqual(size.width);
    await assertNoHorizontalOverflow(page, 'agenda controls ' + width, ['timeline']);
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`作者观察在 ${width}px 保留零和否、冲突草稿及删除确认`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 930 }, 'life-presence');
    const defaults = { enabled: true, text: '', unit: '', explanation: '', valid_from: null,
      valid_until: null as string | null, revision: 1, status: 'known' };
    let items = [
      { ...defaults, key: 'zero', label: '剩余份数', value: 0 },
      { ...defaults, key: 'false', label: '已答应出行', value: false },
      { ...defaults, key: 'unknown', label: '抵达时间', value: null, status: 'unknown' },
      { ...defaults, key: 'expired', label: '旧车票价格', value: 88, valid_until: '2020-01-01T00:00:00Z' },
    ];
    let conflictOnce = true;
    const calls: { method: string; url: string; body?: Record<string, unknown> }[] = [];
    await page.route('**/v1/life/agenda-controls**', route => route.fulfill(json({
      opportunities: [], editable_segments: [],
    })));
    await page.route('**/v1/life/observations**', async route => {
      const method = route.request().method();
      const url = route.request().url();
      if (method === 'GET') return route.fulfill(json({ items, contact_paused: false, revision: 0 }));
      if (method === 'PUT') {
        const body = route.request().postDataJSON();
        calls.push({ method, url, body });
        if (body.key === 'zero' && conflictOnce) {
          conflictOnce = false;
          items = items.map(item => item.key === 'zero' ? { ...item, value: 1, revision: 2 } : item);
          return route.fulfill({ ...json({ error: { code: 'conflict', message: '新版本' } }), status: 409 });
        }
        const changed = { ...body, revision: (body.expected_revision ?? 0) + 1 };
        items = items.map(item => item.key === body.key ? changed : item);
        return route.fulfill(json(changed));
      }
      calls.push({ method, url });
      items = items.filter(item => item.key !== 'false');
      return route.fulfill(json({ forgotten: true }));
    });
    await page.reload();
    await page.locator('[data-testid="life-full-schedule"]').evaluate(el => { (el as HTMLDetailsElement).open = true; });
    await page.getByText('管理作者观察', { exact: true }).click();
    const row = (name: string) => page.getByRole('listitem').filter({ hasText: name });
    expect(await row('剩余份数').textContent()).toContain('已知 · 0');
    expect(await row('已答应出行').textContent()).toContain('已知 · 否');
    expect(await row('抵达时间').textContent()).toContain('未知');
    expect(await row('旧车票价格').textContent()).toContain('已过期');
    await row('剩余份数').getByRole('button', { name: '纠正观察' }).click();
    await page.getByLabel('观察值').fill('2');
    await page.getByRole('button', { name: '保存观察' }).click();
    await page.getByText('已有新版本。已刷新列表，你的输入没有丢。').waitFor();
    expect(await page.getByLabel('观察值').inputValue()).toBe('2');
    await page.getByRole('button', { name: '已核对上方最新内容，用当前输入继续' }).click();
    await page.getByRole('button', { name: '保存观察' }).click();
    await expect.poll(() => calls[1]?.body?.expected_revision).toBe(2);
    expect(calls[1]?.body?.value).toBe(2);
    await row('已答应出行').getByRole('button', { name: '停用观察', exact: true }).click();
    await row('已答应出行').getByText('已停用 · 否', { exact: false }).waitFor();
    expect(calls[2]?.body?.value).toBe(false);
    await row('已答应出行').getByRole('button', { name: '忘掉观察' }).click();
    expect(calls).toHaveLength(3);
    await page.getByRole('button', { name: '确认忘掉' }).click();
    await expect.poll(() => calls[3]?.method).toBe('DELETE');
    expect(calls[3]?.url).toContain('/false?expected_revision=2');
    await row('已答应出行').waitFor({ state: 'detached' });
    await assertNoHorizontalOverflow(page, 'observation controls ' + width, ['timeline']);
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`自主生活在 ${width}px 仅向 owner 显示独立暂停和可纠正、清除的个人理解`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 930 }, 'life-presence');
    let revision = 4;
    let contact = false;
    let autonomous = false;
    const writes: unknown[] = [];
    let note: { activity_id: string; text: string; kind: string; updated_at: string; source_types: string[] } | null = {
      activity_id: 'old', text: '第一条个人理解', kind: 'reflection',
      updated_at: '2026-11-08T08:00:00+08:00', source_types: ['作者观察'],
    };
    await page.route('**/v1/life/agenda-controls**', route => route.fulfill(json({
      opportunities: [], editable_segments: [],
    })));
    await page.route('**/v1/life/observations', route => route.fulfill(json({
      items: [], revision, contact_paused: contact, autonomous_paused: autonomous, autonomous_life_enabled: true,
    })));
    await page.route('**/v1/life/motives', route => route.fulfill(json({ enabled: true, items: [], creation: {
      autonomous_life: true, motives: true, automatic_memory: true, reflection: true,
      action: width === 1440, ongoing: true, workshop: false,
    } })));
    await page.route('**/v1/life/observations/*-pause', async route => {
      const body = route.request().postDataJSON();
      const kind = route.request().url().split('/').at(-1);
      writes.push({ kind, ...body });
      if (body.expected_revision !== revision) return route.fulfill({ ...json({ detail: 'conflict' }), status: 409 });
      if (kind === 'autonomous-pause') autonomous = body.paused;
      else contact = body.paused;
      revision++;
      return route.fulfill(json({ updated: true }));
    });
    await page.route('**/v1/life/reflection', async route => {
      if (route.request().method() === 'GET') return route.fulfill(json(note));
      const body = route.request().postDataJSON();
      writes.push({ kind: 'edit', ...body });
      if (note!.activity_id === 'old') {
        note = { ...note!, activity_id: 'newer', text: '已在别处更新的内容' };
        return route.fulfill({ ...json({ detail: 'conflict' }), status: 409 });
      }
      note = { ...note!, activity_id: 'mine', text: body.text };
      return route.fulfill(json(note));
    });
    await page.route('**/v1/life/reflection/clear', async route => {
      writes.push({ kind: 'clear', ...route.request().postDataJSON() });
      note = null;
      await route.fulfill({ status: 204 });
    });
    await page.reload();
    await page.locator('[data-testid="life-full-schedule"]').evaluate(el => { (el as HTMLDetailsElement).open = true; });
    const agenda = page.getByTestId('agenda-controls');
    const pause = (name: string) => agenda.getByRole('button', { name, exact: true });
    const motives = page.getByTestId('private-motives');
    await motives.locator('summary').click();
    await motives.getByText(width === 1440 ? /选择发起持续事项/ : /自主行为模型未启用或不可用/).waitFor();
    await pause('暂停自主生活').click();
    await pause('恢复自主生活').waitFor();
    await motives.getByText(/自主生活已暂停/).waitFor();
    await pause('暂停日程主动联系').click();
    await pause('恢复日程主动联系').waitFor();
    expect(await pause('恢复自主生活').isVisible()).toBe(true);
    expect(writes).toEqual([
      { kind: 'autonomous-pause', paused: true, expected_revision: 4 },
      { kind: 'contact-pause', paused: true, expected_revision: 5 },
    ]);

    const reflection = page.getByTestId('private-reflection');
    await reflection.getByText('个人理解（仅你可见）', { exact: true }).click();
    await reflection.getByText('来源类型：作者观察', { exact: true }).waitFor();
    expect(await reflection.locator('time').getAttribute('datetime')).toBe('2026-11-08T08:00:00+08:00');
    await reflection.getByRole('button', { name: '纠正个人理解' }).click();
    const draft = reflection.getByLabel('修正内容');
    await draft.fill('我纠正的内容');
    const save = reflection.getByRole('button', { name: '保存个人理解' });
    await save.click();
    await reflection.getByText('保留的个人理解：已在别处更新的内容', { exact: true }).waitFor();
    expect(await save.isDisabled()).toBe(true);
    expect(await draft.inputValue()).toBe('我纠正的内容');
    await reflection.getByRole('button', { name: '已核对最新内容，保留我的输入' }).click();
    await save.click();
    await reflection.getByText('保留的个人理解：我纠正的内容', { exact: true }).waitFor();
    await reflection.getByRole('button', { name: '清除个人理解' }).click();
    expect(writes).toHaveLength(4);
    await reflection.getByRole('button', { name: '确认清除' }).click();
    await reflection.getByText('没有可查看的个人理解。', { exact: true }).waitFor();
    expect(writes.slice(2)).toEqual([
      { kind: 'edit', expected_activity_id: 'old', text: '我纠正的内容' },
      { kind: 'edit', expected_activity_id: 'newer', text: '我纠正的内容' },
      { kind: 'clear', expected_activity_id: 'mine' },
    ]);
    await assertNoHorizontalOverflow(page, 'private life controls ' + width, ['timeline']);
    await page.close();
  }, TIMEOUT);
}

it('非 owner 不请求独处私记或作者控制设置，也不渲染计数', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 930 }, 'life-presence');
  let privateReads = 0;
  await page.route('**/v1/life/agenda-controls**', route => route.fulfill({
    status: 403, contentType: 'application/json', body: '{}',
  }));
  await page.route('**/v1/life/observations**', route => { privateReads++; return route.fulfill(json({})); });
  await page.route('**/v1/life/reflection**', route => { privateReads++; return route.fulfill(json(null)); });
  await page.route('**/v1/life/motives**', route => { privateReads++; return route.fulfill(json(null)); });
  const denied = page.waitForResponse(response => response.url().includes('/v1/life/agenda-controls')
    && response.status() === 403);
  await page.reload();
  await page.locator('[data-testid="life-full-schedule"]').evaluate(el => { (el as HTMLDetailsElement).open = true; });
  await denied;
  await page.waitForLoadState('networkidle');
  expect(privateReads).toBe(0);
  expect(await page.getByTestId('agenda-controls').count()).toBe(0);
  expect(await page.getByTestId('private-reflection').count()).toBe(0);
  expect(await page.getByTestId('private-motives').count()).toBe(0);
  expect(await page.getByText('没有可查看的个人理解。').count()).toBe(0);
  await page.close();
}, TIMEOUT);

for (const onRequest of [true, false]) {
  it(`私稿说明区分原记录按需查阅与自动召回关闭 · ${onRequest}`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width: 375, height: 930 }, 'life-presence');
    page.setDefaultTimeout(6000);
    await page.route('**/v1/life/agenda-controls**', route => route.fulfill(json({
      opportunities: [], editable_segments: [],
    })));
    await page.route('**/v1/life/observations', route => route.fulfill(json({
      items: [], revision: 5, contact_paused: true, autonomous_paused: false, autonomous_life_enabled: true,
    })));
    await page.route('**/v1/life/motives', route => route.fulfill(json({ enabled: false, items: [], creation: {
      autonomous_life: true, motives: true, automatic_memory: false, records_on_request: onRequest,
      reflection: true, action: true, ongoing: true, workshop: false,
    } })));
    await page.reload();
    await page.locator('[data-testid="life-full-schedule"]').evaluate(el => { (el as HTMLDetailsElement).open = true; });
    const agenda = page.getByTestId('agenda-controls');
    await agenda.getByText('如何从独处时的想法开始创作').click();
    const mode = '按需查阅原记录';
    const limit = '每轮最多带入的旧记忆';
    const detail = await agenda.textContent();
    expect(detail).toContain(onRequest ? mode : limit);
    expect(detail).not.toContain(onRequest ? limit : mode);
    expect(detail).not.toContain('LING_LIFE_MOTIVES_ENABLED');
    expect(await agenda.getByRole('link', { name: '查看学习设置' }).getAttribute('href')).toBe('/memory?tab=settings');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.close();
  }, TIMEOUT);
}

it('owner 灰度未开启和暂缓私记，不伪造暂停状态或显示失效文字', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 375, height: 930 }, 'life-presence');
  await page.route('**/v1/life/agenda-controls**', route => route.fulfill(json({
    opportunities: [], editable_segments: [],
  })));
  await page.route('**/v1/life/observations', route => route.fulfill(json({
    items: [], revision: 5, contact_paused: true, autonomous_paused: false, autonomous_life_enabled: false,
  })));
  await page.route('**/v1/life/motives', route => route.fulfill(json({ enabled: false, items: [], creation: {
    autonomous_life: false, motives: true, automatic_memory: true, reflection: true,
    action: true, ongoing: true, workshop: false,
  } })));
  await page.route('**/v1/life/reflection', route => route.fulfill(json({
    activity_id: 'deferred-example', kind: 'deferred', text: '此旧句不得渲染',
  })));
  await page.reload();
  await page.locator('[data-testid="life-full-schedule"]').evaluate(el => { (el as HTMLDetailsElement).open = true; });
  const agenda = page.getByTestId('agenda-controls');
  await agenda.getByText('自主生活当前未启用。').waitFor();
  await agenda.getByText('如何从独处时的想法开始创作').click();
  await agenda.getByText('LING_AUTONOMOUS_LIFE_ENABLED', {exact:true}).waitFor();
  expect(await agenda.getByText('LING_LIFE_MOTIVES_ENABLED', {exact:true}).count()).toBe(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(await agenda.getByRole('button', { name: '暂停自主生活', exact: true }).count()).toBe(0);
  expect(await agenda.getByRole('button', { name: '恢复日程主动联系', exact: true }).isVisible()).toBe(true);
  const reflection = page.getByTestId('private-reflection');
  await reflection.getByText('个人理解（仅你可见）', { exact: true }).click();
  await reflection.getByText('这次暂缓形成个人理解。', { exact: true }).waitFor();
  expect(await reflection.getByText('此旧句不得渲染').count()).toBe(0);
  expect(await reflection.getByRole('button', { name: '纠正个人理解' }).count()).toBe(0);
  await page.close();
}, TIMEOUT);

for (const width of [375, 1440]) {
  it(`在日记与创作读私稿，清除想法时收起依赖它的正文 · ${width}px`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 930 }, 'life-presence');
    page.setDefaultTimeout(6000);
    let visible = true;
    let opened = 0;
    await page.route('**/v1/life/drafts', route => route.fulfill(json(visible ? [
      {activity_id: 'note', version: 2, title: '星星'.repeat(24), started_at: NOW, state: 'completed'},
    ] : [])));
    await page.route('**/v1/life/drafts/note?version=2', route => {
      opened++;
      return route.fulfill(json({text: '# ' + '星星'.repeat(24) + '\n\n缺口盛着一小片月亮。\n' + 'x'.repeat(150)}));
    });
    await page.route('**/v1/life/reflection', route => route.fulfill(json({
      activity_id: 'note', kind: 'reflection', text: '我想给一只杯子写小传。',
    })));
    await page.route('**/v1/life/reflection/clear', route => {
      visible = false;
      return route.fulfill({ status: 204 });
    });
    await page.getByTestId('world-tab-diary').click();
    await page.getByText('试写的私稿', { exact: true }).click();
    const read = page.getByRole('button', { name: '阅读私稿' });
    await read.waitFor();
    expect(opened).toBe(0);
    await read.click();
    const draft = page.getByText(/缺口盛着一小片月亮/);
    await draft.waitFor();
    expect(await draft.innerText()).not.toContain('星星');
    expect(opened).toBe(1);
    await assertNoHorizontalOverflow(page, 'private draft ' + width, []);
    await page.getByText('独处时的想法', {exact: true}).click();
    page.once('dialog', d => d.accept());
    await page.getByRole('button', { name: '清除独处想法', exact: true }).click();
    await page.getByText('暂时没有可查看的私稿。').waitFor();
    expect(await draft.count()).toBe(0);
    expect(await read.count()).toBe(0);
    await page.close();
  }, TIMEOUT);

  it(`清除动机时立即撤下私人创作和迟到的正文，保留新事项输入 · ${width}px`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 930 }, 'life-presence');
    page.setDefaultTimeout(6000);
    let visible = true;
    let release!: () => void;
    const reply = new Promise<void>(resolve => { release = resolve; });
    const row = { id: 'story', version: 7, revision: 1, source: 'life', state: 'review',
      objective: '私人创作 · 瓷杯小传', private_creation: true, note: '换一个结尾',
      delivery: {mode:'none', state:'none'}, latest: 3, budget: 16, spent: 6, plan: [], attempts: [] };
    await page.route('**/v1/life/agenda-controls**', route => route.fulfill(json({ opportunities: [], editable_segments: [] })));
    await page.route('**/v1/life/reflection', route => route.fulfill(json(null)));
    await page.route('**/v1/life/motives', route => route.fulfill(json({ enabled: true,
      items: visible ? [{ id:'cup', revision:1, state:'active', text:'杯口有一弯月' }] : [] })));
    await page.route('**/v1/life/motives/cup*', route => {
      visible = false;
      return route.fulfill({ status: 204 });
    });
    await page.route('**/v1/work**', async route => {
      const path = new URL(route.request().url()).pathname;
      if (path === '/v1/work') {
        if (!visible) await reply; // The API has not supplied the new list yet.
        return route.fulfill(json(visible ? [row] : []));
      }
      if (path.endsWith('/artifacts/3')) {
        if (width === 375) await reply;
        return route.fulfill(json({ body: '杯子接住了月亮' }));
      }
      if (path.endsWith('/story/events')) return route.fulfill(json([
        {seq:3, at: NOW, kind:'artifact', readable:true},
        {seq:4, at: NOW, kind:'draft_requested'},
        {seq:5, at: NOW, kind:'draft_unavailable'},
        {seq:6, at: NOW, kind:'draft_unchanged', reason:'与稿件 #3 完全相同。'},
        {seq:7, at: NOW, kind:'draft_unchanged', reason:'与稿件 #3 完全相同。'},
      ]));
      return route.fulfill(json(path.endsWith('/story') ? row : []));
    });
    await page.reload();
    await page.locator('[data-testid="life-full-schedule"]').evaluate(el => { (el as HTMLDetailsElement).open = true; });
    const motives = page.getByTestId('private-motives');
    await motives.locator('summary').click();
    await page.getByText('持续事项', {exact:true}).click();
    const panel = page.locator('.work-panel');
    await panel.getByText(row.objective).click();
    await panel.getByText(/只保存在本地/).waitFor();
    expect(await panel.getByText('撤回外送').count()).toBe(0);
    await panel.getByText('执行记录', {exact:true}).click();
    await panel.locator('.work-event').filter({hasText:'原稿未变'}).first().waitFor();
    expect(await panel.locator('.work-event').filter({hasText:'原稿未变'}).count()).toBe(2);
    await panel.locator('.work-event').filter({hasText:'未取得完整正文'}).waitFor();
    await panel.getByRole('button', {name:'重新核对', exact:true}).waitFor();
    expect(await panel.getByRole('button', {name:/^打开 #/}).allTextContents()).toEqual(['打开 #3']);
    await panel.getByRole('button', {name:'新建事项'}).click();
    const input = panel.getByLabel('想交给她的事');
    await input.fill('另一件事');
    const started = page.waitForRequest('**/artifacts/3');
    const result = page.waitForResponse('**/artifacts/3');
    await panel.getByRole('button', {name:'查看作品', exact:true}).click();
    await started;
    if (width === 1440) {
      await panel.getByText('杯子接住了月亮').waitFor();
      expect(await panel.getByRole('button', {name:'查看作品', exact:true}).count()).toBe(0);
      expect(await panel.getByRole('button', {name:'收起作品', exact:true}).count()).toBe(1);
    }
    await motives.getByRole('button', {name:'清除动机',exact:true}).click();
    await motives.getByRole('button', {name:'确认清除动机'}).click();
    try {
      await panel.getByText(row.objective).waitFor({state:'detached',timeout:2500});
      expect(await panel.innerText()).not.toMatch(/杯子接住了月亮|换一个结尾/);
    } finally { release(); }
    await (await result).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    expect(await panel.innerText()).not.toMatch(/杯子接住了月亮|换一个结尾|瓷杯小传|原稿未变|未取得完整正文/);
    expect(await input.inputValue()).toBe('另一件事');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }, TIMEOUT);

  it(`owner 动机在 ${width}px 可核对冲突、逐条清除且不渲染墓碑`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 930 }, 'life-presence');
    const props = { updated_at: '2026-11-08T08:00:00+08:00', source_types: ['观察'], tension: '尚未清楚' };
    let items = [
      { ...props, id: 'keep', revision: 1, state: 'active', text: '正在考虑的事' },
      { ...props, id: 'shelf', revision: 2, state: 'shelved', text: '先放一下的事' },
      { ...props, id: 'done', revision: 3, state: 'satisfied', text: '已满足不得渲染' },
      { ...props, id: 'gone', revision: 4, state: 'closed', text: '已清除不得渲染' },
    ];
    const writes: unknown[] = [];
    const tension = width === 1440 ? { tension: '已改说明' } : {};
    await page.route('**/v1/life/agenda-controls**', route => route.fulfill(json({
      opportunities: [], editable_segments: [],
    })));
    await page.route('**/v1/life/reflection', route => route.fulfill(json(null)));
    await page.route('**/v1/life/motives', route => route.fulfill(json({ enabled: true, items })));
    await page.route('**/v1/life/motives/*', async route => {
      const url = new URL(route.request().url());
      if (route.request().method() === 'DELETE') {
        writes.push({ id: url.pathname.split('/').at(-1), revision: url.searchParams.get('expected_revision') });
        items = items.filter(item => item.id !== 'shelf');
        return route.fulfill({ status: 204 });
      }
      const body = route.request().postDataJSON();
      writes.push(body);
      if (body.expected_revision === 1) {
        items = items.map(item => item.id === 'keep' ? { ...item, text: '已在别处更新动机', revision: 7 } : item);
        return route.fulfill({ ...json({ detail: 'conflict' }), status: 409 });
      }
      items = items.map(item => item.id === 'keep' ? { ...item, text: body.text, tension: body.tension ?? item.tension, revision: 8 } : item);
      return route.fulfill(json(items[0]));
    });
    await page.reload();
    await page.locator('[data-testid="life-full-schedule"]').evaluate(el => { (el as HTMLDetailsElement).open = true; });
    const panel = page.getByTestId('private-motives');
    await panel.getByText('保留的动机（仅你可见）', { exact: true }).click();
    const row = (name: string) => panel.getByRole('listitem').filter({ hasText: name });
    await row('正在考虑的事').getByRole('button', { name: '纠正动机' }).click();
    expect(await panel.getByText('暂放', { exact: true }).isVisible()).toBe(true);
    expect(await panel.getByText('不得渲染', { exact: false }).count()).toBe(0);
    const draft = panel.getByLabel('修正动机内容');
    const save = panel.getByRole('button', { name: '保存动机' });
    await draft.fill('保留我纠正的内容');
    if (width === 1440) await panel.getByLabel('牵挂说明（可留空）').fill('已改说明');
    await save.click();
    await row('已在别处更新动机').waitFor();
    expect(await draft.inputValue()).toBe('保留我纠正的内容');
    expect(await save.isDisabled()).toBe(true);
    await panel.getByRole('button', { name: '已核对最新动机，保留我的输入' }).click();
    await save.click();
    await row('保留我纠正的内容').waitFor();
    await row('保留我纠正的内容').getByText(width === 1440 ? '牵挂：已改说明' : '牵挂：尚未清楚').waitFor();
    await row('先放一下的事').getByRole('button', { name: '清除动机', exact: true }).click();
    expect(writes).toHaveLength(2);
    await panel.getByRole('button', { name: '确认清除动机' }).click();
    await row('先放一下的事').waitFor({ state: 'detached' });
    await row('保留我纠正的内容').waitFor();
    expect(writes).toEqual([
      { expected_revision: 1, text: '保留我纠正的内容', ...tension },
      { expected_revision: 7, text: '保留我纠正的内容', ...tension },
      { id: 'shelf', revision: '2' },
    ]);
    await assertNoHorizontalOverflow(page, 'motive controls ' + width, ['timeline']);
    await page.close();
  }, TIMEOUT);
}

it('邀请只授权正在预览的定稿，换宽度和刷新后仍只有一份表单', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', { width: 1440, height: 930 }, 'life-presence');
  page.setDefaultTimeout(6000);
  const manuscript = '杯子的缺口里，接住了一小片月亮。';
  const digest = 'a'.repeat(64);
  const deadline = '2040-03-14T11:25';
  let permission: unknown;
  let invitationState = 'observation_paused';
  let grant = 'opp_this_copy';
  let revoked = '';
  let version = 7;
  const row = {
    id: 'story', revision: 1, source: 'life', state: 'completed',
    objective: '私人创作 · 瓷杯小传', private_creation: true, note: '她选择的收尾',
    delivery: { mode: 'none', state: 'none' }, latest: 3, budget: 16, spent: 6, plan: [], attempts: [],
  };
  await page.route('**/v1/work**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (path === '/v1/work') return route.fulfill(json([{...row, version}]));
    if (path.endsWith('/artifacts/3')) return route.fulfill(json({body: manuscript, digest}));
    if (path.endsWith('/events')) return route.fulfill(json([]));
    if (path.endsWith('/invitation') && req.method() === 'POST') {
      permission = req.postDataJSON();
      version++;
      return route.fulfill(json({event: 8, grant:'opp_this_copy'}));
    }
    if (req.method() === 'DELETE') {
      revoked = path;
      permission = undefined;
      version++;
      return route.fulfill(json({withdrawn: true}));
    }
    const invitation = permission
      ? {current: {event: 8, grant, state: invitationState, window_id: 'home', title: '窗台边'}}
      : {choices: [{window_id: 'home', title: '窗台边'}]};
    return route.fulfill(json({...row, invitation, version}));
  });
  await page.getByText('持续事项', {exact: true}).click();
  const panel = page.locator('.work-panel').filter({hasText: row.objective});
  await panel.getByRole('button', {name: /瓷杯小传/}).click();
  const open = panel.getByRole('button', {name: '查看作品', exact: true});
  await open.waitFor();
  expect(await panel.locator('.work-invitation').count()).toBe(0);
  await open.click();
  await panel.getByText('允许她邀请我读这一稿').click();
  const form = panel.locator('.work-invitation form');
  await form.getByText(/这个私聊里的近况和你对以往邀请的回复/).waitFor();
  const submit = form.getByRole('button', {name: '允许她自行决定'});
  expect(await submit.isDisabled()).toBe(true);
  await form.getByLabel('本人 Web 私聊').selectOption('home');
  const expires = form.locator('input[type=datetime-local]');
  await expires.fill(deadline);
  const utc = await expires.evaluate(el => new Date((el as HTMLInputElement).value).toISOString());
  const excerpt = form.getByLabel(/邀请里可提的原文/);
  expect(await excerpt.inputValue()).toBe('');
  await excerpt.fill('私下的便笺');
  expect(await submit.isDisabled()).toBe(true);
  await panel.locator('pre').evaluate(node => {
    const text = node.firstChild!;
    const start = text.textContent!.indexOf('一小片月亮');
    const range = document.createRange();
    range.setStart(text, start);
    range.setEnd(text, start + 5);
    window.getSelection()!.removeAllRanges();
    window.getSelection()!.addRange(range);
  });
  await form.getByRole('button', {name: '填入选中原文'}).click();
  for (const width of [375, 1440]) {
    await page.setViewportSize({width, height: 930});
    await Promise.all([
      page.waitForResponse(r => new URL(r.url()).pathname === '/v1/work/story'),
      panel.getByRole('button', {name:'刷新', exact:true}).click(),
    ]);
    expect(await panel.locator('.work-invitation').count()).toBe(1);
    expect(await excerpt.inputValue()).toBe('一小片月亮');
    await assertNoHorizontalOverflow(page, 'invitation ' + width, []);
  }
  expect(permission).toBeUndefined();
  await submit.click();
  await panel.getByText('日程观察已关闭，邀请暂停中').waitFor();
  expect(await panel.getByRole('button', {name: '撤回邀请许可'}).isVisible()).toBe(true);
  invitationState = 'passed';
  await panel.getByRole('button', {name:'刷新', exact:true}).click();
  await panel.getByText('她决定这次不邀请').waitFor();
  expect(permission).toEqual({
    version: 7, revision: 1, ref: 3, digest, excerpt: '一小片月亮', window_id: 'home',
    expires_at: utc, confirm: 'invite_to_this_private_edition',
  });
  expect(await form.count()).toBe(0);
  expect(await panel.locator('pre').count()).toBe(0);
  expect(await panel.getByRole('button', {name: '打开原私聊'}).count()).toBe(0);
  await panel.getByRole('button', {name: '撤回邀请许可'}).click();
  await panel.getByRole('button', {name: '确认撤回许可'}).waitFor();
  grant = 'opp_next_copy';
  invitationState = 'candidate';
  await panel.getByRole('button', {name:'刷新', exact:true}).click();
  await panel.getByText('已许可，等她决定').waitFor();
  expect(await panel.getByRole('button', {name: '确认撤回许可'}).count()).toBe(0);
  expect(revoked).toBe('');
  await panel.getByRole('button', {name: '撤回邀请许可'}).click();
  await panel.getByRole('button', {name: '确认撤回许可'}).click();
  await expect.poll(() => revoked).toBe('/v1/work/story/invitation/opp_next_copy');
  await page.close();
}, TIMEOUT);
for (const width of [1440, 390]) for (const again of [false, true]) {
  it((again ? '再次委托' : '直接交办') + '电脑任务，在原事项核对目标、模型和导出版本，宽度 ' + width, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 900 }, 'life-presence');
    page.setDefaultTimeout(6500);
    const field = { name: '路线图', ref: 'computer:map', state: 'available', revision: 4,
      mode: 'operate', check: 'artifact', format: 'png', base: 3, at: NOW };
    const goal = '只改工作副本，给西岸渡口补上标记。';
    const edits: Record<string, unknown>[] = [];
    await page.route('**/v1/work**', async route => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      if (path === '/v1/work-sources') return route.fulfill(json([field]));
      if (path === '/v1/work-windows') return route.fulfill(json([]));
      if (path.endsWith('/events')) return route.fulfill(json([
        {seq: 3, revision: again ? 2 : 1, kind: again ? 'approve_rewrite' : 'approve_tool', at: NOW},
      ]));
      if (req.method() === 'POST') edits.push(req.postDataJSON());
      const done = edits.length === 2;
      const item = {
        id: 'west', version: done ? 9 : 2, revision: again ? 2 : 1, source: 'owner', objective: '补画西岸',
        state: done ? 'completed' : 'tool', delivery: { mode: 'none', state: 'none' }, spent: 2, budget: 16,
      };
      if (req.method() === 'POST') return route.fulfill(json(item, path === '/v1/work' ? 202 : 200));
      if (path === '/v1/work') return route.fulfill(json(edits.length ? [item] : []));
      return route.fulfill(json({ ...item, plan: [], requirements: '',
        computer_field: { ...field, ready: true }, job_check: { kind: 'computer', required: true, passed: done },
        attempts: [{
          id: 'call_map', runner: 'tool', tool: 'computer.perform', expires_at: NOW,
          receipt: done ? { verified:true, version:2, local_version:5, check:'artifact' } : {},
          state: done ? 'succeeded' : 'approval',
          tool_proposal: done ? null : { name: '操作选定范围', kind: 'computer', destination: field.name, rewrite: again,
            args: { ...field, goal, action_model: '行动模型', vision_model: '识图模型', confirm_input: true } },
        }],
      }));
    });
    await page.getByText('持续事项', { exact: true }).click();
    const panel = page.locator('.work-panel');
    const press = (name: string) => panel.getByRole('button', { name, exact: true }).click();
    await press('新建事项');
    await panel.getByLabel('想交给她的事').fill('补画西岸');
    await panel.getByLabel('关联作业').selectOption(field.ref);
    expect(await panel.getByLabel('本机结果经我验收后才能完成').isChecked()).toBe(true);
    await panel.getByText(/本机核对原件与 PNG 导出版本/).waitFor();
    await press('登记事项');
    await expect.poll(() => edits[0]).toMatchObject({ job: field.ref, job_revision: 4, require_job: true });
    await panel.getByRole('button', { name: /补画西岸/ }).click();
    await panel.getByText('本机范围 · 路线图').waitFor();
    await panel.getByText(/每次输入前需你确认/).waitFor();
    expect(await panel.locator('pre').textContent()).toBe(goal);
    const text = await panel.innerText();
    expect(text).toContain('行动模型');
    expect(text).toContain('识图模型');
    expect(text).toContain('明文保存在本机版本库，起点 v3');
    expect(text).not.toContain('替换编辑区');
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    expect(text.includes('此前有过验收记录')).toBe(again);
    await press(again ? '确认再次委托' : '批准本次委托');
    await panel.getByText('本机第 2 个导出版本已验收 · 版本库 v5').waitFor();
    expect(edits[1]).toMatchObject({ expected: 2, action: again ? 'approve_rewrite' : 'approve_tool', target: 'call_map' });
    await panel.getByText('执行记录', { exact: true }).click();
    await panel.locator('.work-event').filter({ hasText: again ? /已批准再次调用/ : /允许本次调用/ }).waitFor();
    expect(await panel.getByText(/已核验写入|已发送文件|再次写入/).count()).toBe(0);
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`日程主线在 ${width}px 按关联检查进展并调整未来步骤`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: 900 }, 'life-presence');
    const patches: unknown[] = [];
    const start = '2026-11-08T00:00:00Z', end = '2026-11-08T01:00:00Z';
    const root = { ...TIMELINE.segments[1]!, title: '改短篇《纸船》', detail: '只改开头，结尾留给明天。' };
    const child = { ...TIMELINE.segments[2]!, title: '核对开场对白' };
    const progress = { ...TIMELINE.facts[1]!, schedule_segment_id: root.segment_id, schedule_outcome: 'skipped', kind: 'writing' };
    const separate = { ...TIMELINE.facts[1]!, activity_id: 'call', kind: 'call' };
    await page.route('**/v1/life/timeline', route => route.fulfill(json({
      ...TIMELINE, segments: [root, child], facts: [progress, separate],
    })));
    await page.route('**/v1/life/agenda-controls?*', route => route.fulfill(json({
      opportunities: [],
      editable_segments: [{ id: child.segment_id, parent_id: root.segment_id, parent_title: root.title,
        title: child.title, source: '角色计划', start, end, revision: 7 }],
    })));
    await page.route('**/v1/life/agenda-controls/segments/seg-hour', async route => {
      patches.push(route.request().postDataJSON());
      await route.fulfill(json({ updated: true }));
    });
    await page.reload();
    const today = page.getByTestId('life-plan-list');
    await today.getByText('本次已略过').waitFor();
    expect(await today.getByRole('listitem').count()).toBe(1);
    expect(await today.getByText('核对开场对白').count()).toBe(0);
    await today.getByRole('button', {name: root.title}).click();
    const parent = page.getByTestId('tl-seg-seg-block');
    await parent.getByText('核对开场对白', {exact:true}).waitFor();
    expect(await parent.getByText('接电话').count()).toBe(0);
    expect(await page.getByTestId('tl-loose').innerText()).toContain('接电话');
    expect(await page.getByTestId('tl-seg-seg-block').evaluate(node => node === document.activeElement)).toBe(true);
    if (width === 375) await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
    await parent.getByRole('button', { name: '调整后续步骤' }).click();
    const panel = page.getByTestId('agenda-controls');
    await panel.getByText('取消这一步').waitFor();
    expect(await panel.getByText('取消安排').count()).toBe(0);
    await panel.getByRole('button', { name: '改期' }).click();
    const begins = panel.getByLabel('开始（Asia/Shanghai）');
    expect(await begins.inputValue()).toBe('2026-11-08T08:00');
    await begins.fill('2026-11-08T09:30');
    await panel.getByRole('button', { name: '保存修改' }).click();
    await panel.getByText('结束时间须晚于开始时间。').waitFor();
    expect(patches).toEqual([]);
    await begins.fill('2026-11-08T08:30');
    expect(await panel.getByText('结束时间须晚于开始时间。').count()).toBe(0);
    await assertNoHorizontalOverflow(page, '调整未来步骤 ' + width, ['page', 'timeline']);
    if (process.env.SHOTS_DIR) await page.screenshot({path: `${process.env.SHOTS_DIR}/steps-${width}.png`, fullPage: true});
    await panel.getByRole('button', { name: '保存修改' }).click();
    await expect.poll(() => patches.length).toBe(1);
    expect(patches[0]).toEqual({ operation: 'move', revision: 7, start: '2026-11-08T08:30:00+08:00', end });
  }, TIMEOUT);
}

for (const width of [375,1440]) {
  it(`休息记录在 ${width}px 显示实际起止和中断，过期退出当前状态`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', {width, height:1100}, 'life-presence');
    const stamp = (hour:string) => '2026-11-08T' + hour + ':00+08:00';
    await page.clock.install({time:new Date(stamp('13:30'))});
    const sleep = {...TIMELINE.segments[0]!, title:'睡觉', detail:'预计休息', rest_periods:[
      {kind:'sleep', started_at:'2026-11-07T23:16:00+08:00', ended_at:stamp('01:17'), valid_until:null, interrupted:true},
      {kind:'sleep', started_at:stamp('01:39'), ended_at:stamp('05:54'), valid_until:null, interrupted:false},
    ]};
    const rest = (id:string,start:string,end:string) => ({...TIMELINE.segments[0]!, title:'预计休息',
      segment_id:id, continues_from_previous_day:false, start_at:stamp(start), display_start_at:stamp(start),
      end_at:stamp(end), display_end_at:stamp(end)});
    const planned = {...rest('draft','08:00','10:15'), title:'校对画册', anchor_kind:'', source:'model'};
    const open = {...rest('walk','11:00','11:30'), title:'去湖边散步', anchor_kind:'', source:'model'};
    const nap = {...rest('nap','13:00','14:00'), rest_periods:[
      {kind:'rest', started_at:stamp('13:17'), ended_at:null, valid_until:stamp('13:40'), interrupted:false},
    ]};
    const evening = rest('evening','22:30','23:59');
    const facts = [
      {...TIMELINE.facts[1]!, activity_id:'paper', schedule_segment_id:'draft', kind:'writing', state:'paused',
        origin:'tool_receipt', started_at:stamp('08:18'), ended_at:stamp('09:02')},
      {...TIMELINE.facts[0]!, activity_id:'pending', schedule_segment_id:'walk', schedule_outcome:'pending',
        started_at:null, ended_at:null},
    ];
    const segments = [sleep,rest('morning','06:15','07:15'),planned,open,nap,evening];
    await page.route('**/v1/life/timeline', route=>route.fulfill(json({...TIMELINE, segments, facts, unplanned:null,
      day_focus:'整理完画册，傍晚留给自己。', intents:[], dream:null})));
    await page.reload();
    if (width===375) await page.evaluate(()=>{document.documentElement.dataset.theme='dark';});
    const headline = page.getByTestId('life-now-headline');
    const today = page.locator('.life-today');
    await today.getByText('睡眠已结束').waitFor();
    expect(await headline.innerText()).toBe('正在小休');
    expect(await page.getByTestId('life-now-basis').innerText()).toContain('计划至 13:40');
    const body = await today.innerText();
    expect(body).toMatch(/睡眠已中断 · 前一天 23:16–01:17/);
    expect(body).toContain('暂无休息记录');
    const paused = await today.getByTestId('life-plan-draft').innerText();
    expect(paused).toMatch(/08:18[\s\S]*已暂停[\s\S]*09:02/);
    expect(paused).not.toMatch(/08:00|10:15/);
    expect(body).toContain('时段已过，执行未确认');
    expect(body.match(/预计/g)).toHaveLength(1);
    expect(body).not.toMatch(/等待选择|已完成|预计到/);
    await assertNoHorizontalOverflow(page,'今日休息 ' + width,['page']);
    if (process.env.SHOTS_DIR) {
      await today.screenshot({path:`${process.env.SHOTS_DIR}/rest-day-${width}.png`});
      await page.getByTestId('life-presence').screenshot({path:`${process.env.SHOTS_DIR}/presence-${width}.png`});
    }
    await today.getByRole('button',{name:'睡眠已结束'}).click();
    const track = page.getByTestId('life-timeline');
    await track.waitFor();
    expect(await track.getByTestId('tl-seg-seg-night').innerText()).not.toMatch(/预计|睡觉/);
    expect((await track.innerText()).match(/预计/g)).toHaveLength(1);
    expect(await track.getByTestId('tl-seg-draft').innerText()).toMatch(/08:18–09:02/);
    await assertNoHorizontalOverflow(page,'休息详情 ' + width,['page','timeline']);
    if (process.env.SHOTS_DIR) await track.locator('.tl-track').screenshot({path:`${process.env.SHOTS_DIR}/timeline-${width}.png`});
    await page.clock.fastForward(11*60*1000);
    await today.getByText('结束时间未记录').waitFor();
    expect(await headline.innerText()).not.toMatch(/正在小休/);
    expect(await track.getByTestId('tl-seg-nap').innerText()).not.toMatch(/正在小休|小休已结束|13:40/);
    expect(await track.getByTestId('tl-seg-nap').innerText()).toContain('结束时间未记录');
    if (process.env.SHOTS_DIR) await today.screenshot({path:`${process.env.SHOTS_DIR}/expired-${width}.png`});
  }, TIMEOUT);
}

for (const width of [375, 1440]) {
  it(`日常摘要在 ${width}px 只给将来的休息加预计，已开始的显示记录`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/dashboard', {width, height: 1000}, 'dash-今天的安排');
    const stamp = (hour: string) => '2026-11-08T' + hour + ':00+08:00';
    await page.clock.install({time:new Date(stamp('13:30'))});
    const next = {relation:'next', title:'睡觉', anchor_kind:'sleep', segment_id:'later',
      start_at:stamp('13:45'), end_at:stamp('14:35')};
    const nap = {...next, relation:'now', segment_id:'nap', title:'预计休息',
      start_at:stamp('13:00'), end_at:stamp('13:45'), rest_periods:[
        {kind:'rest', started_at:stamp('13:17'), ended_at:null, valid_until:stamp('13:40'), interrupted:false},
      ]};
    await page.route('**/v1/dashboard**', route => route.fulfill(json({...DASHBOARD, sections:{
      ...DASHBOARD.sections, today_outline:{status:'ok',as_of:stamp('13:30'),data:{
        ...TODAY_OUTLINE, plan_day:'2026-11-08', items:[nap,next],
      }},
    }})));
    await page.reload();
    await page.getByRole('button', {name:'查看今天'}).click();
    const outline = page.getByTestId('dash-今天的安排');
    await outline.getByText('正在小休').waitFor();
    expect(await outline.innerText()).toContain('13:17 起 · 计划至 13:40');
    expect((await outline.innerText()).match(/预计/g)).toHaveLength(1);
    await assertNoHorizontalOverflow(page, '日常小休摘要 ' + width, ['page','overview']);
    if (process.env.SHOTS_DIR) await outline.screenshot({path:`${process.env.SHOTS_DIR}/outline-${width}.png`});
    await page.clock.fastForward(16*60*1000);
    await outline.getByText(/暂无休息记录/).waitFor();
    expect(await outline.innerText()).not.toMatch(/预计|正在小休|13:40|当前时段暂无安排/);
    expect(await outline.innerText()).toContain('结束时间未记录');
  }, TIMEOUT);
}

it('跨午夜换日后沿用实际入睡时间，保留有效的计划截止', async ctx => {
  if (skip(ctx)) return;
  const page = await openRoute('/world', {width:375, height:900}, 'life-presence');
  await page.clock.install({time:new Date('2026-11-08T15:59:00Z')});
  const start = '2026-11-08T14:15:00Z';
  const end = '2026-11-09T00:30:00Z';
  let afterMidnight = false;
  await page.route('**/v1/life/timeline', route => route.fulfill(json({
    ...TIMELINE, facts:[], unplanned:null, intents:[], dream:null, ...afterMidnight ? {
      display_date:'2026-11-09', display_window_start_at:TIMELINE.display_window_end_at,
      display_window_end_at:'2026-11-09T16:00:00Z',
    } : {},
    segments:[{...TIMELINE.segments[0]!, title:'睡觉', start_at:start, end_at:end,
      display_start_at:afterMidnight ? TIMELINE.display_window_end_at : start,
      display_end_at:afterMidnight ? end : TIMELINE.display_window_end_at,
      continues_from_previous_day:afterMidnight, continues_next_day:!afterMidnight,
      rest_periods:[{kind:'sleep', started_at:'2026-11-08T14:37:00Z',
        ended_at:null, valid_until:'2026-11-09T00:05:00Z', interrupted:false}],
    }],
  })));
  await page.reload();
  const today = page.locator('.life-today');
  await today.getByText('正在睡觉').waitFor();
  expect(await today.innerText()).toContain('计划至 次日 08:05');
  afterMidnight = true;
  await page.clock.fastForward(61_000);
  await today.getByText('11月9日').waitFor();
  expect(await today.innerText()).toContain('前一天 22:37');
  expect(await today.innerText()).toContain('计划至 08:05');
  expect(await today.innerText()).not.toMatch(/预计|次日|22:15|08:30/);
  expect(await page.getByTestId('life-next').count()).toBe(0);
  await assertNoHorizontalOverflow(page,'跨午夜睡眠记录',['page']);
  if (process.env.SHOTS_DIR) await today.screenshot({path:`${process.env.SHOTS_DIR}/midnight-375.png`});
}, TIMEOUT);


for (const width of [1440, 375, 320]) {
  it(`稍后再想在 ${width}px 随同一版日程刷新收起`, async ctx => {
    if (skip(ctx)) return;
    const focus = '早上慢一点，等太阳出来。';
    const message = '吃过早餐，再想想下午要不要去湖边画一会儿。';
    let answered = false;
    const clock = (time: string) => '2026-11-08T' + time + ':00+08:00';
    const breakfast = {
      ...TIMELINE.segments[1]!, title: '在窗边吃早饭', kind: 'meal', is_leaf: true,
      start_at: clock('08:10'), end_at: clock('08:40'),
      display_start_at: clock('08:10'), display_end_at: clock('08:40'),
    };
    const mock = scheduleMock({
      timeline: () => ({
        ...TIMELINE, day_focus: focus, revisit_note: answered ? null : message,
        segments: [TIMELINE.segments[0]!, breakfast, TIMELINE.segments.at(-1)!],
        facts: [], intents: [], dream: null,
      }),
      poll: () => {
        answered = true;
        return {status: 200, body: jobPayload({
          state: 'unchanged', plan_state: 'ready', revision: TIMELINE.revision,
          reason_code: 'keep', note: '保留原计划。',
        })};
      },
    });
    const page = await openRoute('/world', {width, height: 1050}, 'life-timeline', mock);
    await page.clock.setFixedTime(new Date(clock('07:45')));
    await page.reload();
    const today = page.locator('.life-today');
    const note = page.locator('.life-day-revisit');
    await expect.poll(() => note.count()).toBe(1);
    expect(await note.innerText()).toContain(message);
    expect((await page.locator('body').innerText()).split(message)).toHaveLength(2);
    for (const theme of ['light', 'dark']) {
      await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
      await note.scrollIntoViewIfNeeded();
      await assertNoHorizontalOverflow(page, '稍后再想 ' + width + theme, ['page', 'timeline', 'generate']);
      if (process.env.SHOTS_DIR) await today.screenshot({
        path: `${process.env.SHOTS_DIR}/revisit-${width}-${theme}.png`,
      });
    }
    await today.getByTestId('tl-generate-button').click();
    await today.getByTestId('tl-generate-confirm-ok').click();
    await expect.poll(() => note.count(), {timeout: 12_000}).toBe(0);
    expect(await today.innerText()).toContain(focus);
    expect(mock.calls.posts).toHaveLength(1);
  }, TIMEOUT);
}

for (const width of [320, 375, 1440]) {
  it(`睡眠记录在 ${width}px 先读自然语言，再查主睡、回笼、短睡与分期缺口`, async ctx => {
    if (skip(ctx)) return;
    const page = await openRoute('/world', { width, height: width === 320 ? 1060 : 900 }, 'life-presence');
    await page.clock.setFixedTime(new Date('2026-11-08T15:00:00+08:00'));
    const start = '2026-11-07T23:00:00+08:00';
    let cursor = Date.parse(start);
    const stages = ([
      ['N1', 6], ['N2', 22], ['N3', 32], ['N2', 20], ['REM', 10], ['N2', 24], ['N3', 26], ['N2', 26], ['REM', 14],
      ['W', 60], ['N1', 8], ['N2', 32], ['N3', 16], ['N2', 28], ['REM', 36], ['S', 30], ['?', 20], ['N2', 28], ['REM', 42],
    ] as const).map(([stage, minutes]) => {
      const started_at = new Date(cursor).toISOString();
      cursor += minutes * 60000;
      return { stage, started_at, ended_at: new Date(cursor).toISOString(),
        ...(stage === 'W' && { wake_reason: 'call' }) };
    });
    const end = new Date(cursor).toISOString();
    const main = {
      id: 'main', day: '2026-11-08', kind: 'main', started_at: start, through: end, ended_at: end,
      summary: '昨晚半夜醒过一回，躺了好一阵才又睡着。', feeling: '早上醒来，还想再眯一会儿。',
      sleep_seconds: 24000, awake_seconds: 3600, awakenings: 1, longest_seconds: 10800, interrupted: false, stages,
    };
    const napStart = '2026-11-08T13:00:00+08:00';
    const napEnd = '2026-11-08T13:20:00+08:00';
    const nap = {
      id: 'nap', day: main.day, kind: 'nap', started_at: napStart, through: napEnd, ended_at: napEnd,
      summary: '小睡时被叫醒了。', feeling: null, wake_reason: 'call', sleep_seconds: 1200, awake_seconds: 0,
      awakenings: 0, longest_seconds: 1200, interrupted: true, stages: [{stage:'S', started_at:napStart, ended_at:napEnd}],
    };
    const earlier = {
      ...nap, id: 'doze', day: '2026-11-07', kind: 'doze', started_at: '2026-11-07T14:00:00+08:00',
      through: '2026-11-07T14:00:15+08:00', ended_at: '2026-11-07T14:00:15+08:00', summary: '打了个盹，已经醒了。',
      wake_reason: null, interrupted: false, sleep_seconds: 15, longest_seconds: 15,
      stages: [{ stage:'S', started_at:'2026-11-07T14:00:00+08:00', ended_at:'2026-11-07T14:00:15+08:00' }],
    };
    await page.route('**/v1/life/body', route => route.fulfill(json({
      profile: { traits:'', food:true, water:true, voice:true }, generation: 1, mode: 'awake', bedtime: false,
      timezone: 'Asia/Shanghai', water: 50, satiety: 65, events: [], sleep_sessions: [nap, main, earlier],
    })));
    await page.reload();
    const hero = page.getByTestId('life-presence');
    const inspect = hero.getByRole('button', { name: /查看睡眠经过/ });
    await inspect.waitFor();
    expect(await hero.innerText()).toContain(main.summary);
    expect(await hero.innerText()).toContain(main.feeling);
    expect(await hero.innerText()).not.toMatch(/小时|分期|精力/);
    expect(await page.locator('.sleep-chart').count()).toBe(0);
    if (process.env.SHOTS_DIR) await hero.screenshot({path: `${process.env.SHOTS_DIR}/sleep-hero-${width}.png`});
    await inspect.press('Enter');
    const record = page.getByRole('region', { name: '睡眠记录' });
    const chart = record.locator('.sleep-chart');
    await chart.waitFor();
    expect(await record.evaluate(el => el.contains(document.activeElement))).toBe(true);
    const text = await record.innerText();
    expect(text).toContain('前一天 23:00–07:00');
    expect(text).toContain('睡了 6 小时 40 分');
    expect(text).toContain('中途醒来 1 次');
    expect(text).not.toContain('来电叫醒');
    expect(text).toContain('清醒 1 小时');
    expect(text).toContain('这一天共睡 7 小时');
    expect(text).toContain('已睡，未分期 30 分');
    expect(text).toContain('记录缺失 20 分');
    expect(text).toContain('只统计已确认的部分');
    expect(await chart.locator('.sleep-chart__labels span').allTextContents()).toEqual(['清醒', 'REM', '浅睡', '深睡']);
    const ratio = await chart.locator('i[data-stage=W]').evaluate(el => el.clientWidth / el.parentElement!.clientWidth);
    expect(ratio).toBeCloseTo(1 / 8, 2);
    for (const theme of ['light', 'dark']) {
      await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
      await assertNoHorizontalOverflow(page, '睡眠记录 ' + width + theme, ['page']);
      expect(await chart.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
      if (process.env.SHOTS_DIR) await record.screenshot({path: `${process.env.SHOTS_DIR}/sleep-${width}-${theme}.png`});
    }
    if (width === 320) await page.setViewportSize({width, height: 568});
    await chart.locator('summary').press('Enter');
    await assertNoHorizontalOverflow(page, '夜醒经过 ' + width, ['page']);
    expect(await chart.innerText()).toMatch(/02:00–03:00[\s\S]*清醒（来电叫醒），随后又睡着/);
    expect((await record.innerText()).match(/来电叫醒/g)).toHaveLength(1);
    expect(await chart.innerText()).toMatch(/浅睡 N1[\s\S]*浅睡 N2/);
    if (process.env.SHOTS_DIR) await chart.locator('li').filter({ hasText: '来电叫醒' }).screenshot({
      path: `${process.env.SHOTS_DIR}/sleep-wake-${width}.png`,
    });
    await record.getByRole('combobox', { name: '睡眠时段' }).selectOption('nap');
    expect(await record.innerText()).toContain('来电叫醒');
    expect(await record.innerText()).toContain('已睡，未分期 20 分');
    expect(await record.innerText()).not.toMatch(/醒后自述|REM|记录缺失 20 分/);
    await record.getByRole('combobox', { name: '睡眠日期' }).selectOption(earlier.day);
    expect(await record.innerText()).toContain('睡了 15 秒');
    expect(await record.innerText()).toContain('14:00:00–14:00:15');
    expect(await record.innerText()).not.toMatch(/来电|主睡|小睡/);
    await inspect.click();
    expect(await record.innerText()).toContain(main.feeling);
    await page.getByRole('button', { name: '身体设定' }).click();
    await page.getByRole('radio', { name: '关闭', exact: true }).check();
    await assertNoHorizontalOverflow(page, '身体设定 ' + width, ['page']);
  }, TIMEOUT);
}
