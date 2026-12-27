/**
 * 接入器页（`/settings/connectors`）的**真实浏览器**回归：能不能真的改、改完说了什么。
 *
 * 为什么必须真浏览器：这一轮用户的原话是「点进去居然没有配置界面」。SSR 测试
 * 能证明"画出了 `<input>`"，证明不了**真的能输入、点击真的会发请求**——
 * 受控输入框没接 `onChange`、表单 `onSubmit` 没 `preventDefault` 导致整页刷新、
 * 按钮被 CSS 盖住点不到，这些在 `renderToStaticMarkup` 里全绿。
 *
 * 钉住的六条（都是"只看 HTTP 状态码就会骗人"的地方）：
 *
 * 1. 改一个字段 → 点保存 → **请求体只含那一个键**、`If-Match` 是当前 generation，
 *    界面说的是"已生效"并刷新了卡片；
 * 2. **密钥留空不发**（`set` 里没有它），填了新值才发；
 * 3. `rolled_back`（后端此时仍返回 **202**）→ 界面必须说"没起来 / 已恢复旧配置 /
 *    没有生效"，**不能出现"已生效"**；
 * 4. `409` → 说"别处改过了"并给「刷新后重试」；
 * 5. `422` → 点名哪个键不合法，并说"一个连接都没停过"，只有那一行标红；
 * 6. `503` → 说是进程切换不了，不是你填错了。
 *
 * 另外量布局：375px 下不横向溢出、输入框与按钮 ≥44px。
 *
 * `/v1/**` 全部由 `page.route` 模拟（不碰真后端、不写库），固件取自
 * `connectors.fixtures.test-helpers.tsx`（字段名来自后端 REGISTRY）。没有浏览器时
 * 标 skipped，不静默 passed。
 */
import { fileURLToPath } from 'node:url';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';
import { makeActivation, makeConnector, makeResponse, onebotFields } from './connectors.fixtures.test-helpers';
import type { ConnectorChangeResult, ConnectorsResponse } from './types';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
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
  console.warn(`[connectors.browser] 跳过：${launchError}`);
  ctx.skip();
  return true;
}

/* ------------------------------------------------------------ 模拟后端 */

interface PutCall {
  scope: string;
  ifMatch: string | null;
  body: { set: Record<string, unknown>; clear: string[] };
}

type CadenceFields = {
  inbound_merge_enabled: boolean;
  reply_when_available: boolean;
};

interface Harness {
  page: Page;
  puts: PutCall[];
  posts: string[];
  cadenceDrafts: { dialogue: CadenceFields }[];
  cadencePublishes: number[];
  /** 每次 PUT 的响应（按调用顺序排队；用完之后一律 500，避免"没配就当成成功"）。 */
}

function json(body: unknown, status = 200): { status: number; contentType: string; body: string } {
  return { status, contentType: 'application/json', body: JSON.stringify(body) };
}

/** 一份 `PUT` 的成功返回：`state` 决定界面说什么。 */
function changeResult(
  scope: string,
  state: string,
  overrides: Partial<ConnectorChangeResult> = {},
): ConnectorChangeResult {
  return {
    schema_version: 'v2',
    operation_id: `crev_${state}`,
    scope,
    generation: state === 'active' ? 4 : 3,
    status: state,
    state,
    changed: state === 'active',
    revision_id: `crev_${state}`,
    active_revision_id: state === 'active' ? `crev_${state}` : 'crev_0',
    ack_count: 1,
    expected_count: 1,
    started_at: '2026-11-10T02:00:00+00:00',
    finished_at: '2026-11-10T02:00:01+00:00',
    error_code: null,
    error_safe: null,
    timings: {},
    ...overrides,
  };
}

/** 保存成功之后 GET 到的"新状态"：generation +1，值变成刚才保存的那个。 */
function afterSave(apiBase: string): ConnectorsResponse {
  const body = makeResponse();
  return {
    ...body,
    connectors: body.connectors.map((connector) =>
      connector.id === 'onebot'
        ? {
            ...connector,
            fields: onebotFields().map((field) =>
              field.key === 'LING_ONEBOT_API_BASE'
                ? { ...field, value: apiBase, source: 'db' as const, configured: true }
                : field,
            ),
            generation: 4,
            activation: makeActivation({ scope: 'onebot', generation: 4, state: 'active' }),
          }
        : connector,
    ),
  };
}

type PutPlan =
  | { kind: 'ok'; result: ConnectorChangeResult }
  | { kind: 'error'; status: number; error: Record<string, unknown> };

async function openConnectors(
  viewport: { width: number; height: number },
  plans: PutPlan[] = [],
  options: { body?: ConnectorsResponse; compact?: boolean } = {},
): Promise<Harness> {
  if (!browser || launchError) throw new Error(launchError ?? '浏览器未启动');
  const context = await browser.newContext({ viewport, reducedMotion: 'reduce' });
  contexts.push(context);
  const page = await context.newPage();
  const puts: PutCall[] = [];
  const posts: string[] = [];
  let getBody = options.body ?? makeResponse();
  const cadenceDrafts: Harness['cadenceDrafts'] = [];
  const cadencePublishes: number[] = [];
  let dialogue = {
    inbound_merge_enabled: false,
    reply_when_available: false,
    group_turn_budget: 12,
  };

  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const method = route.request().method();
    if (!path.startsWith('/v1/')) return route.continue();

    if (path === '/v1/auth/me') {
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
    if (path === '/v1/version') return route.fulfill(json({ current: '0.0.6' }));
    if (path === '/v1/persona') return route.fulfill(json({ name: '灵', display_name: '灵' }));
    if (path === '/v1/sessions') return route.fulfill(json({ sessions: [] }));

    if (path === '/v1/settings/config' && method === 'GET') {
      return route.fulfill(json({ dialogue }));
    }
    if (path === '/v1/settings/draft' && method === 'PUT') {
      cadenceDrafts.push(route.request().postDataJSON());
      return route.fulfill(json({ revision: 7, state: 'draft', validation_errors: [] }));
    }
    if (path === '/v1/settings/publish' && method === 'POST') {
      cadencePublishes.push(route.request().postDataJSON().revision);
      dialogue = { ...dialogue, ...cadenceDrafts.at(-1)?.dialogue };
      return route.fulfill(json({ published_revision: 7 }));
    }

    if (path === '/v1/settings/connectors' && method === 'GET') {
      return route.fulfill(json(getBody));
    }
    if (path === '/v1/settings/connectors/onebot' && method === 'GET') {
      return route.fulfill(json(getBody));
    }
    if (path.startsWith('/v1/settings/connectors/') && method === 'PUT') {
      const scope = decodeURIComponent(path.split('/').pop() ?? '');
      const body = JSON.parse(route.request().postData() ?? '{}') as PutCall['body'];
      puts.push({ scope, ifMatch: route.request().headers()['if-match'] ?? null, body });
      const plan = plans.shift();
      if (!plan) {
        return route.fulfill(
          json({ error: { code: 'internal', message: '测试没有为这次 PUT 准备响应' } }, 500),
        );
      }
      if (plan.kind === 'error') return route.fulfill(json({ error: plan.error }, plan.status));
      // 生效后 GET 到的是新状态（卡片要跟着变）。
      if (plan.result.state === 'active') {
        const next = afterSave(String(body.set.LING_ONEBOT_API_BASE ?? ''));
        getBody = next;
      }
      return route.fulfill(json(plan.result, 202));
    }
    if (path === '/v1/settings/connectors/reset' && method === 'POST') {
      posts.push(path);
      return route.fulfill(
        json({
          schema_version: 'v2',
          ok: true,
          results: [{ scope: 'onebot', state: 'active', cleared: ['LING_ONEBOT_API_BASE'] }],
        }),
      );
    }
    return route.fulfill(json({ error: { code: 'not_found', message: path } }, 404));
  });

  await page.goto(`${baseUrl}/settings/connectors`, { waitUntil: 'domcontentloaded' });
  await page.getByTestId('connector-onebot').waitFor({ timeout: 20_000 });
  // Vite 开发态下样式是模块注入的：等样式真的生效再量布局。
  await page.waitForFunction(() => document.styleSheets.length > 3, undefined, { timeout: 20_000 });
  const settings = page.getByTestId('connector-onebot').locator('.connector-settings');
  if ((await settings.getAttribute('open')) === null) await settings.locator(':scope > summary').click();
  if (!options.compact) {
    await page.getByTestId('onebot-group-advanced').locator('summary').click();
  }
  return { page, puts, posts, cadenceDrafts, cadencePublishes };
}

/** 打开 OneBot 卡里的一个字段输入框。 */
function inputOf(page: Page, key: string) {
  return page.getByTestId(`connector-input-${key}`);
}

async function showField(page: Page, key: string) {
  const group = page.locator('.connector-group').filter({ has: page.getByTestId(`connector-input-${key}`) });
  if (await group.count() && (await group.getAttribute('open')) === null) {
    await group.locator(':scope > summary').click();
  }
  return inputOf(page, key);
}

async function showAccess(page: Page) {
  await page.getByTestId('connector-platform-access').click();
  await expect.poll(() => page.getByTestId('connector-access').isVisible()).toBe(true);
}

/* ------------------------------------------------------------ 用例 */

it('切换平台和接法只改变当前视图，不改已有凭据或草稿', async (ctx) => {
  if (skip(ctx)) return;
  const base = makeResponse();
  const body = makeResponse({ connectors: base.connectors.map((connector) => connector.id === 'onebot'
    ? { ...connector, fields: connector.fields.map((field) =>
      ['LING_ONEBOT_SECRET', 'LING_ONEBOT_WS_TOKEN'].includes(field.key)
        ? { ...field, configured: false, set: false, preview: null } : field) }
    : connector) });
  const { page, puts } = await openConnectors({ width: 375, height: 800 }, [
    { kind: 'ok', result: changeResult('onebot', 'active') },
  ], { body, compact: true });

  expect(await page.getByTestId('connector-onebot-status').textContent()).toContain('等待 OneBot 连入');
  const port = inputOf(page, 'LING_ONEBOT_WS_PORT');
  await port.fill('6799');
  expect(await inputOf(page, 'LING_ONEBOT_WS_TOKEN').isVisible()).toBe(false);
  expect(await inputOf(page, 'LING_ONEBOT_SECRET').isVisible()).toBe(false);
  const method = page.getByLabel('配置接法');
  await method.selectOption('http');
  expect(await page.getByTestId('onebot-group-http').textContent()).toContain('/v1/onebot/events');
  const pending = page.getByTestId('onebot-other-changes');
  expect(await pending.getByTestId('connector-input-LING_ONEBOT_WS_PORT').inputValue()).toBe('6799');
  await page.getByTestId('onebot-group-advanced').locator('summary').click();
  expect(await inputOf(page, 'LING_ONEBOT_SECRET').inputValue()).toBe('');
  expect(await inputOf(page, 'LING_ONEBOT_SECRET').isVisible()).toBe(true);
  expect(await inputOf(page, 'LING_ONEBOT_SOURCE_IPS').isVisible()).toBe(true);
  await page.getByTestId('connector-clear-LING_ONEBOT_SECRET').click();
  await method.selectOption('direct');
  expect(await inputOf(page, 'LING_ONEBOT_WS_URL').isVisible()).toBe(true);
  expect(await inputOf(page, 'LING_ONEBOT_API_BASE').isVisible()).toBe(true);
  expect(await inputOf(page, 'LING_ONEBOT_SOURCE_IPS').count()).toBe(0);
  expect(await pending.getByTestId('connector-cleared-LING_ONEBOT_SECRET').isVisible()).toBe(true);
  await pending.getByTestId('connector-clear-LING_ONEBOT_SECRET').click();
  await page.getByRole('button', { name: 'QQ 官方机器人', exact: true }).click();
  expect(await inputOf(page, 'LING_QQBOT_APP_ID').isVisible()).toBe(true);
  expect(await method.isVisible()).toBe(false);
  await page.getByRole('button', { name: 'OneBot', exact: true }).click();
  await method.selectOption('reverse');
  expect(await port.inputValue()).toBe('6799');
  await page.getByTestId('connector-onebot-save').click();
  await page.getByTestId('connector-onebot-notice').waitFor();
  expect(puts[0]?.body).toEqual({ set: { LING_ONEBOT_WS_PORT: '6799' }, clear: [] });
}, TIMEOUT);

it('私聊节律只保存相关字段并发布，两个开关按依赖联动', async (ctx) => {
  if (skip(ctx)) return;
  const { page, cadenceDrafts, cadencePublishes } = await openConnectors(
    { width: 1280, height: 900 }, [], { compact: true },
  );
  const merge = page.getByRole('switch', { name: 'QQ 私聊连发合并' });
  const available = page.getByRole('switch', { name: 'QQ 私聊有空才回' });
  await expect.poll(() => available.isChecked()).toBe(false);

  await available.click();
  await expect.poll(() => available.isChecked()).toBe(true);
  expect(await merge.isChecked()).toBe(true);

  await merge.focus();
  await page.keyboard.press('Space');
  await expect.poll(() => merge.isChecked()).toBe(false);
  expect(await available.isChecked()).toBe(false);
  expect(cadenceDrafts).toEqual([
    { dialogue: { inbound_merge_enabled: true, reply_when_available: true } },
    { dialogue: { inbound_merge_enabled: false, reply_when_available: false } },
  ]);
  expect(cadencePublishes).toEqual([7, 7]);
}, TIMEOUT);

describe('接入器：真的能改并保存', () => {
  it('改一个字段 → 保存：请求体只含那一个键，If-Match 是当前 generation，界面说已生效', async (ctx) => {
    if (skip(ctx)) return;
    const { page, puts } = await openConnectors({ width: 1440, height: 1000 }, [
      { kind: 'ok', result: changeResult('onebot', 'active') },
    ]);

    // 打开时表单就已展开（用户抱怨的正是"点进去没有配置界面"）。
    await expect.poll(() => inputOf(page, 'LING_ONEBOT_API_BASE').isVisible()).toBe(true);
    await expect.poll(() => page.getByTestId('connector-onebot-save').isVisible()).toBe(true);

    const input = inputOf(page, 'LING_ONEBOT_API_BASE');
    await expect.poll(() => input.inputValue()).toBe('http://127.0.0.1:5700');
    // 改之前：备注是"当前版本 + 终态"，不是"有未保存的改动"。
    expect(await page.getByTestId('connector-onebot-note').textContent()).toContain('当前版本 3');

    await input.fill('http://192.0.2.10:5700');
    expect(await page.getByTestId('connector-onebot-note').textContent()).toContain('有未保存的改动');

    await page.getByTestId('connector-onebot-save').click();
    await page.getByTestId('connector-onebot-notice').waitFor({ timeout: 15_000 });

    // 请求体：只有改过的那一个键；密钥一个都没发。
    expect(puts).toHaveLength(1);
    const put = puts[0]!;
    expect(put.scope).toBe('onebot');
    expect(put.ifMatch).toBe('3');
    expect(put.body.set).toEqual({ LING_ONEBOT_API_BASE: 'http://192.0.2.10:5700' });
    expect(put.body.clear).toEqual([]);

    const notice = page.getByTestId('connector-onebot-notice');
    expect(await notice.getAttribute('data-tone')).toBe('ok');
    expect(await notice.textContent()).toContain('已生效');
    // 保存成功后重新读了 GET：卡片的值与新 generation 都来自服务端。
    await expect.poll(() => inputOf(page, 'LING_ONEBOT_API_BASE').inputValue()).toBe(
      'http://192.0.2.10:5700',
    );
    expect(await page.getByTestId('connector-onebot-note').textContent()).toContain('当前版本 4');
  }, TIMEOUT);

  it('密钥留空不发；填了新值才发，且输入框始终不回显已有值', async (ctx) => {
    if (skip(ctx)) return;
    const { page, puts } = await openConnectors({ width: 1440, height: 1000 }, [
      { kind: 'ok', result: changeResult('onebot', 'active') },
    ]);

    const token = inputOf(page, 'LING_ONEBOT_WS_TOKEN');
    // 输入框是密码框且值为空：已有密钥不回显。
    expect(await token.getAttribute('type')).toBe('password');
    expect(await token.inputValue()).toBe('');
    expect(await token.getAttribute('placeholder')).toContain('已设置（留空则不修改）');

    // 只改一个普通字段就保存：密钥不出现在请求体里。
    await (await showField(page, 'LING_ONEBOT_API_BASE')).fill('http://192.0.2.10:5700');
    await page.getByTestId('connector-onebot-save').click();
    await page.getByTestId('connector-onebot-notice').waitFor();
    expect(puts[0]?.body.set).toEqual({ LING_ONEBOT_API_BASE: 'http://192.0.2.10:5700' });
    expect('LING_ONEBOT_WS_TOKEN' in (puts[0]?.body.set ?? {})).toBe(false);
    expect(puts[0]?.body.clear).not.toContain('LING_ONEBOT_WS_TOKEN');
  }, TIMEOUT);

  it('「清除」密钥 → 走 clear（不是 set:""），输入框换成一段说明', async (ctx) => {
    if (skip(ctx)) return;
    const { page, puts } = await openConnectors({ width: 1440, height: 1000 }, [
      { kind: 'ok', result: changeResult('onebot', 'active') },
    ]);

    await showField(page, 'LING_ONEBOT_WS_TOKEN');
    await page.getByTestId('connector-clear-LING_ONEBOT_WS_TOKEN').click();
    await page.getByTestId('connector-cleared-LING_ONEBOT_WS_TOKEN').waitFor();
    await page.getByTestId('connector-onebot-save').click();
    await page.getByTestId('connector-onebot-notice').waitFor();

    expect(puts[0]?.body.clear).toEqual(['LING_ONEBOT_WS_TOKEN']);
    expect('LING_ONEBOT_WS_TOKEN' in (puts[0]?.body.set ?? {})).toBe(false);
  }, TIMEOUT);

  it('白名单组（access）也能保存，If-Match 用它自己的 generation', async (ctx) => {
    if (skip(ctx)) return;
    const { page, puts } = await openConnectors({ width: 1440, height: 1000 }, [
      { kind: 'ok', result: changeResult('access', 'active') },
    ]);

    await showAccess(page);
    await page.getByTestId('connector-input-LING_ACCESS_LIST').fill('100200300\n0456');
    // A fresh access policy is a singleton, not a directory instance.
    const request = page.waitForRequest((r) =>
      r.method() === 'PUT' && new URL(r.url()).pathname.endsWith('/connectors/access'));
    await page.getByTestId('connector-access-save').click();
    expect(new URL((await request).url()).search).toBe('');
    await page.getByTestId('connector-access-notice').waitFor();

    expect(puts[0]?.scope).toBe('access');
    expect(puts[0]?.ifMatch).toBe('1');
    // 名单保持字符串（前导零 0456 不能变成 456）。
    expect(puts[0]?.body.set).toEqual({ LING_ACCESS_LIST: ['100200300', '0456'] });
  }, TIMEOUT);
});

describe('接入器：最难的分支 —— rolled_back（HTTP 202 但没生效）', () => {
  it('说"新配置没起来、已恢复旧配置、没有生效"，绝不出现"已生效"', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openConnectors({ width: 1440, height: 1000 }, [
      {
        kind: 'ok',
        result: changeResult('onebot', 'rolled_back', {
          error_code: 'connector_start_failed',
          error_safe: '切换时发生异常：RuntimeError',
        }),
      },
    ]);

    await (await showField(page, 'LING_ONEBOT_API_BASE')).fill('http://192.0.2.99:1');
    await page.getByTestId('connector-onebot-save').click();
    const notice = page.getByTestId('connector-onebot-notice');
    await notice.waitFor({ timeout: 15_000 });

    const tone = await notice.getAttribute('data-tone');
    const text = (await notice.textContent()) ?? '';
    // eslint-disable-next-line no-console
    console.info('[connectors.browser] rolled_back 提示：', text);

    expect(tone).toBe('error');
    expect(text).toContain('新配置没起来');
    expect(text).toContain('已恢复旧配置');
    expect(text).toContain('没有生效');
    // **关键**：不能出现"已生效"这句（"没有生效"是允许的否定句）。
    expect(text.replace(/没有生效/g, '')).not.toContain('已生效');
    // 也不能出现"保存成功"这类说法。
    expect(text).not.toContain('保存成功');
    // 后端给的安全原因要转达出来（用户要知道为什么没起来）。
    expect(text).toContain('切换时发生异常');

    // 回滚后卡片状态仍是原来那个（generation 没涨）：不能说成"已连接"。
    expect(await page.getByTestId('connector-onebot-note').textContent()).not.toContain(
      '当前版本 4',
    );
    // 用户填的内容要留着（他还要接着改），不能被清空。
    expect(await (await showField(page, 'LING_ONEBOT_API_BASE')).inputValue()).toBe('http://192.0.2.99:1');
  }, TIMEOUT);
});

describe('接入器：失败分支各说各的话', () => {
  it('409 → 说"别处改过了"，给「刷新后重试」，不假装保存成功', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openConnectors({ width: 1440, height: 1000 }, [
      {
        kind: 'error',
        status: 409,
        error: {
          code: 'conflict',
          message: '配置刚被别处改过，请刷新后再保存',
          detail: 'generation_conflict',
        },
      },
    ]);

    await (await showField(page, 'LING_ONEBOT_API_BASE')).fill('http://192.0.2.10:5700');
    await page.getByTestId('connector-onebot-save').click();
    const notice = page.getByTestId('connector-onebot-notice');
    await notice.waitFor();

    expect(await notice.getAttribute('data-tone')).toBe('error');
    const text = (await notice.textContent()) ?? '';
    expect(text).toContain('别处已经改过了');
    expect(text).toContain('刷新状态');
    expect(text).not.toContain('已生效');
    expect(await page.getByTestId('connector-onebot-notice-reload').isVisible()).toBe(true);

    // 点「刷新后重试」= 重新读 GET（拿到新 generation 才能重试）。
    await page.getByTestId('connector-onebot-notice-reload').click();
    await expect.poll(() => page.getByTestId('connector-onebot').isVisible()).toBe(true);
  }, TIMEOUT);

  it('422 → 点名那个键，说"一个连接都没停过"，只有那一行标红', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openConnectors({ width: 1440, height: 1000 }, [
      {
        kind: 'error',
        status: 422,
        error: {
          code: 'invalid_request',
          message: '端口必须是数字',
          detail: 'invalid_field',
          field: 'LING_ONEBOT_WS_PORT',
        },
      },
    ]);

    await inputOf(page, 'LING_ONEBOT_WS_PORT').fill('abc');
    await page.getByTestId('connector-onebot-save').click();
    const notice = page.getByTestId('connector-onebot-notice');
    await notice.waitFor();

    expect(await notice.getAttribute('data-tone')).toBe('error');
    const text = (await notice.textContent()) ?? '';
    expect(text).toContain('LING_ONEBOT_WS_PORT');
    expect(text).toContain('一个连接都没停过');
    expect(text).toContain('端口必须是数字');

    // 逐字段：只有出错那一行有 data-invalid。
    expect(
      await page.locator('[data-invalid="true"]').count(),
    ).toBe(1);
    const row = page.getByTestId('connector-field-LING_ONEBOT_WS_PORT');
    expect(await row.getAttribute('data-invalid')).toBe('true');
    expect(await inputOf(page, 'LING_ONEBOT_WS_PORT').getAttribute('aria-invalid')).toBe('true');
    expect(await (await showField(page, 'LING_ONEBOT_API_BASE')).getAttribute('aria-invalid')).toBeNull();
  }, TIMEOUT);

  it('503 → 说是这个进程切换不了，不是你填错了', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openConnectors({ width: 1440, height: 1000 }, [
      {
        kind: 'error',
        status: 503,
        error: {
          code: 'invalid_request',
          message: '这个进程不负责切换连接器，改配置请到 API 进程',
          detail: 'activation_unavailable',
        },
      },
    ]);

    await (await showField(page, 'LING_ONEBOT_API_BASE')).fill('http://192.0.2.10:5700');
    await page.getByTestId('connector-onebot-save').click();
    const notice = page.getByTestId('connector-onebot-notice');
    await notice.waitFor();

    const text = (await notice.textContent()) ?? '';
    expect(text).toContain('切换不了接入器');
    expect(text).toContain('不是你填错了');
    expect(text).not.toContain('已生效');
  }, TIMEOUT);
});

describe('接入器：恢复默认要二次确认', () => {
  it('点「恢复默认」先弹确认；确认才 POST reset，并说清结果', async (ctx) => {
    if (skip(ctx)) return;
    const { page, posts } = await openConnectors({ width: 1440, height: 1000 });

    await page.getByText('管理', { exact: true }).click();
    await page.getByTestId('connectors-reset').click();
    await page.getByTestId('connectors-reset-confirm').waitFor();
    expect(posts).toHaveLength(0);

    // 先「再想想」：不发任何请求。
    await page.getByTestId('connectors-reset-cancel').click();
    await expect.poll(() => page.getByTestId('connectors-reset-confirm').count()).toBe(0);
    expect(posts).toHaveLength(0);

    await page.getByTestId('connectors-reset').click();
    await page.getByTestId('connectors-reset-confirm').click();
    await page.getByTestId('connectors-reset-notice').waitFor();
    expect(posts).toEqual(['/v1/settings/connectors/reset']);
    const text = (await page.getByTestId('connectors-reset-notice').textContent()) ?? '';
    expect(text).toContain('已恢复默认');
    expect(text).toContain('LING_ONEBOT_API_BASE');
  }, TIMEOUT);
});

describe('接入器：实例与配置同屏', () => {
  it('字段和保存按钮位于右侧详情栏，窄屏详情排在实例列表之后', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openConnectors({ width: 1440, height: 1000 });
    const panel = page.getByTestId('connector-instance-panel-onebot');
    const detail = page.getByTestId('connector-instance-panel-onebot-detail');
    expect(await detail.getByTestId('connector-input-LING_ONEBOT_API_BASE').count()).toBe(1);
    expect(await detail.getByTestId('connector-onebot-save').count()).toBe(1);
    const rail = panel.locator('.connector-instances__rail');
    const railBox = await rail.boundingBox();
    const detailBox = await detail.boundingBox();
    expect(railBox).not.toBeNull();
    expect(detailBox).not.toBeNull();
    expect(detailBox!.x).toBeGreaterThanOrEqual(railBox!.x + railBox!.width);
    await page.screenshot({ path: '/tmp/ling-connectors-redesign-wide.png', fullPage: true });
    await page.setViewportSize({ width: 375, height: 900 });
    const mobileRail = await rail.boundingBox();
    const mobileDetail = await detail.boundingBox();
    expect(mobileDetail!.y).toBeGreaterThanOrEqual(mobileRail!.y + mobileRail!.height);
    await page.screenshot({ path: '/tmp/ling-connectors-redesign-mobile.png', fullPage: true });
  }, TIMEOUT);
});

describe('接入器：窄屏表单可用', () => {
  it('375：不横向溢出，输入框与保存按钮都 ≥44px', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openConnectors({ width: 375, height: 720 });
    await page.getByTestId('nav-open').click();
    await page.getByTestId('nav-drawer').getByTestId('theme-toggle').click();
    await page.getByRole('radio', { name: '夜间' }).check();
    await page.keyboard.press('Escape');
    await page.keyboard.press('Escape');
    const selects = page.locator('select.connector-input:visible');
    expect(await selects.count()).toBeGreaterThan(0);
    expect(await selects.evaluateAll(fields => fields.every(field => {
      const style = getComputedStyle(field);
      return style.appearance !== 'none' || style.backgroundImage !== 'none';
    }))).toBe(true);
    await showField(page, 'LING_ONEBOT_API_BASE');
    await showField(page, 'LING_ONEBOT_WS_TOKEN');

    const info = await page.evaluate(() => {
      const input = document.querySelector<HTMLElement>(
        '[data-testid="connector-input-LING_ONEBOT_API_BASE"]',
      );
      const save = document.querySelector<HTMLElement>('[data-testid="connector-onebot-save"]');
      const clear = document.querySelector<HTMLElement>(
        '[data-testid="connector-clear-LING_ONEBOT_WS_TOKEN"]',
      );
      const box = (el: HTMLElement | null) => {
        const rect = el?.getBoundingClientRect();
        return rect ? { w: Math.round(rect.width), h: Math.round(rect.height) } : null;
      };
      return {
        doc: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        input: box(input),
        save: box(save),
        clear: box(clear),
        overflow: [...document.querySelectorAll<HTMLElement>('body *')]
          .filter((el) => el.getBoundingClientRect().right > document.documentElement.clientWidth + 1)
          .slice(0, 5)
          .map((el) => `${el.tagName.toLowerCase()}.${el.className}`),
      };
    });

    expect(info.doc).toBeLessThanOrEqual(1);
    expect(info.overflow, `溢出元素：${info.overflow.join(', ')}`).toEqual([]);
    // 量不到就是真 bug，不能当成 0 蒙混过去。
    expect(info.input).not.toBeNull();
    expect(info.input?.h ?? 0).toBeGreaterThanOrEqual(44);
    expect(info.save?.h ?? 0).toBeGreaterThanOrEqual(44);
    expect(info.save?.w ?? 0).toBeGreaterThanOrEqual(44);
    expect(info.clear?.h ?? 0).toBeGreaterThanOrEqual(44);

    // 窄屏也能真的输入（不是被 CSS 盖住 / 不可聚焦）。
    await (await showField(page, 'LING_ONEBOT_API_BASE')).fill('http://192.0.2.10:5700');
    expect(await (await showField(page, 'LING_ONEBOT_API_BASE')).inputValue()).toBe(
      'http://192.0.2.10:5700',
    );
  }, TIMEOUT);
});

describe('接入器：非 owner 只读', () => {
  it('can_edit=false 时没有保存按钮与「恢复默认」', async (ctx) => {
    if (skip(ctx)) return;
    const body: ConnectorsResponse = {
      ...makeResponse(),
      can_edit: false,
      connectors: [
        makeConnector({
          editable: false,
          status: 'connected',
          configured: true,
          enabled: true,
          fields: onebotFields(),
        }),
      ],
    };
    const { page } = await openConnectors({ width: 1440, height: 1000 }, [], { body });

    await expect.poll(() => page.getByTestId('connectors-readonly').isVisible()).toBe(true);
    const save = page.getByTestId('connector-onebot-save');
    expect(await save.isDisabled()).toBe(true);
    expect(await (await showField(page, 'LING_ONEBOT_API_BASE')).isDisabled()).toBe(true);
    expect(await page.getByTestId('connectors-reset').count()).toBe(0);
  }, TIMEOUT);
});

it('群消息恢复绑定保留失败状态，成功后提示重新连接', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openConnectors({ width: 1440, height: 900 }, [], { compact: true });
  let epoch = 0;
  let fail = true;
  const requests: unknown[] = [];
  await page.route('**/v1/onebot/instances/default/recovery**', async (route) => {
    if (route.request().method() === 'GET') return route.fulfill(json({ enabled: true, epoch }));
    requests.push(route.request().postDataJSON());
    if (fail) return route.fulfill(json({ error: { code: 'conflict', message: '账号核验失败' } }, 409));
    epoch = 1;
    return route.fulfill(json({ epoch }));
  });
  await page.reload({ waitUntil: 'domcontentloaded' });
  const panel = page.getByRole('region', { name: '群消息恢复' });
  const button = panel.getByRole('button', { name: '绑定当前接收账号' });
  await button.click();
  await expect.poll(() => panel.getByRole('alert').count()).toBe(1);
  expect(await button.isVisible()).toBe(true);
  fail = false;
  await button.click();
  await expect.poll(() => panel.textContent()).toContain('接收账号已绑定');
  expect(await panel.textContent()).toContain('重新连接 NapCat');
  expect(requests).toEqual([{ expected_epoch: 0 }, { expected_epoch: 0 }]);
  expect(await panel.getByRole('button', { name: '绑定当前接收账号' }).count()).toBe(0);
}, TIMEOUT);

it('群接收按真实模式解释；核对已有绑定需二次点击，旧后端不冒称已恢复', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openConnectors({ width: 1160, height: 800 }, [], { compact: true });
  const path = '**/v1/onebot/instances/default/recovery**';
  let backend = { enabled: true, mode: 'receive_only', epoch: 1 };
  const writes: unknown[] = [];
  await page.route(path, async route => {
    if (route.request().method() === 'GET') return route.fulfill(json(backend));
    writes.push(route.request().postDataJSON());
    return route.fulfill(json({ epoch: backend.epoch }));
  });
  const panel = page.getByRole('region', { name: '群消息恢复' });
  await page.reload({ waitUntil: 'domcontentloaded' });
  await expect.poll(() => panel.textContent()).toContain('即使 @ 她也不会触发回复');
  await panel.getByRole('button', { name: '重新核对当前账号' }).click();
  expect(writes).toEqual([]);
  expect(await panel.textContent()).toContain('旧账号待归档的消息将被丢弃');
  await panel.getByRole('button', { name: '取消' }).click();
  expect(writes).toEqual([]);
  await panel.getByRole('button', { name: '重新核对当前账号' }).click();
  await panel.getByRole('button', { name: '确认核对当前账号' }).click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes).toEqual([{ expected_epoch: 1 }]);
  for (const [mode, epoch, text] of [
    ['paused_bound', 1, '新群消息不会归档或回复'],
    ['ordinary', 0, '群消息按常规接话规则处理'],
    ['receive_only', 1, '不能据此判定群回复已恢复'],
  ] as const) {
    backend = { enabled: false, mode, epoch };
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect.poll(() => panel.textContent()).toContain(text);
    if (mode === 'paused_bound') {
      expect(await panel.getByRole('status').textContent()).toContain('群消息接收已暂停');
      expect(await panel.textContent()).toContain('LING_ONEBOT_RECOVERY_INSTANCES');
      expect(await panel.textContent()).toContain('default');
    } else {
      expect(await panel.textContent()).not.toContain('LING_ONEBOT_RECOVERY_INSTANCES');
    }
    expect(await panel.getByRole('button').count()).toBe(0);
  }
}, TIMEOUT);


it('新群消息走正常处理，不要求指定群，也不声称已送达', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openConnectors({ width: 1160, height: 800 }, [], { compact: true });
  await page.route('**/v1/onebot/instances/default/recovery**', route =>
    route.fulfill(json({ enabled: true, epoch: 1, mode: 'receive_only', normal_live_group_ingress: true })));
  await page.reload({ waitUntil: 'domcontentloaded' });
  const panel = page.getByRole('region', { name: '群消息恢复' });
  await expect.poll(() => panel.textContent()).toContain('正常连接收到的新群消息按现有规则处理');
  expect(await panel.textContent()).toContain('旧档案不补回');
  expect(await panel.textContent()).not.toContain('即使 @ 她也不会触发回复');
}, TIMEOUT);

it('区分接收开关、已核对连接和实际群消息帧，并可就地刷新', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openConnectors({ width: 390, height: 844 }, [], { compact: true });
  let ready = false;
  await page.route('**/v1/onebot/instances/default/recovery**', route => route.fulfill(json({
    enabled: true, epoch: 1, normal_live_group_ingress: true,
    reverse_ws: { clients: 1, normal_group_verified: ready, current_binding: {
      clients: 1, last_group_frame_at: ready ? '2026-10-12T03:11:00Z' : null,
    } },
  })));
  await page.reload({ waitUntil: 'domcontentloaded' });
  const panel = page.getByRole('region', { name: '群消息恢复' });
  await expect.poll(() => panel.textContent()).toContain('尚未核实常规接话权限');
  expect(await panel.textContent()).not.toContain('最近收到');
  ready = true;
  await panel.getByRole('button', { name: '刷新连接状态' }).click();
  await expect.poll(() => panel.textContent()).toContain('已核对接收账号');
  expect(await panel.textContent()).toContain('最近收到群消息帧');
  expect(await panel.textContent()).not.toContain('已送达');
}, TIMEOUT);
