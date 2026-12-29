/**
 * 设置页 / 权限页的真浏览器布局测试。
 *
 * 使用真实浏览器检查 CSS 加载、布局和响应式断点。
 *
 * - 设置页：1440 两列**等宽**、375 单列，都不横向溢出；
 * - 卡片等高、跳转卡片有箭头、就地可改的两格没有；
 * - 权限页：一条权限只占一行（不再是三行），已授权/未授权各一行。
 *
 * `/v1/**` 全部由 `page.route` 模拟（不碰真后端、不写库），与
 * `life-timeline.browser.test.tsx` 同一套做法；没有浏览器时标 skipped，
 * 不静默 passed。
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';
import type { ProfileDraftInput, ProfileResolution, QuickConfigRow } from './types';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const { version }: { version: string } = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));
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
  console.warn(`[settings-layout.browser] 跳过：${launchError}`);
  ctx.skip();
  return true;
}

/* ------------------------------------------------------------ 模拟数据 */

/** 与后端 `KNOWN_SCOPES` 同序；第一条授予、其余默认关闭。 */
const SCOPES = [
  'camera',
  'location',
  'public_publish',
  'memory.cross_device',
  'proactive_contact',
  'media_upload',
  'media.inbound',
  'device',
];

const PREFS = {
  schema_version: 'v1',
  timezone: 'Asia/Shanghai',
  source: 'default',
  stored: null,
  env: null,
  default: 'Asia/Shanghai',
  common: ['Asia/Shanghai', 'Asia/Tokyo'],
  video_mode: 'frames',
  video_modes: ['frames', 'native'],
  video_mode_default: 'frames',
};

function json(body: unknown): { status: number; contentType: string; body: string } {
  return { status: 200, contentType: 'application/json', body: JSON.stringify(body) };
}

/** 打开某个设置子页，`/v1/**` 全模拟。 */
async function openSettings(
  path: string,
  viewport: { width: number; height: number },
  waitFor: string, // CSS 选择器
  extraApi?: (path: string) => unknown,
): Promise<Page> {
  if (!browser || launchError) throw new Error(launchError ?? '浏览器未启动');
  const context = await browser.newContext({ viewport, reducedMotion: 'reduce' });
  contexts.push(context);
  const page = await context.newPage();

  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    const p = url.pathname;
    if (!p.startsWith('/v1/') && p !== '/readyz') return route.continue();
    const extra = extraApi?.(p);
    if (extra !== undefined) return route.fulfill(json(extra));
    if (p === '/v1/auth/me') {
      return route.fulfill(
        json({
          schema_version: 'v1',
          user: {
            id: 'u1',
            username: 'demo-user',
            role: 'owner',
            subject_id: 's1',
            display_name: '主人',
            must_change_password: false,
          },
          config_revision: 1,
          test_mode: false,
          csrf_token: 'csrf',
        }),
      );
    }
    if (p === '/v1/version') return route.fulfill(json({ current: version }));
    if (p === '/v1/sessions') return route.fulfill(json({ sessions: [] }));
    if (p === '/v1/settings/preferences') return route.fulfill(json(PREFS));
    if (p === '/v1/settings/taxonomy') {
      return route.fulfill(json({ schema_version: 'v1', summary: { total: 9, editable: 2, pending: 0 }, categories: [] }));
    }
    if (p === '/v1/consents') {
      return route.fulfill(
        json({
          schema_version: 'v1',
          known_scopes: SCOPES,
          consents: [{ scope: 'camera', granted: true, revision: 2, valid_until: null }],
        }),
      );
    }
    return route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ error: { code: 'not_found', message: p } }) });
  });

  await page.goto(`${baseUrl}${path}`, { waitUntil: 'domcontentloaded' });
  // Vite 开发态下样式是模块注入的：等**样式真的生效**再量，否则量到的是
  // 注入前的裸 DOM（这一个文件第一版就是这么误判"设置页没生效"的）。
  await page.locator(waitFor).first().waitFor({ timeout: 20_000 });
  await page.waitForFunction(() => document.styleSheets.length > 3, undefined, { timeout: 20_000 });
  await page.waitForTimeout(400);
  return page;
}

async function overflowX(page: Page): Promise<number> {
  return page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
}

describe('设置页布局', () => {
  it('1440：账号卡片等宽，时区独占一行，跳转卡片有箭头', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openSettings('/settings', { width: 1440, height: 900 }, '[data-testid="settings-card-timezone"]');
    const report = await page.evaluate(() => {
      const cards = [...document.querySelectorAll<HTMLElement>('[data-settings-card]')];
      const grids = [...document.querySelectorAll<HTMLElement>('.settings-grid')].map((grid) =>
        getComputedStyle(grid).gridTemplateColumns,
      );
      return {
        grids,
        cards: cards.map((card) => ({
          key: card.dataset.settingsCard ?? '',
          w: Math.round(card.getBoundingClientRect().width),
          h: Math.round(card.getBoundingClientRect().height),
          arrow: card.querySelector('.settings-card__arrow') !== null,
        })),
        docW: document.documentElement.scrollWidth,
        clientW: document.documentElement.clientWidth,
      };
    });

    const widths = report.grids.map(template => template.trim().split(/\s+/).map(Number.parseFloat));
    expect(widths.map(grid => grid.length).sort()).toEqual([1, 2]);
    const [left = 0, right = 0] = widths.find(grid => grid.length === 2)!;
    expect(Math.abs(left - right)).toBeLessThan(2);

    // 「基础运行」的时区和提醒各占整行宽度
    const tiles = report.cards.filter((c) => c.key === 'timezone');
    expect(tiles.length).toBe(1);
    expect(report.cards.some((c) => c.key === 'video')).toBe(false);
    const [timezoneTile] = tiles;
    expect(timezoneTile?.w ?? 0).toBeGreaterThan(500);

    // 跳转卡片都有箭头；就地编辑的卡片没有
    for (const card of report.cards) {
      if (card.key === 'timezone' || card.key === 'commitments') expect(card.arrow).toBe(false);
      else expect(card.arrow, `${card.key} 缺箭头`).toBe(true);
    }

    expect(report.docW).toBeLessThanOrEqual(report.clientW + 1);
    await page.close();
  }, TIMEOUT);

  it('375：一列、不横向溢出、按钮不重叠', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openSettings('/settings', { width: 375, height: 667 }, '[data-testid="settings-card-timezone"]');
    await page.locator('.sys-tz summary').click();
    const report = await page.evaluate(() => {
      const grids = [...document.querySelectorAll<HTMLElement>('.settings-grid')].map(
        (grid) => getComputedStyle(grid).gridTemplateColumns,
      );
      const buttons = [...document.querySelectorAll<HTMLElement>('.inline-form .button')].map(
        (b) => b.getBoundingClientRect(),
      );
      const overflow = [...document.querySelectorAll<HTMLElement>('body *')]
        .filter((el) => el.getBoundingClientRect().right > document.documentElement.clientWidth + 1)
        .slice(0, 5)
        .map((el) => `${el.tagName.toLowerCase()}.${el.className}`);
      return {
        grids,
        docW: document.documentElement.scrollWidth,
        clientW: document.documentElement.clientWidth,
        overflow,
        buttons: buttons.map((b) => ({ w: Math.round(b.width), top: Math.round(b.top) })),
      };
    });

    // 单列：每列的宽度只有一段
    for (const template of report.grids) {
      expect(template.trim().split(/\s+/).length, `窄屏不是单列：${template}`).toBe(1);
    }
    expect(report.docW).toBeLessThanOrEqual(report.clientW + 1);
    expect(report.overflow, `溢出元素：${report.overflow.join(', ')}`).toEqual([]);

    // 按钮要么同一行要么上下排，不能叠在一起
    const first = report.buttons[0];
    const second = report.buttons[1];
    if (first && second) {
      const sameRow = Math.abs(first.top - second.top) < 4;
      const stacked = second.top > first.top + 10;
      expect(sameRow || stacked, '保存/清空按钮叠在一起').toBe(true);
    }
    await page.close();
  }, TIMEOUT);
});

describe('权限页：一条权限 = 一行', () => {
  it('每行是一行字的高度量级，已授权与未授权各一行，动作是撤回/授予', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openSettings('/settings/privacy', { width: 1440, height: 900 }, '.consent-row');

    const rows = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>('.consent-row')].map((row) => {
        const badge = row.querySelector<HTMLElement>('.consent-row__badge');
        const action = row.querySelector<HTMLElement>('.consent-row__action button');
        return {
          name: row.querySelector('.consent-row__name')?.textContent?.trim() ?? '',
          h: Math.round(row.getBoundingClientRect().height),
          state: row.dataset.state ?? '',
          badgeText: badge?.textContent?.trim() ?? '',
          action: action?.textContent?.trim() ?? '',
        };
      }),
    );

    // 每种 scope 都有一行（模拟数据就是后端那 8 条）
    expect(rows.length).toBe(SCOPES.length);
    /*
     * 一行式应在 72px 以内：旧的"三行一条"（名称 / 说明 / scope=… 各占一行）
     * 实测 104px。这条断言就是"压成一行"的量化标准。
     */
    // 先把每行的实测高度打出来：断言失败时要能一眼看出是几条行高的量级。
    console.info('[settings-layout.browser] consent 行高：', rows.map((r) => `${r.name}=${r.h}`).join(', '));
    for (const row of rows) expect(row.h, `行高 ${row.h} 说明还占三行`).toBeLessThan(72);

    // 徽标文字与状态一致，动作与状态相反
    for (const row of rows) {
      if (row.state === 'granted') {
        expect(row.badgeText).toBe('已授权');
        expect(row.action).toBe('撤回');
      } else {
        expect(row.badgeText).toBe('未授权');
        expect(row.action).toBe('授予');
      }
    }
    // 至少各有一行，否则上面那个循环没真正覆盖两态
    expect(rows.some((r) => r.state === 'granted')).toBe(true);
    expect(rows.some((r) => r.state === 'denied')).toBe(true);

    expect(await overflowX(page)).toBeLessThanOrEqual(1);
  }, TIMEOUT);

  it('375：行内不横向溢出，按钮独占一行且可点', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openSettings('/settings/privacy', { width: 375, height: 720 }, '.consent-row');
    const info = await page.evaluate(() => {
      const row = document.querySelector<HTMLElement>('.consent-row');
      const button = row?.querySelector<HTMLElement>('.consent-row__action button');
      const box = button?.getBoundingClientRect();
      return {
        w: box ? Math.round(box.width) : 0,
        h: box ? Math.round(box.height) : 0,
        doc: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      };
    });
    expect(info.doc).toBeLessThanOrEqual(1);
    // 触控下限 44×44（量不到按钮就是真 bug，不能当成 0 蒙混过去）
    expect(info.h).toBeGreaterThanOrEqual(44);
    expect(info.w).toBeGreaterThanOrEqual(44);
  }, TIMEOUT);
});

describe('模型设置 · 单模型测试', () => {
  it('从供应商卡片打开抽屉，同一模型按每次证据区分未判定、可用和不可用', async (ctx) => {
    if (skip(ctx)) return;
    const model = 'fixture-chat';
    const provider = { provider_id: 'fixture', kind: 'openai_compatible', capabilities: ['chat'],
      base_url: 'https://stub.invalid/v1', enabled: true, has_secret: true, secret_last4: 'test',
      secret_fingerprint: '', extra: {}, models: [{ model_id: model, enabled: true, note: '' }],
      timeout_seconds: 30, max_output_tokens: null, daily_token_limit: null };
    const page = await openSettings('/settings/model?tab=providers', { width: 1280, height: 900 }, '.ms-prov-card', (p) => {
      if (p === '/v1/settings/config') return { revision: 1, providers: [provider], profiles: [],
        revisions: [], known_kinds: [provider.kind], known_profiles: [], test_mode: true, log_access_denials: true };
      if (p === '/v1/settings/resolve') return { profile_resolutions: [], slots: [] };
      return undefined;
    });
    await page.getByRole('button', { name: /fixture/ }).click();
    const button = page.getByRole('button', { name: `测试模型 ${model}` });
    const responseCases = [
      ['inconclusive', false, '本次探测达到输出上限，未收到可见文本', '未能判定 · 本次探测达到输出上限，未收到可见文本'],
      ['inconclusive', false, '供应商限流（HTTP 429），可稍后手动重试', '未能判定 · 供应商限流（HTTP 429），可稍后手动重试'],
      ['inconclusive', false, '供应商服务暂时异常（HTTP 503），可稍后手动重试', '未能判定 · 供应商服务暂时异常（HTTP 503），可稍后手动重试'],
      ['inconclusive', false, '模型探测超时，可稍后手动重试', '未能判定 · 模型探测超时，可稍后手动重试'],
      ['inconclusive', false, '未能连接供应商或连接中断，可稍后手动重试', '未能判定 · 未能连接供应商或连接中断，可稍后手动重试'],
      ['available', true, '模型已返回文本', '可用 · 125 毫秒'],
      ['unavailable', false, '鉴权失败', '不可用 · 鉴权失败'],
    ] as const;
    const calls: unknown[] = [];
    await page.route('**/v1/settings/providers/fixture/model-probe', (route) => {
      const next = responseCases[calls.length];
      if (!next) throw new Error('单次点击不应自动重试');
      const [status, ok, detail] = next;
      calls.push([route.request().method(), route.request().postDataJSON()]);
      return route.fulfill(json({ model_id: model, provider_id: 'fixture', status, ok, detail, latency_ms: 125, models: [] }));
    });
    for (const [status, , , label] of responseCases) {
      await button.click();
      const row = page.locator(`.ms-model__probe-result--${status}`).filter({ hasText: label });
      await row.waitFor();
      expect(await row.textContent()).toBe(label);
      expect(await page.locator('.ms-model__probe-result').count()).toBe(1);
    }
    expect(calls).toEqual(responseCases.map(() => ['POST', { model_id: model }]));
  }, TIMEOUT);
});

const studio = { provider_id: 'studio', model_id: 'composer' };
const everyday = { provider_id: 'studio', model_id: 'swift' };
const originalAction: ProfileDraftInput = {
  profile: 'life.action', mode: 'explicit', enabled: true, ...everyday,
  fallback_provider_id: 'old', fallback_model_id: 'backup',
};
const hidden: ProfileDraftInput = { ...originalAction, profile: 'dialogue.deep', enabled: false };

function modelSettings() {
  const provider = {
    provider_id: 'studio', kind: 'openai_compatible', capabilities: ['chat'], enabled: true,
    base_url: 'https://example.invalid/v1', has_secret: true, extra: {}, timeout_seconds: 30,
    models: ['swift', 'composer', 'archive'].map((model_id) => ({ model_id, enabled: model_id !== 'archive', note: '' })),
  };
  const slotRoles = [
    ['dialogue.fast', 'fast', '快速'], ['dialogue.group', 'daily', '日常'],
    ['memory.extract', 'creation', '创作'], ['perception.vision', 'vision', '识图'],
    ['perception.video', 'video', '视频'],
  ] as const;
  const unsupported = ['memory.embed', 'memory.rerank', 'speech.asr', 'speech.tts'];
  const base = { requested: null, fell_back: false, enabled: true, reason: '' };
  const profile_resolutions: ProfileResolution[] = [
    { ...base, profile: 'life.plan', source: 'inherited', slot: null, follows: 'memory.extract', effective: studio },
    { ...base, profile: 'life.action', source: 'explicit', slot: null, follows: 'dialogue.fast', effective: everyday },
    ...slotRoles.map(([profile, slot]) => ({
      ...base, profile, slot, source: 'slot' as const, effective: slot === 'creation' ? studio : everyday,
    })),
    ...unsupported.map((profile) => ({
      ...base, profile, slot: null, source: 'unavailable' as const, effective: null, reason: '未配置模型',
    })),
  ];
  const slots = slotRoles.map(([profile, slot, label]) => ({
    slot, label, hint: '', roles: [profile], configured: true, usable: true,
    ...(slot === 'creation' ? studio : everyday),
  }));
  return {
    revision: 7, revisions: [], test_mode: false, log_access_denials: true,
    providers: [provider], known_kinds: [provider.kind], profiles: [originalAction, hidden],
    known_profiles: [...profile_resolutions.map((r) => r.profile), 'dialogue.deep'],
    profile_capabilities: Object.fromEntries(profile_resolutions.map(({ profile }) => [
      profile, unsupported.includes(profile) ? profile.split('.')[1] : 'chat',
    ])),
    slots, profile_resolutions, memory_sources: { 'memory.embed': 'env', 'memory.rerank': null },
  };
}

const modelTabs = { providers: '供应商与模型', profiles: '职责与生成', history: '发布与回滚' } as const;
type ModelTab = keyof typeof modelTabs;

async function openModelSettings(config = modelSettings(), width = 1440, tab?: ModelTab) {
  const url = tab ? `/settings/model?tab=${tab}` : '/settings/model';
  return openSettings(url, { width, height: 920 }, tab ? '.ms-head' : '.ms-role-row', (path) => {
    if (path === '/v1/settings/config') return config;
    if (path === '/v1/settings/usage') return {
      usage: { studio: { used_tokens: 1725, estimated: true, calls: 4,
        cache_input_tokens: 800, cached_tokens: 200, cache_hit_ratio: 0.25 } },
      profile_usage: [
        { profile: 'life.plan', calls: 1, tokens: 725, estimated: true },
        { profile: 'dialogue.fast', calls: 3, tokens: 1000, estimated: false,
          cache_input_tokens: 800, cached_tokens: 200, cache_hit_ratio: 0.25 },
      ],
    };
    return undefined;
  });
}

async function checkModelTab(page: Page, tab: ModelTab) {
  await page.getByRole('tab', { name: modelTabs[tab], selected: true }).waitFor({ timeout: 5000 });
  expect(await page.getByRole('tab', { selected: true }).count()).toBe(1);
  expect(new URL(page.url()).searchParams.get('tab')).toBe(tab);
}

async function selectModelTab(page: Page, tab: ModelTab) {
  await page.getByRole('tab', { name: modelTabs[tab] }).click();
  await checkModelTab(page, tab);
}

function recordWrites(page: Page) {
  const writes: string[] = [];
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname;
    if (['/v1/settings/draft', '/v1/settings/publish', '/v1/settings/rollback'].includes(path)) {
      writes.push(`${request.method()} ${path}`);
    }
  });
  return writes;
}

async function reviewChanges(page: Page) {
  expect(await page.getByRole('button', { name: '保存并生效', exact: true }).count()).toBe(0);
  await page.getByRole('button', { name: '核对改动', exact: true }).click();
  await checkModelTab(page, 'history');
}

async function publishAndReturn(page: Page) {
  const draft = page.waitForRequest('**/v1/settings/draft');
  await page.getByRole('button', { name: '保存并生效', exact: true }).click();
  await page.getByText('当前修订 #8').waitFor({ timeout: 5000 });
  await checkModelTab(page, 'history');
  expect(await page.locator('.ms-head__draft').count()).toBe(0);
  await selectModelTab(page, 'profiles');
  return (await draft).postDataJSON();
}

async function captureModelTab(page: Page, tab: ModelTab, width: number) {
  await page.setViewportSize({ width, height: width > 900 ? 920 : 810 });
  await checkModelTab(page, tab);
  await page.locator('.model-page').evaluate((element) => { element.scrollTop = 0; });
  const overflow = await page.evaluate(() => Array.from(document.querySelectorAll<HTMLElement>(
    '.model-page, .ms-head, .ms-head__draft, [role="tablist"], [role="tabpanel"], .ms-library, .ms-prov-card, [data-impact]',
  )).filter((el) => el.clientWidth && (el.scrollWidth > el.clientWidth + 1
    || el.getBoundingClientRect().left < -1 || el.getBoundingClientRect().right > window.innerWidth + 1))
    .map((el) => el.className));
  expect(overflow, `${tab} @ ${width}`).toEqual([]);
  expect(await overflowX(page)).toBeLessThanOrEqual(1);
  if (width === 1440 || width === 375) {
    await page.screenshot({ path: `/tmp/ling-dev-${tab}-${width}.png` });
  }
}

describe('模型设置 · 职责分工', () => {
  it('首次保存密钥按真实回包更新，清除和失败不能误报成功', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    config.providers[0]!.has_secret = false;
    const page = await openModelSettings(config, 1280, 'providers');
    const writes = recordWrites(page);
    const calls: string[] = [];
    await page.route('**/v1/settings/providers/studio/secret', (route) => {
      calls.push(route.request().method());
      if (calls.length === 1) return route.fulfill({ status: 503, body: '{}' });
      return route.fulfill(json(calls.length === 2
        ? { provider_id: 'studio', last4: '1234', fingerprint: 'sample' }
        : { provider_id: 'studio', has_secret: false }));
    });
    await page.locator('.ms-prov-card').click();
    const drawer = page.getByRole('dialog');
    const field = drawer.getByLabel('新 API Key');
    const save = drawer.getByRole('button', { name: '保存密钥', exact: true });
    const clear = drawer.getByRole('button', { name: '清除密钥' });
    await field.fill('example-value-1234');
    await save.click();
    await drawer.getByText('密钥保存失败，请重试。').waitFor({ timeout: 3000 });
    expect(await clear.isEnabled()).toBe(false);
    await save.click();
    await drawer.getByText('••••1234').waitFor({ timeout: 3000 });
    expect(await field.inputValue()).toBe('');
    expect(await clear.isEnabled()).toBe(true);
    page.once('dialog', (dialog) => void dialog.accept());
    await clear.click();
    await drawer.getByText('未保存密钥').waitFor({ timeout: 3000 });
    expect(await clear.isEnabled()).toBe(false);
    expect(calls).toEqual(['PUT', 'PUT', 'DELETE']);
    expect(writes).toEqual([]);
  }, TIMEOUT);

  it('已发布的供应商改地址后，不能向旧连接写新密钥，核对时提示密钥沿用', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const page = await openModelSettings(config, 1280, 'providers');
    const writes = recordWrites(page);
    await page.route('**/v1/settings/resolve', (route) => route.fulfill(json(config)));
    await page.locator('.ms-prov-card').click();
    const drawer = page.getByRole('dialog');
    const url = drawer.getByLabel('API Base URL');
    const secret = drawer.getByLabel('新 API Key');
    await secret.fill('example-value');
    await url.fill('https://next.invalid/v1');
    expect(await drawer.getByRole('button', { name: '保存密钥', exact: true }).isEnabled()).toBe(false);
    expect(await secret.isEnabled()).toBe(false);
    await url.fill(config.providers[0]!.base_url);
    expect(await secret.isEnabled()).toBe(true);
    expect(await secret.inputValue()).toBe('');
    await url.fill('https://next.invalid/v1');
    await drawer.getByRole('button', { name: '核对改动', exact: true }).click();
    await page.getByText(/studio.*沿用现有密钥/).first().waitFor({ timeout: 3000 });
    expect(writes).toEqual([]);
  }, TIMEOUT);

  it('新增供应商当场按服务端能力选模型，改协议同步刷新，旧服务端不猜能力', async (ctx) => {
    if (skip(ctx)) return;
    const createDraft = async (advertised: boolean) => {
      const config = {
        ...modelSettings(), known_kinds: ['openai_compatible', 'openai_embedding'],
        ...(advertised ? { kind_capabilities: { openai_compatible: ['chat'], openai_embedding: ['embed'] } } : {}),
      };
      const page = await openModelSettings(config, 1280, 'providers');
      const writes = recordWrites(page);
      const previews: ProfileDraftInput[][] = [];
      await page.route('**/v1/settings/resolve', (route) => {
        previews.push(route.request().postDataJSON().profiles);
        return route.fulfill(json({ profile_resolutions: config.profile_resolutions, slots: config.slots }));
      });
      await page.getByRole('button', { name: '新增', exact: true }).click();
      const drawer = page.getByRole('dialog');
      await drawer.getByLabel('显示名称 / ID').fill('orchard');
      await drawer.getByLabel('接口协议').selectOption('openai_compatible');
      await drawer.getByLabel('API Base URL').fill('https://orchard.invalid/v1');
      await drawer.getByRole('button', { name: '新增供应商', exact: true }).click();
      expect(await drawer.getByLabel('日限额（tokens）').inputValue()).toBe('');
      expect(await drawer.getByLabel('单次输出上限（tokens）').inputValue()).toBe('');
      await drawer.getByRole('radiogroup', { name: '供应商 orchard' }).getByRole('radio', { name: '启用' }).check();
      await drawer.getByLabel('手动输入模型 ID').fill('swift');
      await drawer.getByRole('button', { name: '添加模型', exact: true }).click();
      const review = async () => {
        await drawer.getByRole('button', { name: '核对改动', exact: true }).click();
        await checkModelTab(page, 'history');
        await selectModelTab(page, 'profiles');
        expect(writes).toEqual([]);
      };
      const assign = drawer.getByRole('button', { name: '分配职责', exact: true });
      if (advertised) {
        await assign.click({ timeout: 3000 });
        await checkModelTab(page, 'profiles');
        expect(writes).toEqual([]);
      } else {
        expect(await assign.count()).toBe(0);
        await review();
      }
      const picker = (role: string) => page.getByLabel(`${role} 用哪个模型`, { exact: true });
      const candidate = (role: string) => picker(role).locator('option[value="orchard::swift"]:enabled');
      return { page, drawer, picker, candidate, review, previews, writes };
    };
    const { page, drawer, picker, candidate, review, previews, writes } = await createDraft(true);
    const chatRoles = ['日程安排', '行动判断'];
    expect(await candidate('嵌入').count()).toBe(0);
    for (const role of chatRoles) {
      expect(await candidate(role).count()).toBe(1);
      await picker(role).selectOption('orchard::swift');
      expect(await picker(role).inputValue()).toBe('orchard::swift');
    }
    await expect.poll(() => previews.at(-1), { timeout: 3000 }).toEqual(expect.arrayContaining(
      ['life.plan', 'life.action'].map((profile) => expect.objectContaining({
        profile, mode: 'explicit', provider_id: 'orchard', model_id: 'swift',
      })),
    ));
    await selectModelTab(page, 'providers');
    await page.locator('.ms-prov-card').filter({ hasText: 'orchard' }).click();
    await drawer.getByLabel('接口协议').selectOption('openai_embedding');
    await review();
    for (const role of chatRoles) {
      // 已选项允许保留供修正，但不再是可选的聊天模型。
      expect(await picker(role).inputValue()).toBe('orchard::swift');
      expect(await candidate(role).count()).toBe(0);
    }
    expect(await candidate('记忆提炼').count()).toBe(0);
    expect(await candidate('嵌入').count()).toBe(1);
    await picker('嵌入').selectOption('orchard::swift');
    expect(await picker('嵌入').inputValue()).toBe('orchard::swift');
    expect(writes).toEqual([]);

    const legacy = await createDraft(false);
    for (const role of [...chatRoles, '嵌入']) expect(await legacy.candidate(role).count()).toBe(0);
    expect(await legacy.picker('日程安排').locator('option[value="studio::swift"]:enabled').count()).toBe(1);
    expect(await legacy.page.locator('.ms-head__draft').isVisible()).toBe(true);
    expect(legacy.writes).toEqual([]);
  }, TIMEOUT);

  it('有供应商和职责时默认进入职责与生成，页签和浏览器历史同步', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openModelSettings();
    expect(await page.getByRole('tab').allTextContents()).toEqual(['供应商与模型', '职责与生成', '发布与回滚']);
    expect(await page.getByRole('tab', { selected: true }).textContent()).toBe('职责与生成');
    expect(await page.locator('.ms-prov-card:visible').count()).toBe(0);
    await selectModelTab(page, 'providers');
    expect(await page.locator('.ms-prov-card').isVisible()).toBe(true);
    expect(await page.locator('.ms-role-row:visible').count()).toBe(0);
    await selectModelTab(page, 'history');
    await page.goBack();
    await checkModelTab(page, 'providers');
    await page.goForward();
    await checkModelTab(page, 'history');
    await page.reload();
    await checkModelTab(page, 'history');
    await selectModelTab(page, 'profiles');
    await page.reload();
    await checkModelTab(page, 'profiles');
    expect(await page.locator('.ms-role-row:visible').count()).toBe(11);
  }, TIMEOUT);

  it('修改上游后核对跟随者，供应商抽屉只带草稿进入核对页，最终只发布一次', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const orchard = { provider_id: 'orchard', model_id: 'swift' };
    config.providers.push({ ...config.providers[0]!, provider_id: orchard.provider_id });
    const next = config.profile_resolutions.map((res): ProfileResolution => {
      if (res.profile === 'life.plan') return { ...res, effective: orchard };
      if (res.profile === 'memory.extract') return { ...res, source: 'explicit', effective: orchard };
      return res;
    });
    const page = await openModelSettings(config, 1440, 'providers');
    const writes = recordWrites(page);
    await page.route('**/v1/settings/resolve', (route) =>
      route.fulfill(json({ ...config, profile_resolutions: next })));
    await page.route('**/v1/settings/draft', (route) =>
      route.fulfill(json({ revision: 8, validation_errors: [] })));
    await page.route('**/v1/settings/publish', (route) => {
      config.revision = 8;
      config.profile_resolutions = next;
      config.profiles.push({ ...originalAction, profile: 'memory.extract', ...orchard,
        fallback_provider_id: null, fallback_model_id: null });
      config.providers[0]!.models.push({ model_id: 'longform', enabled: true, note: '' });
      return route.fulfill(json({ published_revision: 8 }));
    });
    expect(await page.locator('.ms-prov-card:visible').count()).toBe(2);
    for (const width of [1440, 320, 375]) await captureModelTab(page, 'providers', width);

    await selectModelTab(page, 'profiles');
    const parent = page.getByLabel('记忆提炼 用哪个模型');
    await parent.selectOption('orchard::swift');
    const plan = page.locator('[data-profile="life.plan"]');
    await plan.locator('.ms-role-row__effective-model').filter({ hasText: 'orchard / swift' }).waitFor({ timeout: 5000 });
    expect(await plan.locator('select[aria-label$="用哪个模型"]').inputValue()).toBe('__follow_slot__');
    await selectModelTab(page, 'providers');
    await page.locator('.ms-prov-card').filter({ hasText: 'studio' }).click();
    const drawer = page.getByRole('dialog');
    await drawer.getByLabel('手动输入模型 ID').fill('longform');
    await drawer.getByRole('button', { name: '添加模型', exact: true }).click();
    expect(await drawer.getByRole('button', { name: '保存并生效' }).count()).toBe(0);
    await drawer.getByRole('button', { name: '核对改动', exact: true }).click();
    await checkModelTab(page, 'history');
    expect(await drawer.isVisible()).toBe(false);
    const impact = page.locator('[data-impact="life.plan"]');
    await impact.waitFor({ timeout: 5000 });
    expect(await impact.textContent()).toMatch(/studio\s*\/\s*composer.*orchard\s*\/\s*swift/s);
    expect(await page.locator('[data-impact="memory.extract"]').textContent()).toContain('orchard / swift');
    expect(await page.locator('[data-impact="life.action"]').count()).toBe(0);
    expect(await page.getByRole('region', { name: '本次改动' }).textContent()).toContain('模型清单');
    expect(writes).toEqual([]);
    for (const width of [375, 320, 1440]) await captureModelTab(page, 'history', width);

    await selectModelTab(page, 'profiles');
    expect(await parent.inputValue()).toBe('orchard::swift');
    expect(await plan.locator('.ms-role-row__published').textContent()).toContain('studio / composer');
    await reviewChanges(page);
    expect(writes).toEqual([]);
    const submitted = await publishAndReturn(page);
    expect(writes).toEqual(['PUT /v1/settings/draft', 'POST /v1/settings/publish']);
    expect(submitted.providers).toContainEqual(expect.objectContaining({
      provider_id: 'studio', models: expect.arrayContaining([expect.objectContaining({ model_id: 'longform' })]),
    }));
    expect(submitted.profiles).toContainEqual(expect.objectContaining({ profile: 'memory.extract', mode: 'explicit', ...orchard }));
    expect(submitted.profiles).not.toContainEqual(expect.objectContaining({ profile: 'life.plan' }));
    expect(await plan.locator('.ms-role-row__effective-model').textContent()).toContain('orchard / swift');
    expect(await plan.locator('.ms-role-row__published').count()).toBe(0);
  }, TIMEOUT);

  it('预览待定和失败时不能发布，重试按当前草稿核对停用，撤销后清空影响', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const page = await openModelSettings(config);
    const writes = recordWrites(page);
    const seen: ProfileDraftInput[][] = [];
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    await page.route('**/v1/settings/resolve', async (route) => {
      seen.push(route.request().postDataJSON().profiles);
      if (seen.length === 1) {
        await pending;
        return route.fulfill({ status: 503, body: '{}' });
      }
      const profile_resolutions = config.profile_resolutions.map((res) => res.profile === 'life.action'
        ? { ...res, enabled: false, effective: null, source: 'unavailable', reason: '该职责已停用' }
        : res);
      return route.fulfill(json({ ...config, profile_resolutions }));
    });
    const publish = page.getByRole('button', { name: '保存并生效', exact: true });
    const canPublish = async () => (await publish.isVisible()) && (await publish.isEnabled());
    try {
      await page.getByRole('button', { name: '停用行动判断' }).click();
      await selectModelTab(page, 'history');
      await expect.poll(() => seen.length, { timeout: 5000 }).toBe(1);
      expect(await canPublish()).toBe(false);
      expect(await page.locator('[data-impact]').count()).toBe(0);
    } finally {
      release();
    }
    const retry = page.getByRole('button', { name: '重新预览', exact: true });
    await retry.waitFor({ timeout: 5000 });
    expect(await canPublish()).toBe(false);
    expect(writes).toEqual([]);
    await retry.click();
    await expect.poll(canPublish, { timeout: 5000 }).toBe(true);
    expect(seen).toHaveLength(2);
    expect(seen[1]).toEqual(seen[0]);
    expect(seen[1]).toContainEqual({ ...originalAction, enabled: false });
    expect(await page.locator('[data-impact="life.action"]').textContent()).toMatch(/studio\s*\/\s*swift.*已停用/s);
    await page.getByRole('button', { name: '撤销改动' }).click();
    expect(await page.locator('[data-impact]').count()).toBe(0);
    expect(await canPublish()).toBe(false);
    await selectModelTab(page, 'profiles');
    expect(await page.getByRole('button', { name: '停用行动判断' }).isVisible()).toBe(true);
    expect(writes).toEqual([]);
  }, TIMEOUT);

  it('五组来自服务端清单，按分组和实际模型查找，窄屏可切换到模型库', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openModelSettings();
    const row = (id: string) => page.locator(`[data-profile="${id}"]`);
    expect(await page.locator('.ms-role-group h3').allTextContents()).toEqual([
      '生活规划', '自主行为', '语言与互动', '反思记忆', '感知与语音',
    ]);
    expect(await page.locator('.ms-role-row').count()).toBe(11);
    expect(await row('dialogue.deep').count()).toBe(0);
    expect(await row('life.plan').locator('option').first().textContent()).toBe('跟随 · 记忆提炼');
    expect(await row('life.action').locator('option').first().textContent()).toBe('跟随 · 日常对话');
    expect(await row('dialogue.fast').locator('option').first().textContent()).toBe('跟随默认 · 快速');
    expect(await row('dialogue.group').locator('option').first().textContent()).toBe('跟随默认 · 日常');
    expect(await row('memory.embed').locator('option').first().textContent()).toContain('未绑定');
    expect(await row('life.plan').getByRole('button', { name: '停用日程安排' }).count()).toBe(1);
    for (const key of ['memory.embed', 'memory.rerank', 'speech.asr', 'speech.tts']) {
      expect(await row(key).getByRole('button', { name: /停用/ }).count()).toBe(0);
    }
    expect(await row('life.plan').locator('.ms-role-row__usage').textContent()).toContain('今日 1 次 · 约 725');
    expect(await page.locator('.ms-kpi-grid').innerText()).toContain('4 次 · 缓存命中率 25%');
    expect(await row('dialogue.fast').locator('.ms-role-row__usage').textContent()).toContain('缓存命中率 25%');
    expect(await row('dialogue.fast').locator('.ms-role-row__usage').textContent()).not.toContain('约');
    expect(await page.locator('.ms-role-row__usage').count()).toBe(2);
    for (const width of [1440, 1120, 860, 375, 320]) {
      await page.setViewportSize({ width, height: width > 900 ? 920 : 810 });
      const clipped = await page.evaluate(() => {
        const elements = document.querySelectorAll<HTMLElement>(
          '.model-page, .ms-head, .ms-role-group, .ms-role-row, .ms-kpi-grid, .ms-role-row__effective, .ms-role-row__pick',
        );
        return [...elements].filter((el) => el.scrollWidth > el.clientWidth + 1).map((el) => el.className);
      });
      expect(clipped, `宽度 ${width}`).toEqual([]);
      const first = row('life.plan');
      const select = await first.locator('select[aria-label$="用哪个模型"]').boundingBox();
      const title = await first.locator('.ms-role-row__title').boundingBox();
      if (!select || !title) throw new Error('日程安排选择器未显示');
      if (width === 1440) expect(select.x).toBeGreaterThan(title.x + title.width);
      if (width <= 375) {
        expect(select.y).toBeGreaterThan(title.y + title.height);
        expect(select.height).toBeGreaterThanOrEqual(44);
      }
      if (width === 1440 || width === 375) {
        await page.screenshot({ path: `/tmp/ling-chain-web-${width}.png` });
        await page.screenshot({ path: `/tmp/ling-dev-profiles-${width}.png` });
      }
    }
    await selectModelTab(page, 'providers');
    expect(await page.locator('.ms-prov-card').isVisible()).toBe(true);
    await selectModelTab(page, 'profiles');
    await page.getByLabel('筛选职责分组').selectOption('反思记忆');
    expect(await page.locator('.ms-role-row').count()).toBe(3);
    const search = page.getByRole('searchbox');
    await search.fill('composer');
    expect(await page.locator('.ms-role-row').count()).toBe(1);
    expect(await row('memory.extract').isVisible()).toBe(true);
    await search.fill('life.plan');
    await page.getByRole('button', { name: '清除筛选' }).click();
    expect(await page.locator('.ms-role-row').count()).toBe(11);
  }, TIMEOUT);

  it('预览失败、单独指定不可用与恢复跟随，均保留各自的已发布结果', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const page = await openModelSettings(config);
    const row = page.locator('[data-profile="life.action"]');
    const effective = row.locator('.ms-role-row__effective');
    const requests: ProfileDraftInput[][] = [];
    await page.route('**/v1/settings/resolve', (route) => {
      const profiles: ProfileDraftInput[] = route.request().postDataJSON().profiles;
      requests.push(profiles);
      if (requests.length === 1) return route.fulfill({ status: 503, body: '{}' });
      const action = profiles.find((item) => item.profile === 'life.action');
      const profile_resolutions = config.profile_resolutions.map((item) =>
        item.profile !== 'life.action' ? item : action?.mode === 'explicit'
          ? { ...item, source: 'unavailable', effective: null, reason: '指定的模型暂不可用' }
          : { ...item, source: 'inherited', effective: { provider_id: 'override', model_id: 'server-only' } });
      return route.fulfill(json({ profile_resolutions, slots: config.slots }));
    });
    await row.locator('select[aria-label$="用哪个模型"]').selectOption('studio::composer');
    await page.getByRole('button', { name: '重新预览' }).click();
    await effective.getByText('指定的模型暂不可用').waitFor({ timeout: 5000 });
    expect(await effective.textContent()).toContain('已发布 · studio / swift');
    expect(await effective.textContent()).not.toContain('composer');
    expect(requests[0]?.find((r) => r.profile === 'life.action')).toMatchObject({ mode: 'explicit', ...studio });
    await row.getByRole('button', { name: '行动判断 恢复跟随' }).click();
    await effective.getByText('override / server-only').waitFor({ timeout: 5000 });
    expect(await effective.textContent()).toContain('跟随「日常对话」');
    expect(requests.at(-1)?.find((r) => r.profile === 'life.action')).toMatchObject({
      mode: 'slot', model_id: '', provider_id: '', fallback_model_id: null, fallback_provider_id: null,
    });
    await page.screenshot({ path: '/tmp/ling-chain-web-preview.png' });
    await page.getByRole('button', { name: '撤销改动' }).click();
    expect(await row.locator('select[aria-label$="用哪个模型"]').inputValue()).toBe('studio::swift');
    expect(await effective.textContent()).not.toContain('server-only');
  }, TIMEOUT);

  it('改上游时显示跟随者的预览，再次改动不能沿用上一份预览', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const page = await openModelSettings(config, 375);
    const plan = page.locator('[data-profile="life.plan"]');
    const parent = page.getByLabel('记忆提炼 用哪个模型');
    const resolved = { ...config, profile_resolutions: config.profile_resolutions.map((item) => {
      if (item.profile === 'life.plan') return { ...item, effective: everyday };
      if (item.profile === 'memory.extract') return { ...item, effective: everyday, source: 'explicit' };
      return item;
    }) };
    await page.route('**/v1/settings/resolve', (route) => route.fulfill(json(resolved)));
    await parent.selectOption('studio::swift');
    await plan.getByText('草稿预览', { exact: true }).waitFor({ timeout: 5000 });
    expect(await plan.locator('.ms-role-row__effective-model').textContent()).toContain('studio / swift');
    expect(await plan.locator('.ms-role-row__published').textContent()).toContain('studio / composer');
    expect(await plan.locator('select[aria-label$="用哪个模型"]').inputValue()).toBe('__follow_slot__');
    await plan.scrollIntoViewIfNeeded();
    expect(await page.locator('.ms-head__draft').evaluate((el) => el.scrollWidth - el.clientWidth)).toBe(0);
    await page.screenshot({ path: '/tmp/ling-chain-web-mobile-preview.png' });
    await page.route('**/v1/settings/resolve', (route) => route.fulfill({ status: 503, body: '{}' }));
    await parent.selectOption('studio::composer');
    await page.getByRole('button', { name: '重新预览' }).waitFor({ timeout: 5000 });
    expect(await plan.locator('.ms-role-row__effective-model').textContent()).toContain('studio / composer');
    expect(await plan.locator('.ms-role-row__published').count()).toBe(0);
  }, TIMEOUT);

  it('旧版无跟随字段、未统计用量，仍保留清单外的历史选择', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const old = {
      ...config, known_profiles: ['dialogue.fast', 'memory.embed'],
      profiles: [{ ...originalAction, profile: 'dialogue.fast', provider_id: 'previous', model_id: 'retired' }],
      profile_resolutions: config.profile_resolutions.filter((item) => !item.profile.startsWith('life.')),
    };
    const page = await openSettings('/settings/model', { width: 1440, height: 900 }, '.ms-role-row', (path) => {
      if (path === '/v1/settings/config') return old;
      if (path === '/v1/settings/usage') return { usage: {}, profile_usage: null };
      return undefined;
    });
    expect(await page.locator('.ms-role-row').count()).toBe(2);
    expect(await page.locator('.ms-role-row__usage').count()).toBe(0);
    expect(await page.getByLabel('日常对话 用哪个模型').inputValue()).toBe('previous::retired');
    expect(await page.getByLabel('日常对话 用哪个模型').locator('option').first().textContent()).toBe('跟随默认 · 快速');
    expect(await page.getByLabel('嵌入 用哪个模型').locator('option').first().textContent()).toContain('未绑定');
  }, TIMEOUT);

  it('无默认来源的四项可解除绑定，区分环境变量接管与关闭，撤销和发布都保留边界', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const cleared = modelSettings();
    const protocols = [
      ['memory.embed', 'embed', 'openai_embedding'], ['memory.rerank', 'rerank', 'openai_rerank'],
      ['speech.asr', 'asr', 'siliconflow_asr'], ['speech.tts', 'tts', 'minimax_tts'],
    ] as const;
    const bindings = protocols.map(([profile, capability, kind]) => {
      const provider_id = `svc-${capability}`;
      config.providers.push({ ...config.providers[0]!, kind, provider_id, capabilities: [capability] });
      return { ...originalAction, profile, provider_id };
    });
    config.profiles.push(...bindings);
    config.profile_resolutions = config.profile_resolutions.map((item) => {
      const binding = bindings.find((b) => b.profile === item.profile);
      return binding ? { ...item, source: 'explicit', reason: '', effective: {
        provider_id: binding.provider_id, model_id: binding.model_id,
      } } : item;
    });
    Object.assign(config.memory_sources, { 'memory.embed': 'binding', 'memory.rerank': 'binding' });
    const page = await openModelSettings(config);
    const row = (id: string) => page.locator(`[data-profile="${id}"]`);
    const embed = row('memory.embed');
    const rerank = row('memory.rerank');
    const reset = { ...originalAction, profile: 'memory.extract', mode: 'slot', model_id: '', provider_id: '',
      fallback_model_id: null, fallback_provider_id: null };
    await page.route('**/v1/settings/resolve', (route) => route.fulfill(json(cleared)));
    await page.route('**/v1/settings/quick-config/preview', (route) => route.fulfill(json({
      rows: [{ profile: 'memory.extract', slot_label: '创作', ...studio, change: '跟随默认', change_kind: 'same' }],
      profiles: [reset], summary: { total: 1, overrides: 0, still_unavailable: 0 },
    })));
    await page.route('**/v1/settings/draft', (route) => route.fulfill(json({ revision: 8, validation_errors: [] })));
    await page.route('**/v1/settings/publish', (route) => {
      Object.assign(config, { ...cleared, providers: config.providers, revision: 8 });
      return route.fulfill(json({ published_revision: 8 }));
    });
    await embed.getByRole('button', { name: '停用嵌入' }).click();
    await embed.locator('.ms-badge--env').waitFor({ timeout: 5000 });
    expect(await embed.locator('select').inputValue()).toBe('svc-embed::swift');
    expect(await embed.getByRole('button', { name: '重新启用嵌入' }).count()).toBe(1);
    await page.getByRole('button', { name: '撤销改动' }).click();
    const clear = async () => {
      for (const { profile, provider_id } of bindings) {
        const target = row(profile);
        expect(await target.getByRole('button', { name: /停用/ }).count()).toBe(1);
        expect(await target.locator('select').inputValue()).toBe(`${provider_id}::swift`);
        await target.locator('select').selectOption({ label: '未绑定' });
        expect(await target.getByRole('button', { name: /停用/ }).count()).toBe(0);
      }
      await embed.locator('.ms-badge--env').waitFor({ timeout: 5000 });
    };
    await clear();
    expect(await embed.locator('.ms-role-row__effective').textContent()).toContain('草稿预览');
    expect(await embed.locator('.ms-role-row__published').textContent()).toContain('svc-embed / swift');
    expect(await embed.locator('.ms-role-row__source').textContent()).toContain('来自网页绑定');
    expect(await rerank.locator('.ms-role-row__effective-model').textContent()).toContain('不可用');
    expect(await page.locator('.ms-roles__counts').textContent()).toContain('1 个来自环境变量');
    expect(await page.locator('.ms-kpi[data-tone] strong').textContent()).toBe('3');
    await page.getByRole('button', { name: '撤销改动' }).click();
    expect(await embed.locator('.ms-badge--env').count()).toBe(0);
    await clear();
    await page.getByRole('button', { name: '快速配置' }).click();
    await page.getByRole('button', { name: '覆盖 1 个职责' }).click();
    await reviewChanges(page);
    const impact = page.locator('[data-impact="memory.embed"]');
    await impact.waitFor({ timeout: 5000 });
    expect(await impact.textContent()).toMatch(/svc-embed\s*\/\s*swift.*环境变量/s);
    const submitted: ProfileDraftInput[] = (await publishAndReturn(page)).profiles;
    expect(submitted.filter((profile) => profile.mode === 'unbound')).toEqual(bindings.map((binding) => ({
      ...binding, mode: 'unbound', model_id: '', provider_id: '', fallback_model_id: null, fallback_provider_id: null,
    })));
    expect(submitted).toContainEqual(reset);
    expect(await embed.locator('.ms-role-row__source').textContent()).toContain('来自环境变量');
    expect(await embed.locator('.ms-role-row__published').count()).toBe(0);
    expect(await rerank.locator('.ms-role-row__source').textContent()).toContain('没有配置');
    expect(await embed.getByRole('button', { name: /停用/ }).count()).toBe(0);
  }, TIMEOUT);

  it('按供应商、模型和备注搜索可用候选，只改当前职责，筛选中也能跳到跟随的上游', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const studioProvider = config.providers[0]!;
    const orchard = { provider_id: 'orchard', model_id: 'swift' };
    config.providers.push(
      { ...studioProvider, provider_id: 'orchard', models: [
        { model_id: 'swift', note: '清晨用的轻量模型', enabled: true },
        { model_id: 'swift-archive', note: '清晨旧版', enabled: false },
      ] },
      { ...studioProvider, provider_id: 'closed', enabled: false },
      { ...studioProvider, provider_id: 'vectors', kind: 'openai_embedding', capabilities: ['embed'] },
    );
    const page = await openModelSettings(config, 375);
    const writes = recordWrites(page);
    await page.route('**/v1/settings/resolve', (route) => {
      const profiles: ProfileDraftInput[] = route.request().postDataJSON().profiles;
      const explicit = profiles.find((item) => item.profile === 'life.plan' && item.mode === 'explicit');
      const profile_resolutions = config.profile_resolutions.map((res) =>
        res.profile === 'life.plan' && explicit ? { ...res, effective: orchard, source: 'explicit' } : res);
      return route.fulfill(json({ ...config, profile_resolutions }));
    });
    const plan = page.locator('[data-profile="life.plan"]');
    const candidates = plan.getByRole('button', { name: /^选择 /, disabled: false });
    const values = () => page.locator('.ms-role-row select[aria-label$="用哪个模型"]').evaluateAll((elements) =>
      Object.fromEntries(elements.map((el) => [el.closest<HTMLElement>('[data-profile]')!.dataset.profile, (el as HTMLSelectElement).value])));
    const before = await values();
    expect(before['life.plan']).toBe('__follow_slot__');
    await plan.getByRole('button', { name: '日程安排 搜索候选模型' }).click({ timeout: 3000 });
    const search = plan.getByRole('searchbox', { name: '日程安排 筛选候选模型' });
    await search.fill('swift');
    const target = plan.getByRole('button', { name: '选择 orchard / swift', exact: true, disabled: false });
    expect(await target.isVisible()).toBe(true);
    expect(await plan.getByRole('button', { name: '选择 studio / swift', exact: true, disabled: false }).isVisible()).toBe(true);
    expect(await candidates.count()).toBe(2);
    expect(await overflowX(page)).toBeLessThanOrEqual(1);
    await page.screenshot({ path: '/tmp/ling-dev-search-375.png' });
    for (const query of ['orchard', '清晨']) {
      await search.fill(query);
      expect(await candidates.count()).toBe(1);
      expect(await target.isVisible()).toBe(true);
    }
    await target.click();
    expect(await values()).toEqual({ ...before, 'life.plan': 'orchard::swift' });
    await plan.getByRole('button', { name: '日程安排 恢复跟随' }).click();
    expect(await values()).toEqual(before);

    const parent = page.getByLabel('记忆提炼 用哪个模型');
    await page.getByLabel('筛选职责分组').selectOption('生活规划');
    await page.getByRole('searchbox', { name: '查找职责、供应商或模型' }).fill('日程安排');
    expect(await parent.isVisible()).toBe(false);
    await plan.getByRole('button', { name: '调整记忆提炼' }).click({ timeout: 3000 });
    await parent.waitFor({ timeout: 3000 });
    await expect.poll(() => parent.evaluate((el) => document.activeElement === el), { timeout: 3000 }).toBe(true);
    expect(await parent.inputValue()).toBe(before['memory.extract']);
    expect(writes).toEqual([]);
  }, TIMEOUT);

  for (const change of ['停用记忆提炼', '切换页签再返回']) {
    it(`快速配置请求途中${change}，旧响应不得弹窗或覆盖草稿，新请求仍可预览`, async (ctx) => {
      if (skip(ctx)) return;
      const config = modelSettings();
      const page = await openModelSettings(config);
      const writes = recordWrites(page);
      const endpoint = '**/v1/settings/quick-config/preview';
      const calls: ProfileDraftInput[][] = [];
      const reset = { ...hidden, profile: 'memory.extract', mode: 'slot', enabled: true,
        provider_id: '', model_id: '', fallback_provider_id: null, fallback_model_id: null };
      let release!: () => void;
      const pending = new Promise<void>((resolve) => { release = resolve; });
      await page.route('**/v1/settings/resolve', (route) => route.fulfill(json(config)));
      await page.route(endpoint, async (route) => {
        calls.push(route.request().postDataJSON().profiles);
        if (calls.length === 1) await pending;
        return route.fulfill(json({
          rows: [{ profile: 'memory.extract', slot_label: '创作', ...studio, change: '跟随默认', change_kind: 'same' }],
          profiles: [reset], summary: { total: 1, overrides: 0, still_unavailable: 0 },
        }));
      });
      const quick = page.getByRole('button', { name: '快速配置', exact: true });
      const modal = page.getByRole('dialog', { name: '快速配置' });
      const action = page.getByLabel('行动判断 用哪个模型');
      await action.selectOption('studio::composer');
      const started = page.waitForRequest(endpoint, { timeout: 3000 });
      await quick.click();
      const request = await started;
      try {
        if (change === '停用记忆提炼') {
          await page.getByRole('button', { name: change }).click();
        } else {
          await selectModelTab(page, 'providers');
        }
      } finally {
        release();
      }
      // 等旧请求完结及客户端渲染。取消旧请求也允许，检查的是最终可见状态。
      await (await request.response())?.finished();
      if (change !== '停用记忆提炼') await selectModelTab(page, 'profiles');
      await expect.poll(() => quick.isEnabled(), { timeout: 3000 }).toBe(true);
      await page.evaluate(() => new Promise<void>((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
      expect(await modal.count()).toBe(0);
      expect(await action.inputValue()).toBe('studio::composer');
      const toggle = change === '停用记忆提炼' ? '重新启用记忆提炼' : '停用记忆提炼';
      expect(await page.getByRole('button', { name: toggle }).isVisible()).toBe(true);
      await quick.click();
      await modal.waitFor({ timeout: 3000 });
      expect(calls).toHaveLength(2);
      expect(calls[1]).toContainEqual({ ...originalAction, ...studio });
      if (change === '停用记忆提炼') {
        expect(calls[1]).toContainEqual(expect.objectContaining({ profile: 'memory.extract', enabled: false }));
      } else {
        expect(calls[1]).toEqual(calls[0]);
      }
      await modal.getByRole('button', { name: '关闭' }).click();
      expect(writes).toEqual([]);
    }, TIMEOUT);
  }

  it('快速配置按服务端结果区分群聊跟随行动、停用和日常槽位', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openModelSettings();
    const writes = recordWrites(page);
    const preview = '**/v1/settings/quick-config/preview';
    const row = { profile: 'dialogue.group', ...everyday, change: '保持', change_kind: 'same' } as const;
    const cases: QuickConfigRow[] = [
      { ...row, slot: null, follows: 'life.action', slot_label: '跟随 · 行动判断' },
      { ...row, slot: null, slot_label: '已停用', provider_id: null, model_id: null },
      { ...row, slot: 'daily', slot_label: '日常' },
    ];
    for (const item of cases) {
      await page.route(preview, (route) => route.fulfill(json({
        rows: [item], profiles: [], summary: { total: 1, overrides: 0, still_unavailable: 0 },
      })), { times: 1 });
      await page.getByRole('button', { name: '快速配置' }).click();
      const dialog = page.getByRole('dialog', { name: '快速配置' });
      expect(await dialog.locator('td[data-label="配置为"]').textContent()).toBe(item.slot_label);
      await dialog.getByRole('button', { name: '取消' }).click();
    }
    expect(writes).toEqual([]);
  }, TIMEOUT);

  it('快速配置说明上游影响，只合并确认过的范围，保存时保留未发布和隐藏职责', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const page = await openModelSettings(config);
    const switched = { ...originalAction, ...studio };
    const reset = { ...hidden, profile: 'memory.extract', mode: 'slot', provider_id: '', model_id: '',
      fallback_provider_id: null, fallback_model_id: null, enabled: true };
    await page.route('**/v1/settings/quick-config/preview', (route) => route.fulfill(json({
      rows: [{ profile: 'memory.extract', slot: 'creation', slot_label: '创作', ...everyday, change: '切换模型', change_kind: 'override' }],
      profiles: [reset], summary: { total: 1, overrides: 1, still_unavailable: 0 },
      inherited_changes: [{ profile: 'life.plan', follows: 'memory.extract', before: studio, after: everyday }],
    })));
    await page.route('**/v1/settings/resolve', (route) => route.fulfill(json(config)));
    await page.route('**/v1/settings/draft', (route) => route.fulfill(json({ revision: 8, validation_errors: [] })));
    await page.route('**/v1/settings/publish', (route) => {
      config.profiles = [switched, hidden];
      config.profile_resolutions = config.profile_resolutions.map((item) =>
        item.profile === 'life.action' ? { ...item, effective: studio } : item);
      config.revision = 8;
      return route.fulfill(json({ published_revision: 8 }));
    });
    await page.getByLabel('行动判断 用哪个模型').selectOption('studio::composer');
    await page.getByRole('button', { name: '快速配置' }).click();
    await page.getByText('日程安排 跟随 记忆提炼 · studio / composer → studio / swift').waitFor({ timeout: 5000 });
    await page.getByRole('button', { name: '覆盖 1 个职责' }).click();
    expect(await page.getByLabel('行动判断 用哪个模型').inputValue()).toBe('studio::composer');
    await reviewChanges(page);
    expect((await publishAndReturn(page)).profiles).toEqual([switched, hidden, reset]);
    expect(await page.locator('[data-profile="life.action"] .ms-role-row__effective-model').textContent()).toContain('studio / composer');
  }, TIMEOUT);
});

it('系统概览在窄屏和桌面展示性能表，查看趋势后返回原筛选', async ctx => {
  if (skip(ctx)) return;
  const items = Array.from({ length: 24 }, (_, i) => ({
    turn_id: 'sample-' + i, created_at: new Date(1800000000000 + i * 30000).toISOString(),
    attempt: 1, channel: i % 4 ? 'onebot' : 'web',
    reply_wait_ms: i % 4 ? 1650 + i * 150 : null, first_delivery_ms: i % 4 ? 800 + i * 70 : null,
    ttft_ms: 200 + i * 20, recall_ms: i * 2, llm_ms: 624 + i * 60, delivery_ms: i % 4 ? 57 : null,
    total_ms: 1900 + i * 195,
  }));
  const query = { count: 200, median_ms: 1.782, p95_ms: 32.861, trend_ms: [2.1, 1.3, 2.6, 1.7] };
  const acquire = { count: 41, median_ms: 0.296, p95_ms: 1.237, trend_ms: [0.1, 0.4, 0.2] };
  const page = await openSettings('/logs', { width: 1440, height: 900 }, '.perf-db', path => {
    if (path === '/readyz') return { status: 'ready', database: 'ok', backend: 'postgresql' };
    if (path === '/v1/maintenance/overview') return {
      database_timing: { query, acquire },
      checks: [{ id: 'delivery_uncertain', title: '发送回执', status: 'warning', detail: '20 条' }],
    };
    if (path === '/v1/logs/performance') return { items };
  });
  page.setDefaultTimeout(5000);
  const region = page.getByRole('region', { name: '近期性能' });
  await region.getByText('查询中位数 1.782 ms').waitFor();
  expect(await page.getByText('20 次发送结果待确认').isVisible()).toBe(true);
  expect(await page.getByRole('link', { name: '查近期消息' }).getAttribute('href'))
    .toBe('/logs?view=messages&symptom=uncertain');
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 880 });
    expect(await overflowX(page)).toBeLessThanOrEqual(1);
    await region.getByRole('button', { name: '查看明细' }).click();
    for (const name of ['数据库耗时', '回复阶段耗时']) {
      const table = region.getByRole('table', { name });
      expect(await table.evaluate(el => el.getBoundingClientRect().right <= innerWidth)).toBe(true);
      expect(await table.locator('td').evaluateAll(cells => cells.filter(cell => cell.scrollWidth > cell.clientWidth + 1)
        .map(cell => cell.textContent))).toEqual([]);
    }
    expect(await overflowX(page)).toBeLessThanOrEqual(1);
    await region.getByRole('button', { name: '收起明细' }).click();
  }
  await region.getByRole('button', { name: '查看明细' }).click();
  await region.getByRole('button', { name: 'QQ' }).click();
  await region.getByText('查看轮次趋势 →').click();
  await page.getByRole('heading', { name: '等到回复趋势' }).waitFor();
  expect(await page.getByRole('button', { name: 'QQ', pressed: true, exact: true }).isVisible()).toBe(true);
  await page.goBack();
  await region.getByRole('button', { name: 'QQ', pressed: true, exact: true }).waitFor();
  await region.getByRole('table', { name: '回复阶段耗时' }).waitFor();
}, TIMEOUT);

describe('侧栏外观', () => {
  it('保留原来的夜间设置，配色独立切换、刷新后恢复，跟随系统只影响明暗', async ctx => {
    if (skip(ctx)) return;
    const page = await openSettings('/settings', { width: 1360, height: 860 }, '.settings-card');
    await page.evaluate(() => localStorage.setItem('ling.theme', 'dark'));
    await page.reload();
    const root = page.locator('html');
    const toggle = page.getByTestId('theme-toggle');
    await toggle.click();
    const panel = page.getByRole('dialog', { name: '外观' });
    expect(await root.getAttribute('data-theme')).toBe('dark');
    expect(await panel.getByRole('radio', { name: '夜间' }).isChecked()).toBe(true);

    const colors = new Set<string>();
    for (const mode of ['夜间', '浅色']) {
      await panel.getByRole('radio', { name: mode }).check();
      for (const palette of ['雾蓝', '暖纸', '青竹', '藤紫']) {
        await panel.getByRole('radio', { name: palette }).check();
        expect(await root.getAttribute('data-theme')).toBe(mode === '夜间' ? 'dark' : 'light');
        const [paper, bar] = await page.evaluate(() => [
          getComputedStyle(document.documentElement).getPropertyValue('--paper').trim(),
          document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')?.content,
        ]);
        expect(paper).toBeTruthy();
        expect(bar).toBe(paper);
        const textContrast = await root.evaluate(element => {
          const style = getComputedStyle(element);
          const context = document.createElement('canvas').getContext('2d')!;
          function luminance(token: string) {
            const color = style.getPropertyValue(token).trim();
            if (!CSS.supports('color', color)) throw new Error(token + ' 缺少有效颜色');
            context.fillStyle = color;
            context.fillRect(0, 0, 1, 1);
            const [r, g, b] = Array.from(context.getImageData(0, 0, 1, 1).data, value => {
              const c = value / 255;
              return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
            });
            return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!;
          }
          function contrast(fg: string, bg: string) {
            const a = luminance(fg);
            const b = luminance(bg);
            return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
          }
          return {
            基础文字: contrast('--ink', '--paper'),
            辅助文字: contrast('--ink-faint', '--paper-sunken'),
            消息时间: contrast('--ink-faint', '--user-bubble'),
            选中项: contrast('--accent', '--accent-soft'),
            主按钮: contrast('--accent-ink', '--accent'),
          };
        });
        for (const [usage, ratio] of Object.entries(textContrast)) {
          expect(ratio, [mode, palette, usage].join(' · ')).toBeGreaterThanOrEqual(4.5);
        }
        colors.add(paper!);
      }
    }
    expect(colors.size).toBe(8);
    await page.emulateMedia({ colorScheme: 'dark' });
    expect(await root.getAttribute('data-theme')).toBe('light');
    await panel.getByRole('radio', { name: '跟随系统' }).check();
    expect(await root.getAttribute('data-theme')).toBe('dark');
    await page.reload();
    await toggle.waitFor();
    expect(await toggle.innerText()).toContain('藤紫');
    expect(await toggle.innerText()).toContain('跟随系统');
    await page.emulateMedia({ colorScheme: 'light' });
    await page.waitForFunction(() => document.documentElement.dataset.theme === 'light');
    expect(await root.getAttribute('data-palette')).toBe('iris');
  }, TIMEOUT);

  it('手机上的配色支持键盘选择，先关外观，再关导航；无法存储时当前页仍可切换', async ctx => {
    if (skip(ctx)) return;
    const page = await openSettings('/settings', { width: 320, height: 720 }, '.settings-card');
    await page.addInitScript(() => {
      Object.defineProperty(window, 'localStorage', {
        get() { throw new DOMException('不可用', 'SecurityError'); },
      });
    });
    await page.reload();
    await page.getByTestId('nav-open').click();
    const drawer = page.getByTestId('nav-drawer');
    await drawer.getByTestId('theme-toggle').click();
    const panel = drawer.getByRole('dialog', { name: '外观' });
    await panel.getByRole('radio', { name: '雾蓝' }).press('ArrowRight');
    expect(await page.locator('html').getAttribute('data-palette')).toBe('paper');
    await panel.getByRole('radio', { name: '夜间' }).check();
    expect(await page.locator('html').getAttribute('data-theme')).toBe('dark');
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth)).toBe(true);
    await page.keyboard.press('Escape');
    await panel.waitFor({ state: 'hidden' });
    expect(await drawer.isVisible()).toBe(true);
    await page.keyboard.press('Escape');
    await drawer.waitFor({ state: 'hidden' });
  }, TIMEOUT);
});

describe('日常与系统导航', () => {
  for (const width of [1440, 375]) {
    it(`${width}：按旧名搜索、键盘直达和权限内排查`, async (ctx) => {
      if (skip(ctx)) return;
      const page = await openSettings('/settings', { width, height: 760 }, '[data-testid="settings-card-timezone"]');
      await page.getByRole('button', {name: '搜索功能', exact: true}).click();
      const query = page.getByRole('combobox', {name: '搜索内容'});
      await query.fill('扩展与接入');
      await page.getByRole('option', {name: '渠道与设备'}).waitFor();
      await query.press('Escape');
      await page.keyboard.press('Control+k');
      await query.fill('第二条才回');
      await query.press('Enter');
      await page.waitForURL('**/logs?view=messages&symptom=next');
      await page.getByRole('button', { name: '第二条才回', pressed: true }).waitFor();
      await page.getByRole('heading', {name: '消息排查'}).first().waitFor();
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
    }, TIMEOUT);
  }

  for (const width of [1440, 375]) {
    it(`${width}：分区记住上次页面，取消离开时不重置或提交职责草稿`, async (ctx) => {
      if (skip(ctx)) return;
      const config = modelSettings();
      const page = await openModelSettings(config, width, 'profiles');
      const mobile = width === 375;
      const menu = mobile ? page.getByRole('dialog', { name: '导航' }) : page.getByTestId('sidenav');
      const openMenu = async () => {
        if (mobile) await page.getByTestId('nav-open').click();
        await menu.waitFor({ timeout: 5000 });
      };
      const daily = menu.getByRole('button', { name: '日常', exact: true });
      const system = menu.getByRole('button', { name: '系统', exact: true });
      const model = menu.getByTestId('nav-model');
      const dashboard = menu.getByTestId('nav-dashboard');
      const writes = recordWrites(page);

      // 直接打开子页也应按真实路由定位，不能只记住最后点过的分类。
      await openMenu();
      expect(await system.count()).toBe(1);
      expect(await system.getAttribute('aria-pressed')).toBe('true');
      expect(await model.getAttribute('aria-current')).toBe('page');
      expect(await dashboard.count()).toBe(0);
      expect(await menu.getByTestId('nav-extensions').isVisible()).toBe(true);
      expect(await menu.getByTestId('nav-backup').count()).toBe(0);
      await menu.getByRole('button', { name: '系统维护' }).click();
      expect(await menu.getByTestId('nav-backup').isVisible()).toBe(true);
      expect(await menu.getByTestId('nav-apps').count()).toBe(0);
      expect(await menu.getByTestId('nav-dialogue').count()).toBe(0);
      expect(await menu.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
      await page.screenshot({ path: `/tmp/ling-dev-nav-system-${width}.png` });

      const modelUrl = page.url();
      await daily.click();
      await page.waitForURL('**/dashboard');
      await openMenu();
      expect(await dashboard.getAttribute('aria-current')).toBe('page');
      expect(await daily.getAttribute('aria-pressed')).toBe('true');
      expect(await model.count()).toBe(0);
      expect(await menu.getByTestId('nav-apps').isVisible()).toBe(true);
      expect(await menu.getByTestId('nav-live').count()).toBe(0);
      expect(await menu.getByTestId('nav-desktop').count()).toBe(0);
      expect(await menu.getByTestId('nav-extensions').count()).toBe(0);
      expect(await menu.getByTestId('nav-dialogue').isVisible()).toBe(true);
      await menu.getByTestId('nav-persona').click();
      await page.waitForURL('**/persona');
      await page.reload();
      await openMenu();
      await system.click();
      await page.waitForURL(modelUrl);
      await page.goBack();
      await page.waitForURL('**/persona');
      await page.goForward();
      await page.waitForURL(modelUrl);
      await page.locator('[data-profile="life.action"]').waitFor();
      expect(await page.locator('.ms-role-group h3').allTextContents()).toEqual([
        '生活规划', '自主行为', '语言与互动', '反思记忆', '感知与语音',
      ]);

      const row = page.locator('[data-profile="life.action"]');
      const select = row.locator('select[aria-label$="用哪个模型"]');
      await page.route('**/v1/settings/resolve', (route) => route.fulfill(json({
        slots: config.slots,
        profile_resolutions: config.profile_resolutions.map((item) =>
          item.profile === 'life.action' ? { ...item, effective: studio } : item),
      })));
      expect(await select.inputValue()).toBe('studio::swift');
      await select.selectOption('studio::composer');
      await row.getByText('草稿预览').waitFor({ timeout: 5000 });
      const url = page.url();
      await openMenu();
      const confirmation = page.waitForEvent('dialog').then(async dialog => {
        const text = dialog.message();
        await dialog.dismiss();
        return text;
      });
      await daily.click();
      expect(await confirmation).toContain('放弃');
      expect(page.url()).toBe(url);
      await openMenu();
      expect(await model.getAttribute('aria-current')).toBe('page');
      await system.click();
      if (mobile) await page.getByTestId('nav-close').click();
      expect(page.url()).toBe(url);
      expect(await select.inputValue()).toBe('studio::composer');
      expect(await page.locator('.ms-head__draft').textContent()).toContain('1 处未保存');
      expect(await row.getByText('草稿预览').isVisible()).toBe(true);
      expect(writes).toEqual([]);
      expect(await overflowX(page)).toBeLessThanOrEqual(1);
      await openMenu();
      page.once('dialog', dialog => dialog.accept());
      await daily.click();
      await page.waitForURL('**/persona');
      expect(writes).toEqual([]);
    }, TIMEOUT);
  }

  it('普通成员仅有模型和设置入口，两个分区均不展示所有者专用功能', async (ctx) => {
    if (skip(ctx)) return;
    const page = await openSettings('/settings', { width: 1280, height: 900 }, '[data-testid="sidenav"]',
      (path) => path === '/v1/auth/me' ? {
        user: { id: 'member', username: 'reader', role: 'member', subject_id: 's2', must_change_password: false },
        config_revision: 1, test_mode: false, csrf_token: 'csrf',
      } : undefined);
    const menu = page.getByTestId('sidenav');
    expect(await menu.getByTestId('nav-settings').getAttribute('aria-current')).toBe('page');
    expect(await menu.getByTestId('nav-logs').count()).toBe(0);
    expect(await menu.getByTestId('nav-model').isVisible()).toBe(true);
    expect(await menu.getByTestId('nav-backup').count()).toBe(0);
    expect(await menu.getByTestId('nav-extensions').count()).toBe(0);
    await menu.getByRole('button', { name: '日常', exact: true }).click();
    expect(await menu.getByTestId('nav-dashboard').isVisible()).toBe(true);
    expect(await menu.getByTestId('nav-apps').isVisible()).toBe(true);
    expect(await menu.getByTestId('nav-live').count()).toBe(0);
    expect(await menu.getByTestId('nav-desktop').count()).toBe(0);
    expect(await menu.getByTestId('nav-logs').count()).toBe(0);
  }, TIMEOUT);
});

describe('模型设置 · 首选与回退', () => {
  const mainRoles = ['life.plan', 'life.action', 'dialogue.fast', 'memory.extract', 'perception.vision'];
  const media = ['perception.vision', 'perception.video'];
  const primary = (page: Page, role: string) => page.locator(`[data-profile="${role}"] select[aria-label$="用哪个模型"]`);
  const fallback = (page: Page, role: string) => page.locator(`[data-profile="${role}"] select[aria-label$="回退模型"]`);

  function withAlternatives() {
    const config = modelSettings();
    const provider = config.providers[0]!;
    config.providers.push(
      { ...provider, provider_id: 'second' },
      { ...provider, provider_id: 'offline', enabled: false },
      { ...provider, provider_id: 'mock', kind: 'fake' },
      { ...provider, provider_id: 'vectors', capabilities: ['embed'], kind: 'openai_embedding' },
    );
    return config;
  }

  it('五条链路首选与回退分别核对、发布、重新读取，独立职责不串改', async (ctx) => {
    if (skip(ctx)) return;
    const config = withAlternatives();
    const page = await openModelSettings(config);
    let draft: ProfileDraftInput[] = [];
    const preview = (profiles: ProfileDraftInput[]) => config.profile_resolutions.map((item): ProfileResolution => {
      const profile = profiles.find((p) => p.profile === item.profile);
      return !profile || profile.mode !== 'explicit' ? item : {
        ...item, source: 'explicit', effective: { provider_id: profile.provider_id, model_id: profile.model_id },
      };
    });
    await page.route('**/v1/settings/resolve', (route) =>
      route.fulfill(json({ slots: config.slots, profile_resolutions: preview(route.request().postDataJSON().profiles) })));
    await page.route('**/v1/settings/draft', (route) => {
      draft = route.request().postDataJSON().profiles;
      return route.fulfill(json({ revision: 8, validation_errors: [] }));
    });
    await page.route('**/v1/settings/publish', (route) => {
      config.revision = 8;
      config.profiles = draft;
      config.profile_resolutions = preview(draft);
      return route.fulfill(json({ published_revision: 8 }));
    });
    expect(await page.locator('select[aria-label$="回退模型"]').count()).toBe(mainRoles.length + 2);
    expect(await fallback(page, 'life.plan').isDisabled()).toBe(true);
    for (const role of ['memory.embed', 'memory.rerank', 'speech.asr', 'speech.tts']) {
      expect(await fallback(page, role).count()).toBe(0);
    }
    for (const role of mainRoles) {
      const pick = primary(page, role);
      const backup = fallback(page, role);
      await pick.selectOption('studio::swift');
      expect(await backup.isEnabled()).toBe(true);
      const options = await backup.locator('option:enabled').evaluateAll((items) =>
        items.map((item) => (item as HTMLOptionElement).value));
      expect(options).toEqual(media.includes(role)
        ? ['', 'studio::composer']
        : ['', 'studio::composer', 'second::swift', 'second::composer']);
      await backup.selectOption(media.includes(role) ? 'studio::composer' : 'second::swift');
    }
    await page.locator('[data-profile="life.action"]').getByText('草稿预览').waitFor({ timeout: 5000 });
    for (const width of [1440, 375]) {
      await page.setViewportSize({ width, height: 900 });
      expect(await overflowX(page)).toBeLessThanOrEqual(1);
      expect(await page.locator('.ms-role-row').evaluateAll((rows) =>
        rows.every((row) => row.scrollWidth <= row.clientWidth + 1))).toBe(true);
      await page.locator('.model-page').evaluate((el) => { el.scrollTop = 0; });
      await page.screenshot({ path: `/tmp/ling-dev-fallback-${width}.png` });
    }
    await reviewChanges(page);
    for (const role of mainRoles) {
      const change = page.locator(`[data-impact="${role}"]`);
      await change.waitFor({ timeout: 5000 });
      expect(await change.textContent()).toContain(media.includes(role) ? '回退 · studio / composer' : '回退 · second / swift');
    }
    // 行动判断的首选没变。只核对首选模型会漏掉这次修改。
    expect(await page.locator('[data-impact="life.action"]').textContent()).toContain('回退 · old / backup');
    await publishAndReturn(page);
    expect(draft.find((item) => item.profile === hidden.profile)).toEqual(hidden);
    expect(draft).toHaveLength(mainRoles.length + 1);
    for (const role of mainRoles) {
      const [provider, model] = media.includes(role) ? ['studio', 'composer'] : ['second', 'swift'];
      expect(draft.find((p) => p.profile === role)).toMatchObject({
        ...everyday, mode: 'explicit', fallback_provider_id: provider, fallback_model_id: model,
      });
      expect(await fallback(page, role).inputValue()).toBe(`${provider}::${model}`);
    }
  }, TIMEOUT);

  it('已存回退可移除，停用保留，主备相同或恢复跟随时清除，媒体不能跨供应商', async (ctx) => {
    if (skip(ctx)) return;
    const config = withAlternatives();
    const page = await openModelSettings(config, 375);
    const writes = recordWrites(page);
    const requests: ProfileDraftInput[][] = [];
    await page.route('**/v1/settings/resolve', (route) => {
      requests.push(route.request().postDataJSON().profiles);
      return route.fulfill(json(config));
    });
    const role = 'life.action';
    const backup = fallback(page, role);
    expect(await backup.inputValue()).toBe('old::backup');
    await backup.selectOption('');
    await reviewChanges(page);
    const change = page.locator('[data-impact="life.action"]');
    await change.waitFor({ timeout: 5000 });
    expect(await change.textContent()).toMatch(/回退 · old \/ backup.*回退 · 未设置/s);
    expect(requests.at(-1)?.find((p) => p.profile === role)).toMatchObject({
      ...everyday, fallback_provider_id: null, fallback_model_id: null,
    });
    await selectModelTab(page, 'profiles');
    await backup.selectOption('second::swift');
    await page.getByRole('button', { name: '停用行动判断' }).click();
    expect(await backup.inputValue()).toBe('second::swift');
    expect(await backup.isDisabled()).toBe(true);
    await page.getByRole('button', { name: '重新启用行动判断' }).click();
    await primary(page, role).selectOption('second::swift');
    expect(await backup.inputValue()).toBe('');
    await backup.selectOption('studio::swift');
    await page.getByRole('button', { name: '行动判断 恢复跟随' }).click();
    expect(await backup.inputValue()).toBe('');
    expect(await backup.isDisabled()).toBe(true);
    for (const key of media) {
      await primary(page, key).selectOption('studio::composer');
      await fallback(page, key).selectOption('studio::swift');
      await primary(page, key).selectOption('second::composer');
      expect(await fallback(page, key).inputValue()).toBe('');
      expect(await fallback(page, key).locator('option[value="studio::swift"]').count()).toBe(0);
      await fallback(page, key).selectOption('second::swift');
    }
    expect(writes).toEqual([]);
  }, TIMEOUT);

  for (const [child, parent, childLabel, parentLabel, initial, changed] of [
    ['life.plan', 'memory.extract', '规划', '记忆', studio, everyday],
    ['life.action', 'dialogue.fast', '行为', '日常', everyday, studio],
  ] as const) {
    it(`${childLabel}只跟随${parentLabel}的首选，授权独立回退后可核对，停用有提示`, async (ctx) => {
      if (skip(ctx)) return;
      const config = withAlternatives();
      config.profiles = [hidden, {
        ...originalAction, ...initial, profile: parent, fallback_provider_id: 'second', fallback_model_id: 'composer',
      }];
      config.profile_resolutions = config.profile_resolutions.map((item) =>
        item.profile === child ? { ...item, source: 'inherited', follows: parent, effective: initial }
          : item.profile === parent ? { ...item, source: 'explicit', effective: initial } : item);
      const page = await openModelSettings(config);
      await page.route('**/v1/settings/resolve', (route) => {
        const profiles: ProfileDraftInput[] = route.request().postDataJSON().profiles;
        const profile_resolutions = config.profile_resolutions.map((item) => {
          const own = profiles.find((p) => p.profile === item.profile && p.mode === 'explicit');
          const selected = own ?? (item.profile === child ? profiles.find((p) => p.profile === parent) : undefined);
          if (!selected) return item;
          return { ...item, source: own ? 'explicit' : 'inherited',
            effective: { provider_id: selected.provider_id, model_id: selected.model_id } };
        });
        return route.fulfill(json({ slots: config.slots, profile_resolutions }));
      });
      const impact = page.locator(`[data-impact="${child}"]`);
      const upstream = page.locator(`[data-impact="${parent}"]`);
      const backup = fallback(page, child);
      expect(await fallback(page, parent).inputValue()).toBe('second::composer');
      expect(await backup.isDisabled()).toBe(true);
      expect(await backup.locator('option:checked').textContent()).toBe('先单独指定首选');

      // 只换上游的备用没有联动。换首选才改变下游的主模型，且不连带备用。
      await fallback(page, parent).selectOption('second::swift');
      await reviewChanges(page);
      await upstream.waitFor({ timeout: 5000 });
      expect(await upstream.textContent()).toContain('回退 · second / swift');
      expect(await impact.count()).toBe(0);
      await selectModelTab(page, 'profiles');
      await primary(page, parent).selectOption(`studio::${changed.model_id}`);
      await reviewChanges(page);
      await impact.waitFor({ timeout: 5000 });
      expect(await impact.textContent()).toContain('联动变化');
      expect(await impact.textContent()).toContain(`studio / ${changed.model_id}`);
      expect(await impact.textContent()).not.toContain('回退');
      await selectModelTab(page, 'profiles');
      expect(await backup.locator('option:checked').textContent()).toBe('先单独指定首选');
      await primary(page, child).selectOption('studio::swift');
      expect(await backup.inputValue()).toBe('');
      await backup.selectOption('studio::composer');
      await selectModelTab(page, 'providers');
      await page.locator('.ms-prov-card').filter({ hasText: 'second' }).click();
      const drawer = page.getByRole('dialog');
      expect(await drawer.getByText(`${parentLabel}回退`).isVisible()).toBe(true);
      expect(await drawer.getByText(`${childLabel}回退`).count()).toBe(0);
      await drawer.getByRole('radiogroup', { name: '供应商 second' }).getByRole('radio', { name: '停用' }).check();
      await drawer.getByRole('button', { name: '核对改动', exact: true }).click();
      await upstream.waitFor({ timeout: 5000 });
      expect(await upstream.textContent()).toContain('回退 · second / swift（供应商不可用）');
      expect(await impact.textContent()).toContain('回退 · studio / composer');
      expect(await impact.textContent()).not.toContain('second / swift');
    }, TIMEOUT);
  }

  it('未指定群聊时按服务端配置跟随行动主备，单独选话可覆盖且能恢复', async (ctx) => {
    if (skip(ctx)) return;
    const config = withAlternatives();
    const action = 'life.action';
    const group = 'dialogue.group';
    config.profiles = [hidden];
    config.profile_resolutions = config.profile_resolutions.map((item) =>
      item.profile === action ? { ...item, source: 'inherited' } : item);
    const page = await openModelSettings(config);
    await page.route('**/v1/settings/resolve', (route) => {
      const profiles: ProfileDraftInput[] = route.request().postDataJSON().profiles;
      const profile_resolutions = config.profile_resolutions.map((item) => {
        const own = profiles.find((p) => p.profile === item.profile && p.mode === 'explicit');
        if (item.profile === group) return {
          ...item, follows: action, source: own ? 'explicit' : 'inherited', effective: own ? everyday : studio,
        };
        return item.profile === action ? { ...item, source: 'explicit', effective: studio } : item;
      });
      return route.fulfill(json({ slots: config.slots, profile_resolutions }));
    });
    const groupRow = page.locator('[data-profile="dialogue.group"]');
    expect(await primary(page, group).locator('option:checked').textContent()).toBe('跟随默认 · 日常');
    await primary(page, action).selectOption('studio::composer');
    await fallback(page, action).selectOption('second::swift');
    await groupRow.getByText('草稿预览').waitFor({ timeout: 5000 });
    expect(await primary(page, group).locator('option:checked').textContent()).toBe('跟随 · 行动判断');
    expect(await fallback(page, group).locator('option:checked').textContent()).toBe('跟随 · second / swift');
    expect(await fallback(page, group).isDisabled()).toBe(true);
    await reviewChanges(page);
    const change = page.locator('[data-impact="dialogue.group"]');
    expect(await change.textContent()).toContain('联动变化');
    expect(await change.textContent()).toContain('回退 · second / swift');
    await selectModelTab(page, 'profiles');
    await primary(page, group).selectOption('studio::swift');
    expect(await fallback(page, group).inputValue()).toBe('');
    await fallback(page, group).selectOption('studio::composer');
    await reviewChanges(page);
    await change.waitFor({ timeout: 5000 });
    expect(await change.textContent()).toContain('直接修改');
    expect(await change.textContent()).toContain('回退 · studio / composer');
    await selectModelTab(page, 'profiles');
    await groupRow.getByRole('button', { name: '群聊 恢复跟随' }).click();
    await groupRow.getByText('草稿预览').waitFor({ timeout: 5000 });
    expect(await fallback(page, group).locator('option:checked').textContent()).toBe('跟随 · second / swift');
  }, TIMEOUT);

  it('普通用户可查看已发布的首选和回退，保留个人视频偏好，不能改实例配置', async (ctx) => {
    if (skip(ctx)) return;
    const config = modelSettings();
    const page = await openSettings('/settings/model?tab=profiles', { width: 1240, height: 860 }, '.ms-role-row',
      (path) => path === '/v1/auth/me' ? {
        user: { id: 'u2', username: 'reader', role: 'member', subject_id: 's2', must_change_password: false },
        config_revision: 1, test_mode: false, csrf_token: 'csrf',
      } : path === '/v1/settings/config' ? config : undefined);
    expect(await primary(page, 'life.action').isDisabled()).toBe(true);
    expect(await fallback(page, 'life.action').inputValue()).toBe('old::backup');
    expect(await fallback(page, 'life.action').isDisabled()).toBe(true);
    expect(await page.getByRole('button', { name: '快速配置' }).count()).toBe(0);
    expect(await page.getByTestId('settings-card-video').isVisible()).toBe(true);
    await selectModelTab(page, 'providers');
    expect(await page.getByRole('button', { name: '全部探测' }).count()).toBe(0);
    expect(await page.getByRole('button', { name: '新增', exact: true }).count()).toBe(0);
  }, TIMEOUT);
});

function distributionConfig() {
  const base = modelSettings();
  const { providers } = base;
  const standard = { ...everyday, fallback_provider_id: null, fallback_model_id: null };
  const model_routing: import('./types').ModelRouting = {
    default_model: everyday, paused: false,
    scenes: { realtime: { ...standard, model_id: 'composer' } }, groups: [],
  };
  const speech_endpoints: import('./types').SpeechEndpoint[] = [
    { key: 'message:onebot:default', scene: 'message', label: 'QQ · OneBot' },
    { key: 'message:wechat', scene: 'message', label: '微信消息' },
    { key: 'message:web', scene: 'message', label: '网页聊天' },
    { key: 'realtime:web', scene: 'realtime', label: '网页语音通话' },
    { key: 'realtime:embodiment', scene: 'realtime', label: '具身交谈' },
    { key: 'live:custom_http:room', scene: 'live', label: '直播间' },
  ].map(e => ({ ...e, scene: e.scene as import('./types').Scene, available: true, reason: '',
    source: e.scene === 'realtime' ? 'scene' : 'speech', effective: e.scene === 'realtime' ? studio : everyday }));
  const roles = ['life.plan', 'life.action', 'dialogue.fast', 'dialogue.group'];
  return {
    ...base, model_routing, speech_endpoints,
    providers: [...providers, { ...providers[0]!, provider_id: 'green', kind: 'local' }],
    profiles: roles.map(profile => ({ ...standard, profile, enabled: true,
      mode: profile === 'dialogue.group' ? 'action' : 'default', provider_id: '', model_id: '' })),
    profile_resolutions: base.profile_resolutions.map(row => roles.includes(row.profile)
      ? { ...row, effective: everyday, slot: null, source: 'inherited', follows: row.profile === 'dialogue.group' ? 'life.action' : null }
      : row),
  };
}

async function openDistribution(width: number, owner = true, config = distributionConfig()) {
  const page = await openSettings('/settings/model?tab=profiles', { width, height: 880 }, '.ms-routing', (path) => {
    if (!owner && path === '/v1/auth/me') return {
      user: { id: 'u2', role: 'operator', username: 'reader', subject_id: 's2', must_change_password: false },
      csrf_token: 'reader', config_revision: 7, test_mode: false,
    };
    if (path === '/v1/settings/config') return config;
    if (path === '/v1/settings/usage') return { usage: { studio: { used_tokens: 4212 } } };
  });
  page.setDefaultTimeout(4500);
  return { config, page };
}

function withRequestPolicy() {
  const base = distributionConfig();
  const request_policy: import('./types').ModelRequestPolicy = {
    first_response_seconds: 60, timeout_seconds: 120, max_output_tokens: null, daily_token_limit: null,
  };
  return { ...base, request_policy, providers: base.providers.map((p, i) => ({
    ...p, ...request_policy, request_mode: i ? 'custom' as const : 'inherit' as const,
    first_response_seconds: i ? 15 : 60, timeout_seconds: i ? 45 : 120,
    daily_token_limit: i ? 60000 : null, max_output_tokens: i ? 4096 : null,
    effective_max_output_tokens: i ? 4096 : null,
  })) };
}

describe('全局模型请求设置', () => {
  it('直接打开请求页，区分共享用量和在用供应商，校验时限、预览和回读', async ctx => {
    if (skip(ctx)) return;
    const config = withRequestPolicy();
    const writes: import('./types').ModelPatch[] = [];
    const page = await openSettings('/settings/model?tab=requests', { width: 1440, height: 900 }, '.rp-settings', path => {
      if (path === '/v1/settings/config') return config;
      if (path === '/v1/settings/usage') return { usage: { studio: { used_tokens: 4212 } },
        total_tokens: 65432, total_estimated: true, shared_daily_limit: null };
    });
    page.setDefaultTimeout(4500);
    const ui = page.locator('.rp-settings');
    const preview = ui.getByRole('button', { name: '预览改动' });
    const save = ui.getByRole('button', { name: '保存', exact: true });
    const first = ui.getByLabel('首次有效响应（秒）');
    expect(await first.inputValue()).toBe('60');
    expect(await ui.locator('.rp-count').innerText()).toMatch(/约\s*65,432/);
    expect(await ui.locator('.rp-summary').innerText()).toContain('1 家跟随全局');
    await first.fill('130.5');
    expect(await preview.isDisabled()).toBe(true);
    expect(await ui.getByRole('alert').innerText()).toContain('不能超过');
    await ui.getByLabel('整体请求（秒）').fill('180');
    await ui.getByLabel('单次输出上限（tokens）').fill('0');
    expect(await preview.isDisabled()).toBe(true);
    await ui.getByLabel('单次输出上限（tokens）').fill('2048');
    expect(await ui.locator('.rp-row').innerText()).toContain('输出 2,048');
    await ui.getByLabel('每日共享额度（tokens）').fill('60000');
    await page.locator('.pm-main').getByText('供应商管理').click();
    await ui.getByText('继续编辑').click();
    expect(await first.inputValue()).toBe('130.5');
    const policy = { first_response_seconds: 130.5, timeout_seconds: 180, max_output_tokens: 2048, daily_token_limit: 60000 };
    const providers = config.providers.map(p => ({
      ...p, ...p.request_mode === 'inherit' ? { ...policy, daily_token_limit: null } : {},
      effective_max_output_tokens: 2048,
    }));
    let verified = false;
    await page.route('**/v1/settings/resolve', route => route.fulfill(json({
      ...config, request_policy: policy, providers: verified ? providers : config.providers,
    })));
    await page.route('**/v1/settings/models', route => {
      writes.push(route.request().postDataJSON());
      config.request_policy = policy;
      return route.fulfill(json({ published_revision: ++config.revision }));
    });
    await preview.click();
    await ui.getByText(/今日已达到拟设额度/).waitFor();
    await ui.getByText(/服务端未确认请求设置/).waitFor();
    expect(await save.isDisabled()).toBe(true);
    verified = true;
    await ui.getByText('重新预览').click();
    await ui.getByText(/首次有效响应 · 60 → 130.5 秒/).waitFor();
    await save.click();
    await ui.getByText(/当前配置与预览不一致/).waitFor();
    expect(await ui.getByText('已保存', { exact: true }).count()).toBe(0);
    config.providers = providers;
    await ui.getByText('核对保存结果').click();
    await ui.getByText('已保存', { exact: true }).waitFor();
    expect(writes).toEqual([{ request_policy: policy, expected_revision: config.revision - 1 }]);
    expect(await ui.locator('progress').getAttribute('max')).toBe('60000');
    expect(await ui.locator('.rp-row').innerText()).toContain('首次 15 秒');
    expect(await preview.isDisabled()).toBe(true);

    for (const width of [1440, 375, 320]) {
      await page.setViewportSize({ width, height: 900 });
      for (const theme of ['light', 'dark']) {
        await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
        expect(await overflowX(page)).toBeLessThanOrEqual(1);
        expect(await page.locator('.pm-main').evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
        if (process.env.LING_REQUEST_SHOTS_DIR) {
          const prefix = process.env.LING_REQUEST_SHOTS_DIR + '/global-' + width + '-' + theme;
          await ui.locator('h2').scrollIntoViewIfNeeded();
          await page.screenshot({ path: prefix + '.png' });
          if (width < 500) {
            await ui.locator('.rp-summary').scrollIntoViewIfNeeded();
            await page.screenshot({ path: prefix + '-usage.png' });
          }
        }
      }
    }
  }, TIMEOUT);

  it('按供应商单独设置后可以切回继承，丢弃草稿不改变全局设置', async ctx => {
    if (skip(ctx)) return;
    const config = withRequestPolicy();
    const { page } = await openDistribution(1360, true, config);
    const ui = page.locator('.ms-routing');
    const writes: import('./types').ModelPatch[] = [];
    function proposed(patch: import('./types').ModelPatch) {
      const input = patch.providers![0]!;
      return config.providers.map(p => p.provider_id === input.provider_id
        ? { ...p, ...input, effective_max_output_tokens: input.max_output_tokens } : p);
    }
    await page.route('**/v1/settings/resolve', route => route.fulfill(json({
      ...config, providers: proposed(route.request().postDataJSON()),
    })));
    await page.route('**/v1/settings/models', route => {
      const patch = route.request().postDataJSON();
      writes.push(patch);
      Object.assign(config, { providers: proposed(patch) });
      return route.fulfill(json({ published_revision: ++config.revision }));
    });
    await ui.getByText('供应商管理').click();
    await ui.locator('.pm-overview-row[data-provider="studio"] .pm-name').first().click();
    await ui.getByText('连接设置', { exact: true }).click();
    const detail = ui.locator('.rp-connection');
    const open = async () => {
      if (!(await detail.evaluate(e => e.hasAttribute('open')))) await detail.locator('summary').click();
    };
    await open();
    await detail.getByRole('radio', { name: '单独设置' }).check();
    const first = detail.getByLabel('首次有效响应（秒）');
    await first.fill('150');
    expect(await detail.getByRole('alert').innerText()).toContain('不能超过');
    await first.fill('20');
    await detail.getByLabel('本供应商每日额度（tokens）').fill('75000');
    await detail.getByRole('radio', { name: '跟随全局' }).check();
    expect(await first.count()).toBe(0);
    await detail.getByRole('radio', { name: '单独设置' }).check();
    expect(await first.inputValue()).toBe('20');
    if (process.env.LING_REQUEST_SHOTS_DIR) await page.screenshot({
      path: process.env.LING_REQUEST_SHOTS_DIR + '/provider.png', fullPage: true,
    });
    const save = async () => {
      await ui.getByText('预览改动').click();
      await ui.getByRole('button', { name: '保存', exact: true }).click();
      await ui.getByText('连接设置', { exact: true }).click();
      await open();
    };
    await save();
    expect(writes[0]!.request_policy).toBeUndefined();
    expect(writes[0]!.providers?.[0]).toMatchObject({ request_mode: 'custom', first_response_seconds: 20, daily_token_limit: 75000 });
    await detail.getByRole('radio', { name: '跟随全局' }).check();
    await save();
    expect(writes[1]!.providers?.[0]).toMatchObject({ request_mode: 'inherit', first_response_seconds: 60, daily_token_limit: null });
    await ui.locator('.pm-main').getByText('请求设置').click();
    await ui.getByLabel('整体请求（秒）').fill('180');
    await ui.locator('.pm-main').getByText('模型分配').click();
    await ui.getByText('放弃改动').click();
    await ui.locator('.pm-main').getByText('请求设置').click();
    expect(await ui.getByLabel('整体请求（秒）').inputValue()).toBe('120');
  }, TIMEOUT);

  it('只读用户能看有效值，用量读取不完整时不显示零', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openDistribution(375, false, withRequestPolicy());
    await page.locator('.pm-main').getByText('请求设置').click();
    const ui = page.locator('.rp-settings');
    await ui.getByText('暂时读不到用量。').waitFor();
    expect(await ui.getByLabel('首次有效响应（秒）').isDisabled()).toBe(true);
    expect(await ui.locator('input:enabled').count()).toBe(0);
    expect(await ui.getByText('预览改动').count()).toBe(0);
  }, TIMEOUT);
});

describe('模型分工与场景选择', () => {
  it('默认模型只改备用也能保存、回读和清除，独立场景不变', async ctx => {
    if (skip(ctx)) return;
    const { page, config } = await openDistribution(1340);
    const ui = page.locator('.ms-routing');
    const card = ui.getByRole('region', { name: '默认模型' });
    const edit = card.getByRole('button', { name: '更换默认模型' });
    const backup = ui.getByRole('button', { name: /^备用模型，/ });
    const save = ui.getByRole('button', { name: '保存', exact: true });
    const original = config.model_routing;
    const pair = { ...everyday, fallback_provider_id: 'green', fallback_model_id: 'swift' };
    const writes: unknown[] = [];
    await page.route('**/v1/settings/resolve', route =>
      route.fulfill(json({ ...config, ...route.request().postDataJSON() })));
    await page.route('**/v1/settings/models', route => {
      const data = route.request().postDataJSON();
      writes.push(data);
      config.model_routing = data.model_routing;
      return route.fulfill(json({ published_revision: ++config.revision }));
    });

    await card.getByRole('button', { name: '备用模型' }).click();
    expect(await save.isDisabled()).toBe(true);
    await backup.click();
    expect(await ui.getByRole('option', { name: /swift.*studio/ }).count()).toBe(0);
    await ui.getByRole('option', { name: /swift.*green/ }).click();
    await ui.locator('.lx-impact').filter({ hasText: /另一条连接/ }).waitFor();
    await save.click();
    await card.getByText('备用 · swift · green').waitFor();
    expect(writes).toEqual([{ expected_revision: 7, model_routing: { ...original, default_model: pair } }]);
    expect(await ui.locator('[data-allocation="dialogue.fast"]').innerText()).toContain('备用 · swift · green');
    expect(await ui.locator('.lx-scene').innerText()).not.toContain('green');

    await page.setViewportSize({ width: 320, height: 760 });
    await page.reload();
    await card.getByText('备用 · swift · green').waitFor();
    expect(await overflowX(page)).toBeLessThanOrEqual(1);
    await edit.click();
    expect(await backup.getAttribute('aria-label')).toContain('swift · green');
    await backup.click();
    await ui.getByRole('option', { name: /composer.*studio/ }).click();
    await ui.locator('.lx-impact').filter({ hasText: /composer · studio/ }).waitFor();
    await ui.getByRole('button', { name: '取消编辑' }).click();
    await edit.click();
    expect(await backup.getAttribute('aria-label')).toContain('swift · green');
    await backup.click();
    await ui.getByRole('option', { name: '不使用备用' }).click();
    await ui.getByText(/移除原备用/).waitFor();
    expect(await overflowX(page)).toBeLessThanOrEqual(1);
    await save.click();
    await card.getByRole('button', { name: '备用模型' }).waitFor();
    expect(writes).toHaveLength(2);
    expect(writes[1]).toEqual({ expected_revision: 8, model_routing: original });
    expect(await card.innerText()).not.toContain('green');
  }, TIMEOUT);

  for (const [key, option] of [['dialogue.fast', '跟随默认'], ['dialogue.group', '跟随行动判断']] as const) {
    it(`切换到默认备用时预览跨连接提醒 · ${option}`, async ctx => {
      if (skip(ctx)) return;
      const config = distributionConfig();
      config.model_routing.default_model = { ...everyday, fallback_provider_id: 'green', fallback_model_id: 'swift' };
      config.model_routing.paused = key === 'dialogue.fast';
      config.profiles = config.profiles.map(p => p.profile === key ? { ...p, ...everyday, mode: 'fixed' } : p);
      const inherited = config.profile_resolutions;
      config.profile_resolutions = inherited.map(row =>
        row.profile === key ? { ...row, source: 'explicit', follows: null } : row);
      const { page } = await openDistribution(1340, true, config);
      await page.route('**/v1/settings/resolve', route => route.fulfill(json({
        ...config, ...route.request().postDataJSON(), profile_resolutions: inherited,
      })));
      const ui = page.locator('.ms-routing');
      if (key === 'dialogue.group') await ui.locator('.lx-chain').filter({ hasText: '自主行为' }).click();
      await ui.locator(`[data-allocation="${key}"] .lx-pick`).click();
      const sheet = ui.getByRole('region', { name: '分配详情' });
      await sheet.getByRole('button', { name: /^首选模型，/ }).click();
      await sheet.getByRole('option', { name: new RegExp(option) }).click();
      const changes = await sheet.locator('.lx-impact').innerText();
      expect(changes).toContain('备用模型 swift · green');
      expect(changes).toContain('另一条连接');
    }, TIMEOUT);
  }

  it('默认备用未被预览或回读确认时不显示保存成功', async ctx => {
    if (skip(ctx)) return;
    const { page, config } = await openDistribution(375);
    const ui = page.locator('.ms-routing');
    let writes = 0;
    await page.route('**/v1/settings/resolve', route =>
      route.fulfill(json({ ...config, ...route.request().postDataJSON() })));
    await page.route('**/v1/settings/resolve', route => route.fulfill(json(config)), { times: 1 });
    await page.route('**/v1/settings/models', route => {
      writes++;
      return route.fulfill(json({ published_revision: ++config.revision }));
    });
    await ui.getByRole('button', { name: '更换默认模型' }).click();
    await ui.getByRole('button', { name: '备用模型' }).click();
    await ui.getByRole('button', { name: /^备用模型，/ }).click();
    await ui.getByRole('option', { name: /composer.*studio/ }).click();
    const save = ui.getByRole('button', { name: '保存', exact: true });
    await ui.getByText(/分配预览不完整/).waitFor();
    expect(await save.isDisabled()).toBe(true);
    await ui.getByText('重新预览', { exact: true }).click();
    await save.click();
    await ui.getByText(/当前配置与预览不一致/).waitFor();
    expect(await ui.getByText('已保存').count()).toBe(0);
    expect(writes).toBe(1);
  }, TIMEOUT);

  it('今日用量按供应商和职责显示调用次数、用量和缓存命中率，刷新后区分零与未知', async ctx => {
    if (skip(ctx)) return;
    const first = { calls: 2, cache_input_tokens: 1000, cached_tokens: 80, cache_hit_ratio: 0.08 };
    const second = { calls: 1, cache_input_tokens: 500, cached_tokens: 500, cache_hit_ratio: 1 };
    const unknown = { calls: 1, cache_input_tokens: 0, cached_tokens: 0, cache_hit_ratio: null };
    const miss = { calls: 1, cache_input_tokens: 100, cached_tokens: 0, cache_hit_ratio: 0 };
    let daily: unknown = {
      usage: {
        studio: { ...first, used_tokens: 1300 },
        green: { ...second, used_tokens: 550 },
        other: { ...unknown, used_tokens: 30, estimated: true },
        live: { ...unknown, used_tokens: 10 },
      },
      profile_usage: [
        { profile: 'dialogue.fast', ...first, tokens: 1300 },
        { profile: 'life.action', ...second, tokens: 550 },
        { profile: 'life.plan', ...unknown, tokens: 30, estimated: true },
        { profile: 'realtime.voice', ...unknown, tokens: 10 },
      ],
    };
    const page = await openSettings('/settings/model', { width: 1360, height: 860 }, '.ms-routing', path => {
      if (path === '/v1/settings/config') return distributionConfig();
      if (path === '/v1/settings/usage') return daily;
    });
    page.setDefaultTimeout(4500);
    const ui = page.locator('.ms-routing');
    const button = ui.locator('.lx-top').getByRole('button', { name: /今日/ });
    const lane = ui.locator('.lx-head .lx-usage-summary');
    expect(await lane.innerText()).toContain('2 次');
    expect(await lane.innerText()).toContain('8%');
    await button.click();
    const summary = ui.locator('.lx-usage-summary');
    // 580 / 1500. Neither the mean of provider rates nor a share of total tokens.
    expect(await summary.innerText()).toContain('5 次');
    expect(await summary.innerText()).toContain('约 1,890 tokens');
    expect(await summary.innerText()).toContain('38.67%');
    const providers = ui.getByRole('table', { name: '供应商' });
    const roles = ui.getByRole('table', { name: '职责' });
    const row = async (table: typeof providers, name: string) =>
      table.getByRole('row').filter({ hasText: name }).getByRole('cell').allTextContents();
    expect(await row(providers, 'studio')).toEqual(['2', '1,300', '8%']);
    expect(await row(providers, 'green')).toEqual(['1', '550', '100%']);
    expect(await row(providers, 'other')).toEqual(['1', '约 30', '—']);
    expect(await row(roles, '说话模型')).toEqual(['2', '1,300', '8%']);
    expect(await row(roles, '实时语音')).toEqual(['1', '10', '—']);
    expect(await roles.innerText()).not.toContain('realtime.voice');
    for (const theme of ['light', 'dark']) {
      await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
      for (const width of [1360, 375, 320]) {
        await page.setViewportSize({ width, height: 840 });
        expect(await overflowX(page)).toBeLessThanOrEqual(1);
        expect(await ui.getByRole('table').evaluateAll(tables =>
          tables.every(t => t.getBoundingClientRect().right <= window.innerWidth))).toBe(true);
      }
    }
    daily = {
      usage: { studio: { ...miss, used_tokens: 120 } },
      profile_usage: [{ profile: 'dialogue.fast', ...miss, tokens: 120 }],
    };
    await ui.getByRole('button', { name: '重新读取' }).click();
    await providers.getByText('0%', { exact: true }).waitFor();
    expect(await row(roles, '说话模型')).toEqual(['1', '120', '0%']);
    expect(await summary.innerText()).toContain('1 次');
    const boundary = { calls: 1, cache_input_tokens: 32, cached_tokens: 1, cache_hit_ratio: 0.03125 };
    daily = {
      usage: { studio: { ...boundary, used_tokens: 37 } },
      profile_usage: [{ profile: 'dialogue.fast', ...boundary, tokens: 37 }],
    };
    await ui.getByRole('button', { name: '重新读取' }).click();
    await providers.getByText('3.13%', { exact: true }).waitFor();
    expect(await summary.innerText()).toContain('3.13%');
    expect(await row(roles, '说话模型')).toEqual(['1', '37', '3.13%']);
    daily = { usage: {}, profile_usage: [] };
    await ui.getByRole('button', { name: '重新读取' }).click();
    await ui.getByText('暂无用量记录').waitFor();
    expect(await button.innerText()).toBe('今日用量');
    daily = { usage: {}, profile_usage: null };
    await ui.getByRole('button', { name: '重新读取' }).click();
    await ui.getByText('暂时无法读取今日用量').waitFor();
    expect(await ui.getByRole('table').count()).toBe(0);
  }, TIMEOUT);

  it('今日用量保留旧接口的 token 记录，不推算调用次数和缓存命中率', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openDistribution(375, false);
    const ui = page.locator('.ms-routing');
    await ui.getByRole('button', { name: /今日/ }).click();
    const providers = ui.getByRole('table', { name: '供应商' });
    expect(await providers.getByRole('cell').allTextContents()).toEqual(['—', '4,212', '—']);
    expect(await ui.getByText('查看调用记录', { exact: false }).count()).toBe(0);
  }, TIMEOUT);

  it('自主反思可独立指定、停用和恢复跟随，额度与主路由分别核对', async ctx => {
    if (skip(ctx)) return;
    const config = distributionConfig();
    const role = 'reflection';
    config.known_profiles.push(role);
    config.profile_capabilities[role] = 'chat';
    const inherited: ProfileResolution = {
      profile: role, enabled: true, source: 'inherited', follows: 'memory.extract', effective: studio,
      slot: null, requested: null, fell_back: false, reason: '',
    };
    config.profile_resolutions.push(inherited);
    config.model_routing.reflection_daily_limit = 0;
    const { page } = await openDistribution(375, true, config);
    const ui = page.locator('.ms-routing');
    const writes: ProfileDraftInput[][] = [];
    const updated = (data: { profiles: ProfileDraftInput[]; model_routing?: unknown }) => {
      const selection = data.profiles[0]!;
      const row = !selection.enabled ? { ...inherited, enabled: false, effective: null, follows: null, source: 'unavailable' }
        : selection.mode === 'slot' ? inherited : { ...inherited, source: 'explicit', follows: null,
          effective: { provider_id: selection.provider_id, model_id: selection.model_id } };
      return { ...config, profiles: [...config.profiles.filter(p => p.profile !== role), selection],
        model_routing: data.model_routing ?? config.model_routing,
        profile_resolutions: config.profile_resolutions.map(item => item.profile === role ? row : item) };
    };
    await page.route('**/v1/settings/resolve', route => route.fulfill(json(updated(route.request().postDataJSON()))));
    await page.route('**/v1/settings/models', route => {
      const data = route.request().postDataJSON();
      writes.push(data.profiles);
      Object.assign(config, updated(data));
      return route.fulfill(json({ published_revision: ++config.revision }));
    });
    await ui.locator('.lx-chain').filter({ hasText: '反思记忆' }).click();
    const edit = ui.getByRole('button', { name: /^设置自主反思/ });
    const pick = ui.getByRole('button', { name: /^首选模型，/ });
    const save = ui.getByRole('button', { name: '保存', exact: true });
    expect(await edit.getAttribute('aria-label')).toContain('跟随记忆提炼');
    await edit.click();
    const statementNote = ui.locator('.lx-note').filter({ hasText: '自述' });
    expect(await statementNote.allTextContents()).toEqual([expect.stringContaining('可从已送达的私聊回复中摘录自述')]);
    await pick.click();
    expect(await ui.getByRole('option', { name: /跟随默认/ }).count()).toBe(0);
    await ui.getByRole('combobox').fill('swift green');
    await ui.getByRole('option').click();
    const limit = ui.getByRole('spinbutton', { name: /事后反思/ });
    expect(await statementNote.allTextContents()).toEqual([expect.stringContaining('已有自述保留')]);
    expect(await limit.inputValue()).toBe('0');
    await limit.fill('-1');
    expect(await save.isDisabled()).toBe(true);
    await limit.fill('3');
    await ui.getByText(/每天最多额外请求 3 次/).waitFor();
    expect(await overflowX(page)).toBeLessThanOrEqual(1);
    await save.click();
    await edit.waitFor();
    for (const [name, note] of [[/停用/, '停止摘录自述'], [/跟随记忆提炼/, '可从已送达的私聊回复中摘录自述']] as const) {
      await edit.click();
      await pick.click();
      await ui.getByRole('option', { name }).click();
      expect(await statementNote.allTextContents()).toEqual([expect.stringContaining(note)]);
      expect(await overflowX(page)).toBeLessThanOrEqual(1);
      await save.click();
      await edit.waitFor();
    }
    expect(writes).toMatchObject([
      [{ profile: role, mode: 'fixed', provider_id: 'green', model_id: 'swift' }],
      [{ profile: role, enabled: false }],
      [{ profile: role, mode: 'slot', enabled: true, provider_id: '', model_id: '', fallback_provider_id: null }],
    ]);
    expect(config.model_routing.reflection_daily_limit).toBe(3);
    expect(await edit.getAttribute('aria-label')).toContain('跟随记忆提炼');
  }, TIMEOUT);

  async function openConnection(config = distributionConfig()) {
    const { page } = await openDistribution(1340, true, config);
    const ui = page.locator('.ms-routing');
    await ui.locator('.lx-scene').click();
    await ui.getByRole('button', { name: /^首选模型，/ }).click();
    await ui.locator('.lx-menu-add button').click();
    await ui.getByText('连接设置与测试').click();
    const drawer = page.locator('dialog.ms-drawer');
    await drawer.waitFor();
    return { page, drawer };
  }

  it('接入抽屉区分连接成功、超时未确认和鉴权失败', async ctx => {
    if (skip(ctx)) return;
    const { page, drawer } = await openConnection();
    for (const [status, detail, label] of [
      ['available', '', '正常'], ['inconclusive', '请求超时', '未确认'], ['unavailable', '401', '失败'],
    ] as const) {
      await page.route('**/providers/studio/probe', route => route.fulfill(json({
        provider_id: 'studio', status, ok: status === 'available', detail: detail + ' do-not-echo',
        latency_ms: 5, models: [],
      })), { times: 1 });
      await drawer.getByText('探测连通并拉取模型列表').click();
      await drawer.locator('.ms-probe-pill').filter({ hasText: label }).waitFor();
      expect(await drawer.innerText()).not.toContain('do-not-echo');
    }
    await page.route('**/providers/studio/probe', route => route.abort());
    await drawer.getByText('探测连通并拉取模型列表').click();
    await drawer.locator('.ms-probe-pill').filter({ hasText: '未确认' }).waitFor();
  }, TIMEOUT);

  it('接入抽屉保护已分配的型号，未分配的型号仍可移除', async ctx => {
    if (skip(ctx)) return;
    const { drawer } = await openConnection();
    for (const id of ['swift', 'composer']) {
      expect(await drawer.getByLabel('移除模型 ' + id).isDisabled()).toBe(true);
      const group = drawer.getByRole('radiogroup', { name: '模型 ' + id, exact: true });
      expect(await group.getByRole('radio', { name: '启用' }).isEnabled()).toBe(true);
      expect(await group.getByRole('radio', { name: '停用' }).isEnabled()).toBe(true);
    }
    await drawer.getByLabel('移除模型 archive').click();
    expect(await drawer.locator('.ms-drawer-model').count()).toBe(2);
  }, TIMEOUT);

  for (const kind of ['默认', '场景']) {
    it(`接入抽屉识别仅用于${kind}备用的型号，同名的另一条连接不受影响`, async ctx => {
      if (skip(ctx)) return;
      const config = distributionConfig();
      const backup = { fallback_provider_id: 'studio', fallback_model_id: 'archive' };
      if (kind === '默认') config.model_routing.default_model = { ...everyday, ...backup };
      else config.model_routing.scenes.realtime = { ...studio, ...backup };
      const { page, drawer } = await openConnection(config);
      expect(await drawer.getByLabel('移除模型 archive').isDisabled()).toBe(true);
      await drawer.getByLabel('关闭供应商配置').click();
      const ui = page.locator('.ms-routing');
      await ui.getByRole('button', { name: /^连接，/ }).click();
      await ui.getByRole('option', { name: /green/ }).click();
      await ui.getByText('连接设置与测试').click();
      expect(await drawer.getByLabel('移除模型 archive').isEnabled()).toBe(true);
    }, TIMEOUT);
  }

  it('只展示已分配场景，搜索并区分同型号，收到保存响应后还要回读', async ctx => {
    if (skip(ctx)) return;
    const { page, config } = await openDistribution(1340);
    const ui = page.locator('.ms-routing');
    const writes: unknown[] = [];
    let release!: () => void;
    const hold = new Promise<void>(resolve => { release = resolve; });
    await page.route('**/v1/settings/resolve', route => {
      const changes = route.request().postDataJSON();
      const picked = changes.model_routing.groups[0];
      return route.fulfill(json({ ...config, ...changes, speech_endpoints: config.speech_endpoints.map(e =>
        picked.endpoints.includes(e.key) ? { ...e, source: 'group', effective: picked } : e) }));
    });
    await page.route('**/v1/settings/models', route => {
      const data = route.request().postDataJSON();
      writes.push(data);
      config.model_routing = data.model_routing;
      config.revision++;
      const picked = config.model_routing.groups[0]!;
      for (const e of config.speech_endpoints) {
        if (picked.endpoints.includes(e.key)) { e.source = 'group'; e.effective = picked; }
      }
      return route.fulfill(json({ published_revision: config.revision }));
    });
    await page.route('**/v1/settings/config', async route => {
      await hold;
      await route.fulfill(json(config));
    });
    expect(await ui.locator('.lx-chain').count()).toBe(5);
    expect(await page.getByRole('tab').count()).toBe(0);
    expect(await ui.innerText()).not.toMatch(/默认槽位|供应商与模型|发布与回滚/);
    expect(await ui.locator('.lx-scene').count()).toBe(1);
    await ui.getByText('添加分组').click();
    await ui.getByText('选择渠道（可多选）').click();
    await ui.getByRole('checkbox', { name: /OneBot/ }).check();
    await ui.getByRole('checkbox', { name: /微信消息/ }).check();
    await ui.getByText('完成选择').click();
    const primary = ui.getByRole('button', { name: /^首选模型/ });
    await primary.click();
    const search = ui.getByRole('combobox');
    await search.fill('swift green');
    expect(await ui.getByRole('option').count()).toBe(1);
    await search.press('ArrowDown');
    expect(writes).toHaveLength(0);
    await search.press('Enter');
    expect(await primary.innerText()).toContain('green');
    await primary.click();
    expect(await ui.getByRole('option', { selected: true }).count()).toBe(1);
    expect(await ui.getByRole('option', { selected: true }).innerText()).toContain('green');
    expect(await ui.locator('[role=option]:disabled').count()).toBe(2);
    await search.fill('missing');
    expect(await ui.getByText('没有匹配的结果').count()).toBe(1);
    await ui.getByLabel('清空搜索').click();
    await search.press('Escape');
    expect(await primary.innerText()).toContain('green');
    await ui.getByRole('button', { name: '保存', exact: true }).click();
    await expect.poll(() => writes.length).toBe(1);
    expect(writes[0]).toMatchObject({ expected_revision: 7, model_routing: {
      groups: [{ endpoints: ['message:onebot:default', 'message:wechat'], provider_id: 'green', model_id: 'swift' }],
    } });
    expect(await ui.getByText('已保存').count()).toBe(0);
    release();
    await ui.getByText('已保存').waitFor();
    await ui.getByText('查看分配').click();
    await ui.getByLabel('搜索平台或场景').fill('微信');
    expect(await ui.locator('.lx-row').innerText()).toContain('green');
    expect(await ui.locator('.lx-row').innerText()).toContain('自选');
    expect(writes).toHaveLength(1);
  }, TIMEOUT);

  it('窄屏深色与减少动态，键盘跳过失效项，点外部或取消不提交', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openDistribution(320);
    await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
    const writes = recordWrites(page);
    const ui = page.locator('.ms-routing');
    await ui.locator('.lx-chain').filter({ hasText: '语言与互动' }).click();
    await ui.getByText('添加分组').click();
    await ui.getByRole('button', { name: /^首选模型/ }).click();
    const search = ui.getByRole('combobox');
    await search.press('ArrowDown');
    await search.press('ArrowDown');
    await search.press('ArrowDown');
    expect(await ui.locator('[data-cursor]').innerText()).toContain('green');
    expect(await ui.getByRole('option', { selected: true }).count()).toBe(0);
    const rect = await ui.locator('.lx-fly').boundingBox();
    expect(rect!.x).toBeGreaterThanOrEqual(0);
    expect(rect!.x + rect!.width).toBeLessThanOrEqual(320);
    expect(await ui.locator('.lx-opt').first().evaluate(e => getComputedStyle(e).transitionDuration)).toBe('0s');
    await ui.locator('.lx-head h2').click();
    expect(await search.count()).toBe(0);
    await ui.getByRole('button', { name: '取消', exact: true }).click();
    await ui.getByText('全部用途').click();
    expect(await ui.locator('.lx-chain:visible').count()).toBe(5);
    expect(writes).toHaveLength(0);
  }, TIMEOUT);

  it('只读账号可查来源，不能更换或分配', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openDistribution(1340, false);
    const ui = page.locator('.ms-routing');
    expect(await ui.getByText('添加分组').count()).toBe(0);
    expect(await ui.getByLabel('更换默认模型').count()).toBe(0);
    expect(await ui.getByRole('button', { name: '备用模型' }).count()).toBe(0);
    expect(await ui.locator('.lx-pick').isDisabled()).toBe(true);
    await ui.getByText('查看分配').click();
    expect(await ui.locator('.lx-row').count()).toBe(6);
  }, TIMEOUT);
});

describe('模型分工与场景选择 · 保护未保存的更改', () => {
  it('在不同连接各接入一次型号，保留两个选择并说明备用影响', async ctx => {
    if (skip(ctx)) return;
    const { page, config } = await openDistribution(1340);
    const ui = page.locator('.ms-routing');
    let preview: import('./types').ModelPatch = {};
    await page.route('**/v1/settings/resolve', route => {
      preview = route.request().postDataJSON();
      return route.fulfill(json({ ...config, ...preview }));
    });
    await ui.locator('.lx-scene').click();
    await ui.getByRole('button', { name: /^首选模型，/ }).click();
    await ui.locator('.lx-menu-add button').click();
    await ui.getByLabel('或填写模型 ID').fill('custom-primary');
    await ui.getByText('选用此模型').click();
    await ui.getByRole('region', { name: '分配详情' }).getByRole('button', { name: '备用模型', exact: true }).click();
    await ui.getByRole('button', { name: /^备用模型，/ }).click();
    await ui.locator('.lx-menu-add button').click();
    await ui.getByRole('button', { name: /^连接，/ }).click();
    await ui.getByRole('option', { name: /green/ }).click();
    await ui.getByLabel('或填写模型 ID').fill('custom-backup');
    await ui.getByText('选用此模型').click();
    await ui.locator('.lx-impact').filter({ hasText: /另一条连接/ }).waitFor();
    expect(preview.providers?.map(p => p.provider_id)).toEqual(['studio', 'green']);
    expect(preview.model_routing?.scenes.realtime).toMatchObject({
      provider_id: 'studio', model_id: 'custom-primary', fallback_provider_id: 'green', fallback_model_id: 'custom-backup',
    });
    await page.getByTestId('nav-daily').click();
    expect(await page.getByTestId('nav-system').getAttribute('aria-pressed')).toBe('true');
    await ui.getByText('继续编辑').click();
    expect(await ui.getByRole('button', { name: /^首选模型，/ }).innerText()).toContain('custom-primary');
    await ui.getByRole('button', { name: '取消', exact: true }).click();
    expect(await ui.locator('.lx-scene').innerText()).toContain('composer');
  }, TIMEOUT);

  it('超时先回读，回读失败时核对按钮不会重复写入', async ctx => {
    if (skip(ctx)) return;
    const { page, config } = await openDistribution(1340);
    const ui = page.locator('.ms-routing');
    let reads = 0;
    let writes = 0;
    await page.route('**/v1/settings/resolve', route => route.fulfill(json(config)));
    await page.route('**/v1/settings/models', route => {
      writes++;
      config.log_access_denials = route.request().postDataJSON().log_access_denials;
      config.revision++;
      return route.abort();
    });
    await page.route('**/v1/settings/config', route => ++reads === 1 ? route.abort() : route.fulfill(json(config)));
    await ui.getByText('测试与日志').click();
    await ui.getByLabel('记录被拒绝的接入请求').uncheck();
    await ui.getByText('保存', { exact: true }).click();
    await ui.getByText('核对保存结果').waitFor();
    expect(await ui.getByText('已保存').count()).toBe(0);
    await ui.getByText('核对保存结果').click();
    await ui.getByText('已保存').waitFor();
    expect(writes).toBe(1);
    expect(reads).toBe(2);
    expect(config.log_access_denials).toBe(false);
  }, TIMEOUT);
});

describe('供应商管理', () => {
  it('新增连接不预填额度，原连接保留显式限额，保存时允许单独设置日限额', async ctx => {
    if (skip(ctx)) return;
    const config = distributionConfig();
    Object.assign(config.providers[0]!, { daily_token_limit: 60000, max_output_tokens: 4096 });
    const { page } = await openDistribution(1360, true, config);
    const ui = page.locator('.ms-routing');
    const writes: import('./types').ModelPatch[] = [];
    await page.route('**/v1/settings/resolve', route => route.fulfill(json({ ...config, ...route.request().postDataJSON() })));
    await page.route('**/v1/settings/models', route => {
      writes.push(route.request().postDataJSON());
      return route.fulfill(json({ published_revision: ++config.revision }));
    });
    await ui.getByText('供应商管理').click();
    await ui.locator('.pm-overview-row[data-provider="studio"] .pm-name').first().click();
    await ui.getByText('连接设置', { exact: true }).click();
    const daily = ui.getByLabel('日限额（tokens）');
    const output = ui.getByLabel('单次输出上限（tokens）');
    expect(await daily.inputValue()).toBe('60000');
    expect(await output.inputValue()).toBe('4096');
    await ui.getByRole('button', { name: '新增供应商' }).click();
    await ui.getByText('高级参数（超时与额度）').click();
    expect(await daily.inputValue()).toBe('');
    expect(await output.inputValue()).toBe('');
    await ui.getByLabel('显示名称 / ID').fill('new-connection');
    await ui.getByLabel('接口协议').selectOption('openai_compatible');
    await ui.getByLabel('API Base URL').fill('https://new.invalid/v1');
    await daily.fill('75000');
    await ui.getByText('预览改动').click();
    await ui.getByRole('button', { name: '保存', exact: true }).click();
    await expect.poll(() => writes.length).toBe(1);
    expect(writes[0]?.providers).toMatchObject([
      { provider_id: 'new-connection', daily_token_limit: 75000, max_output_tokens: -1 },
    ]);
  }, TIMEOUT);

  it('供应商面板和当前配色同步，窄屏能完整操作且切换外观保留草稿', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openDistribution(1360, true);
    const ui = page.locator('.ms-routing');
    await ui.getByText('供应商管理').click();
    await ui.locator('.pm-overview-row[data-provider="studio"] .pm-name').first().click();
    const model = ui.getByRole('radiogroup', { name: '模型 swift' });
    await model.getByRole('radio', { name: '停用' }).check();
    await page.getByTestId('theme-toggle').click();
    const panel = page.getByRole('dialog', { name: '外观' });
    await panel.getByRole('radio', { name: '夜间' }).check();
    await panel.getByRole('radio', { name: '藤紫' }).check();
    await page.keyboard.press('Escape');
    await page.setViewportSize({ width: 320, height: 820 });
    await model.waitFor();
    expect(await model.getByRole('radio', { name: '停用' }).isChecked()).toBe(true);
    const report = await ui.evaluate((element) => {
      const styles = getComputedStyle(element);
      return {
        ink: styles.color,
        clipped: [...element.querySelectorAll('.pm-model-row,.pm-header,.binary-choice')]
          .some(node => node.scrollWidth > node.clientWidth + 1),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      };
    });
    expect(report.ink).toBe(await page.locator('body').evaluate(node => getComputedStyle(node).color));
    expect(report.clipped).toBe(false);
    expect(report.overflow).toBeLessThanOrEqual(1);
  }, TIMEOUT);

  it('两个型号同时开启，参数只影响当前连接，清空一项时仍保留另一项', async ctx => {
    if (skip(ctx)) return;
    const { page, config } = await openDistribution(1360);
    const writes: import('./types').ModelPatch[] = [];
    const ui = page.locator('.ms-routing');
    await page.route('**/v1/settings/resolve', route => route.fulfill(json({ ...config, ...route.request().postDataJSON() })));
    await page.route('**/v1/settings/models', route => {
      const data = route.request().postDataJSON();
      writes.push(data);
      config.providers[0] = { ...config.providers[0], ...data.providers[0] };
      return route.fulfill(json({ published_revision: ++config.revision }));
    });
    await ui.getByText('供应商管理').click();
    await ui.locator('.pm-overview-row[data-provider="studio"] .pm-name').first().click();
    const swift = ui.getByRole('radiogroup', { name: '模型 swift' });
    const sibling = ui.getByRole('radiogroup', { name: '模型 composer' }).getByRole('radio', { name: '启用' });
    const provider = ui.getByRole('radiogroup', { name: '供应商 studio' });
    const off = swift.getByRole('radio', { name: '停用' });
    await off.check();
    expect(await off.evaluate(el => el === document.activeElement)).toBe(true);
    expect(await off.isChecked()).toBe(true);
    expect(await sibling.isChecked()).toBe(true);
    await provider.getByRole('radio', { name: '停用' }).check();
    await provider.getByRole('radio', { name: '启用' }).check();
    expect(await off.isChecked()).toBe(true);
    await off.press('ArrowRight');
    await ui.getByLabel('设置模型 swift').click();
    expect(await swift.getByRole('radio', { name: '启用' }).isChecked()).toBe(true);
    expect(await sibling.isChecked()).toBe(true);
    expect(writes).toHaveLength(0);
    const preview = ui.getByText('预览改动');
    await ui.getByLabel('上下文窗口').fill('65536');
    for (const value of ['-1', '0', '3.4', '65536']) {
      await ui.getByLabel('单次输出上限').fill(value);
      expect(await preview.isDisabled()).toBe(true);
      expect(await ui.locator('.pm-fields [role=alert]').isVisible()).toBe(true);
    }
    await ui.getByLabel('单次输出上限').fill('8192');
    await ui.getByText('模型分配').click();
    await ui.getByText('继续编辑').click();
    expect(await ui.getByLabel('上下文窗口').inputValue()).toBe('65536');
    await preview.click();
    await ui.getByRole('button', { name: '保存', exact: true }).click();
    await ui.getByText('已保存', { exact: true }).waitFor();
    expect(Object.keys(writes[0]!).sort()).toEqual(['expected_revision', 'providers']);
    expect(writes[0]?.providers).toHaveLength(1);
    expect(writes[0]?.providers?.[0]?.models?.[0]).toMatchObject({
      model_id: 'swift', context_window_tokens: 65536, max_output_tokens: 8192,
    });
    expect(writes[0]?.providers?.[0]?.models?.[1]).not.toHaveProperty('max_output_tokens');
    await ui.getByText('恢复继承').click();
    await preview.click();
    await ui.getByRole('button', { name: '保存', exact: true }).click();
    await ui.getByText('已保存', { exact: true }).waitFor();
    expect(writes[1]?.providers?.[0]?.models?.[0]).toMatchObject({ context_window_tokens: 65536, max_output_tokens: null });
    await ui.locator('.pm-list .lx-chain').filter({ hasText: 'green' }).click();
    await ui.getByLabel('设置模型 swift').click();
    expect(await ui.getByLabel('上下文窗口').inputValue()).toBe('');
    expect(await ui.getByText('移出清单').isEnabled()).toBe(true);
  }, TIMEOUT);

  it('窄屏总览搜索非首项，回到场景，直达型号，保护未保存的修改', async ctx => {
    if (skip(ctx)) return;
    const config = distributionConfig();
    const page = await openSettings('/settings/model?tab=providers', { width: 320, height: 760 },
      '.pm-overview', path => path === '/v1/settings/config' ? config : undefined);
    page.setDefaultTimeout(4000);
    const ui = page.locator('.ms-routing');
    await ui.getByLabel('搜索供应商').fill('composer');
    await ui.locator('[data-provider="studio"] .pm-name').first().click();
    expect(await ui.getByLabel('上下文窗口').isVisible()).toBe(true);
    expect(await ui.getByText('移出清单').isDisabled()).toBe(true);
    expect(await ui.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await ui.getByText('供应商总览').click();
    expect(await ui.getByLabel('搜索供应商').inputValue()).toBe('composer');
    await ui.locator('[data-provider="studio"] .pm-name').last().click();
    await ui.getByRole('button', { name: /实时交谈/ }).click();
    expect(await ui.locator('[data-allocation=realtime]').isVisible()).toBe(true);
    await ui.locator('.lx-block').getByLabel('管理 swift · studio').click();
    await ui.getByLabel('上下文窗口').fill('16384');
    await page.goBack();
    await ui.getByText('继续编辑').click();
    expect(await ui.getByLabel('上下文窗口').inputValue()).toBe('16384');
    await page.goBack();
    await ui.getByText('放弃改动').click();
    await ui.getByRole('heading', { name: '说话模型' }).waitFor();
    expect(await ui.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  }, TIMEOUT);

  it('搜索外仍探测，目录不自动加入，型号失败不覆盖连接状态且不回显上游详情', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openDistribution(1260);
    const ui = page.locator('.ms-routing');
    const hits: string[] = [];
    page.on('dialog', dialog => dialog.accept());
    await page.route('**/providers/*/probe', route => {
      const provider_id = route.request().url().split('/').at(-2)!;
      hits.push(provider_id);
      return route.fulfill(json({ provider_id, ok: true, latency_ms: 5, models: ['fresh'] }));
    });
    await page.route('**/providers/*/model-probe', route => route.fulfill(json({
      provider_id: 'studio', model_id: 'swift', status: 'unavailable', ok: false, detail: '401 do-not-echo', latency_ms: 2, models: [],
    })));
    await ui.getByText('供应商管理').click();
    await ui.getByText('供应商总览').click();
    await ui.getByLabel('搜索供应商').fill('studio');
    await ui.getByText('全部探测').click();
    await ui.getByText(/可达 2/).waitFor();
    expect(hits.sort()).toEqual(['green', 'studio']);
    await ui.locator('.pm-overview-row .pm-name').first().click();
    await ui.getByLabel('测试 swift').click();
    await ui.getByText(/不可用.*请检查密钥/).waitFor();
    expect(await ui.innerText()).not.toContain('do-not-echo');
    expect(await ui.getByText(/已连通/).isVisible()).toBe(true);
    await ui.getByText('获取模型').click();
    await ui.locator('.pm-catalog button').waitFor();
    expect(await ui.locator('.pm-model').count()).toBe(3);
    await ui.locator('.pm-catalog button').click();
    expect(await ui.locator('.pm-model').count()).toBe(4);
  }, TIMEOUT);

  it('非所有者仅查看模型与使用情况', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openDistribution(1260, false);
    const ui = page.locator('.ms-routing');
    await ui.getByText('供应商管理').click();
    await ui.locator('.pm-overview-row[data-provider="studio"] .pm-name').first().click();
    await ui.getByLabel('设置模型 swift').click();
    expect(await ui.getByLabel('上下文窗口').isEditable()).toBe(false);
    expect(await ui.getByRole('switch').count()).toBe(0);
    expect(await ui.getByRole('radiogroup', { name: /^(供应商|模型) / }).count()).toBe(0);
    expect(await ui.innerText()).not.toMatch(/全部探测|预览改动|移出清单|获取模型|新增供应商/);
    await ui.getByText('连接设置').click();
    expect(await ui.getByLabel('API Base URL').isDisabled()).toBe(true);
    expect(await ui.locator('[type=password]').count()).toBe(0);
  }, TIMEOUT);
});

describe('我的提醒与约定', () => {
  const original = '2035-04-03T23:30:00+00:00';
  const item = {
    commitment_id:'lesson', text:'核对旅行计划', due_at:original, timezone:'America/New_York', duration_minutes:45,
    state:'active', delivery_state:null, delivery_operation_id:null, window_id:'private-a',
  };
  const current = '[data-testid="settings-card-commitments"]';
  const due = '2035-04-06T20:00:00-04:00';

  async function openPersonal(width: number, role = 'member') {
    let early = 0;
    const page = await openSettings('/settings', {width, height:900}, current, path => {
      if (path === '/v1/auth/me') return {user: {id:'u1', username:'demo', role, subject_id:'self',
        display_name:'示例', must_change_password:false}, csrf_token:'test'};
      if (path === '/v1/commitments') ++early;
    });
    page.setDefaultTimeout(9_000);
    await page.clock.setFixedTime(new Date('2035-01-15T00:00:00Z'));
    if (width === 375) await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
    expect(early).toBe(0);
    return page;
  }

  for (const width of [375, 1440]) {
    it(`${width}px 只按本人记录改期、取消，明确原时区并校验夏令时`, async ctx => {
      if (skip(ctx)) return;
      const page = await openPersonal(width, width === 375 ? 'member' : 'owner');
      const card = page.locator(current);
      let latest = {...item};
      const reads: string[] = [];
      const writes: {path:string; data:unknown}[] = [];
      await page.route('**/v1/commitments**', route => {
        const request = route.request();
        const {pathname, search} = new URL(request.url());
        if (request.method() === 'GET') {
          reads.push(pathname + search);
          return route.fulfill(json({commitments:[
            latest,
            {...item, commitment_id:'rain', text:'带伞', duration_minutes:0, timezone:'Asia/Shanghai'},
            {...item, commitment_id:'old', text:'旧约定', duration_minutes:null, state:'delivered',
              delivery_state:'sent', delivery_operation_id:'hidden-receipt'},
            {...item, commitment_id:'unknown', text:'状态不明', state:'unknown'},
          ]}));
        }
        writes.push({path:pathname, data:request.postDataJSON()});
        if (pathname.endsWith('/reschedule')) latest = {...latest, due_at:due};
        if (pathname.endsWith('/cancel')) latest = {...latest, state:'cancelled'};
        return route.fulfill(json(latest));
      });
      await card.getByText('查看、改期或取消').click();
      const entry = card.locator('li').filter({hasText:'核对旅行计划'});
      await entry.waitFor();
      expect(await entry.innerText()).toContain('预留 45 分钟');
      expect(await entry.innerText()).toContain('2035-04-03 19:30 · America/New_York');
      expect(await entry.innerText()).toContain('2035-04-04 07:30 · Asia/Shanghai');
      expect(await card.locator('li').filter({hasText:'带伞'}).innerText()).toContain('仅提醒');
      await entry.getByRole('button', {name:'改期'}).click();
      const field = entry.getByLabel('新时间（America/New_York）');
      expect(await field.inputValue()).toBe('2035-04-03T19:30');
      const submit = entry.getByRole('button', {name:'保存改期'});
      for (const [value, message] of [
        ['2035-03-11T02:30', '不存在'], ['2035-11-04T01:30', '重复出现'], ['2035-01-01T08:30', '未来'],
      ] as const) {
        await field.fill(value);
        await submit.click();
        expect(await entry.getByRole('alert').innerText()).toContain(message);
      }
      expect(writes).toEqual([]);
      await field.fill('2035-04-06T20:00');
      await entry.getByText('对应 2035-04-07 08:00 · Asia/Shanghai').waitFor();
      expect(await overflowX(page)).toBe(0);
      if (process.env.SHOTS_DIR) await card.screenshot({path:`${process.env.SHOTS_DIR}/commitments-${width}.png`});
      await submit.click();
      await entry.getByText(/2035-04-06 20:00/).waitFor();
      expect(writes[0]).toEqual({path:'/v1/commitments/lesson/reschedule',
        data:{expected_due_at:original, due_at:due}});
      await entry.getByRole('button', {name:'取消约定'}).click();
      expect(writes).toHaveLength(1);
      await entry.getByRole('button', {name:'确认取消'}).click();
      await card.getByText('已取消这项安排。').waitFor();
      expect(await card.locator('li').filter({hasText:'状态不明'}).innerText()).toContain('状态待核实');
      expect(await card.locator('li').filter({hasText:'状态不明'}).getByRole('button').count()).toBe(0);
      await card.getByText('过往记录（2）').click();
      expect(writes[1]).toEqual({path:'/v1/commitments/lesson/cancel', data:{expected_due_at:due}});
      expect(reads).toEqual(Array(3).fill('/v1/commitments?state=all'));
      expect(await entry.getByRole('button').count()).toBe(0);
      expect(await card.innerText()).toContain('约定时长未记录 · 提醒已发出，履约待核实');
      expect(await card.innerText()).toContain('状态待核实');
      expect(await card.innerText()).not.toMatch(/已履约|已履行|private-a|hidden-receipt|unknown/);
      expect(await overflowX(page)).toBe(0);
    }, TIMEOUT);
  }

  it('有时长的约定已提醒仍可取消剩余时间，保留提醒回执，缺少回执不报保存成功', async ctx => {
    if (skip(ctx)) return;
    const page = await openPersonal(375);
    await page.clock.setFixedTime(new Date('2035-04-03T23:35:00Z'));
    const card = page.locator(current);
    const sent = {...item, state:'delivered', delivery_state:'delivered', delivery_operation_id:'operation'};
    let cancelled = false;
    await page.route('**/v1/commitments**', route => {
      if (route.request().method() === 'GET') return route.fulfill(json({commitments:[
        {...sent, state:cancelled ? 'cancelled' : 'delivered'},
        {...sent, text:'只带伞', duration_minutes:0, commitment_id:'notice'},
      ]}));
      cancelled = true;
      return route.fulfill(json({}));
    });
    await card.getByText('查看、改期或取消').click();
    await card.getByText('预留 45 分钟 · 提醒已送达，履约待核实').waitFor();
    expect(await card.getByRole('button', {name:'改期'}).count()).toBe(0);
    await card.getByRole('button', {name:'取消约定'}).click();
    await card.getByRole('button', {name:'确认取消'}).click();
    await card.getByText(/未收到保存结果/).waitFor();
    await card.getByText('过往记录（2）').click();
    expect(await card.getByText('已取消这项安排。').count()).toBe(0);
    expect(await card.innerText()).toContain('已取消，原提醒已送达');
    expect(await card.innerText()).toContain('仅提醒 · 提醒已送达');
    expect(await card.getByRole('button', {name:'取消提醒'}).count()).toBe(0);
  }, TIMEOUT);

  it('旧时间冲突立即替换表单，权限撤回后不残留内容，无法读取和空列表分开', async ctx => {
    if (skip(ctx)) return;
    const page = await openPersonal(375);
    let reads = 0;
    const writes: unknown[] = [];
    await page.route('**/v1/commitments**', route => {
      const req = route.request();
      if (req.method() === 'GET') {
        ++reads;
        if (reads === 3) return route.fulfill({status:403, json:{error:{code:'forbidden', message:'没有权限'}}});
        return route.fulfill(json({commitments:reads > 3 ? [] : [
          {...item, duration_minutes:0, due_at:reads === 1 ? original : due},
        ]}));
      }
      writes.push(req.postDataJSON());
      return route.fulfill({status:409, json:{error:{code:'conflict',message:'已变更'}}});
    });
    const card = page.locator(current);
    await card.getByText('查看、改期或取消').click();
    await card.getByRole('button', {name:'取消提醒'}).click();
    await card.getByRole('button', {name:'确认取消'}).click();
    await card.getByText('记录已变更，请核对最新时间和状态。').waitFor();
    await card.getByText(/2035-04-06 20:00/).waitFor();
    expect(await card.getByRole('button', {name:'确认取消'}).count()).toBe(0);
    expect(writes).toEqual([{expected_due_at:original}]);
    await card.getByRole('button', {name:'刷新'}).click();
    await card.getByRole('alert').waitFor();
    expect(await card.innerText()).not.toMatch(/核对旅行计划|目前没有待处理/);
    await card.getByRole('button', {name:'重试'}).click();
    await card.getByText(/目前没有待处理/).waitFor();
  }, TIMEOUT);
});
