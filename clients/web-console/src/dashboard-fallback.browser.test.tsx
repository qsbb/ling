// Vite + Chromium，以旧版后端带有冗长 fallback 的响应验证新视图。
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';
import { layoutReady } from './layout.browser.test-helpers';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const NOW = '2026-11-08T02:30:00Z';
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
  console.warn(`[dashboard-fallback.browser] 跳过：${launchError}`);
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

/** 后端 `FallbackNotice` 两态：这次用没用默认参数。 */
const FALLBACK_USED = {
  upstream: 'schedule',
  used: true,
  state: 'empty',
  source: 'domain_default',
  reason: '今天还没有日程，先按默认每 20 分钟看一次手机',
};

const FALLBACK_NOT_USED = {
  upstream: 'schedule',
  used: false,
  state: 'ready',
  source: 'upstream',
  reason: null,
};

const EMPTY_SECTION = { status: 'empty', as_of: NOW, data: {} };

function dashboard(
  phone: Record<string, unknown>,
  presence: Record<string, unknown> = {},
  media: Record<string, unknown> | null = null,
) {
  return {
    schema_version: 'v1',
    generated_at: NOW,
    timezone: 'Asia/Shanghai',
    timezone_source: 'default',
    sections: {
      activity: { status: 'empty', as_of: NOW },
      affect: { status: 'ok', as_of: NOW, data: { emotion: 'calm', intensity: 0.4 } },
      presence: {
        status: 'ok',
        as_of: NOW,
        data: {
          availability: 'low',
          social_load: 78,
          describe: '你精神一般，回复可以短一点',
          fallback: { ...FALLBACK_NOT_USED, upstream: 'scene' },
          ...presence,
        },
      },
      proactive: { status: 'empty', as_of: NOW, data: { pending_count: 0, delivery_enabled: true } },
      today_outline: { status: 'ok', as_of: NOW, data: { state: 'ready', items: [], display_date: '2026-11-08' } },
      intent_teaser: { status: 'empty', as_of: NOW, data: { horizon_unplanned: true, items: [] } },
      agenda: { status: 'ok', as_of: NOW, data: { plans: [], commitments: [], goals: [] } },
      memories: EMPTY_SECTION,
      timeline: EMPTY_SECTION,
      relationship: { status: 'ok', as_of: NOW, data: { familiarity: 0.4, trust: 0.5 } },
      connectivity: { status: 'ok', as_of: NOW, data: { channels: [], bound_model_roles: ['dialogue.fast'] } },
      phone: { status: phone.state ? 'ok' : 'empty', as_of: NOW, data: phone },
      ...(media ? { media: { status: 'ok', as_of: NOW, data: media } } : {}),
    },
  };
}

function json(body: unknown): { status: number; contentType: string; body: string } {
  return { status: 200, contentType: 'application/json', body: JSON.stringify(body) };
}

/** 打开总览，`/v1/**` 全模拟。 */
async function openDashboard(
  viewport: { width: number; height: number },
  payload: unknown,
  fetchDashboard?: (url: URL) => Promise<unknown>,
): Promise<Page> {
  if (!browser || launchError) throw new Error(launchError ?? '浏览器未启动');
  const context = await browser.newContext({ viewport, reducedMotion: 'reduce' });
  contexts.push(context);
  const page = await context.newPage();
  await page.clock.setFixedTime(new Date(NOW));

  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (!path.startsWith('/v1/')) return route.continue();
    if (path === '/v1/auth/me') {
      return route.fulfill(
        json({ schema_version: 'v1', user: USER, config_revision: 1, test_mode: false, csrf_token: 'csrf' }),
      );
    }
    if (path === '/v1/version') return route.fulfill(json({ current: '0.0.5' }));
    if (path === '/v1/sessions') return route.fulfill(json({ sessions: [] }));
    if (path === '/v1/world/creative') return route.fulfill(json({ drafts: [] }));
    if (path === '/v1/dashboard') return route.fulfill(json(fetchDashboard ? await fetchDashboard(url) : payload));
    return route.fulfill({
      status: 404,
      contentType: 'application/json',
      body: JSON.stringify({ error: { code: 'not_found', message: path } }),
    });
  });

  await page.goto(`${baseUrl}/dashboard`, { waitUntil: 'domcontentloaded' });
  await page.getByRole('button', { name: '查看今天' }).click({ timeout: 20_000 });
  await page.getByTestId('dash-此刻').waitFor();
  await page.waitForFunction(layoutReady, '.dash-board', { timeout: 20_000 });
  return page;
}

async function checkLayout(page: Page) {
  const overflows = await page.evaluate(() => {
    const cards = [...document.querySelectorAll<HTMLElement>('.dw-under .dash-card, .day-now .dash-card, .dw-meta details[open] .dash-card')];
    return {
      document: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      body: document.body.scrollWidth - document.body.clientWidth,
      cards: cards.filter((el) => el.clientWidth === 0 || el.scrollWidth > el.clientWidth + 1)
        .map((el) => el.dataset.testid),
    };
  });
  expect(overflows.document).toBeLessThanOrEqual(1);
  expect(overflows.body).toBeLessThanOrEqual(1);
  expect(overflows.cards).toEqual([]);
}

it('已睡着时仍可进入聊天，交流负担不承诺回复，旧版 resting 不代表在休息', async ctx => {
  if (skip(ctx)) return;
  let presence: Record<string, unknown> = { availability: 'available', social_load: 0, sleep_summary: '已经睡着了。' };
  const page = await openDashboard({ width: 320, height: 800 }, null, async () => dashboard({}, presence));
  const now = page.locator('.day-now');
  await now.getByText('已经睡着了。').waitFor();
  expect(await now.innerText()).toContain('交流负担正常');
  expect(await now.innerText()).not.toContain('可以聊');
  expect(await now.getByRole('button', { name: '去聊天' }).isEnabled()).toBe(true);
  await checkLayout(page);
  if (process.env.SHOTS_DIR) await now.screenshot({path: `${process.env.SHOTS_DIR}/dashboard-asleep-320.png`});
  presence = { availability: 'resting', social_load: 32 };
  await page.getByRole('button', { name: '刷新', exact: true }).click();
  await now.getByText('已经睡着了。').waitFor({ state: 'hidden' });
  await page.getByText('状态详情', { exact: true }).click();
  expect(await page.getByTestId('dash-交流负担').locator('strong').innerText()).toBe('32');
  expect(await page.locator('.dash-board').innerText()).not.toMatch(/可以聊|在休息|交流负担正常|交流负担较重/);
  await checkLayout(page);
}, TIMEOUT);

for (const width of [1440, 375]) {
  const viewport = { width, height: width === 375 ? 667 : 900 };

  it(`${width} 宿舍入口在详情等待时已可阅读，补齐后分别显示空态、无权和故障`, async ctx => {
    if (skip(ctx)) return;
    const { core, details } = JSON.parse(readFileSync('../../tests/fixtures/dashboard-panels.json', 'utf8'));
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    const requests: string[] = [];
    const page = await openDashboard(viewport, core, async url => {
      requests.push(url.search);
      if (url.searchParams.get('scope') === 'details') {
        await pending;
        return details;
      }
      return core;
    });
    const board = page.locator('.dash-board');
    try {
      expect(requests).toEqual(['?scope=core&layout=overview', '?scope=details&layout=overview']);
      expect(await board.getByText('画水彩').isVisible()).toBe(true);
      expect(await board.getByText('给薄荷浇了水').isVisible()).toBe(true);
      expect(await board.getByTestId('dash-今天的安排').innerText()).toContain('正在读取');
      await checkLayout(page);
    } finally {
      release();
    }
    await board.getByText('暂无日程', { exact: true }).waitFor();
    // The compact layout closes the previous disclosure when another one opens.
    expect(await board.getByTestId('dash-渠道与模型').innerText()).toContain('暂时读不到');
    await board.getByText('记忆与关系', { exact: true }).click();
    expect(await board.getByTestId('dash-关系').innerText()).toContain('尚无关系记录');
    expect(await board.getByTestId('dash-最近记住的事').innerText()).toContain('无权查看');
    await checkLayout(page);
  }, TIMEOUT);

  it(`${width}：日程已生成但没有当前时段，手机和场景保持各自的空态`, async (ctx) => {
    if (skip(ctx)) return;
    const page = await openDashboard(viewport, dashboard({
      next_look_interval_minutes: 10,
      fallback: { ...FALLBACK_USED, state: 'ready', reason: 'schedule 状态是 ready，先按默认每 10 分钟看一次手机' },
    }, {
      availability: 'available', social_load: 0, sleep_summary: '昨晚半夜醒过一回，躺了一阵才又睡着。',
      describe_note: '状态正常，可以随时说话',
      scene: { state: 'unknown', expired: true, note: '上一次的场景已经过期' },
      fallback: { upstream: 'scene', used: true, reason: '场景不明，按未知处理' },
    }));
    const main = page.locator('.dash-board');
    const status = main.locator('details').filter({ hasText: '状态详情' });
    expect(await status.getByText('暂无查看记录').isVisible()).toBe(false);
    expect(await main.getByText('暂无当前活动记录').isVisible()).toBe(true);
    expect(await main.locator('.day-now').getByText('交流负担正常').isVisible()).toBe(true);
    expect(await main.locator('.day-now').getByText(/昨晚半夜醒过一回/).isVisible()).toBe(true);
    const load = status.getByTestId('dash-交流负担');
    expect(await load.isVisible()).toBe(false);
    expect(await main.getByText(/日程已生成，接下来暂无安排/).isVisible()).toBe(true);
    expect(await main.innerText()).not.toMatch(/过期|默认|ready|schedule|真实状态|没有登记的日程|未生成大纲|随时说话|更新于/);
    await checkLayout(page);
    await main.getByText(/日程已生成/).scrollIntoViewIfNeeded();
    const schedule = await main.getByText(/日程已生成/).boundingBox();
    expect(schedule).toBeTruthy();
    expect(schedule!.y).toBeGreaterThanOrEqual(0);
    expect(schedule!.y + schedule!.height).toBeLessThanOrEqual(viewport.height);
    await status.locator('summary').click();
    expect(await status.getByText('暂无查看记录').isVisible()).toBe(true);
    expect(await load.isVisible()).toBe(true);
    expect(await load.locator('strong').innerText()).toBe('0');
    expect(await load.getByText('正常', { exact: true }).isVisible()).toBe(true);
    expect(await status.innerText()).not.toMatch(/精力/);
    await checkLayout(page);
    await status.locator('summary').click();
    if (process.env.SHOTS_DIR) {
      await page.locator('.dash').screenshot({ path: `${process.env.SHOTS_DIR}/dashboard-empty-${width}.png` });
    }
    await main.getByRole('button', { name: '查看世界' }).click();
    await page.waitForURL('**/world');
  }, TIMEOUT);

  it(`${width}：当前活动、时间表、意向和已经发生的事各自标明来源与时间`, async (ctx) => {
    if (skip(ctx)) return;
    const base = dashboard({
      state: 'idle', last_looked_at: '2026-11-08T02:10:00Z', next_look_at: '2026-11-08T02:50:00Z',
    }, { availability: 'available', social_load: 12 });
    const section = (data: Record<string, unknown>) => ({ status: 'ok', as_of: NOW, data });
    const page = await openDashboard(viewport, {
      ...base,
      sections: {
        ...base.sections,
        activity: section({ state: 'running', kind: 'reading', origin: 'simulated', place_id: 'home' }),
        agenda: section({plans: [], goals: [], commitments: [
          {commitment_id:'notice', text:'记得带伞', state:'active', duration_minutes:0, due_at:'2026-11-08T08:00:00Z'},
          {commitment_id:'appointment', text:'核对旅行计划', state:'delivered', duration_minutes:120, due_at:'2026-11-08T11:00:00Z'},
        ]}),
        today_outline: section({
          display_date: '2026-11-08', display_timezone: base.timezone, state: 'ready',
          items: [
            { relation: 'now', title: '读完借来的小说', start_at: '2026-11-08T02:00:00Z', end_at: '2026-11-08T03:00:00Z' },
            { relation: 'next', title: '去公园散步', start_at: '2026-11-08T03:10:00Z', end_at: '2026-11-08T03:50:00Z' },
            { relation: 'anchor', title: '一起看电影', start_at: '2026-11-08T11:00:00Z', end_at: '2026-11-08T13:00:00Z' },
          ],
        }),
        intent_teaser: section({ items: [{
          intention_id: 'next-week', title: '去看摄影展', target_start_day: '2026-11-10',
          target_end_day: '2026-11-10', state: 'planned', source_kind: 'user',
        }] }),
        timeline: section({ items: [{
          experience_id: 'morning', summary: '在阳台给薄荷浇了水', origin: 'simulated', occurred_at: '2026-11-08T01:15:00Z',
        }] }),
      },
    });
    const outline = page.getByTestId('dash-今天的安排');
    expect(await page.getByTestId('dash-此刻').innerText()).toMatch(/正在读书[\s\S]*模拟日常/);
    expect(await outline.locator('[data-relation=now]').innerText()).toContain('10:00–11:00');
    expect(await outline.locator('[data-relation=next]').innerText()).toContain('去公园散步');
    expect(await outline.locator('[data-relation=anchor]').innerText()).toContain('已约定');
    expect(await page.getByTestId('dash-未来意向').innerText()).toContain('你提的');
    expect(await page.getByTestId('dash-近期生活').innerText()).toContain('薄荷');
    expect(await outline.innerText()).not.toMatch(/薄荷|暂无安排|暂无其他安排/);
    const reminders = page.getByRole('list', {name:'提醒与约定'});
    expect(await reminders.innerText()).toContain('仅提醒 · 已安排');
    expect(await reminders.innerText()).toContain('预留 120 分钟 · 提醒已送达，履约待核实');
    await checkLayout(page);
    if (process.env.SHOTS_DIR) {
      await page.locator('.dash').screenshot({ path: `${process.env.SHOTS_DIR}/dashboard-active-${width}.png` });
    }
  }, TIMEOUT);

  it(`${width}：有上次查看和下次考虑时间，显示有效的模拟场景`, async (ctx) => {
    if (skip(ctx)) return;
    const page = await openDashboard(viewport, dashboard({
      state: 'idle', last_looked_at: '2026-11-08T02:10:00Z', next_look_at: '2026-11-08T02:50:00Z',
      last_device: 'computer', fallback: FALLBACK_NOT_USED,
      expected_devices: {
        phone: { available: true, in_use: false, notices: true },
        computer: { available: false, in_use: true, notices: false },
      },
    }, { scene: { state: 'chat', expired: false, origin: 'simulated' } }));
    const main = page.locator('.dash-board');
    expect(await main.getByText('正在聊天').isVisible()).toBe(true);
    expect(await main.getByText('模拟日常').isVisible()).toBe(true);
    await main.getByText('状态详情').click();
    expect(await main.getByText(/上次查看 .*:10/).isVisible()).toBe(true);
    expect(await main.getByText(/下次考虑查看 .*:50/).isVisible()).toBe(true);
    expect(await main.innerText()).not.toMatch(/默认|暂无查看记录|暂无当前活动记录/);
    const card = main.getByTestId('dash-消息查看');
    expect(await card.innerText()).toContain('本段预期');
    expect(await card.innerText()).toContain('电脑 在用，不便查看，察觉不到提醒');
    expect(await card.innerText()).toContain('手机 未在用，方便查看，能察觉提醒');
    expect(await card.innerText()).toMatch(/上次查看 .*:10 · 电脑/);
    for (const theme of ['light', 'dark']) {
      await page.evaluate((value) => { document.documentElement.dataset.theme = value; }, theme);
      await checkLayout(page);
      if (process.env.SHOTS_DIR) await card.screenshot({
        path: process.env.SHOTS_DIR + '/notification-' + width + '-' + theme + '.png',
      });
    }
  }, TIMEOUT);
}

/**
 * 「正在忙什么」在真浏览器里：1440 与 375 都要真的出现在页面上，
 * 且不把页面撑出横向滚动。
 *
 * 为什么不只做 SSR 断言：这块是新增卡片，宽度与换行只有真排版才知道。
 * 「她正在看视频」这类短句在 375 下换行后如果卡片没有弹性约束，最容易撑破。
 */
describe('正在忙什么：真浏览器渲染', () => {
  it('1440：自己的会话 → 说出在看什么，且无横向溢出', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openDashboard(
      { width: 1440, height: 900 },
      dashboard({ state: 'idle' }, {}, {
        kind: 'video_watch',
        started_at: '2026-11-08T02:12:00Z',
        in_my_session: true,
      }),
    );
    const title = page.getByText('正在忙什么').first();
    await title.waitFor({ timeout: 10_000 });
    expect(await title.isVisible()).toBe(true);
    const body = page.getByText('正在看视频').first();
    expect(await body.isVisible()).toBe(true);

    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    await page.close();
  }, 60_000);

  it('375：别人的会话只说"正忙着"，且无横向溢出', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openDashboard(
      { width: 375, height: 812 },
      dashboard({ state: 'idle' }, {}, {
        kind: 'bilibili_feed',
        started_at: '2026-11-08T02:12:00Z',
        in_my_session: false,
      }),
    );
    const text = page.getByText('正忙着看东西').first();
    await text.waitFor({ timeout: 10_000 });
    expect(await text.isVisible()).toBe(true);
    // 「刷视频」是别人会话里的细节，这一侧不该出现
    expect(await page.getByText('正在刷视频').count()).toBe(0);

    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    await page.close();
  }, 60_000);
});
