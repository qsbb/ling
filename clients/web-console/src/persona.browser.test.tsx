/**
 * 人设页卡片列表的**真实浏览器**验证（playwright + 真 Vite 开发服务器）。
 *
 * 为什么不能只靠 SSR：这次改版的几条要求全是交互——
 * 「无人设时按钮在页面中间」、「有人设时右上角创建」、「点卡片进编辑」、
 * 「⋮ 菜单里的设为当前 / 删除」、「删除要二次确认」、「空输入框不预填」。
 * SSR 只能断言静态标记，点不到也填不了。
 *
 * `/v1/**` 全部由 `page.route` 模拟（一个内存假后端）：**不碰真后端、不写库**。
 * 没有 playwright 浏览器时整组标成 skipped（不是静默 passed）并打印原因。
 */
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import { fileURLToPath } from 'node:url';
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';
import type { RoleDraft, RoleEntry } from './personaProfiles';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const CREATED = '2026-10-22T04:23:11+08:00';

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
}, 90_000);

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
  console.warn(`[persona.browser] 跳过：${launchError}`);
  ctx.skip();
  return true;
}

/* ------------------------------------------------------------ 假后端 */

interface FakePersona {
  id: string;
  name: string;
  display_name: string;
  system_prompt: string;
  traits: Record<string, unknown>;
  boundaries: string[];
  scenario_prompts: Record<string, string>;
  anti_prompt_injection: boolean;
  anti_prompt_leak: boolean;
  deny_ai_assistant: boolean;
  typing_chars_per_second?: number;
  revision: number;
  published: boolean;
  created_at: string;
  tool_count?: number;
  skill_count?: number;
}

const SCENARIOS = [
  {
    key: 'group',
    label: '群聊',
    when: '在群里说话时',
    text: '群里默认：少说一句',
    default_text: '群里默认：少说一句',
    custom: false,
  },
];

function seed(displayName: string, prompt: string, extra: Partial<FakePersona> = {}): FakePersona {
  const id = extra.id ?? displayName;
  return {
    id,
    name: id,
    display_name: displayName,
    system_prompt: prompt,
    traits: {},
    boundaries: [],
    scenario_prompts: {},
    anti_prompt_injection: false,
    anti_prompt_leak: false,
    deny_ai_assistant: false,
    revision: 3,
    published: true,
    created_at: CREATED,
    ...extra,
  };
}

interface Backend {
  calls: string[];
  personas: FakePersona[];
  activeId: string;
  /** 置为非空时，DELETE 这个 id 会 409（模拟"正在生效的人格不能删"）。 */
  refuseDelete: string | null;
}

/**
 * 等条件成立（最多 5s）。
 *
 * 不用 `expect(locator).toHaveCount()`：那是 `@playwright/test` 的 matcher，
 * 仓库依赖里只有浏览器驱动的 `playwright`，vitest 的 `expect` 没有这一套。
 */
async function waitUntil(check: () => Promise<boolean>, what: string): Promise<void> {
  const deadline = Date.now() + 5000;
  for (;;) {
    if (await check()) return;
    if (Date.now() > deadline) throw new Error(`等待超时：${what}`);
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}

function json(body: unknown, status = 200) {
  return { status, contentType: 'application/json', body: JSON.stringify(body) };
}

/**
 * 列表项：**按后端真实的 `PersonaListItem` 形状返回**——刻意不带正文
 * （`system_prompt`），也没有 `created_at`。前端必须靠 `has_content` /
 * `system_prompt_chars` 说明卡片状态，靠 `GET /v1/personas/{id}` 取摘要。
 * 这里故意贴着后端的裁剪来测，而不是回一个"什么都有"的假对象。
 */
function listItem(persona: FakePersona, backend: Backend) {
  return {
    persona_id: persona.id,
    revision: persona.revision,
    name: persona.name,
    display_name: persona.display_name,
    is_active: persona.id === backend.activeId,
    has_content: persona.system_prompt.trim() !== '',
    system_prompt_chars: persona.system_prompt.length,
    trait_count: Object.keys(persona.traits).length,
    boundary_count: persona.boundaries.length,
    scenario_count: Object.keys(persona.scenario_prompts).length,
    published: persona.published,
    ...(persona.created_at ? { created_at: persona.created_at } : {}),
    ...(persona.tool_count !== undefined ? { tool_count: persona.tool_count } : {}),
    ...(persona.skill_count !== undefined ? { skill_count: persona.skill_count } : {}),
  };
}

/** 详情：完整的 `PersonaOut`（正文 + 场景对照）。 */
function detail(persona: FakePersona, backend: Backend) {
  return { ...listItem(persona, backend), system_prompt: persona.system_prompt, traits: persona.traits, boundaries: persona.boundaries, scenario_prompts: persona.scenario_prompts, anti_prompt_injection: persona.anti_prompt_injection, anti_prompt_leak: persona.anti_prompt_leak, deny_ai_assistant: persona.deny_ai_assistant, typing_chars_per_second: persona.typing_chars_per_second, scenarios: SCENARIOS };
}

async function openPersona(
  initial: FakePersona[],
  options: { activeId?: string; refuseDelete?: string; failDetails?: boolean } = {},
): Promise<{ page: Page; backend: Backend; createBodies: Array<Record<string, unknown>> }> {
  if (!browser || launchError) throw new Error(launchError ?? '浏览器未启动');
  const context = await browser.newContext({
    viewport: { width: 1280, height: 900 },
    reducedMotion: 'reduce',
    timezoneId: 'Asia/Shanghai',
  });
  contexts.push(context);
  const page = await context.newPage();

  const createBodies: Array<Record<string, unknown>> = [];
  const backend: Backend = {
    calls: [],
    personas: initial.map((item) => ({ ...item })),
    activeId: options.activeId ?? initial[0]?.id ?? '',
    refuseDelete: options.refuseDelete ?? null,
  };

  await page.route('**/*', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const method = request.method();
    if (!path.startsWith('/v1/')) return route.continue();
    backend.calls.push(`${method} ${path}`);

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
          },
          config_revision: 1,
          test_mode: false,
          csrf_token: 'csrf',
        }),
      );
    }
    if (path === '/v1/version') return route.fulfill(json({ current: '0.0.3' }));

    const body = request.postDataJSON?.() as Record<string, unknown> | null;

    if (path === '/v1/personas' && method === 'GET') {
      return route.fulfill(
        json({
          items: backend.personas.map((item) => listItem(item, backend)),
          active_persona_id: backend.activeId,
          total: backend.personas.length,
        }),
      );
    }
    if (path === '/v1/persona' && method === 'GET') {
      const active = backend.personas.find((item) => item.id === backend.activeId);
      if (!active) {
        return route.fulfill(
          json({ error: { code: 'not_found', message: '还没有人设', retriable: false } }, 404),
        );
      }
      return route.fulfill(json({ ...detail(active, backend), active: true, exists: true }));
    }

    if (path === '/v1/personas' && method === 'POST') {
      createBodies.push((body as Record<string, unknown>) ?? {});
      const display = String(body?.display_name ?? '');
      const created: FakePersona = {
        ...seed(display || 'new', String(body?.system_prompt ?? '')),
        id: `p-new-${backend.personas.length + 1}`,
        display_name: display,
        traits: (body?.traits as Record<string, unknown>) ?? {},
        boundaries: (body?.boundaries as string[]) ?? [],
        scenario_prompts: (body?.scenario_prompts as Record<string, string>) ?? {},
        revision: 1,
      };
      backend.personas.push(created);
      return route.fulfill(json(detail(created, backend), 201));
    }

    const idMatch = path.match(/^\/v1\/personas\/([^/]+)(\/activate)?$/);
    if (idMatch) {
      const id = decodeURIComponent(idMatch[1]!);
      const index = backend.personas.findIndex((item) => item.id === id);
      const found = backend.personas[index];
      if (!found) {
        return route.fulfill(
          json({ error: { code: 'not_found', message: '目标不存在', retriable: false } }, 404),
        );
      }
      if (idMatch[2] && method === 'POST') {
        backend.activeId = id;
        return route.fulfill(json({ persona_id: id }));
      }
      if (method === 'GET' && !idMatch[2]) {
        if (options.failDetails) return route.fulfill(json({ error: { code: 'internal' } }, 500));
        return route.fulfill(json(detail(found, backend)));
      }
      if (method === 'PUT') {
        if (body?.expected_revision !== found.revision) {
          return route.fulfill(json({ error: { code: 'conflict', message: '修订已更新' } }, 409));
        }
        const updated = { ...found, ...(body as Partial<FakePersona>), revision: found.revision + 1 };
        backend.personas[index] = updated;
        return route.fulfill(json(detail(updated, backend)));
      }
      if (method === 'DELETE') {
        if (backend.refuseDelete === id) {
          return route.fulfill(
            json(
              {
                error: {
                  code: 'conflict',
                  message: '正在使用的人格不能删除，请先切换到其他人格',
                  retriable: false,
                },
              },
              409,
            ),
          );
        }
        backend.personas.splice(index, 1);
        return route.fulfill({ status: 204, body: '' });
      }
    }
    // 兜底给 404，而不是让 `/v1/persona` 掉进 index.html（那会变成 JSON 解析错误）。
    return route.fulfill(
      json({ error: { code: 'not_found', message: `${method} ${path}`, retriable: false } }, 404),
    );
  });

  await page.goto(`${baseUrl}/persona`, { waitUntil: 'domcontentloaded' });
  await page.getByTestId('persona-tab-profile').waitFor();
  return { page, backend, createBodies };
}

it('相处倾向按情境分别编写，私聊试用与群聊分开', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openPersona([]);
  page.setDefaultTimeout(5000);
  let draft: RoleDraft = {
    id: 'd-pair', display_name: '唐梨', persona_id: null, base_revision: null, revision: 1,
    updated_at: CREATED, published_revision: null, import_state: {},
    profile: { schema_version: 1, entries: [], inherit_interests: true },
  };
  const requests: Array<Record<string, unknown>> = [];
  await page.route('**/v1/role-inheritance/model?purpose=trial', route => route.fulfill(json({
    model_id: 'test', model_ref: 'trial', destination: 'local', transfer_requires_confirmation: false,
  })));
  await page.route('**/v1/persona-profiles/**', route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (req.method() === 'GET') return route.fulfill(json([]));
    if (path.endsWith('/drafts')) return route.fulfill(json(draft, 201));
    if (req.method() === 'PUT') {
      draft = { ...draft, revision: draft.revision + 1, profile: req.postDataJSON().profile };
      return route.fulfill(json(draft));
    }
    if (path.endsWith('/preview')) {
      const body = req.postDataJSON();
      requests.push(body);
      return route.fulfill(json({
        profile_text: body.audience === 'private' ? '我有自己的分寸。' : '剧团排练',
        entries: [], topics: [], ranking: [], reply: body.message ? '试用回复' : '',
      }));
    }
    return route.abort();
  });
  await page.getByRole('button', { name: '新建或导入档案' }).click();
  await page.getByRole('button', { name: '新建档案草稿' }).click();
  const add = page.getByRole('button', { name: '添加相处倾向' });
  const conditions = page.getByLabel('适用情境', { exact: true });
  const behavior = page.getByLabel('角色想怎么相处');
  await add.press('Enter');
  await page.locator('input[id^="role-condition-"]:focus').waitFor();
  expect(await conditions.count()).toBe(1);
  expect(await behavior.inputValue()).toBe('');
  await conditions.fill('彼此都放松时');
  await page.getByRole('button', { name: '保存草稿' }).click();
  await page.getByText('已填写适用情境，请补上角色想怎么相处。').waitFor();
  expect(draft.revision).toBe(1);
  await behavior.fill('我会先邀舞。');
  expect(await page.getByText('已填写适用情境，请补上角色想怎么相处。').count()).toBe(0);
  await add.click();
  await conditions.nth(1).fill('忙了一整天时');
  await behavior.nth(1).fill('我只想歇会儿。');
  for (const [width, theme] of [[1280, 'light'], [390, 'dark'], [320, 'light'], [1280, 'dark']] as const) {
    await page.setViewportSize({ width, height: 844 });
    await page.evaluate(t => { document.documentElement.dataset.theme = t; }, theme);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    expect(await conditions.first().isVisible()).toBe(true);
  }
  await page.getByText('场景预览', { exact: true }).click();
  const situation = page.getByLabel('试用情境（可选）');
  const message = page.getByLabel('对方来信');
  await situation.fill('两位成年伴侣刚下班，其中唐梨今天很累。');
  await message.fill('今晚要跳舞吗？');
  await page.getByRole('button', { name: '查看可用设定' }).click();
  await page.getByText('我有自己的分寸。').waitFor();
  expect(requests[0]?.situation).toBeUndefined();
  expect(requests[0]?.message).toBe('');
  expect(draft.profile.entries.map(e => [e.condition, e.text])).toEqual([
    ['彼此都放松时', '我会先邀舞。'], ['忙了一整天时', '我只想歇会儿。'],
  ]);
  for (const entry of draft.profile.entries) {
    expect(entry).toMatchObject({ section: 'relationships', kind: 'preference', audience: 'private', purposes: ['dialogue'] });
  }
  await page.getByRole('button', { name: '核对试用模型' }).click();
  const trial = page.getByRole('button', { name: '隔离试用' });
  await trial.click();
  await page.getByText('试用回复').waitFor();
  await situation.fill('两位成年伴侣正在庆祝纪念日。');
  expect(await page.getByText('试用回复').count()).toBe(0);
  await trial.click();
  await page.getByText('试用回复').waitFor();
  expect(requests.slice(1).map(x => x.message)).toEqual(['今晚要跳舞吗？', '今晚要跳舞吗？']);
  expect(requests[1]?.situation).not.toBe(requests[2]?.situation);
  expect(draft.revision).toBe(2);
  await page.getByRole('combobox', { name: '受众' }).selectOption('group');
  expect(await situation.inputValue()).toBe('');
  expect(await message.inputValue()).toBe('');
  expect(await trial.isDisabled()).toBe(true);
  expect(await page.getByText('我有自己的分寸。').count()).toBe(0);
}, 30_000);

it('导入多个人物先选对象，改写需核对，场景预览区分判断与表达', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openPersona([]);
  await page.setViewportSize({ width: 375, height: 812 });
  const entry: RoleEntry = {
    id: 'quote', text: '小禾很爱接梗。', section: 'relationships', kind: 'example',
    condition: '', purposes: [], audience: 'owner', topic: null,
  };
  let draft: RoleDraft = {
    id: 'd-choice', display_name: '', persona_id: null, base_revision: null, revision: 1,
    updated_at: CREATED, published_revision: null, import_state: {},
    profile: { schema_version: 1, entries: [], inherit_interests: true },
  };
  page.setDefaultTimeout(3000);
  let imports = 0;
  await page.route('**/v1/role-inheritance/model?purpose=extract', route => route.fulfill(json({
    model_id: 'local-test', model_ref: 'sample', destination: 'local', transfer_requires_confirmation: false,
  })));
  await page.route('**/v1/persona-profiles/**', route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (req.method() === 'GET') return route.fulfill(json([]));
    if (path.endsWith('/drafts')) return route.fulfill(json(draft, 201));
    if (path.endsWith('/import')) {
      imports++;
      if (imports === 1) {
        draft = { ...draft, revision: 2, import_state: { needs_focus: true, focus_options: ['小禾', '小夏'] } };
      } else {
        expect(req.postData()).toMatch(/name="focus"\s+小禾/);
        draft = { ...draft, revision: 3, display_name: '小禾', import_state: {
          focus: '小禾', candidates: { quote: { entry, support: 'explicit', prefill: false, rewritten: true,
            evidence: [{ line: 1, quote: '小禾不爱接梗。' }] } },
        } };
      }
      return route.fulfill(json(draft));
    }
    if (req.method() === 'PUT') {
      draft = { ...draft, revision: draft.revision + 1, profile: req.postDataJSON().profile };
      return route.fulfill(json(draft));
    }
    if (path.endsWith('/preview')) {
      expect(req.postDataJSON().audience).toBe('group');
      return route.fulfill(json({
        profile_text: '表达材料', decision_text: { group_unaddressed: '普通判断材料', group_mentioned: '点名判断材料' },
        counts: { omitted: 1, filtered: 1, expression_only: 0, unmatched: 1 },
        omitted_entry_ids: [draft.profile.entries[0]?.id, 'removed'],
        entries: [], topics: [], ranking: [], reply: '',
      }));
    }
    return route.abort();
  });
  await page.getByRole('button', { name: '新建或导入档案' }).click();
  await page.getByRole('button', { name: '新建档案草稿' }).click();
  await page.getByText('从文档一键填写', { exact: true }).click();
  await page.getByLabel('粘贴资料').fill('小禾不爱接梗。小夏爱接梗。');
  const fill = page.getByRole('button', { name: '填写草稿', exact: true });
  await fill.click();
  await page.getByRole('button', { name: '小禾', exact: true }).click();
  await fill.click();
  await page.getByText('模型改写 · 小禾很爱接梗。').waitFor();
  await page.getByText('第 1 行「小禾不爱接梗。」').waitFor();
  expect(await page.getByLabel('设定内容').inputValue()).toBe('');
  await page.getByLabel('设定内容').fill('小禾不爱接梗。');
  await page.getByText('场景预览', { exact: true }).click();
  await page.getByRole('combobox', { name: '受众' }).selectOption('group');
  await page.getByRole('button', { name: '查看可用设定' }).click();
  await page.getByText('普通判断材料').waitFor();
  await page.getByText('被点名时', { exact: true }).click();
  expect(await page.getByText('点名判断材料').isVisible()).toBe(true);
  expect(await page.getByText('表达材料').isVisible()).toBe(true);
  expect(await page.getByText(/替换无法唯一匹配/).isVisible()).toBe(true);
  const omitted = page.getByRole('button', { name: '查看略过的第 1 条' });
  await omitted.click();
  expect(await page.evaluate(() => document.activeElement?.id)).toMatch(/^role-entry-/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
  await page.getByLabel('设定内容').fill('改过了');
  expect(await page.getByText('表达材料').count()).toBe(0);
}, 20_000);

it('窄屏一键从粘贴资料填写，并在确认可见范围后发布', async (ctx) => {
  if (skip(ctx)) return;
  const { page } = await openPersona([]);
  await page.setViewportSize({ width: 375, height: 812 });
  const entry: RoleEntry = {
    id: 'old-maps', text: '岚喜欢研究被遗忘的地图。', section: 'interests', kind: 'preference',
    condition: '', purposes: [], audience: 'owner', topic: null,
  };
  let draft: RoleDraft = {
    id: 'd-lan', display_name: '', persona_id: null, base_revision: null, revision: 1,
    updated_at: CREATED, published_revision: null, import_state: {},
    profile: { schema_version: 1, entries: [], inherit_interests: true },
  };
  const changes: string[] = [];
  await page.route('**/v1/role-inheritance/model?purpose=extract', (route) => route.fulfill(json({
    model_id: 'local-test', model_ref: 'extract-fixture', destination: 'local',
    transfer_requires_confirmation: false,
  })));
  await page.route('**/v1/persona-profiles/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (method === 'GET') return route.fulfill(json([]));
    changes.push(`${method} ${path}`);
    if (path.endsWith('/drafts')) return route.fulfill(json(draft, 201));
    if (path.endsWith('/import')) {
      expect(request.headers()['content-type']).toMatch(/^multipart\/form-data; boundary=/);
      expect(request.postData()).toContain(entry.text);
      expect(request.postData()).toContain('extract-fixture');
      draft = {
        ...draft, revision: 2, profile: { ...draft.profile, entries: [entry] },
        import_state: { focus: '岚', candidates: { [entry.id]: {
          entry, support: 'explicit', prefill: true, evidence: [{ line: 1, quote: entry.text }],
        } } },
      };
      return route.fulfill(json(draft));
    }
    if (method === 'PUT') {
      const saved = request.postDataJSON() as { expected_revision: number; display_name: string; profile: RoleDraft['profile'] };
      expect(saved.expected_revision).toBe(2);
      expect(saved.display_name).toBe('岚');
      expect(saved.profile.entries[0]?.audience).toBe('shared');
      draft = { ...draft, display_name: saved.display_name, profile: saved.profile, revision: 3 };
      return route.fulfill(json(draft));
    }
    expect(path).toMatch(/\/publish$/);
    expect(request.postDataJSON()).toEqual({ expected_revision: 3 });
    return route.fulfill(json({ persona_id: 'p-lan', revision: 1 }));
  });

  await page.getByRole('button', { name: '新建或导入档案' }).click();
  await page.getByRole('button', { name: '新建档案草稿' }).click();
  await page.getByText('从文档一键填写', { exact: true }).click();
  await page.getByLabel('粘贴资料').fill(entry.text);
  await page.getByRole('button', { name: '填写草稿', exact: true }).click();
  await waitUntil(async () => (await page.getByLabel('设定内容').inputValue()) === entry.text, '已填写的叙事');
  expect(await page.getByLabel('可见范围').inputValue()).toBe('owner');
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
  await page.getByLabel('显示名').fill('岚');
  await page.getByLabel('可见范围').selectOption('shared');
  await page.getByRole('button', { name: '发布修订', exact: true }).click();
  await page.getByText('已发布「岚」修订 1', { exact: true }).waitFor();
  expect(changes).toEqual([
    'POST /v1/persona-profiles/drafts', 'POST /v1/persona-profiles/drafts/d-lan/import',
    'PUT /v1/persona-profiles/drafts/d-lan', 'POST /v1/persona-profiles/drafts/d-lan/publish',
  ]);
}, 20_000);

/* ------------------------------------------------------------ 空状态 */

describe('无人设时的空状态', () => {
  it('页面中间显示「暂无人设」，新建按钮在中间而不是右上角', async (ctx) => {
    if (skip(ctx)) return;
    const { page, backend } = await openPersona([]);

    expect(await page.getByTestId('persona-empty').innerText()).toContain('暂无人设');
    expect(await page.getByTestId('persona-empty').innerText()).toContain('不会注入任何角色设定');
    // 固定文案不许再出现错字"没有人生成"（那是"无人设"的笔误）。
    expect(await page.getByTestId('persona-empty').innerText()).not.toContain('人生成');

    // 右上角的「创建人格」不出现；唯一入口是空状态里的「新建人设」。
    expect(await page.getByTestId('persona-create').count()).toBe(0);

    const box = await page.getByTestId('persona-empty-create').boundingBox();
    const panel = await page.getByTestId('persona-empty').boundingBox();
    const viewport = page.viewportSize()!;
    expect(box).not.toBeNull();
    expect(panel).not.toBeNull();
    if (!box || !panel) return;
    // 水平居中：按钮中心与空状态中心相差不超过 2px。
    const buttonCenter = box.x + box.width / 2;
    const panelCenter = panel.x + panel.width / 2;
    expect(Math.abs(buttonCenter - panelCenter)).toBeLessThanOrEqual(2);
    // 而且它不在右边缘：按钮右缘离视口右缘至少还有 1/5 屏宽。
    expect(viewport.width - (box.x + box.width)).toBeGreaterThan(viewport.width / 5);
    // 也不贴着页顶：空状态是居中在页面里，而不是顶上一行。
    expect(box.y).toBeGreaterThan(120);
    expect(backend.calls).toContain('GET /v1/personas');
  }, 30_000);

  it('点「新建人设」进入创建表单；空字段带 placeholder，输入框 value 为空', async (ctx) => {
    if (skip(ctx)) return;
    const { page, createBodies } = await openPersona([]);
    await page.getByTestId('persona-empty-create').click();
    await page.getByTestId('persona-form').waitFor();

    const prompt = page.getByTestId('persona-field-system-prompt');
    // 关键回归：不许预填任何"默认人设"。
    expect(await prompt.inputValue()).toBe('');
    expect(await prompt.getAttribute('placeholder')).toContain('留空只省略这段正文');
    expect(await page.getByTestId('persona-field-name').count()).toBe(0);
    expect(await page.getByTestId('persona-field-boundaries').inputValue()).toBe('');
    // traits：框里是合法的 `{}`，但**不是用户写的**——placeholder 在，提醒"没写过"。
    expect(await page.getByTestId('persona-field-traits').inputValue()).toBe('{}');
    expect(await page.getByTestId('persona-field-traits').getAttribute('placeholder')).toBeTruthy();

    const speed = page.getByRole('spinbutton', { name: '打字速度（字/秒）' });
    expect(await speed.inputValue()).toBe('10');
    expect(await page.locator('#persona-typing-interval').innerText()).toContain('0.1 秒');
    await speed.fill('5');
    await page.getByTestId('persona-field-display-name').fill('心夏 1022-kimi');
    await page.getByRole('button', { name: '创建', exact: true }).click();

    await page.getByTestId('persona-grid').waitFor();
    expect(await page.getByTestId('persona-grid').innerText()).toContain('心夏 1022-kimi');
    // 创建请求体里不许有 `name`（后端 `PersonaCreate` 没有这个字段；
    // pydantic 会静默忽略未知键，所以"发错了"在界面上完全看不出来）。
    expect(createBodies).toHaveLength(1);
    expect(createBodies[0]?.typing_chars_per_second).toBe(5);
    expect(Object.keys(createBodies[0] ?? {})).not.toContain('name');
    // 没写系统提示词 → 那个键也不发（空就是空，不让后端拿到一个 `''`）。
    expect(Object.keys(createBodies[0] ?? {})).not.toContain('system_prompt');
    // 没写系统提示词 → 卡片上"未设置人设"，而不是摘要或空白。
    expect(await page.getByTestId('persona-grid').innerText()).toContain('未设置人设');
    // 有人设之后，右上角出现「创建人格」。
    expect(await page.getByTestId('persona-create').count()).toBe(1);
  }, 30_000);
});

/* ------------------------------------------------------------ 卡片列表 */

describe('有人设时的卡片列表', () => {
  it('右上角「创建人格」；当前生效的卡片带「当前使用」，其余没有', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openPersona(
      [
        seed('心夏 1022-kimi', '你是心夏。说话慢一点。', { id: 'p1', tool_count: 12, skill_count: 4 }),
        seed('另一套', '', { id: 'p2' }),
      ],
      { activeId: 'p1' },
    );

    await page.getByTestId('persona-grid').waitFor();
    expect(await page.getByTestId('persona-create').count()).toBe(1);
    expect(await page.getByTestId('persona-active-p1').count()).toBe(1);
    expect(await page.getByTestId('persona-active-p2').count()).toBe(0);

    expect(await page.getByRole('tab', { name: /对话与主动性|表情与形象|通用能力|QQ 授权/ }).count()).toBe(0);
    expect(await page.getByText('按当前人设选视频').count()).toBe(0);
    const p1 = await page.getByTestId('persona-card-p1').innerText();
    expect(p1).not.toContain('使用 12 个工具');
    expect(p1).not.toContain('4 个技能');
    expect(p1).toContain('创建时间：2026/10/22 04:23:11');

    // 空 system_prompt：灰色提示，不是空白摘要。
    const empty = await page.getByTestId('persona-summary-p2').innerText();
    expect(empty).toContain('未设置人设');

    // 两行截断真的生效（-webkit-line-clamp: 2），长摘要不会把卡片撑高。
    const clamp = await page
      .getByTestId('persona-card-p1')
      .evaluate((element) => {
        const summary = element.querySelector('.persona-card__summary');
        if (!summary) return null;
        const style = getComputedStyle(summary);
        return { lineClamp: style.webkitLineClamp, overflow: style.overflow };
      });
    expect(clamp?.lineClamp).toBe('2');
    expect(clamp?.overflow).toBe('hidden');
  }, 30_000);

  it('宽屏 2 列、窄屏 1 列', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openPersona([seed('A', 'x', { id: 'a' }), seed('B', 'y', { id: 'b' })]);
    await page.getByTestId('persona-grid').waitFor();

    const columns = async () =>
      page.getByTestId('persona-grid').evaluate((element) => getComputedStyle(element).gridTemplateColumns);
    await page.setViewportSize({ width: 1280, height: 900 });
    expect((await columns()).split(' ').length).toBe(2);
    await page.setViewportSize({ width: 480, height: 900 });
    expect((await columns()).split(' ').length).toBe(1);
  }, 30_000);

  it('点卡片进编辑，改完保存打到 PUT /v1/personas/{id}', async (ctx) => {
    if (skip(ctx)) return;
    const { page, backend } = await openPersona([
      seed('心夏', '旧的人设', { id: 'p1' }),
      seed('另一套', '别动这套', { id: 'p2' }),
    ]);

    await page.getByTestId('persona-edit-p1').click();
    await page.getByTestId('persona-form').waitFor();
    expect(await page.getByTestId('persona-field-system-prompt').inputValue()).toBe('旧的人设');
    // 场景覆盖沿用 scenarioDrafts 模式：没写过就是空 + 默认文本当 placeholder。
    expect(await page.getByTestId('scenario-input-group').inputValue()).toBe('');
    expect(await page.getByTestId('scenario-input-group').getAttribute('placeholder')).toBe(
      '群里默认：少说一句',
    );

    await page.getByTestId('persona-field-system-prompt').fill('新的人设');
    await page.getByTestId('scenario-input-group').fill('群里只接技术问题');
    await page.getByRole('button', { name: '保存设定' }).click();

    await page.getByTestId('persona-grid').waitFor();
    expect(backend.calls).toContain('PUT /v1/personas/p1');
    // **绝不能**打到"当前那套"的老端点上。
    expect(backend.calls.filter((call) => call === 'PUT /v1/persona')).toEqual([]);
    expect(backend.personas.find((item) => item.id === 'p1')?.system_prompt).toBe('新的人设');
    expect(backend.personas.find((item) => item.id === 'p1')?.scenario_prompts).toEqual({
      group: '群里只接技术问题',
    });
    // 保存后列表是**重读**回来的：卡片摘要要等这次请求回来才变。网格节点
    // 在切回列表的第一帧就存在了，所以不能只 `waitFor` 网格，得等内容本身。
    await waitUntil(
      async () => (await page.getByTestId('persona-summary-p1').innerText()).includes('新的人设'),
      '列表重读后卡片摘要更新',
    );
  }, 30_000);

  it('详情失败保留卡片，成功重读后只发送修改字段和修订号', async (ctx) => {
    if (skip(ctx)) return;
    const options = { failDetails: true };
    const { page, backend } = await openPersona([seed('江', '正文', { id: 'p1' })], options);
    await page.getByTestId('persona-edit-p1').click();
    await page.getByText(/未能读取.*完整设定/).waitFor();
    expect(await page.getByTestId('persona-form').count()).toBe(0);
    options.failDetails = false;
    await page.getByRole('button', { name: '重新读取' }).click();
    await page.getByTestId('persona-field-display-name').fill('林');
    const sent = page.waitForRequest((req) => req.method() === 'PUT');
    await page.getByRole('button', { name: '保存设定' }).click();
    expect((await sent).postDataJSON()).toEqual({ display_name: '林', expected_revision: 3 });
    await page.getByTestId('persona-grid').waitFor();
    expect(backend.personas[0]?.system_prompt).toBe('正文');
  }, 30_000);

  it('旧页保留草稿并核对新修订，再保存不覆盖另一页的改动', async (ctx) => {
    if (skip(ctx)) return;
    const { page, backend } = await openPersona([seed('江', '原稿', { id: 'p1' })]);
    await page.getByTestId('persona-edit-p1').click();
    const prompt = page.getByTestId('persona-field-system-prompt');
    const draft = '🌲'.repeat(4050) + '结尾';
    await prompt.fill(draft);
    Object.assign(backend.personas[0]!, { display_name: '新名字', system_prompt: '新正文', revision: 4 });
    await page.getByRole('button', { name: '保存设定' }).click();
    await page.getByText(/请先核对修订 #4/).waitFor();
    expect(await prompt.inputValue()).toBe(draft);
    expect(backend.personas[0]?.system_prompt).toBe('新正文');
    for (const [width, theme] of [[360, 'dark'], [1400, 'light']] as const) {
      await page.setViewportSize({ width, height: 900 });
      await page.emulateMedia({ colorScheme: theme });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    }
    await page.getByRole('button', { name: '保留改动并继续编辑' }).click();
    expect(await page.getByTestId('persona-field-display-name').inputValue()).toBe('新名字');
    expect(backend.personas[0]?.revision).toBe(4);
    await page.getByRole('button', { name: '保存设定' }).click();
    await page.getByTestId('persona-grid').waitFor();
    expect(backend.personas[0]).toMatchObject({ display_name: '新名字', system_prompt: draft, revision: 5 });
  }, 30_000);

  it('清空系统提示词能存下去（空就是空，不会被补回默认值）', async (ctx) => {
    if (skip(ctx)) return;
    const { page, backend } = await openPersona([seed('心夏', '旧的人设', { id: 'p1' })]);
    await page.getByTestId('persona-edit-p1').click();
    await page.getByTestId('persona-form').waitFor();
    await page.getByTestId('persona-field-system-prompt').fill('');
    await page.getByRole('button', { name: '保存设定' }).click();
    await page.getByTestId('persona-grid').waitFor();
    // 摘要来自"重读列表 + 重取详情"，是一跳；先等钱货两清再断言。
    await waitUntil(
      async () => backend.personas[0]?.system_prompt === '',
      '保存后后端里的正文被清空',
    );
    // 内容本身也要等：`waitUntil(后端已清空)` 只保证**第一次**重读那批请求
    // 出发时后端清了；请求还在路上时卡片上仍是上一轮的摘要。断言必须盯内容。
    await waitUntil(
      async () =>
        (await page.getByTestId('persona-summary-p1').innerText()).includes('未设置人设'),
      '列表重读后卡片变成"未设置人设"',
    );

    // 再打开一次：框里**还是空的**，没被任何默认值填回来。
    await page.getByTestId('persona-edit-p1').click();
    await page.getByTestId('persona-form').waitFor();
    expect(await page.getByTestId('persona-field-system-prompt').inputValue()).toBe('');
  }, 30_000);

  it('旧人设默认每秒十字，允许小数，越界不提交，重载后仍按各自设置显示', async (ctx) => {
    if (skip(ctx)) return;
    const { page, backend } = await openPersona([
      seed('春', '角色甲', { id: 'a' }),
      seed('秋', '角色乙', { id: 'b', typing_chars_per_second: 20 }),
    ]);
    await page.setViewportSize({ width: 375, height: 800 });
    const speed = page.getByRole('spinbutton', { name: '打字速度（字/秒）' });
    await page.getByTestId('persona-edit-a').click();
    expect(await speed.inputValue()).toBe('10');
    for (const invalid of ['0', '-1', '101', '']) {
      await speed.fill(invalid);
      await page.getByRole('button', { name: '保存设定' }).click();
      expect(backend.calls).not.toContain('PUT /v1/personas/a');
    }
    await speed.fill('2.5');
    expect(await page.locator('#persona-typing-interval').innerText()).toContain('0.4 秒');
    await page.getByRole('button', { name: '保存设定' }).click();
    await page.getByTestId('persona-grid').waitFor();
    expect(backend.personas[0]?.typing_chars_per_second).toBe(2.5);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByTestId('persona-edit-a').click();
    expect(await speed.inputValue()).toBe('2.5');
    await page.getByRole('button', { name: '返回人格列表' }).click();
    await page.getByTestId('persona-edit-b').click();
    expect(await speed.inputValue()).toBe('20');
  }, 30_000);

  it('三个对话开关逐项切换、保存后刷新保持，且互不牵连', async (ctx) => {
    if (skip(ctx)) return;
    const { page, backend } = await openPersona([
      seed('心夏', '旧的人设', { id: 'p1' }),
    ]);

    await page.getByTestId('persona-edit-p1').click();
    await page.getByTestId('persona-form').waitFor();
    const injection = page.getByTestId('persona-switch-anti-injection');
    const leak = page.getByTestId('persona-switch-anti-leak');
    const ai = page.getByTestId('persona-switch-deny-ai');
    for (const width of [1440, 375]) {
      await page.setViewportSize({ width, height: 900 });
      for (const toggle of [injection, leak, ai]) {
        const { gap, verticalOverlap } = await toggle.evaluate((checkbox) => {
          const caption = checkbox.closest('label')?.querySelector('.field__label');
          if (!caption) throw new Error('找不到对话开关的标签');
          const control = checkbox.getBoundingClientRect();
          const text = caption.getBoundingClientRect();
          return {
            gap: text.left - control.right,
            verticalOverlap: Math.min(control.bottom, text.bottom) - Math.max(control.top, text.top),
          };
        });
        expect(gap).toBeGreaterThanOrEqual(0);
        expect(gap).toBeLessThanOrEqual(24);
        expect(verticalOverlap).toBeGreaterThan(0);
      }
    }
    expect(await injection.isChecked()).toBe(false);
    expect(await leak.isChecked()).toBe(false);
    expect(await ai.isChecked()).toBe(false);

    await injection.check();
    await leak.check();
    await ai.check();
    await page.getByRole('button', { name: '保存设定' }).click();
    await page.getByTestId('persona-grid').waitFor();
    await waitUntil(
      async () => backend.personas[0]?.anti_prompt_injection === true
        && backend.personas[0]?.anti_prompt_leak === true
        && backend.personas[0]?.deny_ai_assistant === true,
      '三个开关保存到后端',
    );

    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByTestId('persona-edit-p1').click();
    await page.getByTestId('persona-form').waitFor();
    expect(await injection.isChecked()).toBe(true);
    expect(await leak.isChecked()).toBe(true);
    expect(await ai.isChecked()).toBe(true);

    await injection.uncheck();
    await page.getByRole('button', { name: '保存设定' }).click();
    await page.getByTestId('persona-grid').waitFor();
    await waitUntil(
      async () => backend.personas[0]?.anti_prompt_injection === false,
      '只关闭防注入',
    );
    expect(backend.personas[0]?.anti_prompt_leak).toBe(true);
    expect(backend.personas[0]?.deny_ai_assistant).toBe(true);
    expect(backend.personas[0]?.system_prompt).toBe('旧的人设');
  }, 30_000);

  it('⋮ → 设为当前：调 activate，徽章跟着换卡片', async (ctx) => {
    if (skip(ctx)) return;
    const { page, backend } = await openPersona(
      [seed('A', 'a', { id: 'a' }), seed('B', 'b', { id: 'b' })],
      { activeId: 'a' },
    );

    await page.getByTestId('persona-menu-b').click();
    await page.getByTestId('persona-activate-b').click();

    await waitUntil(
      async () => (await page.getByTestId('persona-active-b').count()) === 1,
      'B 卡片带上「当前使用」徽章',
    );
    expect(await page.getByTestId('persona-active-a').count()).toBe(0);
    expect(backend.calls).toContain('POST /v1/personas/b/activate');
    expect(backend.activeId).toBe('b');
  }, 30_000);

  it('⋮ → 删除：先二次确认，取消就不发请求；确认才 DELETE', async (ctx) => {
    if (skip(ctx)) return;
    const { page, backend } = await openPersona(
      [seed('A', 'a', { id: 'a' }), seed('B', 'b', { id: 'b' })],
      { activeId: 'a' },
    );

    await page.getByTestId('persona-menu-b').click();
    await page.getByTestId('persona-delete-b').click();
    await page.getByTestId('persona-delete-confirm').waitFor();
    expect(backend.calls.filter((call) => call.startsWith('DELETE'))).toEqual([]);

    await page.getByRole('button', { name: '取消' }).click();
    await waitUntil(
      async () => (await page.getByTestId('persona-delete-confirm').count()) === 0,
      '取消后确认框关闭',
    );
    expect(backend.calls.filter((call) => call.startsWith('DELETE'))).toEqual([]);

    await page.getByTestId('persona-menu-b').click();
    await page.getByTestId('persona-delete-b').click();
    await page.getByTestId('persona-delete-confirm-ok').click();

    await waitUntil(
      async () => (await page.getByTestId('persona-card-b').count()) === 0,
      '删除后 B 卡片消失',
    );
    expect(backend.calls).toContain('DELETE /v1/personas/b');
  }, 30_000);

  it('删除正在生效的人格被后端拒绝时，把原因显示在确认框里且不关框', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openPersona([seed('A', 'a', { id: 'a' })], {
      activeId: 'a',
      refuseDelete: 'a',
    });

    await page.getByTestId('persona-menu-a').click();
    await page.getByTestId('persona-delete-a').click();
    await page.getByTestId('persona-delete-confirm-ok').click();

    await page.getByTestId('persona-delete-error').waitFor();
    // 后端拒绝的那句话必须原样出现在框里——只写"状态冲突"等于什么都没说。
    expect(await page.getByTestId('persona-delete-error').innerText()).toContain(
      '正在使用的人格不能删除，请先切换到其他人格',
    );
    expect(await page.getByTestId('persona-delete-confirm').count()).toBe(1);
    expect(await page.getByTestId('persona-card-a').count()).toBe(1);
  }, 30_000);
});
