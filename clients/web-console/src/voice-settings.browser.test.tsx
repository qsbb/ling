/**
 * 语音设置（⑤ 对话与主动性）的**真实浏览器**验证：改了的东西到底有没有进请求体。
 *
 * 为什么必须真浏览器：这一页的核心是"三家按 kind 切换字段"和"上传后把 asset_id
 * 填进表单"，两者**都是交互**。`renderToStaticMarkup` 能证明"画出了三个 radio"，
 * 证明不了点第二个之后 `input[name=voice-kind]` 真的换了、证明不了表单里那个
 * 看不见的 speed 被清掉了、更证明不了保存时请求体里带没带 `voice.reference_asset_id`。
 *
 * ## 这里的每条断言都盯着**请求体**，不盯屏幕
 *
 * 本项目反复出现"控件能看见、能点，但值从来没送到后端"。所以关键用例的结论一律
 * 取自 `PUT /v1/settings/draft` 的 body：
 * `dialogue.voice.kind` / `voice.voice_id` / `voice.reference_asset_id` /
 * `voice.speed` 是什么。界面文字只用于**辅助**断言"用户也能看到"。
 *
 * `/v1/**` 全部由 `page.route` 模拟（一个内存假后端）：不碰真后端、不写库。
 * 没有 playwright 浏览器时整组标成 skipped（不是静默 passed）并打印原因。
 */
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import { fileURLToPath } from 'node:url';

import { chromium, type Browser, type BrowserContext, type Page, type Route } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const ASSET_ID = 'ab'.repeat(32);
/**
 * 每条用例的超时。**必须显式给**：vitest 默认 5 秒，而本文件第一条用例要等
 * Vite 首次编译 + Chromium 首次导航；全量并发跑时它会超 5 秒，于是"产品坏了"
 * 和"机器忙"长得一模一样。与 `connectors.browser.test.tsx` 同一个常量名。
 */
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
  console.warn(`[voice-settings.browser] 跳过：${launchError}`);
  ctx.skip();
  return true;
}

/* ------------------------------------------------------------ 模拟后端 */

function json(body: unknown, status = 200): { status: number; contentType: string; body: string } {
  return { status, contentType: 'application/json', body: JSON.stringify(body) };
}

/** `GET /v1/settings/config` 里本页会读到的那一段（其余字段给最小值即可）。 */
interface FakeDialogue {
  voice_willingness?: string;
  voice?: Record<string, unknown>;
}

function configBody(dialogue: FakeDialogue) {
  const defaults = {
    group_turn_budget: 3,
    group_attention_deferred: false,
    proactive_daily_limit: 2,
    quiet_start_minute: 0,
    quiet_end_minute: 0,
    private_may_stay_silent: true,
    group_mention_requires_reply: true,
    rest_may_skip: true,
    group_reply_delivery_enabled: false,
    proactive_delivery_enabled: false,
  };
  return {
    schema_version: 'v1',
    revision: 3,
    test_mode: false,
    log_access_denials: false,
    memory: {
      relative_score_floor: 0.5,
      rerank_top_n: 10,
      recency_half_life_days: 30,
      max_retention_days: 365,
      max_injected_memories: 3,
    },
    life: {
      scene_ttl_minutes: 120,
      energy_decay_per_hour: 4,
      social_load_per_turn: 3,
      social_load_decay_per_hour: 6,
      max_live_plans: 4,
    },
    dialogue: { ...defaults, ...dialogue },
    providers: [],
    profiles: [],
    revisions: [],
    known_kinds: [],
    known_profiles: [],
    slots: [],
    profile_resolutions: [],
  };
}

interface DraftCall {
  /** `PUT /v1/settings/draft` 的 body，原样。 */
  body: Record<string, unknown>;
}

/** 上传计划：第一次按给定结果回答，之后按顺序。 */
type UploadPlan =
  | { kind: 'ok'; assetId?: string; format?: string; sizeBytes?: number }
  | { kind: 'error'; status: number; detail: string; message: string };

interface Harness {
  page: Page;
  drafts: DraftCall[];
  uploads: Array<{ field: string | null; filename: string | null; bytes: number }>;
  /** 让下一次 PUT 草稿返回给定的 `validation_errors`（模拟"草稿存下了但带错误"）。 */
  queueDraftIssues: (issues: Array<{ field: string; message: string; severity?: string }>) => void;
  /** 让下一次 PUT 草稿直接返回 HTTP 错误（带 `error.field`）。 */
  queueDraftHttpError: (status: number, field: string | null, message: string) => void;
}

async function openDialogue(
  dialogue: FakeDialogue = {},
  uploadPlans: UploadPlan[] = [],
): Promise<Harness> {
  if (!browser || launchError) throw new Error(launchError ?? '浏览器未启动');
  const context = await browser.newContext({ viewport: { width: 1440, height: 1200 }, reducedMotion: 'reduce' });
  contexts.push(context);
  const page = await context.newPage();
  const drafts: DraftCall[] = [];
  const uploads: Harness['uploads'] = [];
  const pendingIssues: Array<Array<{ field: string; message: string; severity?: string }>> = [];
  const pendingHttpErrors: Array<{ status: number; field: string | null; message: string }> = [];
  const plans = [...uploadPlans];

  await page.route('**/*', async (route: Route) => {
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
            username: 'demo',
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
    if (path === '/v1/version') return route.fulfill(json({ current: '0.0.7' }));
    if (path === '/v1/sessions') return route.fulfill(json({ sessions: [] }));
    if (path === '/v1/settings/config' && method === 'GET') {
      return route.fulfill(json(configBody(dialogue)));
    }
    if (path === '/v1/settings/taxonomy') return route.fulfill(json({ categories: [] }));

    if (path === '/v1/settings/draft' && method === 'PUT') {
      const body = JSON.parse(route.request().postData() ?? '{}') as Record<string, unknown>;
      drafts.push({ body });
      const httpError = pendingHttpErrors.shift();
      if (httpError) {
        return route.fulfill(
          json(
            {
              error: {
                code: 'invalid_request',
                message: httpError.message,
                retriable: false,
                ...(httpError.field ? { field: httpError.field } : {}),
              },
            },
            httpError.status,
          ),
        );
      }
      return route.fulfill(
        json({
          revision: 4,
          state: 'draft',
          validation_errors: pendingIssues.shift() ?? [],
        }),
      );
    }
    if (path === '/v1/settings/publish' && method === 'POST') {
      return route.fulfill(json({ published_revision: 4 }));
    }

    if (path === '/v1/settings/speech/voice-reference' && method === 'POST') {
      // 从 multipart body 里读出**真实的**字段名与字节数：后端只认 `upload`。
      const body = route.request().postDataBuffer();
      const text = body ? body.toString('latin1') : '';
      const nameMatch = /name="([^"]+)"/.exec(text);
      const fileMatch = /filename="([^"]*)"/.exec(text);
      uploads.push({
        field: nameMatch?.[1] ?? null,
        filename: fileMatch?.[1] ?? null,
        bytes: body?.length ?? 0,
      });
      const plan = plans.shift();
      if (!plan) {
        return route.fulfill(json({ error: { code: 'internal', message: '没有为这次上传准备响应' } }, 500));
      }
      if (plan.kind === 'error') {
        return route.fulfill(
          json({ error: { code: 'invalid_request', message: plan.message, detail: plan.detail } }, plan.status),
        );
      }
      return route.fulfill(
        json({
          schema_version: 'v1',
          asset_id: plan.assetId ?? ASSET_ID,
          format: plan.format ?? 'wav',
          mime_type: 'audio/wav',
          size_bytes: plan.sizeBytes ?? 2048,
          duration_ms: null,
          retention_days: 0,
        }),
      );
    }

    return route.fulfill(json({ error: { code: 'not_found', message: path } }, 404));
  });

  await page.goto(`${baseUrl}/settings/dialogue?tab=voice`, { waitUntil: 'domcontentloaded' });
  // 面板是异步读出来的（loading 之后才画），等它出现再操作。
  await page.getByTestId('voice-settings').waitFor({ timeout: 20_000 });

  return {
    page,
    drafts,
    uploads,
    queueDraftIssues: (issues) => pendingIssues.push(issues),
    queueDraftHttpError: (status, field, message) => pendingHttpErrors.push({ status, field, message }),
  };
}

/** 选一家音色。radio 在 `<label>` 里，点 label 更接近用户行为。 */
async function pickKind(page: Page, kind: 'minimax_tts' | 'fishaudio_tts' | 'mimo_tts' | 'none') {
  await page.getByTestId(`voice-kind-${kind}`).click();
}

async function save(page: Page) {
  await page.getByRole('button', { name: /保存并发布/ }).click();
}

/** 选中项的 value（读 DOM 状态，不是读文案）。 */
async function checkedKind(page: Page): Promise<string | null> {
  return page.evaluate(() => {
    const checked = document.querySelector<HTMLInputElement>('input[name="voice-kind"]:checked');
    return checked ? checked.value : null;
  });
}

/* ------------------------------------------------------------ 用例 */

describe('对话工具设置', () => {
  it('窄屏群互动把待保存选项、即时开关和两个关系入口分开，切换分区不丢修改', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openDialogue();
    const writes: unknown[] = [];
    const group = {
      group_id: '100200300', accounts: [{ session_id: 's_group_a', instance_id: 'first' }],
      jargon_learning_enabled: false, allow_cross_group_export: true, activity_level: 0.5,
      repeat_willingness: 0.2, poke_preference: 'auto', updated_at: null,
    };
    await page.route('**/v1/group-culture/**', async route => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      if (path.endsWith('/groups')) return route.fulfill(json([group]));
      if (path.endsWith('/advice') && req.method() === 'GET') {
        return route.fulfill(json({ text: '', revision: null, instance_id: 'first' }));
      }
      if (path.endsWith('/jargon')) return route.fulfill(json([]));
      if (req.method() === 'PATCH' && path.endsWith('/100200300/settings')) {
        writes.push(req.postDataJSON());
        return route.fulfill(json(Object.assign(group, req.postDataJSON())));
      }
      return route.fulfill(json({}, 404));
    });
    await page.setViewportSize({ width: 320, height: 820 });
    await page.getByTestId('nav-open').click();
    await page.getByTestId('nav-drawer').getByTestId('theme-toggle').click();
    await page.getByRole('radio', { name: '夜间' }).check();
    await page.keyboard.press('Escape');
    await page.keyboard.press('Escape');
    await page.getByTestId('dialogue-tab-groups').click();
    const editor = page.getByTestId('group-personality-card');
    const background = editor.getByRole('textbox', { name: /本群背景/ });
    await background.fill('画友群');
    const choice = editor.getByRole('radiogroup', { name: '跟读群消息' });
    await choice.getByRole('radio', { name: '不允许' }).check();
    expect(writes).toEqual([]);
    const links = editor.getByRole('link');
    expect(await links.evaluateAll(elements => elements.map(el => el.getAttribute('href')))).toEqual([
      '/relationships?tab=groups&group=s_group_a',
      '/relationships?tab=views&group=s_group_a',
    ]);
    const first = (await links.nth(0).boundingBox())!;
    const second = (await links.nth(1).boundingBox())!;
    expect(second.y).toBeGreaterThanOrEqual(first.y + first.height);
    const select = page.getByRole('combobox', { name: '当前群' });
    expect(await select.evaluate(el => {
      const style = getComputedStyle(el);
      return style.appearance !== 'none' || style.backgroundImage !== 'none';
    })).toBe(true);

    const nav = page.getByRole('group', { name: '群聊分区' });
    await nav.getByRole('button', { name: /^群黑话与梗/ }).click();
    const learn = page.getByRole('switch', { name: '自动学习黑话' });
    await learn.press('Space');
    await expect.poll(() => writes).toEqual([{ jargon_learning_enabled: true }]);
    expect(await learn.isChecked()).toBe(true);
    await nav.getByRole('button', { name: /群互动.*有未保存修改/ }).click();
    expect(await background.inputValue()).toBe('画友群');
    expect(await choice.getByRole('radio', { name: '不允许' }).isChecked()).toBe(true);
    await page.getByTestId('group-personality-save').click();
    await expect.poll(() => writes).toEqual([{ jargon_learning_enabled: true }, { repeat_willingness: 0 }]);
    expect(await background.inputValue()).toBe('画友群');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  }, TIMEOUT);

  it('页签方向键和首尾键只移焦，回车切换，离开后从选中页签返回', async ctx => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue();
    const voice = page.getByTestId('dialogue-tab-voice');
    const replies = page.getByTestId('dialogue-tab-replies');
    const last = page.getByTestId('dialogue-tab-expressions');
    const focused = () => page.locator('[role="tab"]:focus').getAttribute('data-testid', { timeout: 2000 });
    const url = page.url();
    const history = () => page.evaluate(() => window.history.length);
    const initial = await history();
    await voice.focus();
    await page.keyboard.press('Home');
    expect(await focused()).toBe('dialogue-tab-replies');
    await page.keyboard.press('ArrowLeft');
    expect(await focused()).toBe('dialogue-tab-expressions');
    await page.keyboard.press('ArrowRight');
    expect(await focused()).toBe('dialogue-tab-replies');
    await page.keyboard.press('End');
    expect(await focused()).toBe('dialogue-tab-expressions');
    expect(await last.getAttribute('aria-selected')).toBe('false');
    expect(await voice.getAttribute('aria-selected')).toBe('true');
    expect(page.url()).toBe(url);
    expect(await history()).toBe(initial);
    await page.keyboard.press('Tab');
    expect(await page.locator('[role="tab"]:focus').count()).toBe(0);
    await page.keyboard.press('Shift+Tab');
    expect(await focused()).toBe('dialogue-tab-voice');
    await page.keyboard.press('Home');
    await page.keyboard.press('Enter');
    await page.getByRole('tabpanel', { name: '回复规则' }).waitFor();
    expect(await replies.getAttribute('aria-selected')).toBe('true');
    expect(await history()).toBe(initial + 1);
    await replies.press('Space');
    expect(await history()).toBe(initial + 1);
    expect(drafts).toHaveLength(0);
  }, TIMEOUT);

  it('手机切换规则分区可见修改计数，放弃后回到原值且不发布', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue();
    await page.setViewportSize({ width: 375, height: 812 });
    await page.getByTestId('dialogue-tab-replies').click();
    const replies = page.getByRole('region', { name: '私聊回复' });
    const preference = replies.getByLabel('私聊偏好');
    await preference.fill('晚上再聊');
    await page.getByText('1 项修改尚未发布').waitFor();
    await page.getByRole('button', { name: /^主动联系/ }).click();
    const allow = page.getByRole('radio', { name: '允许发送' });
    await allow.check();
    await page.getByText('2 项修改尚未发布').waitFor();
    const saveButton = page.getByRole('button', { name: '保存并发布' });
    const box = await saveButton.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.y + box!.height).toBeLessThanOrEqual(812);
    const form = page.locator('.policy-groups');
    expect(await form.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    expect(await form.locator('.memory-form__actions').evaluate(el =>
      el.getBoundingClientRect().bottom >= window.innerHeight - 1)).toBe(true);
    await page.getByRole('button', { name: '放弃修改' }).click();
    expect(await allow.isChecked()).toBe(false);
    await page.getByRole('button', { name: /^私聊回复/ }).click();
    await expect.poll(() => preference.inputValue()).toBe('');
    expect(await page.getByText(/项修改尚未发布/).count()).toBe(0);
    expect(await saveButton.isDisabled()).toBe(true);
    expect(drafts).toEqual([]);
  }, TIMEOUT);

  it('分区内键盘编辑与跨午夜预览，未填完或服务端校验失败时保留草稿', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts, queueDraftIssues } = await openDialogue();
    await page.getByTestId('dialogue-tab-replies').click();
    const contact = page.getByRole('button', { name: /^主动联系/ });
    await contact.click();
    await page.getByRole('radio', { name: '仅留草稿' }).press('ArrowRight');
    expect(await page.getByRole('radio', { name: '允许发送' }).isChecked()).toBe(true);
    const number = page.getByLabel('每日上限', { exact: true });
    await number.fill('0');
    await page.getByText(/仍不会主动联系/).waitFor();
    await number.fill('1.5');
    const saveButton = page.getByRole('button', { name: '保存并发布' });
    expect(await saveButton.isDisabled()).toBe(true);
    await number.fill('4');
    const start = page.getByLabel('免打扰开始');
    await start.fill('');
    await page.getByRole('button', { name: /^私聊回复/ }).click();
    expect(await saveButton.isDisabled()).toBe(true);
    expect(await contact.getAttribute('data-error')).toBe('true');
    await page.getByTestId('dialogue-tab-voice').click();
    await page.getByTestId('dialogue-tab-replies').click();
    await contact.click();
    expect(await number.inputValue()).toBe('4');
    expect(await start.inputValue()).toBe('');
    await start.fill('23:15');
    await page.getByLabel('免打扰结束').fill('07:00');
    await page.getByText('次日结束').waitFor();
    await page.getByText('7 小时 45 分钟').waitFor();
    await page.getByRole('button', { name: /^调试模式/ }).click();
    expect(drafts).toEqual([]);
    queueDraftIssues([{ field: 'dialogue.proactive_daily_limit', message: '请调整上限' }]);
    await save(page);
    await page.getByText('草稿未通过校验').waitFor();
    expect(await contact.getAttribute('data-error')).toBe('true');
    await contact.click();
    expect(await number.inputValue()).toBe('4');
    expect(await number.getAttribute('aria-invalid')).toBe('true');
    await number.fill('3');
    await save(page);
    await page.getByText(/已发布。新策略/).waitFor();
    expect(drafts[1]?.body.dialogue).toMatchObject({
      proactive_delivery_enabled: 1, proactive_daily_limit: 3, quiet_start_minute: 1395, quiet_end_minute: 420,
    });
  }, TIMEOUT);

  it.for([
    ['免打扰开始', '23:00', 1380, 0],
    ['免打扰结束', '07:00', 0, 420],
  ] as const)('只改%s，仍提交完整时段，保留午夜零值', { timeout: TIMEOUT }, async ([label, time, start, end], ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue();
    await page.getByTestId('dialogue-tab-replies').click();
    await page.getByRole('button', { name: /^主动联系/ }).click();
    await page.getByLabel(label).fill(time);
    await page.getByText('1 项修改尚未发布').waitFor();
    await save(page);
    await page.getByText(/已发布。新策略/).waitFor();
    expect(drafts.map(d => d.body)).toEqual([{
      dialogue: { quiet_start_minute: start, quiet_end_minute: end },
    }]);
  });

  it('发布以草稿的基准版本为准，冲突保留输入，重试使用新草稿', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDialogue();
    const edits: unknown[] = [];
    const publishes: unknown[] = [];
    await page.route('**/v1/settings/draft', route => {
      edits.push(route.request().postDataJSON());
      return route.fulfill(json({
        revision: edits.length === 1 ? 8 : 10, base_revision: edits.length === 1 ? 0 : 9,
        validation_errors: [],
      }));
    });
    await page.route('**/v1/settings/publish', route => {
      publishes.push(route.request().postDataJSON());
      return route.fulfill(publishes.length === 1
        ? json({ error: { code: 'conflict', message: '保存期间设置已更新，本次修改未发布。' } }, 409)
        : json({ published_revision: 10 }));
    });
    await page.getByTestId('dialogue-tab-replies').click();
    await page.setViewportSize({ width: 320, height: 700 });
    const field = page.getByLabel('私聊偏好', { exact: true });
    const preference = '吃饭时可以晚点回';
    await field.fill(preference);
    await page.getByRole('radiogroup', { name: '忙碌时的 QQ 私聊' })
      .evaluate(node => node.scrollIntoView({ block: 'end' }));
    await save(page);
    const alert = page.getByText(/本次修改未发布/);
    await alert.waitFor();
    await expect.poll(() => alert.evaluate(node => {
      const rect = node.getBoundingClientRect();
      return node.contains(document.elementFromPoint(rect.x + 5, rect.y + 5));
    })).toBe(true);
    expect(await field.inputValue()).toBe(preference);
    expect(await page.getByText(/已发布。新策略/).count()).toBe(0);
    await save(page);
    await page.getByText(/已发布。新策略/).waitFor();
    expect(publishes).toEqual([
      { revision: 8, expected_revision: 0 }, { revision: 10, expected_revision: 9 },
    ]);
    const change = { dialogue: { private_reply_preference: preference } };
    expect(edits).toEqual([change, change]);
  }, TIMEOUT);

  it('旧书签进入日常的对话设置，切换分区独立发布，返回时保留正确页签', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue();
    await page.goto(baseUrl + '/persona?tab=dialogue');
    await page.waitForURL('**/settings/dialogue');
    expect(await page.getByTestId('nav-daily').getAttribute('aria-pressed')).toBe('true');
    expect(await page.getByTestId('nav-dialogue').getAttribute('aria-current')).toBe('page');
    await page.getByLabel('私聊偏好').fill('吃饭时可以晚点回');
    await save(page);
    await expect.poll(() => drafts.length).toBe(1);
    const replies = drafts[0]?.body.dialogue;
    expect(replies).toEqual({ private_reply_preference: '吃饭时可以晚点回' });
    await page.getByTestId('dialogue-tab-groups').click();
    await page.getByRole('button', { name: /^默认规则/ }).click();
    const disclosure = page.locator('.policy-more');
    await disclosure.locator('summary').waitFor();
    expect(await disclosure.evaluate(node => node.hasAttribute('open'))).toBe(false);
    await disclosure.locator('summary').click();
    expect(await page.getByText(/群里被点名必须回/).count()).toBe(0);
    const timing = page.getByRole('radio', { name: '稍后一起看' });
    await timing.check();
    const minutes = disclosure.getByRole('spinbutton', { name: '分钟内' });
    await minutes.fill('');
    expect(await page.getByRole('button', { name: '保存并发布' }).isDisabled()).toBe(true);
    await minutes.fill('17');
    await disclosure.getByRole('spinbutton', { name: '轮' }).fill('4');
    await disclosure.locator('summary').click();
    expect(await disclosure.locator('summary').textContent()).toContain('17 分钟内 4 轮');
    await page.getByRole('radio', { name: '允许发送' }).check();
    await save(page);
    await expect.poll(() => drafts.length).toBe(2);
    expect(drafts[1]?.body.dialogue).toEqual({
      group_reply_delivery_enabled: 1, group_attention_deferred: true, group_turn_budget: { minutes: 17, turns: 4 },
    });
    await page.goBack();
    await page.getByText('私聊偏好', { exact: true }).waitFor();
    await page.goto(baseUrl + '/persona?tab=expressions');
    await page.waitForURL('**/settings/dialogue?tab=expressions');
    await page.getByTestId('sticker-expression-panel').waitFor();
    expect(await page.getByTestId('persona-tab-profile').count()).toBe(0);
  }, TIMEOUT);

  it('解除一项历史限制后重新读取工具状态，不要求 Brave 密钥', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDialogue();
    let requests = 0;
    const writes: unknown[] = [];
    await page.route('**/v1/settings/tool-activity', route => route.fulfill(json({
      events: [], limits: [], legacy: writes.length ? [] : ['tools_enabled'], revision: 7 + writes.length,
    })));
    await page.route('**/v1/settings/tool-activity/restore', route => {
      writes.push(route.request().postDataJSON());
      return route.fulfill(json({ revision: 8 }));
    });
    await page.route('**/v1/settings/tool-status', (route) => {
      requests += 1;
      return route.fulfill(json({
        tools_enabled: !!writes.length, search_configured: false, manifest_valid: true, manifest_revision: 'rev-1',
        browser_search_enabled: true, bilibili_search_enabled: true,
        profiles: { 'dialogue.fast': 'response', 'dialogue.deep': 'unverified' },
        plugins: [{ id: 'catalog', name: '目录', enabled: true }, { id: 'old', name: '旧插件', enabled: false }],
      }));
    });
    await page.getByTestId('nav-system').click();
    await page.getByTestId('nav-tools').click();
    await page.getByRole('button', { name: '使用限制 1' }).waitFor();
    expect(await page.getByRole('button', { name: /^视频筛选，/ }).isVisible()).toBe(true);
    expect(requests).toBe(0);
    await page.getByText('工具状态与自定义插件', { exact: true }).click();
    await page.getByText('/plugin catalog 输入', { exact: true }).waitFor();
    expect(requests).toBe(1);
    expect(await page.getByText(/旧配置限制了对话工具/).isVisible()).toBe(true);
    expect(await page.getByText('快速对话：已带工具收到响应（不等于已执行）', { exact: true }).isVisible()).toBe(true);
    expect(await page.getByText('深入对话：有协议编码，尚无工具请求证据', { exact: true }).isVisible()).toBe(true);
    expect(await page.getByText('旧插件：已停用', { exact: true }).isVisible()).toBe(true);
    await page.getByRole('button', { name: '使用限制 1', exact: true }).click();
    await page.getByText('解除限制', { exact: true }).click();
    await page.getByText('没有额外限制。').waitFor();
    await page.getByText(/网页浏览、B 站/).waitFor();
    expect(await page.getByText(/LING_BRAVE_SEARCH_API_KEY/).count()).toBe(0);
    expect(requests).toBe(2);
    expect(writes).toEqual([{ key: 'tools_enabled', revision: 7 }]);
  }, TIMEOUT);

  it('查看搜索经过并只暂停当前会话，窄屏恢复时使用新版本号', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue();
    const writes: unknown[] = [];
    await page.route('**/v1/settings/tool-activity', route => {
      const scope = { window_id: 'win_demo01', channel: 'onebot', group: false, paused: writes.length === 1, revision: writes.length };
      return route.fulfill(json({
        events: [{ id: 'record', at: '2026-12-14T11:00:00Z', scope, steps: [
          {tool: 'web.search', status: 'timeout', source: 'browser'}, {tool: 'web.search', status: 'succeeded', source: 'bilibili'},
        ]}], limits: scope.paused ? [scope] : [], legacy: [], revision: 2,
      }));
    });
    await page.route('**/v1/settings/tool-activity/windows/win_demo01', route => {
      expect(route.request().method()).toBe('PUT');
      writes.push(route.request().postDataJSON());
      return route.fulfill(json({}));
    });
    await page.getByTestId('nav-system').click();
    await page.getByTestId('nav-tools').click();
    await page.getByText('查找公开资料').click();
    expect(await page.getByText('网页浏览 · 请求超时').isVisible()).toBe(true);
    expect(await page.getByText('B 站搜索 · 已完成').isVisible()).toBe(true);
    expect(await page.getByText(/允许对话调用工具|允许浏览公开网页|允许搜索 B 站视频|工具权限/).count()).toBe(0);
    await page.getByText('暂停此会话联网').click();
    await page.getByRole('button', { name: '使用限制 1' }).click();
    await page.setViewportSize({ width: 375, height: 815 });
    await page.getByText('恢复联网', { exact: true }).click();
    await page.getByText('没有额外限制。').waitFor();
    expect(await page.locator('.tool-activity').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    expect(writes).toEqual([{ revision: 0, paused: true }, { revision: 1, paused: false }]);
    expect(drafts).toHaveLength(0);
  }, TIMEOUT);
});

describe('语音设置：自然语言偏好', () => {
  for (const [legacy, expected] of [
    ['natural', ''], ['reserved', '偏向文字'], ['expressive', '更愿意开口'],
  ] as const) {
    it(`旧选项 ${legacy} 展示为可编辑的建议`, async (ctx) => {
      if (skip(ctx)) return;
      const { page } = await openDialogue({ voice_willingness: legacy });
      const value = await page.getByLabel('语音偏好').inputValue();
      if (expected) expect(value).toContain(expected);
      else expect(value).toBe('');
    }, TIMEOUT);
  }

  it('窄屏调整音色后跨页签保留草稿，放弃修改清除未发布的素材', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue({}, [{ kind: 'ok' }]);
    await page.setViewportSize({ width: 320, height: 740 });
    const tab = page.getByTestId('dialogue-tab-voice');
    const form = page.locator('#domain-panel-voice');
    for (const kind of ['minimax_tts', 'fishaudio_tts', 'mimo_tts'] as const) {
      await pickKind(page, kind);
      expect(await form.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    }
    await page.getByLabel('选择音频').setInputFiles({
      name: 'voice.wav', mimeType: 'audio/wav', buffer: Buffer.from('RIFF0000'),
    });
    await page.getByTestId('voice-upload-result').waitFor();
    await page.getByLabel('语音偏好').fill('喜欢听她念诗');
    await page.getByTestId('dialogue-tab-replies').click();
    expect(await tab.getAttribute('data-pending')).toBe('true');
    await tab.click();
    expect(await page.getByLabel('语音偏好').inputValue()).toBe('喜欢听她念诗');
    expect(await checkedKind(page)).toBe('mimo_tts');
    await page.getByRole('button', { name: '放弃修改' }).click();
    await page.getByTestId('voice-not-configured').waitFor();
    expect(await page.getByLabel('语音偏好').inputValue()).toBe('');
    await pickKind(page, 'mimo_tts');
    expect(await page.getByTestId('voice-upload-result').count()).toBe(0);
    expect(drafts).toEqual([]);
  }, TIMEOUT);

  it('单改语音偏好不覆盖其他窗口选的音色，清空可恢复默认', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue({ voice_willingness: 'expressive' });
    for (const [index, value] of ['念诗时再用语音', ''].entries()) {
      await page.getByLabel('语音偏好').fill(value);
      await save(page);
      await expect.poll(() => drafts.length).toBe(index + 1);
      const dialogue = drafts[index]!.body.dialogue!;
      expect(dialogue).toEqual({ voice_preference: value });
      await page.getByText(/已发布/).first().waitFor();
    }
  }, TIMEOUT);
});

describe('语音设置：三家字段按 kind 切换', () => {
  it('未选 kind：一个音色字段都不显示，并说清"只会发文字"', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDialogue();
    await expect.poll(() => page.getByTestId('voice-not-configured').count()).toBe(1);
    for (const field of ['voice_id', 'minimax-params', 'reference_asset_id']) {
      expect(await page.getByTestId(`voice-field-${field}`).count()).toBe(0);
    }
  }, TIMEOUT);

  it('minimax：voice_id + 语速/音量/音高/情绪 全部出现', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDialogue();
    await pickKind(page, 'minimax_tts');
    expect(await checkedKind(page)).toBe('minimax_tts');
    await expect.poll(() => page.getByTestId('voice-field-voice_id').count()).toBe(1);
    await expect.poll(() => page.getByTestId('voice-input-speed').count()).toBe(1);
    await expect.poll(() => page.getByTestId('voice-input-pitch').count()).toBe(1);
    await expect.poll(() => page.getByTestId('voice-input-emotion').count()).toBe(1);
    expect(await page.getByTestId('voice-field-reference_asset_id').count()).toBe(0);
  }, TIMEOUT);

  it('fishaudio：**只有** voice_id，不显示语速/音量/音高/情绪', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDialogue();
    await pickKind(page, 'fishaudio_tts');
    await expect.poll(() => page.getByTestId('voice-field-voice_id').count()).toBe(1);
    for (const field of ['speed', 'vol', 'pitch', 'emotion']) {
      expect(await page.getByTestId(`voice-input-${field}`).count()).toBe(0);
    }
    expect(await page.getByTestId('voice-field-minimax-params').count()).toBe(0);
  }, TIMEOUT);

  it('mimo：只有参考音频上传，**不显示 speed/vol/pitch**，也不显示 voice_id', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDialogue();
    await pickKind(page, 'mimo_tts');
    await expect.poll(() => page.getByTestId('voice-field-reference_asset_id').count()).toBe(1);
    await expect.poll(() => page.getByTestId('voice-upload-input').count()).toBe(1);
    expect(await page.getByTestId('voice-input-speed').count()).toBe(0);
    expect(await page.getByTestId('voice-input-vol').count()).toBe(0);
    expect(await page.getByTestId('voice-input-pitch').count()).toBe(0);
    expect(await page.getByTestId('voice-field-voice_id').count()).toBe(0);
  }, TIMEOUT);
});

describe('语音设置：切 kind 清掉旧家的字段', () => {
  it('minimax（填了语速/音量/音高）→ mimo：切回来的 speed 是默认值，不是刚才填的', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDialogue();
    await pickKind(page, 'minimax_tts');
    await page.getByTestId('voice-input-speed').fill('1.7');
    await page.getByTestId('voice-input-vol').fill('0.4');
    await page.getByTestId('voice-input-pitch').fill('5');

    await pickKind(page, 'mimo_tts');
    // 屏幕上已经看不到它们了。但"看不见"不等于"被清掉"——关键在下面切回来那一下：
    await pickKind(page, 'minimax_tts');
    await expect.poll(() => page.getByTestId('voice-input-speed').inputValue()).toBe('1');
    expect(await page.getByTestId('voice-input-vol').inputValue()).toBe('1');
    expect(await page.getByTestId('voice-input-pitch').inputValue()).toBe('0');
  }, TIMEOUT);

  it('minimax → mimo → 填参考音频 → 保存：请求体里**没有** speed/vol/pitch/voice_id', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue({}, [{ kind: 'ok' }]);
    await pickKind(page, 'minimax_tts');
    await page.getByTestId('voice-input-speed').fill('1.9');
    await pickKind(page, 'mimo_tts');
    await page.getByTestId('voice-upload-input').setInputFiles({
      name: 'ref.wav',
      mimeType: 'audio/wav',
      buffer: Buffer.from('RIFF....WAVEfmt '),
    });
    await expect.poll(() => page.getByTestId('voice-upload-result').count()).toBe(1);

    await save(page);
    await expect.poll(() => drafts.length).toBe(1);
    const voice = (drafts[0]?.body.dialogue as Record<string, unknown>).voice as Record<string, unknown>;
    expect(drafts[0]?.body.dialogue).not.toHaveProperty('voice_preference');
    expect(voice.kind).toBe('mimo_tts');
    expect(voice.reference_asset_id).toBe(ASSET_ID);
    // 这三条就是"残留字段被带上去"的形状：界面上看不见，但请求体里在。
    expect(voice).not.toHaveProperty('speed');
    expect(voice).not.toHaveProperty('vol');
    expect(voice).not.toHaveProperty('pitch');
    expect(voice).not.toHaveProperty('voice_id');
  }, TIMEOUT);

  it('minimax → fishaudio：voice_id 保住，四个参数不出现在请求体里', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue();
    await pickKind(page, 'minimax_tts');
    await page.getByTestId('voice-input-voice_id').fill('mm-abc');
    await page.getByTestId('voice-input-speed').fill('1.6');
    await page.getByTestId('voice-input-emotion').fill('happy');

    await pickKind(page, 'fishaudio_tts');
    // 标签跟着改成那边叫法。
    expect(await page.getByTestId('voice-field-voice_id').textContent()).toContain('reference_id');
    // id 没被清掉（同一件东西换了个名字），参数则一个都不发。
    expect(await page.getByTestId('voice-input-voice_id').inputValue()).toBe('mm-abc');

    await save(page);
    await expect.poll(() => drafts.length).toBe(1);
    const voice = (drafts[0]?.body.dialogue as Record<string, unknown>).voice as Record<string, unknown>;
    expect(voice).toEqual({ kind: 'fishaudio_tts', voice_id: 'mm-abc' });
  }, TIMEOUT);
});

describe('语音设置：MiMo 参考音频上传', () => {
  it('上传成功 → asset_id 填进表单 → 保存请求体里带它', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts, uploads } = await openDialogue({}, [{ kind: 'ok', assetId: ASSET_ID }]);
    await pickKind(page, 'mimo_tts');
    await page.getByTestId('voice-upload-input').setInputFiles({
      name: 'my-voice.wav',
      mimeType: 'audio/wav',
      buffer: Buffer.from('RIFF0).00'),
    });

    // 上传结果：格式 + 大小（人话），以及填进表单的素材。
    await expect.poll(() => page.getByTestId('voice-upload-result').count()).toBe(1);
    const result = await page.getByTestId('voice-upload-result').textContent();
    expect(result).toContain('WAV');
    expect(result).toContain('2.0 KB');
    expect(await page.getByTestId('voice-reference-asset').textContent()).toContain(ASSET_ID.slice(0, 8));

    // 字段名必须是后端要的 `upload`：换个名字后端收不到。
    expect(uploads).toHaveLength(1);
    expect(uploads[0]?.field).toBe('upload');
    expect(uploads[0]?.filename).toBe('my-voice.wav');

    await save(page);
    await expect.poll(() => drafts.length).toBe(1);
    const voice = (drafts[0]?.body.dialogue as Record<string, unknown>).voice as Record<string, unknown>;
    expect(voice.kind).toBe('mimo_tts');
    expect(voice.reference_asset_id).toBe(ASSET_ID);
  }, TIMEOUT);

  it('上传失败 → 说清原因（413 给 MB）→ 可以重试并成功', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts, uploads } = await openDialogue({}, [
      { kind: 'error', status: 413, detail: 'voice_reference_too_large', message: '参考音频超过 10MB 上限' },
      { kind: 'ok', assetId: ASSET_ID },
    ]);
    await pickKind(page, 'mimo_tts');
    await page.getByTestId('voice-upload-input').setInputFiles({
      name: 'huge.wav',
      mimeType: 'audio/wav',
      buffer: Buffer.from('RIFF'),
    });

    await expect.poll(() => page.getByTestId('voice-upload-error').count()).toBe(1);
    const reason = await page.getByTestId('voice-upload-error-reason').textContent();
    expect(reason).toContain('10');
    expect(reason).toContain('MB');
    // 失败后**没有**素材被填进去：失败不是"部分成功"。
    expect(await page.getByTestId('voice-reference-missing').count()).toBe(1);

    // 重试：按钮还在、可点，再选一次就成功。
    const retry = page.getByLabel('重新选择音频');
    await expect.poll(() => retry.isEnabled()).toBe(true);
    const [chooser] = await Promise.all([page.waitForEvent('filechooser'), retry.press('Enter')]);
    await chooser.setFiles({
      name: 'good.wav',
      mimeType: 'audio/wav',
      buffer: Buffer.from('RIFFgood'),
    });
    await expect.poll(() => page.getByTestId('voice-upload-result').count()).toBe(1);
    expect(await page.getByTestId('voice-upload-error').count()).toBe(0);
    expect(uploads).toHaveLength(2);

    await save(page);
    await expect.poll(() => drafts.length).toBe(1);
    const voice = (drafts[0]?.body.dialogue as Record<string, unknown>).voice as Record<string, unknown>;
    expect(voice.reference_asset_id).toBe(ASSET_ID);
  }, TIMEOUT);

  it('上传失败（422 不是音频）→ 列出支持的格式', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDialogue({}, [
      {
        kind: 'error',
        status: 422,
        detail: 'voice_reference_invalid_audio',
        message: '这段内容不是可识别的音频',
      },
    ]);
    await pickKind(page, 'mimo_tts');
    await page.getByTestId('voice-upload-input').setInputFiles({
      name: 'notes.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from('not audio at all'),
    });
    await expect.poll(() => page.getByTestId('voice-upload-error').count()).toBe(1);
    const box = await page.getByTestId('voice-upload-error').textContent();
    for (const fmt of ['wav', 'mp3', 'flac', 'ogg', 'm4a']) {
      expect(box).toContain(fmt);
    }
  }, TIMEOUT);
});

describe('语音设置：保存前拦截与字段级错误', () => {
  it('选了 minimax 但没填 voice_id → 保存被拦，一个 PUT 都没发', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue();
    await pickKind(page, 'minimax_tts');
    await save(page);

    await expect.poll(() => page.getByTestId('voice-error-voice_id').count()).toBe(1);
    expect(await page.getByTestId('voice-error-voice_id').textContent()).toContain('voice_id');
    // 关键：**没有发请求**。发出去再被后端拒，就是另一个故事了。
    expect(drafts).toHaveLength(0);
  }, TIMEOUT);

  it('选了 mimo 但没上传 → 保存被拦，一个 PUT 都没发', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts } = await openDialogue();
    await pickKind(page, 'mimo_tts');
    await save(page);
    await expect.poll(() => page.getByTestId('voice-error-reference_asset_id').count()).toBe(1);
    expect(drafts).toHaveLength(0);
  }, TIMEOUT);

  it('后端在 validation_errors 里报 voice.voice_id → 标在那个输入框上，不是只丢横幅', async (ctx) => {
    if (skip(ctx)) return;
    const { page, drafts, queueDraftIssues } = await openDialogue();
    queueDraftIssues([
      { field: 'dialogue.voice.voice_id', message: '音色类型是 minimax_tts，但没填 voice_id', severity: 'error' },
    ]);
    await pickKind(page, 'minimax_tts');
    await page.getByTestId('voice-input-voice_id').fill('something');
    await save(page);
    await expect.poll(() => drafts.length).toBe(1);
    await expect.poll(() => page.getByTestId('voice-error-voice_id').count()).toBe(1);
    expect(await page.getByTestId('voice-error-voice_id').textContent()).toContain('minimax_tts');
    // 草稿没通过校验就不该发布。
    expect(page.url()).not.toContain('published');
  }, TIMEOUT);
});

it('QQ 私窗按次确认和自主发送分开，撤销发送时联动收回自动撤回', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openDialogue();
  const grant = { revision: 1, tools: ['qq_send_msg'], target_window_id: 'q' };
  let saved: unknown;
  await page.route('**/v1/settings/qq-capabilities', r => r.fulfill({ json: {
    catalog: [], operations: [{ id: 'last', tool_id: 'qq_send_msg', state: 'succeeded' }], windows: [{id:'q', title:'示例窗口', channel:'onebot', visibility:'subject_private', bound:true}],
  } }));
  await page.route('**/v1/settings/qq-capabilities/operations/last', r => r.fulfill({ json: {
    id: 'last', tool_id: 'qq_send_msg', window_id: 'q', target_window_id: 'q', state: 'succeeded', summary: '已收到平台回执',
  } }));
  await page.route('**/v1/settings/qq-capabilities/windows/q', r => {
    if (r.request().method() === 'PUT') saved = r.request().postDataJSON();
    return r.fulfill({ json: saved ?? grant });
  });
  await page.getByTestId('nav-system').click();
  await page.getByTestId('nav-tools').click();
  await page.getByTestId('ext-tab-qq').click();
  expect(await page.getByRole('button', { name: /保存并发布/ }).count()).toBe(0);
  await page.getByLabel('来源窗口').selectOption('q');
  const send = page.getByLabel('额外发送文字');
  const undo = page.getByLabel('撤回工具刚发的消息');
  expect(await send.inputValue()).toBe('ask');
  expect(await undo.inputValue()).toBe('off');
  const receipt = page.getByRole('button', { name: /额外发送文字.*操作成功/ });
  await receipt.click();
  await page.getByText(/已收到平台回执/).waitFor();
  await receipt.click();
  expect(await page.getByText(/已收到平台回执/).count()).toBe(0);
  expect(await send.inputValue()).toBe('ask');
  expect(saved).toBeUndefined();
  await send.selectOption('auto');
  await undo.selectOption('auto');
  await page.getByRole('button',{name:'保存 2 项授权'}).click();
  await expect.poll(() => saved).toMatchObject({
    automatic:['qq_send_msg','qq_delete_msg'], target_window_id:'q', revision:1,
  });
  await send.selectOption('off');
  expect(await undo.inputValue()).toBe('ask');
}, TIMEOUT);

describe('MCP 工具活动', () => {
  it('保存探测到的参数，打开活动不自动提交，逐次确认绑定到同一项', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openDialogue();
    const registrations: Array<{tools: Array<Record<string, unknown>>}> = [];
    const decisions: unknown[] = [];
    const schema = { type: 'object', properties: { keyword: { type: 'string' } } };
    await page.route('**/v1/mcp/probe', route => route.fulfill(json({
      server_name: '本地资料库', tools: [{ name: 'lookup', description: '资料查询', input_schema: schema }],
    })));
    await page.route('**/v1/mcp/servers', route => {
      if (route.request().method() === 'POST') registrations.push(route.request().postDataJSON());
      return route.fulfill(json({ servers: [] }));
    });
    await page.route('**/v1/settings/tool-activity', route => route.fulfill(json({
      limits: [], legacy: [], revision: 5, events: [{
        id: 'mcp_a', at: '2026-12-14T08:00:00Z', review: !decisions.length,
        scope: { channel: 'web', window_id: 'w123456', paused: false, group: false, revision: 0 },
        steps: [{ tool: 'mcp', status: decisions.length ? 'succeeded' : 'awaiting_confirmation' }],
      }],
    })));
    const digest = 'c'.repeat(64);
    await page.route('**/v1/settings/tool-activity/mcp/mcp_a', route => route.fulfill(json({
      digest, server: '资料库', name: 'lookup', arguments: { keyword: '合成样本' },
    })));
    await page.route('**/v1/settings/tool-activity/mcp/mcp_a/confirm', route => {
      decisions.push(route.request().postDataJSON());
      return route.fulfill(json({ status: 'succeeded' }));
    });
    await page.getByTestId('nav-system').click();
    await page.getByTestId('nav-tools').click();
    await page.getByTestId('ext-tab-mcp').click();
    await page.getByTestId('mcp-toggle-form').click();
    await page.getByLabel('Streamable HTTP 端点').fill('https://example.org/mcp');
    await page.getByRole('button', { name: '探测工具清单' }).click();
    await page.getByRole('checkbox', { name: /lookup/ }).check();
    await page.getByRole('checkbox', { name: '需确认' }).check();
    await page.getByRole('button', { name: '登记服务' }).click();
    await expect.poll(() => registrations.length).toBe(1);
    expect(registrations[0]?.tools[0]).toMatchObject({ input_schema: schema, enabled: true, requires_confirmation: true });
    await page.getByTestId('ext-tab-capabilities').click();
    await page.getByText('调用 MCP 工具', { exact: true }).click();
    expect(await page.getByText(/合成样本/).count()).toBe(0);
    await page.getByText('核对待发送参数').click();
    await page.getByText(/合成样本/).waitFor();
    expect(decisions).toHaveLength(0);
    await page.getByText('确认执行一次').click();
    await page.locator('.tool-event__result', { hasText: '已完成' }).waitFor();
    expect(decisions).toEqual([{digest}]);
  }, TIMEOUT);
});

it('QQ 设备按小程序名称独立授权，窄屏和深浅主题可核对名单并保存', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openDialogue();
  const win = { id: 'q', title: '示例私窗', channel: 'onebot', visibility: 'subject_private',
    instance_id: 'demo', receiver: '800001', subject_id: 's', bound: true };
  let saved: unknown = null;
  await page.route('**/v1/settings/qq-capabilities', r => r.fulfill({ json: {
    catalog: [], operations: [], windows: [win],
  } }));
  await page.route('**/v1/desktop/qq/grant', r => {
    if (r.request().method() === 'PUT') {
      saved = r.request().postDataJSON();
      return r.fulfill({ json: { granted: true } });
    }
    return r.fulfill({ json: { grant: saved, available: [] } });
  });
  await page.getByTestId('nav-system').click();
  await page.getByTestId('nav-tools').click();
  await page.getByTestId('ext-tab-qq').click();
  const panel = page.locator('.qq-device-grants');
  const loaded = page.waitForResponse(r => r.url().endsWith('/v1/desktop/qq/grant'));
  await panel.locator('summary').click();
  await loaded;
  await panel.getByLabel('设备要操作的原账号/窗口').selectOption('q');
  await panel.getByLabel('打开指定小程序').press('Space');
  const field = panel.getByLabel(/允许打开的小程序全名/);
  const save = panel.getByRole('button', { name: '保存设备授权' });
  await page.keyboard.press('Tab');
  expect(await field.evaluate(el => el === document.activeElement)).toBe(true);
  await field.fill('https://example.invalid');
  expect(await save.isDisabled()).toBe(true);
  await field.fill('示例日历');
  expect(await save.isEnabled()).toBe(true);
  for (const theme of ['light','dark']) {
    if (theme === 'dark') {
      await page.getByTestId('nav-open').click();
      await page.getByTestId('nav-drawer').getByTestId('theme-toggle').click();
      await page.getByRole('radio', { name: '夜间' }).check();
      await page.keyboard.press('Escape');
      await page.keyboard.press('Escape');
      expect(await page.locator('html').getAttribute('data-theme')).toBe('dark');
    }
    for (const width of [1440, 320]) {
      await page.setViewportSize({ width, height: 880 });
      await field.scrollIntoViewIfNeeded();
      expect(await field.inputValue()).toBe('示例日历');
      const overflowing = await panel.evaluate(el => Array.from(el.querySelectorAll('input,button,select,textarea'))
        .filter(n => n.getBoundingClientRect().left < 0 || n.getBoundingClientRect().right > window.innerWidth + 1)
        .map(n => n.tagName));
      expect(overflowing).toEqual([]);
    }
  }
  expect(saved).toBeNull();
  await save.click();
  await expect.poll(()=>saved).toMatchObject({window_id:'q', actions:['qq.client.open_miniapp'],
    targets:[], miniapp_names:['示例日历']});
  await panel.getByText(/已授权给此设备范围/).waitFor();
}, TIMEOUT);

it('QQ 目录能按版本和日常说法查找，切换筛选保留跨平台勾选', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openDialogue();
  const entry = (action: string, label: string, versions: string[], route = 'napcat') => ({
    channel: 'onebot', tool_id: 'qq_' + action, grant_key: 'qq_' + action, route, action, label, versions,
    model_callable: true, requires_confirmation: action === 'send_like', evidence: '测试回执',
  });
  const nc = '4.18.42', sl = 'snowluma-2.4.2';
  const catalog = [
    entry('send_like', '互动.赞资料', ['4.18.9', '4.18.28', '4.18.41-local', nc, sl]),
    entry('set_qq_profile', '资料.变更本人资料', [nc, sl]),
    entry('get_private_file_url', '私聊文件.打开文件', [nc]),
    entry('get_qzone_share_ark', '空间.制作分享卡', [sl], 'snowluma'),
    entry('client_open_miniapp', '在 QQ 内打开设备已授权的确切小程序名称。', [], 'client'),
  ];
  const win = { id: 'q', title: '测试私聊', channel: 'onebot', visibility: 'subject_private', bound: true };
  let saved: unknown;
  await page.route('**/v1/settings/qq-capabilities', r => r.fulfill({ json: { catalog, windows: [win], operations: [] } }));
  await page.route('**/v1/settings/qq-capabilities/windows/q', r => {
    if (r.request().method() === 'PUT') saved = r.request().postDataJSON();
    return r.fulfill({ json: saved ?? { revision: 1, tools: [], target_window_id: 'q' } });
  });
  await page.getByTestId('nav-system').click();
  await page.getByTestId('nav-tools').click();
  await page.getByTestId('ext-tab-qq').click();
  await page.getByLabel('来源窗口').selectOption('q');
  await page.getByText('当前私聊的操作限制').waitFor();
  const panel = page.locator('.qq-catalog');
  await panel.locator('summary').press('Enter');
  const find = panel.getByLabel('筛选能力');
  const versions = panel.getByLabel('适用平台与版本');
  await versions.selectOption({ label: 'SnowLuma 2.4.2' });
  expect(await panel.getByLabel('私聊文件.打开文件').count()).toBe(0);
  await find.fill('改名');
  expect(await panel.getByLabel('资料.变更本人资料').count()).toBe(1);
  await find.fill('名片点赞');
  const like = panel.getByLabel('互动.赞资料');
  expect(await panel.locator('li').first().innerText()).not.toContain('NapCat');
  await like.press('Space');
  expect(await like.isChecked()).toBe(true);
  for (const theme of ['light', 'dark']) {
    if (theme === 'dark') {
      await page.getByTestId('nav-open').click();
      await page.getByTestId('nav-drawer').getByTestId('theme-toggle').click();
      await page.getByRole('radio', { name: '夜间' }).check();
      await page.keyboard.press('Escape');
      await page.keyboard.press('Escape');
    }
    for (const width of [1440, 320]) {
      await page.setViewportSize({ width, height: 880 });
      await like.scrollIntoViewIfNeeded();
      expect(await page.locator('html').getAttribute('data-theme')).toBe(theme);
      expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1 &&
        Array.from(el.querySelectorAll('input,select,li')).every(x => x.getBoundingClientRect().left >= 0 &&
          x.getBoundingClientRect().right <= innerWidth + 1))).toBe(true);
      expect(await like.isChecked()).toBe(true);
    }
  }
  await versions.selectOption({ label: 'NapCat 4.18.42' });
  await find.fill('qq_get_qzone_share_ark');
  await panel.getByText(/没有匹配的能力/).waitFor();
  await versions.selectOption({ label: 'QQ 客户端' });
  await find.fill('打开小程序');
  await panel.getByRole('checkbox').check();
  expect(saved).toBeUndefined();
  await page.getByRole('button', { name: '保存 2 项授权' }).click();
  await expect.poll(() => saved).toMatchObject({ tools: ['qq_send_like', 'qq_client_open_miniapp'] });
}, TIMEOUT);

it('群聊的独处浏览由管理员单独开启，称呼和授权随窗口隔离', async ctx => {
  if (skip(ctx)) return;
  const { page } = await openDialogue();
  const catalog = ([
    ['qq_get_qun_album_list', '相册.浏览群相册'],
    ['qq_get_group_album_media_list', '相册.列出群相册媒体'],
    ['qq_get_group_root_files', '群文件.浏览根目录'],
  ] as const).map(([id, label]) => ({
    channel: 'onebot', tool_id: id, grant_key: id, label, route: 'napcat', action: id.slice(3),
    model_callable: true, requires_confirmation: false, evidence: '当前群的清单',
  }));
  const windows = ['影社', '书会', '私聊'].map((title, index) => ({
    id: 'w' + index, title, channel: 'onebot', bound: true,
    visibility: index === 2 ? 'subject_private' : 'group_scope',
  }));
  const saved: Record<string, unknown>[] = [];
  let fail = true;
  await page.route('**/v1/settings/qq-capabilities', route => route.fulfill({
    json: { catalog, windows, operations: [], autonomous_life_enabled: false },
  }));
  await page.route('**/v1/settings/qq-capabilities/windows/*', route => {
    const req = route.request(), id = req.url().split('/').at(-1);
    if (req.method() === 'PUT') {
      expect(id).toBe('w0');
      expect(req.headers()['content-type']).toBe('application/json');
      if (fail) {
        fail = false;
        return route.fulfill({ status: 409, json: { error: { code: 'conflict', message: '版本变化' } } });
      }
      saved.push({ ...req.postDataJSON(), revision: saved.length + 2 });
    }
    const initial = { revision: 1, target_window_id: id, tools: [] };
    return route.fulfill({ json: id === 'w0' ? saved.at(-1) ?? initial : initial });
  });
  await page.getByTestId('nav-system').click();
  await page.getByTestId('nav-tools').click();
  await page.getByTestId('ext-tab-qq').click();
  const source = page.getByLabel('来源窗口');
  await source.selectOption('w0');
  const visit = page.getByRole('radiogroup', { name: '独处时浏览本群' });
  const allow = visit.getByRole('radio', { name: '允许' });
  const save = page.getByRole('button', { name: /保存 .*项授权/ });
  await visit.waitFor();
  expect(await allow.isDisabled()).toBe(true);
  await page.locator('.qq-catalog > summary').press('Enter');
  const album = page.getByLabel('相册.浏览群相册');
  await album.check();
  await visit.getByRole('radio', { name: '关闭' }).press('ArrowRight');
  const alias = page.getByLabel('她选择本群时看到的称呼');
  await alias.waitFor();
  expect(await allow.isChecked()).toBe(true);
  expect(await save.isDisabled()).toBe(true);
  await alias.fill('   ');
  expect(await save.isDisabled()).toBe(true);
  await alias.fill('  周末影社  ');
  await page.getByText(/当前未开启自主生活/).waitFor();
  expect(saved).toHaveLength(0);
  for (const theme of ['light', 'dark']) {
    if (theme === 'dark') {
      await page.getByTestId('nav-open').click();
      await page.getByTestId('nav-drawer').getByTestId('theme-toggle').click();
      await page.getByRole('radio', { name: '夜间' }).check();
      await page.keyboard.press('Escape');
      await page.keyboard.press('Escape');
    }
    for (const width of [1440, 390, 320]) {
      await page.setViewportSize({ width, height: 900 });
      await visit.scrollIntoViewIfNeeded();
      expect(await page.locator('html').getAttribute('data-theme')).toBe(theme);
      expect(await page.locator('.qq-visit').evaluate(el =>
        el.scrollWidth <= el.clientWidth + 1 &&
        Array.from(el.querySelectorAll('label, input:not([type=radio])')).every(x =>
          x.getBoundingClientRect().left >= 0 && x.getBoundingClientRect().right <= innerWidth + 1)
      )).toBe(true);
    }
  }
  await save.click();
  await page.getByText(/未保存.*绑定不可用/).waitFor();
  expect(await alias.inputValue()).toBe('  周末影社  ');
  await save.click();
  await page.getByText(/已保存本群授权/).waitFor();
  expect(saved).toEqual([{
    target_window_id: 'w0', revision: 2, tools: ['qq_get_qun_album_list'],
    automatic: [], independent_browse_label: '周末影社',
  }]);
  await source.selectOption('w1');
  await page.getByText(/先在下方勾选/).waitFor();
  expect(await alias.count()).toBe(0);
  await source.selectOption('w2');
  await page.getByText('当前私聊的操作限制').waitFor();
  expect(await visit.count()).toBe(0);
  await source.selectOption('w0');
  await alias.waitFor();
  expect(await alias.inputValue()).toBe('周末影社');
  await page.locator('.qq-catalog > summary').press('Enter');
  await album.uncheck();
  await album.check();
  expect(await allow.isChecked()).toBe(false);
  await save.click();
  await page.getByText(/独处浏览已关闭/).waitFor();
  expect(saved[1]).not.toHaveProperty('independent_browse_label');
}, TIMEOUT);
