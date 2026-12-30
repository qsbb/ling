/**
 * Windows 桌面任务页的**真实浏览器**验证（真 Vite 开发服务器 + 真 Chromium）。
 *
 * 为什么需要这一层：SSR 能证明"画了什么"，但证明不了这一页真正的三个失败面——
 *
 * 1. **排版**：403 字符数最多的那一段提示在 390 宽下会不会把卡片撑破；
 *    令牌是 43 个不换行的字符，最容易横向溢出。
 * 2. **交互真的接上了**：点「提交」发的 `request_id` 是不是 UUID v4、
 *    第二次失败重试时**还是同一个**编号（这条只能在真实浏览器里看请求）。
 * 3. **离开页面**：轮询必须停，且不再有迟到请求把状态写回来。
 *
 * `/v1/**` 全部由 `page.route` 模拟（不碰真后端、不写库）；形状取自
 * `contracts/desktop.py`。没有浏览器时标 skipped，不静默 passed。
 */
import { fileURLToPath } from 'node:url';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import { chromium, type Browser, type BrowserContext, type Page, type Request } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';
import { DESKTOP_POLL_MS } from './desktop';
import { layoutReady } from './layout.browser.test-helpers';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const NOW = '2026-11-24T01:00:00Z';
const TIMEOUT = 60_000;
const UUID4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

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
    if (!address || typeof address === 'string') throw new Error('Vite 没有给出可用的监听地址');
    baseUrl = `http://127.0.0.1:${address.port}`;
    browser = await chromium.launch();
  } catch (error) {
    if (!(error instanceof Error) || !error.message.includes("Executable doesn't exist") || process.env.CI) throw error;
    launchError = error.message;
  }
}, 120_000);

afterEach(async () => {
  while (contexts.length > 0) await contexts.pop()?.close();
});

afterAll(async () => {
  await browser?.close();
  await server?.close();
});

function skip(ctx: { skip: () => void }): boolean {
  if (!launchError) return false;
  console.warn(`[desktop.browser] 跳过：${launchError}`);
  ctx.skip();
  return true;
}

/* -------------------------------------------------------------- 载荷 */

const USER = {
  id: 'user-owner',
  username: 'ling',
  role: 'owner',
  subject_id: 'subject-owner',
  display_name: 'Ling',
  must_change_password: false,
};

function task(overrides: Record<string, unknown> = {}) {
  return {
    id: '11111111-1111-4111-8111-111111111111',
    kind: 'notepad_write',
    text: '第一行\n  两个空格  😀',
    state: 'queued',
    step: null,
    reason: null,
    created_at: NOW,
    started_at: null,
    finished_at: null,
    source: 'manual',
    source_segment_id: null,
    ...overrides,
  };
}

interface Scenario {
  path?: string;
  controlClock?: boolean;
  firstFetchFails?: boolean;
  attention?: () => boolean;
  computer?: (req: Request) => { status: number; body?: string; contentType?: string };
  status?: Record<string, unknown>;
  grant?: Record<string, unknown> | null;
  /** 第一次 POST /tasks 返回什么（用来造"送到一半断了"）。 */
  submitResponses?: Array<{ status: number; body: unknown }>;
}

function statusBody(overrides: Record<string, unknown> = {}) {
  return {
    device: { name: '客厅 Windows', state: 'ready', last_seen_at: NOW },
    paused: false,
    tasks: [],
    ...overrides,
  };
}

function json(body: unknown, status = 200) {
  return { status, contentType: 'application/json', body: JSON.stringify(body) };
}

interface Harness {
  page: Page;
  requests: Request[];
  pollCount: () => number;
}

async function openDesktop(
  viewport: { width: number; height: number },
  scenario: Scenario = {},
  users: typeof USER = USER,
): Promise<Harness> {
  if (!browser || launchError) throw new Error(launchError ?? '浏览器未启动');
  const context = await browser.newContext({ viewport, reducedMotion: 'reduce' });
  contexts.push(context);
  const page = await context.newPage();
  if (scenario.controlClock) await page.clock.install();
  const requests: Request[] = [];
  let polls = 0;
  let failSummary = !!scenario.firstFetchFails;
  let submitIndex = 0;
  let tasks = (scenario.status?.tasks as unknown[] | undefined) ?? [];

  page.on('request', (request) => {
    if (new URL(request.url()).pathname.startsWith('/v1/desktop')) requests.push(request);
  });

  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (!path.startsWith('/v1/')) return route.continue();
    const method = route.request().method();

    if (path === '/v1/auth/me') return route.fulfill(json({ schema_version: 'v1', user: users, config_revision: 1, test_mode: false, csrf_token: 'csrf' }));
    if (path === '/v1/version') return route.fulfill(json({ current: '0.0.15' }));
    if (path === '/v1/sessions') return route.fulfill(json({ sessions: [] }));

    if (path === '/v1/desktop/computer/attention' && method === 'GET') {
      return route.fulfill(json(scenario.attention?.() ?? false));
    }
    if (scenario.computer && path.startsWith('/v1/desktop/computer')) return route.fulfill(scenario.computer(route.request()));
    if (path === '/v1/desktop' && method === 'GET') {
      polls += 1;
      if (failSummary) return route.fulfill(json({}, 503));
      return route.fulfill(json(statusBody({ ...scenario.status, tasks })));
    }
    if (path === '/v1/desktop/autonomy' && method === 'GET') {
      return route.fulfill(json({ grant: scenario.grant ?? null }));
    }
    if (path === '/v1/desktop/tasks' && method === 'POST') {
      const planned = scenario.submitResponses?.[submitIndex];
      submitIndex += 1;
      if (planned && planned.status >= 400) {
        return route.fulfill(json(planned.body, planned.status));
      }
      const body = route.request().postDataJSON() as { request_id: string; text: string };
      const created = task({ id: body.request_id, text: body.text });
      tasks = [created, ...tasks];
      return route.fulfill(json(created, 201));
    }
    if (path === '/v1/desktop/pair' && method === 'PUT') {
      // 43 字符的 base64url，与后端 `new_token()` 同形：这是页面上最长的不可断行内容。
      return route.fulfill(
        json({ token: 'AbCdEfGhIjKlMnOpQrStUvWxYz0123456789ABCDEFG' }),
      );
    }
    const cancelMatch = /^\/v1\/desktop\/tasks\/([^/]+)\/cancel$/.exec(path);
    if (cancelMatch && method === 'POST') {
      const id = decodeURIComponent(cancelMatch[1]!);
      tasks = tasks.map((item) => {
        const row = item as Record<string, unknown>;
        // 只有还在途的才变成 cancelled；已结束的原样返回（与后端一致）。
        if (row.id === id && (row.state === 'queued' || row.state === 'running')) {
          return { ...row, state: 'cancelled', reason: 'owner_cancelled', finished_at: NOW };
        }
        return row;
      });
      return route.fulfill(json(tasks.find((item) => (item as Record<string, unknown>).id === id)));
    }
    if (path === '/v1/desktop/control' && method === 'PUT') {
      const body = route.request().postDataJSON() as { paused: boolean };
      return route.fulfill(json(statusBody({ ...scenario.status, paused: body.paused, tasks })));
    }
    return route.fulfill(json({ error: { code: 'not_found', message: path, retriable: false, detail: null } }, 404));
  });

  await page.goto(baseUrl + (scenario.path || '/desktop'), { waitUntil: 'domcontentloaded' });
  if (scenario.firstFetchFails) {
    const retry = page.getByTestId('desktop-load-error').getByRole('button');
    await retry.waitFor({ timeout: 10_000 });
    failSummary = false;
    await retry.click();
  }
  const screen = '[data-testid="desktop-page"], [data-testid="desktop-forbidden"]';
  await page.locator(screen).first().waitFor({ timeout: 20_000 });
  await page.waitForFunction(layoutReady, screen, { timeout: 20_000 });
  return { page, requests, pollCount: () => polls };
}

async function overflowOf(page: Page): Promise<{ doc: number; offenders: string[] }> {
  return page.evaluate(() => {
    const doc = document.documentElement.scrollWidth - window.innerWidth;
    const offenders: string[] = [];
    for (const element of Array.from(document.querySelectorAll('body *'))) {
      const rect = element.getBoundingClientRect();
      if (rect.width === 0) continue;
      if (rect.right > window.innerWidth + 1) {
        offenders.push(`${element.tagName.toLowerCase()}.${element.className}`.slice(0, 80));
      }
    }
    return { doc, offenders: offenders.slice(0, 5) };
  });
}

/* -------------------------------------------------------------- 用例 */

describe('Windows 桌面任务（真实浏览器）', () => {
  it('1440 与 390 都不横向溢出；令牌那串 43 个不换行字符不会撑破卡片', async (ctx) => {
    if (skip(ctx)) return;
    for (const viewport of [{ width: 1440, height: 1000 }, { width: 390, height: 844 }]) {
      const { page } = await openDesktop(viewport, {
        // 从未配对开始：这时页面才有名字输入框（已配对时它藏在「重新配对」后面）。
        status: { device: null, paused: true, tasks: [] },
      });
      // 配对，拿到令牌面板（最长的不可断行内容就在这里）
      await page.fill('[data-testid="desktop-name"]', '客厅 Windows');
      await page.click('[data-testid="desktop-pair-submit"]');
      const token = page.getByTestId('desktop-token-value');
      await token.waitFor({ timeout: TIMEOUT });
      const mode = page.getByLabel('启动方式');
      const command = page.getByTestId('desktop-command');
      expect(await command.count()).toBe(1);
      expect(await command.innerText()).not.toContain('--computer');
      await mode.selectOption('window');
      await page.getByLabel('支持画面操作').check();
      const guide = page.getByLabel('副本引导');
      expect(await guide.inputValue()).toBe('');
      await guide.selectOption('png');
      expect(await command.innerText()).toContain('--guided-export png');
      await page.getByText(/请只在应用中打开副本/).waitFor();
      await page.getByText(/还可在本机指定改动区域/).waitFor();
      expect(await command.innerText()).toContain('".[computer-use]"');
      expect(await command.innerText()).toContain('--computer window --pixels');
      expect(await command.innerText()).not.toContain(await token.innerText());
      await mode.selectOption('field');
      expect(await guide.count()).toBe(0);
      expect(await command.innerText()).toMatch(/--computer field$/);
      await mode.selectOption('desktop');
      expect(await command.innerText()).toContain('--computer desktop --pixels');
      await guide.selectOption('json');
      expect(await page.getByText(/还可在本机指定改动区域/).count()).toBe(0);
      expect(await command.innerText()).toMatch(/--guided-export json$/);
      const overflow = await overflowOf(page);
      expect(overflow.doc, `${viewport.width}px 横向溢出：${overflow.offenders.join(', ')}`).toBeLessThanOrEqual(1);
    }
  }, TIMEOUT);

  it('在途时提交被禁用并给出明确反馈；成功后输入框清空', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDesktop({ width: 1440, height: 1000 }, {
      status: { tasks: [task({ state: 'running', step: 'opened' })] },
    });
    expect(await page.locator('[data-testid="desktop-submit-button"]').isDisabled()).toBe(true);
    expect(await page.locator('[data-testid="desktop-submit-blocked"]').innerText()).toContain('上一条还在等待或执行');
    // 在途任务有"取消这条任务"
    expect(await page.locator('[data-testid="desktop-cancel-active"]').count()).toBe(1);
  }, TIMEOUT);

  it('提交用 UUID v4；失败后用**同一个**编号重试（新提交才换号）', async (ctx) => {
    if (skip(ctx)) return;
    const { page, requests } = await openDesktop({ width: 1440, height: 1000 }, {
      // 第一次 500（比如网关断了），第二次成功
      submitResponses: [
        { status: 500, body: { error: { code: 'internal', message: '网关错误', retriable: true, detail: null } } },
      ],
    });
    const posts = () => requests.filter((r) => r.method() === 'POST' && new URL(r.url()).pathname === '/v1/desktop/tasks');
    await page.getByRole('textbox', { name: '写一段测试文本' }).fill('第一次会失败的一段 😀');
    await page.click('[data-testid="desktop-submit-button"]');
    await page.locator('[data-testid="desktop-submit-retry"]').waitFor({ timeout: 15000 });
    const first = posts()[0]!.postDataJSON() as { request_id: string; text: string };
    expect(first.request_id).toMatch(UUID4);
    expect(first.text, '前端不能 trim / 折叠空格').toBe('第一次会失败的一段 😀');

    // 重试：同一个编号、同一段文字
    await page.click('[data-testid="desktop-submit-retry"] button');
    await page.waitForFunction(() => document.querySelectorAll('[data-testid="desktop-task"]').length > 0, undefined, { timeout: 15000 });
    const all = posts().map((r) => r.postDataJSON() as { request_id: string; text: string });
    expect(all).toHaveLength(2);
    expect(all[1]!.request_id, '重试沿用同一个编号（后端靠它幂等）').toBe(all[0]!.request_id);
    expect(all[1]!.text).toBe(all[0]!.text);

    // 成功之后输入框清空，任务出现在列表里
    await expect(page.locator('[data-testid="desktop-note"]').inputValue()).resolves.toBe('');

    // 新提交 = 新编号。先取消上一条：这个模拟里任务一直是 queued，
    // 而"一个任务在途时其它提交被挡住"是产品的正确行为（另一条用例在验它）。
    await page.click('[data-testid="desktop-cancel-active"]');
    await page.waitForFunction(
      () => !(document.querySelector('[data-testid="desktop-submit-button"]') as HTMLButtonElement | null)?.disabled,
      undefined,
      { timeout: TIMEOUT },
    );
    await page.fill('[data-testid="desktop-note"]', '第二段');
    const [submitted] = await Promise.all([
      page.waitForRequest((r) => r.method() === 'POST' && new URL(r.url()).pathname === '/v1/desktop/tasks'),
      page.getByTestId('desktop-submit-button').click(),
    ]);
    const third = submitted.postDataJSON();
    expect(third.text).toBe('第二段');
    expect(third.request_id).toMatch(UUID4);
    expect(third.request_id).not.toBe(all[0]!.request_id);
  }, TIMEOUT);

  it('离开页面后轮询停止：不再有 /v1/desktop 请求', async (ctx) => {
    if (skip(ctx)) return;
    const { page, pollCount } = await openDesktop({ width: 1440, height: 1000 }, { controlClock: true });
    const before = pollCount();
    const [next] = await Promise.all([
      page.waitForResponse((r) => new URL(r.url()).pathname === '/v1/desktop' && r.request().method() === 'GET'),
      page.clock.fastForward(DESKTOP_POLL_MS),
    ]);
    expect(next.ok()).toBe(true);
    expect(pollCount()).toBeGreaterThan(before);

    // 走应用内导航，保留同一个文档和计时器，才能发现组件卸载时漏掉的轮询。
    await page.getByTestId('sidenav').getByTestId('nav-dashboard').click();
    await page.getByTestId('desktop-page').waitFor({ state: 'detached' });
    const afterLeaving = pollCount();
    await page.clock.fastForward(DESKTOP_POLL_MS * 2);
    expect(pollCount(), '离开页面后还有轮询在跑').toBe(afterLeaving);
  }, TIMEOUT);

  it('成员看到的是明确的"只对所有者开放"，不是 404', async (ctx) => {
    if (skip(ctx)) return;
    const { page, requests } = await openDesktop({ width: 1440, height: 900 }, {}, { ...USER, role: 'member' });
    const forbidden = page.locator('[data-testid="desktop-forbidden"]');
    await forbidden.waitFor({ timeout: TIMEOUT });
    expect(await forbidden.innerText()).toContain('只对所有者开放');
    expect(await page.locator('[data-testid="unknown-route"]').count(), '权限不足不该显示成"地址不存在"').toBe(0);
    await page.getByTestId('nav-apps').click();
    await page.locator('.dorm-drawer [data-app="qq"]').waitFor();
    expect(await page.locator('.dorm-drawer [data-app="desktop"]').count()).toBe(0);
    expect(requests).toHaveLength(0);
  }, TIMEOUT);

  it('授权 pending 时，任务列表与授权结果分得开（queued ≠ 已写入）', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDesktop({ width: 1440, height: 1200 }, {
      status: {
        tasks: [task({ id: '22222222-2222-4222-8222-222222222222', state: 'queued', source: 'life' })],
      },
      grant: {
        request_id: '33333333-3333-4333-8333-333333333333',
        text: '今天想写三行',
        start_at: '2026-11-24T01:00:00Z',
        end_at: '2026-11-24T02:00:00Z',
        decision: 'queued',
        task_id: '22222222-2222-4222-8222-222222222222',
      },
    });
    expect(await page.locator('[data-testid="desktop-grant-decision"]').innerText()).toBe('已入队，等伴生端领取');
    expect(await page.locator('[data-testid="desktop-grant-current"]').innerText()).toContain('不等于');
    // 同一张屏幕里，任务那一条说的是"等待伴生端领取"，不是"已写入"
    const taskText = await page.locator('[data-testid="desktop-task-outcome"]').first().innerText();
    expect(taskText).toContain('等待伴生端领取');
    expect(taskText).not.toContain('已写入');
    // 它标着「来自授权」，能对上号。在途任务会同时出现在「这一步」与「最近任务」：
    // 后者是紧凑复现（只留状态与去向），所以这里断"至少一处且每处都带标记"。
    const tags = await page.locator('[data-testid="desktop-task-source-life"]').count();
    const rows = await page.locator('[data-testid="desktop-task"]').count();
    expect(tags).toBeGreaterThanOrEqual(1);
    expect(tags).toBe(rows);
  }, TIMEOUT);

  it('窄屏 390：主要操作可达，且按钮不小于 40px', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDesktop({ width: 390, height: 844 });
    const box = await page.locator('[data-testid="desktop-submit-button"]').boundingBox();
    expect(box?.height ?? 0).toBeGreaterThanOrEqual(40);
    // 暂停开关也在首屏可达
    expect(await page.locator('[data-testid="desktop-pause"]').isVisible()).toBe(true);
    const overflow = await overflowOf(page);
    expect(overflow.doc).toBeLessThanOrEqual(1);
  }, TIMEOUT);
});

describe('电脑操作与配对页', () => {
  it('配对页只读取设备摘要，暂停也不会取得任务或授权', async ctx => {
    if (skip(ctx)) return;
    const { page, requests } = await openDesktop({ width: 390, height: 844 }, {
      path: '/extensions?tab=devices', firstFetchFails: true,
    });
    await page.getByTestId('desktop-pause').click();
    await page.getByTestId('desktop-resume').waitFor();
    await page.getByTestId('desktop-refresh').click();
    expect(requests.filter(req => new URL(req.url()).pathname === '/v1/desktop').length).toBeGreaterThanOrEqual(2);
    for (const req of requests) {
      const url = new URL(req.url());
      if (url.pathname === '/v1/desktop/computer/attention') {
        expect(req.method()).toBe('GET');
        expect(url.search).toBe('');
        continue;
      }
      expect(['/v1/desktop', '/v1/desktop/control']).toContain(url.pathname);
      expect(url.searchParams.get('device_only')).toBe('true');
    }
    expect(await page.getByTestId('desktop-computer').count()).toBe(0);
    expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
  }, TIMEOUT);

  it('手机确认按完整窗口显示拖动路径，缺少窗口尺寸时只给图像坐标', async ctx => {
    if (skip(ctx)) return;
    const scope = { scope_ref: 'canvas', kind: 'window', label: '渡口图',
      actions: ['drag', 'scroll'], pixels: true, verify_copy: false };
    const grant = { id: 'grant_a', revision: 1, scope, purposes: ['manual'], mode: 'operate',
      pixels: true, confirm_input: true, expires_at: null, available: true, reason: '' };
    const run = { state: 'waiting', source: 'manual', scope: scope.label, check: 'review',
      grant_id: grant.id, revision: 4, seq: 2, reason: 'input', outcome: '',
      summary: '已读取获准范围内的界面', created_at: NOW, updated_at: NOW };
    const pointer = { width: 1280, height: 720, points: [{x:0,y:5},{x:488,y:307},{x:1229,y:719}] };
    const { page } = await openDesktop({ width: 390, height: 844 }, {
      path: '/desktop?tab=computer',
      status: { device: { name: '演练电脑', state: 'ready', last_seen_at: NOW, notepad_ready: false } },
      computer: () => json({ connected: true, ready: true, taken: false, paused: false, scope,
        action_model: {key:'a', label:'动作'}, vision_model: {key:'b', label:'视觉'}, grants: [grant],
        runs: [
          { ...run, id: 'line', goal: '连接两岸', decision: { kind: 'input', id: 'p', action: 'drag',
            target: scope.label, detail: '(0, 5) → (1229, 719) · 窗口 1280 × 720', pointer } },
          { ...run, id: 'read', goal: '下滚地图', decision: { kind: 'input', id: 'q', action: 'scroll',
            target: scope.label, detail: '(23, 17) -1 格 · 图像 400 × 300' } },
        ] }),
    });
    const area = page.getByTestId('computer-use');
    const path = area.getByRole('img', { name: '窗口内拖动路径' });
    await path.waitFor();
    expect(await path.getAttribute('viewBox')).toBe('0 0 1280 720');
    expect(await path.locator('polyline').getAttribute('points')).toBe('0.5,5.5 488.5,307.5 1229.5,719.5');
    expect(await path.locator('circle').count()).toBe(2);
    await area.getByText('第 3 步 · 拖动').waitFor();
    const legacy = area.getByRole('article').filter({hasText: '下滚地图'});
    expect(await legacy.innerText()).toContain('图像 400 × 300');
    expect(await legacy.getByRole('img').count()).toBe(0);
    expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
  }, TIMEOUT);

  for (const width of [1440, 390]) {
    it('窗口可选持续事项，总览隐藏委托原文，单项才可核对，宽度 ' + width, async ctx => {
      if (skip(ctx)) return;
      const scope = { scope_ref:'map', kind:'window', label:'地图编辑', actions:['set_value'], pixels:false };
      const changes: Record<string, unknown>[] = [];
      const { page } = await openDesktop({width,height:900}, {
        path:'/desktop?tab=computer',
        status:{device:{name:'演练电脑',state:'ready',last_seen_at:NOW,notepad_ready:false}},
        attention: () => changes.length === 1,
        computer:req => {
          if (req.method() !== 'GET') {
            changes.push(req.postDataJSON());
            return json({id:'permit',revision:1});
          }
          const focus = new URL(req.url()).searchParams.get('focus') === 'one';
          return json({connected:true,ready:true,taken:false,paused:false,scope,
            grants:changes.length ? [{id:'permit',scope,revision:1,purposes:['work'],mode:'operate',available:true}] : [],
            runs:changes.length === 1 ? [{id:'one',goal:focus?'标出西岸':'事项委托',source:'work',
              state:'waiting',check:'review',scope:scope.label,grant_id:'permit',revision:3,seq:1,reason:'input',
              summary:'等待确认',created_at:NOW,updated_at:NOW,
              decision:focus?{id:'q',kind:'input',action:'set_value',target:'标注名称',text:'月光渡口'}:null}] : [],
            action_model:{key:'m',label:'动作'},vision_model:null});
        },
      });
      const area = page.getByTestId('computer-use');
      const press = (name:string) => area.getByRole('button',{name,exact:true}).click();
      await press('设置授权');
      await area.getByLabel('允许的操作').selectOption('operate');
      await area.getByLabel('手动任务').uncheck();
      await area.getByLabel('持续事项').check();
      await area.getByText(/由你批准交给电脑模型的目标/).waitFor();
      await press('确认授权');
      await area.getByText('事项委托').waitFor();
      expect(changes[0]).toMatchObject({mode:'operate',purposes:['work'],confirm_input:true});
      expect(await area.getByText('月光渡口').count()).toBe(0);
      expect(await area.getByText('允许这一步').count()).toBe(0);
      const apps = page.getByTestId('nav-apps');
      if (width === 390) await page.getByTestId('nav-open').click();
      await expect.poll(() => apps.getAttribute('aria-description')).toBe('桌面待确认');
      await apps.click();
      const desktop = page.locator('.dorm-drawer [data-app="desktop"]');
      await desktop.getByText('待确认').waitFor();
      expect(await page.getByText('月光渡口').count()).toBe(0);
      await desktop.click();
      await page.waitForURL('**/desktop?tab=computer');
      await page.getByTestId('desktop-computer').filter({ hasText: '待确认' }).waitFor();
      await press('查看本次委托');
      await area.getByText('标出西岸').waitFor();
      await area.getByText('月光渡口').waitFor();
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      await press('允许这一步');
      await expect.poll(() => changes[1]).toMatchObject({kind:'approve',expected_revision:3,decision_id:'q'});
      await area.getByText('月光渡口').waitFor({state:'hidden'});
      if (width === 390) await page.getByTestId('nav-open').click();
      await expect.poll(() => apps.getAttribute('aria-description')).toBeNull();
    }, TIMEOUT);

    it('按需查看两页的原文与判断，验收后清除，宽度 ' + width, async ctx => {
      if (skip(ctx)) return;
      const scope = { scope_ref:'tables', kind:'window', label:'两岸时间表', actions:['invoke'], pixels:false };
      const changes: Record<string, unknown>[] = [];
      const quote = '西岸首班 08:05 · <strong>现场文字</strong>' + '渡'.repeat(160);
      const previousField = width === 390 ? 'value' : 'name';
      const { page } = await openDesktop({width,height:900}, {
        path:'/desktop?tab=computer',
        status:{device:{name:'演练电脑',state:'ready',last_seen_at:NOW,notepad_ready:false}},
        computer:req => {
          if (req.method() !== 'GET') {
            changes.push(req.postDataJSON());
            return json({id:'notice',revision:3});
          }
          const focus = new URL(req.url()).searchParams.get('focus') === 'notice';
          const waiting = changes.length === 1;
          return json({connected:true,ready:true,taken:false,paused:false,scope,
            grants:[{id:'permit',scope,revision:1,purposes:['manual'],mode:'operate',available:true}],
            runs:changes.length ? [{id:'notice',goal:'比较两岸',goal_rev:1,source:'manual',check:'review',
              review_sources:true,scope:scope.label,grant_id:'permit',revision:3,seq:1,
              state:waiting?'waiting':'ended',reason:waiting?'review':'reviewed',outcome:waiting?'':'achieved',
              summary:waiting?'已观察到目标控件变化':'本人已核对',created_at:NOW,updated_at:NOW,
              decision:waiting && focus?{id:'reading',kind:'review',target:scope.label,
                report:{conclusion:'西岸早一些',sources:[
                  {step:'previous',field:previousField,text:'东岸首班 08:40',received_at:'2026-11-24T00:59:45Z',truncated:true},
                  {step:'current',field:'value',text:quote,received_at:NOW,truncated:false},
                ]}}:null}] : [],
            action_model:{key:'m',label:'动作'},vision_model:null});
        },
      });
      const area = page.getByTestId('computer-use');
      const press = (name:string) => area.getByRole('button',{name,exact:true}).click();
      const option = area.getByLabel('验收时附上界面原文和判断');
      await option.waitFor();
      expect(await option.isChecked()).toBe(false);
      expect(await area.getByText(/对照上一步的控件名称和只读文档正文/).count()).toBe(0);
      await option.check();
      expect(await area.getByText(/对照上一步的控件名称和只读文档正文/).isVisible()).toBe(true);
      await area.getByLabel('如何核实').selectOption('explore');
      expect(await option.count()).toBe(0);
      await area.getByLabel('如何核实').selectOption('review');
      expect(await option.isChecked()).toBe(false);
      await option.check();
      await area.getByLabel('目标',{exact:true}).fill('比较两岸');
      await press('开始任务');
      await area.getByText('查看验收依据').waitFor();
      expect(changes[0]).toMatchObject({check:'review',review_sources:true});
      expect(await area.getByText('西岸早一些').count()).toBe(0);
      expect(await area.getByText('我已验收').count()).toBe(0);
      expect(await option.isChecked()).toBe(false);
      await press('查看验收依据');
      const report = area.getByRole('region',{name:'验收依据'});
      await report.getByText('西岸早一些').waitFor();
      const before = previousField === 'value' ? '控件值' : '控件名称';
      expect(await report.getByText('上一步操作前 · ' + before).isVisible()).toBe(true);
      expect(await report.getByText('本次读到 · 控件值').isVisible()).toBe(true);
      expect(await report.locator('dd').allTextContents()).toEqual(['东岸首班 08:40',quote]);
      expect(await report.locator('time').first().getAttribute('datetime')).toBe('2026-11-24T00:59:45Z');
      expect(await report.locator('time').last().getAttribute('datetime')).toBe(NOW);
      expect(await report.getByText(/未读全控件或文字/).isVisible()).toBe(true);
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      await press('我已验收');
      await area.getByText('本人已核对').waitFor();
      expect(changes[1]).toMatchObject({kind:'approve',expected_revision:3,decision_id:'reading'});
      expect(await report.count()).toBe(0);
      expect(await area.getByText('东岸首班 08:40').count()).toBe(0);
    }, TIMEOUT);

    it('停止后等设备回报，断线保留未确认状态，宽度 ' + width, async ctx => {
      if (skip(ctx)) return;
      const scope = { scope_ref:'selected', kind:'window', label:'演练公告', actions:['invoke'], pixels:false };
      const grant = { id:'g', revision:1, scope, purposes:['manual'], mode:'operate',
        pixels:false, confirm_input:true, expires_at:null, available:true, reason:'' };
      const base = { id:'one', goal:'核对路线', check:'explore', source:'manual', grant_id:'g',
        goal_rev:1, scope:scope.label, revision:2, summary:'已读取获准范围内的界面', seq:0,
        state:'running', reason:'', outcome:'', decision:null, created_at:NOW, updated_at:NOW };
      let run: Record<string, unknown> = base;
      const { page } = await openDesktop({ width, height:900 }, {
        path:'/desktop?tab=computer',
        status:{device:{name:'演练电脑',state:'ready',last_seen_at:NOW,notepad_ready:false}},
        computer:req => {
          if (req.method() === 'GET') return json({ connected:true, ready:true, taken:false, paused:false,
            scope, grants:[grant], runs:[run], action_model:{key:'m',label:'动作'}, vision_model:null });
          expect(req.postDataJSON()).toMatchObject({kind:'stop',expected_revision:2});
          run = { ...base, state:'ended', outcome:'incomplete', reason:'stopped', revision:3, release:'pending' };
          return json(run);
        },
      });
      const area = page.getByTestId('computer-use');
      const active = area.getByLabel('当前电脑任务');
      const history = area.getByLabel('电脑使用历史');
      await active.getByRole('button',{name:'停止任务'}).click();
      await active.getByText('等电脑退出本次操作').waitFor();
      await active.getByText(/已经发出的输入可能生效/).waitFor();
      expect(await active.getByRole('button').count()).toBe(0);
      expect(await area.getByText('已停止。').count()).toBe(0);
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      run = { ...run, release:'unconfirmed' };
      await history.getByText('本机退出情况未确认').waitFor();
      await history.getByText(/请在原电脑核对/).waitFor();
      expect(await area.getByText('已停止。').count()).toBe(0);
      expect(await active.count()).toBe(0);
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      run = { ...run, id:'two', goal:'核对另一条路线', release:null };
      await history.getByText('已停止。').waitFor();
      expect(await history.getByText(/未确认/).count()).toBe(0);
    }, TIMEOUT);

    it('在原授权管理选留的观察，清除后核对关联操作，宽度 ' + width, async ctx => {
      if (skip(ctx)) return;
      const scope = { scope_ref:'selected', kind:'window', label:'路线图', actions:['invoke'], pixels:false };
      const until = new Date(Date.now() + 86400000).toISOString();
      const grant = { id:'g', revision:1, scope, purposes:['life'], mode:'read',
        pixels:false, confirm_input:false, expires_at:null, remember_until:until, available:false, reason:'offline' };
      const deleted: string[] = [];
      let requests = 0;
      const { page } = await openDesktop({ width, height:900 }, {
        path:'/desktop?tab=computer',
        status:{device:{name:'演练电脑', state:'offline', last_seen_at:NOW, notepad_ready:false}},
        computer:req => {
          const url = new URL(req.url());
          if (url.pathname.endsWith('/readings')) {
            requests++;
            return json(deleted.length ? [] : ['child','root'].map((id,i) => ({
              id, recorded_at:new Date(Date.now() - i*60000).toISOString(), expires_at:until,
            })));
          }
          if (req.method() === 'DELETE') {
            deleted.push(url.pathname);
            return json({removed:2, stopped:1, awaiting_receipt:true});
          }
          return json({connected:false, ready:false, taken:false, paused:false,
            grants:[grant], runs:[], scope:null, reading_days:10, action_model:{key:'m',label:'动作'}, vision_model:null });
        },
      });
      const area = page.getByTestId('computer-use');
      const button = area.getByRole('button',{name:'管理自用观察'});
      await button.waitFor();
      expect(requests).toBe(0);
      await button.click();
      const list = area.getByRole('region',{name:'自用观察记录'});
      const remove = list.getByRole('button',{name:'清除这条'});
      await remove.last().click();
      expect(await list.getByText(/本机文件和授权保留/).isVisible()).toBe(true);
      await list.getByRole('button',{name:'取消'}).click();
      expect(deleted).toEqual([]);
      await remove.last().click();
      await list.getByRole('button',{name:'确认清除'}).click();
      await list.getByText(/已清除 2 条观察.*等本机回执/).waitFor();
      await list.getByText(/当前没有选留/).waitFor();
      expect(deleted).toEqual(['/v1/desktop/computer/grants/g/readings/root']);
      expect(requests).toBe(2);
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      await area.getByRole('button',{name:'收起观察记录'}).click();
      expect(await list.count()).toBe(0);
      expect(await area.getByRole('button',{name:'收回授权'}).count()).toBe(1);
    }, TIMEOUT);

    it('只为角色自用保留观察，日期受授权限制，宽度 ' + width, async ctx => {
      if (skip(ctx)) return;
      const scope = { scope_ref:'selected', kind:'window', label:'演练公告', actions:['invoke'], pixels:false };
      const submitted: Record<string, unknown>[] = [];
      const { page } = await openDesktop({ width, height: 900 }, {
        path:'/desktop?tab=computer',
        status:{device:{name:'演练电脑', state:'ready', last_seen_at:NOW, notepad_ready:false}},
        computer:req => {
          if (req.method() === 'GET') return json({ connected:true, ready:true, taken:false, paused:false,
            grants:[], runs:[], scope, reading_days:10, action_model:{key:'m',label:'动作'}, vision_model:null });
          submitted.push(req.postDataJSON());
          return json({id:'grant', revision:1});
        },
      });
      const area = page.getByTestId('computer-use');
      await area.getByRole('button', {name:'设置授权'}).click();
      const life = area.getByLabel('角色自主使用');
      const date = area.getByLabel(/自用观察保留至/);
      const save = area.getByRole('button', {name:'确认授权'});
      expect(await date.count()).toBe(0);
      await life.check();
      expect(await area.getByText(/带着这段内容续做时只看原范围的控件/).isVisible()).toBe(true);
      expect(await area.getByText(/要写想法时会再调用一次.*本次和上次选留的原文/).isVisible()).toBe(true);
      expect(await date.inputValue()).toBe('');
      const future = (days: number) => {
        const d = new Date(Date.now() + days * 86400000);
        return new Date(+d - d.getTimezoneOffset() * 60000).toISOString().slice(0,16);
      };
      await area.getByLabel(/截止时间 · 留空/).fill(future(3));
      await date.fill(future(4));
      expect(await save.isDisabled()).toBe(true);
      await date.fill(future(1));
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      await life.uncheck();
      expect(await date.count()).toBe(0);
      await save.click();
      await area.getByRole('button', {name:'设置授权'}).click();
      await life.check();
      await date.fill(future(1));
      await save.click();
      await area.getByRole('button', {name:'设置授权'}).waitFor();
      expect(submitted[0]).not.toHaveProperty('remember_until');
      expect(submitted[1]?.remember_until).toMatch(/Z$/);
    }, TIMEOUT);

    it('原件、格式和内容分别核对，验收后等待文件复核，宽度 ' + width, async ctx => {
      if (skip(ctx)) return;
      const scope = { scope_ref: 'selected', kind: 'window', label: '示例图纸',
        actions: ['invoke'], pixels: false, verify_copy: false, artifact: 'png', guarded_copy:true, check_region:true, project:{project_ref:'studio',base:7} };
      const grant = { id: 'g', revision: 1, scope, purposes: ['manual'], mode: 'operate',
        pixels: false, confirm_input: false, expires_at: null, available: true, reason: '' };
      let runs: Record<string, unknown>[] = [];
      const result = { format: 'png', original: 'same', output: 'ready', version: 2, review: 'waiting', region:'matches' };
      const requests: Request[] = [];
      const { page } = await openDesktop({ width, height: 900 }, {
        path: '/desktop?tab=computer',
        status: { device: { name: '演练电脑', state: 'ready', last_seen_at: NOW, notepad_ready: false } },
        computer: req => {
          requests.push(req);
          if (req.method() === 'GET') return json({ connected:true, ready:true, taken:false, paused:false,
            grants:[grant], runs, scope, action_model:{key:'m',label:'动作'}, vision_model:null });
          const data = req.postDataJSON();
          if (req.url().endsWith('/runs')) {
            runs = [{ id:'atlas', state:'waiting', check:data.check, goal:data.goal, goal_rev:1, revision:4,
              artifact:result, grant_id:grant.id, scope:scope.label, source:'manual', reason:'review', outcome:'',
              seq:3, summary:'请验收', created_at:NOW, updated_at:NOW,
              decision:{ id:'verify_2', kind:'review', target:scope.label, detail:'请确认标记的位置。' } }];
          } else {
            runs = [{ ...runs[0], state:'queued', decision:null, artifact:{...result, review:'rechecking'} }];
          }
          return json(runs[0]);
        },
      });
      const area = page.getByTestId('computer-use');
      await area.getByText(/原件受到写入保护/).waitFor();
      await area.getByText(/本机指定的改动区域/).waitFor();
      await area.getByLabel('目标',{exact:true}).fill('给东岸渡口加标记');
      expect(await area.getByLabel('如何核实').inputValue()).toBe('artifact');
      await area.getByRole('button',{name:'开始任务'}).click();
      await area.getByText('与起始版本相同').waitFor();
      await area.getByText('第 2 版 · 可读').waitFor();
      await area.getByText('原尺寸，像素变化仅在指定区域内').waitFor();
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      await area.getByRole('button',{name:'验收这一版'}).click();
      await area.getByText('正在复核验收版本').waitFor();
      expect(await area.getByText('已验收并复核').count()).toBe(0);
      expect(await area.getByText(/已存 v/).count()).toBe(0);
      runs = [{ ...runs[0], state:'ended', outcome:'achieved', reason:'', revision:6,
        artifact:{...result, review:'accepted', saved:{project_ref:'studio',base:7,number:9,separate:true} } }];
      await area.getByText('已验收并复核').waitFor();
      await area.getByText('第 2 版 · 可读').waitFor();
      await area.getByText('已存 v9 · 起点 v7 · 另存，保留了原有进度').waitFor();
      expect(await area.getByRole('button',{name:'验收这一版'}).count()).toBe(0);
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      expect(requests.every(r => r.headers().accept === 'application/vnd.ling.computer.v2+json')).toBe(true);
      expect(requests.find(r => r.url().endsWith('/commands'))?.postDataJSON()).toMatchObject(
        {kind:'approve', decision_id:'verify_2', expected_revision:4});
    }, TIMEOUT);

    it('接管时可更正暂停的手动任务，保存不交还控制，宽度 ' + width, async ctx => {
      if (skip(ctx)) return;
      const scope = { scope_ref: 'map', kind: 'window', label: '路线图',
        actions: ['invoke'], pixels: false, verify_copy: false };
      const grant = { id: 'map_grant', revision: 1, scope, purposes: ['manual'], mode: 'operate',
        pixels: false, confirm_input: true, expires_at: null, available: false, reason:'taken' };
      let run = {
        id: 'a', goal: '标记西岸', goal_rev: 1, grant_id: grant.id, revision: 4, seq: 0,
        state: 'paused', source: 'manual', scope: scope.label, check: 'review',
        reason: 'taken', outcome: '', summary: '已暂停', created_at: NOW, updated_at: NOW, decision: null,
      };
      const calls: [string, Record<string,unknown>][] = [];
      const { page } = await openDesktop({ width, height: 900 }, {
        path: '/desktop?tab=computer',
        status: { device:{name:'演练电脑',state:'ready',last_seen_at:NOW,notepad_ready:false} },
        computer: req => {
          if (req.method() === 'GET') return json({connected:true, ready:true, taken:true, paused:false, scope,
            action_model:{key:'a',label:'动作'},vision_model:null, grants:[grant], runs:[run]});
          const data = req.postDataJSON();
          calls.push([req.url().split('/').pop()!, data]);
          run = {...run, goal:data.goal, goal_rev:2, revision:5};
          return json(run);
        },
      });
      const area = page.getByTestId('computer-use');
      const button = (name: string) => area.getByRole('button',{name,exact:true});
      await button('更正目标').waitFor();
      expect(await button('继续任务').isDisabled()).toBe(true);
      await button('更正目标').click();
      await area.getByLabel('新目标').fill('只标记东岸，保留手工新增的地点');
      await button('保存更正').click();
      await area.getByText('只标记东岸，保留手工新增的地点',{exact:true}).waitFor();
      expect(await button('继续任务').isDisabled()).toBe(true);
      expect(calls).toHaveLength(1);
      expect(calls[0]).toMatchObject(['revisions',{expected_revision:4,expected_goal_rev:1,goal:run.goal}]);
      grant.reason = 'model_changed';
      await button('更正目标').waitFor({state:'detached'});
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
    }, TIMEOUT);

    it('追问只提交回答，更正先暂停并保留旧操作，宽度 ' + width, async ctx => {
      if (skip(ctx)) return;
      const scope = { scope_ref: 'draft', kind: 'field', label: '绘图备注',
        actions: ['set_value'], pixels: false, verify_copy: false };
      const grant = { id: 'g', revision: 3, scope, purposes: ['manual'], mode: 'field',
        pixels: false, confirm_input: true, expires_at: null, available: true, reason: '' };
      let run: Record<string, unknown> = {
        id: 'a', goal: '标记东岸', goal_rev: 1, grant_id: grant.id, revision: 5, seq: 1,
        state: 'waiting', source: 'manual', scope: scope.label, check: 'value',
        reason: 'question', outcome: '', summary: '需要补充信息', created_at: NOW, updated_at: NOW,
        decision: { kind: 'question', id: 'ask', detail: '保留原桥名吗？', target: scope.label, action: '' },
      };
      const calls: [string, Record<string, unknown>][] = [];
      let available = true;
      const { page } = await openDesktop({ width, height: 900 }, {
        path: '/desktop?tab=computer',
        status: { device: { name: '演练电脑', state: 'ready', last_seen_at: NOW, notepad_ready: false } },
        computer: req => {
          if (req.method() === 'GET') return json({ connected: true, ready: true, taken: false, paused: false, scope,
            action_model: { key: 'a', label: '动作' }, vision_model: null, grants: [{...grant, available}], runs: [run] });
          const data = req.postDataJSON();
          const path = req.url().split('/').pop()!;
          calls.push([path, data]);
          if (req.method() === 'DELETE') { available = false; return {status:204}; }
          if (path === 'revisions' && calls.length === 3) return json({},503);
          run = { ...run, revision: data.expected_revision + 1, decision: null,
            state: data.kind === 'pause' || path === 'revisions' ? 'paused' : 'running' };
          if (path === 'revisions') run = { ...run, goal: data.goal, goal_rev: 2, previous_action:
            { seq: 1, goal_rev: 1, action: 'set_value', pending: true, dispatch: 'unknown', effect: 'unknown' } };
          return json(run);
        },
      });
      const area = page.getByTestId('computer-use');
      const button = (name: string) => area.getByRole('button', { name, exact: true });
      await area.getByText('保留原桥名吗？').waitFor();
      expect(await button('允许这一步').count() + await button('我已验收').count()).toBe(0);
      await area.getByLabel('补充回答').fill('保留');
      await button('回答并继续').click();
      await area.getByText('进行中', {exact:true}).waitFor();
      await button('更正目标').click();
      await area.getByLabel('新目标').fill('标记西岸');
      await area.getByLabel('更换稿件', {exact:false}).fill('西岸新渡口');
      expect(await button('继续任务').count()).toBe(0);
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      await button('保存更正').click();
      await area.getByRole('alert').waitFor();
      await button('保存更正').click();
      await area.getByText(/尚在查证/).waitFor();
      await button('继续任务').waitFor();
      expect(calls.map(([path]) => path)).toEqual(['answers','commands','revisions','revisions']);
      expect(calls[0]![1]).toMatchObject({decision_id:'ask', answer:'保留', expected_revision:5, expected_goal_rev:1});
      expect(calls[1]![1]).toMatchObject({kind:'pause', expected_revision:6});
      expect(calls[2]![1]).toMatchObject({goal:'标记西岸', value:'西岸新渡口', expected_revision:7, expected_goal_rev:1});
      expect(calls[2]![1].command_id).toMatch(UUID4);
      expect(calls[3]).toEqual(calls[2]);
      await button('更正目标').click();
      await area.getByLabel('新目标').fill('待撤回的修改');
      await button('收回授权').click();
      await area.getByLabel('新目标').waitFor({state:'detached'});
      expect(await button('更正目标').count()).toBe(0);
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
    }, TIMEOUT);

    it('逐步授权、断网重试、暂停与查证，宽度 ' + width, async ctx => {
      if (skip(ctx)) return;
      const scope = { scope_ref: 'selected', kind: 'field', label: '示例编辑区',
        actions: ['set_value'], pixels: false, verify_copy: false };
      const base = { connected: true, ready: true, taken: false, paused: false, scope,
        action_model: { key: 'action_model', label: '本地模型 / 动作' }, vision_model: null };
      const material = '东岸渡口 · 只出现一次';
      let grants: Record<string, unknown>[] = [];
      let runs: Record<string, unknown>[] = [];
      let attempt = 0;
      let lost = false;
      const runRequests: Record<string,string>[] = [];
      const commands: Record<string,unknown>[] = [];
      const status = () => json({ ...base, grants, runs });
      const { page } = await openDesktop({ width, height: 940 }, {
        path: '/desktop?tab=computer',
        status: { device: { name: '演练电脑', state: 'ready', last_seen_at: NOW, notepad_ready: false } },
        computer: req => {
          if (req.method() === 'GET') {
            if (lost) { lost = false; return json({},503); }
            return status();
          }
          if (req.method() === 'DELETE') { grants = []; return {status:204}; }
          const data = req.postDataJSON();
          if (req.method() === 'PUT') {
            grants = [{ ...data, scope, id: 'grant_a', revision: 3, available: true, reason: '', pixels: false }];
            return json(grants[0]);
          }
          if (req.url().endsWith('/runs')) {
            runRequests.push(data);
            if (++attempt === 1) { lost = true; return json({},503); }
            runs = [{ id: 'run_a', goal: data.goal, state: 'waiting', source: 'manual', scope: scope.label,
              check: data.check, grant_id: 'grant_a', revision: 4, seq: 0, reason: 'input', outcome: '',
              summary: '已读取获准范围内的界面', created_at: NOW, updated_at: NOW,
              decision: { kind: 'input', id: 'approval_a', target: '示例编辑区', action: 'set_value', text: data.value } }];
            return json(runs[0], 202);
          }
          commands.push(data);
          const state = data.kind === 'pause' ? 'paused' : data.kind === 'stop' ? 'ended' : 'running';
          runs = [{ ...runs[0], revision: data.expected_revision + 1, decision: null, state,
            reason: '', outcome: state === 'ended' ? 'unresolved' : '' }];
          return json(runs[0]);
        },
      });
      const area = page.getByTestId('computer-use');
      const button = (name: string) => area.getByRole('button', { name, exact: true });
      await button('设置授权').click();
      await area.getByLabel('每次输入前由我确认').check();
      await area.getByLabel('角色自主使用').check();
      await area.getByLabel('持续事项').check();
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      await button('确认授权').click();
      await area.getByLabel('目标', {exact:true}).fill('只替换共享稿件');
      await area.getByLabel('指定稿件').fill(material);
      expect(grants[0]).toMatchObject({expected_revision:0,mode:'field',scope_ref:'selected',confirm_input:true,
        purposes:['manual','life','work'],action_model:'action_model',vision_model:null});
      await button('开始任务').click();
      await area.getByRole('alert').first().waitFor();
      await button('开始任务').click();
      await button('允许这一步').waitFor();
      expect(runRequests[0]?.request_id).toMatch(UUID4);
      expect(runRequests[0]).toEqual(runRequests[1]);
      expect(runRequests[0]).toMatchObject({value:material,check:'value',grant_revision:3,grant_id:'grant_a'});
      expect(await area.getByText(material,{exact:true}).count()).toBe(1);
      expect((await overflowOf(page)).doc).toBeLessThanOrEqual(1);
      await button('允许这一步').click();
      await button('停止任务').waitFor();
      expect(commands[0]).toMatchObject({ kind: 'approve', decision_id: 'approval_a',expected_revision:4 });
      expect(await area.getByText(material,{exact:true}).count()).toBe(0);
      await button('暂停任务').click();
      await button('继续任务').click();
      await button('暂停任务').waitFor();
      await button('停止任务').click();
      await area.getByText('结果待核实').waitFor();
      expect(await button('继续任务').count()).toBe(0);
      expect(commands.map(c => c.kind)).toEqual(['approve','pause','resume','stop']);
      expect(new Set(commands.map(c => c.command_id)).size).toBe(4);
      await button('收回授权').click();
      await button('设置授权').waitFor();
      expect(await button('开始任务').count()).toBe(0);
      await page.getByTestId('desktop-notepad').click();
      expect(await page.getByTestId('desktop-submit-button').isDisabled()).toBe(true);
    }, TIMEOUT);
  }
});
