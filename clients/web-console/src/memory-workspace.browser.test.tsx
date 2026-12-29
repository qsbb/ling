/**
 * 独立验收判据（先定行为，再看候选实现）：
 * 1. 有命中也有漏在批次外的记录：能查、能看，计数是已加载量；未命中不等于全库无结果。
 * 2. 四个链接可导航且有唯一当前项。长期库、核心、学习和隐私各自有正向内容；核心按需取数。
 * 3. 先填再取消不写；确认才写正确的记录与内容。切分区回来仍有未提交草稿。
 * 4. 桌面用 Tab/Enter 找到并打开记录；触屏窄屏能查看并返回，不横向撑开。
 * 5. 两种历史筛选都能取数；旧请求最后结束时，不能拿走新筛选已经显示的归档结果。
 * 6. 长期、核心、学习读取分别失败时，当前分区能解释失败，其他分区仍可读。
 * 只用公开 /v1 契约与约定的可访问名称/test id。mock 不验证真实后端或真实持久化。
 */
import { mkdir, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import react from '@vitejs/plugin-react';
import { chromium, type Browser, type BrowserContext, type Locator, type Page, type Request } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import type { MemoryObject, MemoryRecord } from './types';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const WAIT = 8_000;
const CASE_TIMEOUT = 45_000;
const LIST = '/v1/memory';
const CORE = '/v1/core-memory';
const CONFIG = '/v1/settings/config';
const STAMP = '2026-11-03T00:00:00Z';
const TABS = {
  '记忆库': '/memory?tab=content',
  '核心记忆': '/memory?tab=core',
  '学习设置': '/memory?tab=settings',
  '隐私与清理': '/memory?tab=privacy',
} as const;
type Tab = keyof typeof TABS;

let server: ViteDevServer | undefined;
let browser: Browser;
let cacheDir: string | undefined;
let baseUrl: string;
const contexts: BrowserContext[] = [];

beforeAll(async () => {
  cacheDir = await mkdtemp(join(tmpdir(), 'ling-memory-workspace-vite-'));
  server = await createServer({
    root: ROOT, configFile: false, plugins: [react()], cacheDir, logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0 },
  });
  await server.listen();
  const address = server.httpServer?.address();
  if (!address || typeof address === 'string') throw new Error('Vite 未给出测试端口');
  baseUrl = `http://127.0.0.1:${address.port}`;
  // 浏览器启动失败应红，不跳过整套独立验收。
  browser = await chromium.launch();
}, 90_000);

afterEach(async () => {
  while (contexts.length) await contexts.pop()?.close();
});
afterAll(async () => {
  try {
    await browser?.close();
  } finally {
    try {
      await server?.close();
    } finally {
      if (cacheDir) await rm(cacheDir, { recursive: true, force: true });
    }
  }
});

function memory(id: string, text: string) {
  return {
    memory_id: id, text, kind: 'assertion', origin: 'user_statement', visibility: 'subject_private',
    confidence: 0.82, retracted: false, retract_reason: null as string | null,
    supersedes: null as string | null, superseded_by: null as string | null,
    source_event_ids: [`evt_${id}`], valid_until: null, created_at: STAMP,
    archived_at: null as string | null,
  };
}

const FAVORITE = memory('mem_tea', '周末想喝桂花茶');
const WALK = memory('mem_walk', '傍晚喜欢到河边散步');
const RETRACTED = { ...memory('mem_old', '以前用蓝色水杯'), retracted: true, retract_reason: '换了杯子' };
const ARCHIVED = { ...memory('mem_archived', '去年的窗边绿植'), archived_at: STAMP };
const OUTSIDE_BATCH = memory('mem_older', '小时候做过纸风车');
const CORE_ITEM = {
  core_id: 'core_boundary', label: '称呼约定', text: '请不要在群聊里喊我的真名',
  priority: 1, scope: 'private', origin_kind: 'user_statement', created_at: STAMP, updated_at: STAMP,
};
const RETENTION = 137;
const SETTINGS = {
  schema_version: 'v1', revision: 4, test_mode: false, providers: [], profiles: [],
  revisions: [], slots: [], profile_resolutions: [], known_profiles: [], known_kinds: [],
  profile_capabilities: {}, memory_sources: { 'memory.embed': 'none', 'memory.rerank': 'none' },
  memory: {
    relative_score_floor: 0.35, rerank_top_n: 7, recency_half_life_days: 19, max_retention_days: RETENTION,
    max_injected_memories: 3,
  },
};

const json = (body: unknown, status = 200) => ({ status, json: body });
const error = (code: string, message: string, status: number) => json({
  schema_version: 'v1', error: { code, message, retriable: status >= 500, detail: null, trace_id: 'trace-mock' },
}, status);

interface MockOptions {
  coreBudget?: number;
  start?: Tab;
  mobile?: boolean;
  viewport?: { width: number; height: number };
  /** 旧用例默认切到列表；`default` 不切换，用来验证产品默认星图。 */
  view?: 'stars' | 'list' | 'default';
  largeBatch?: boolean;
  memories?: MemoryRecord[];
  fail?: typeof LIST | typeof CORE | typeof CONFIG;
  /**
   * 回到「服务端搜索之前」的行为：只按 `limit` 截断，**忽略 `q`/`offset`**。
   * 用来证明浏览器用例确实依赖服务端搜索——旧行为下它们必须红。
   */
  ignoreServerSearch?: boolean;
  waitForList?: (request: Request, include: string | null) => Promise<void> | undefined;
  /** 卡住某个搜索词的**第一次**响应，用来构造「旧查询的慢响应晚到」。 */
  holdFirst?: string;
  /** 由测试提供并释放的闸门；不传就用自己的内部闸门（永远不会放行）。 */
  holdGate?: Promise<void>;
}

async function openWorkspace(options: MockOptions = {}) {
  const context = await browser.newContext({
    viewport: options.viewport ?? (options.mobile ? { width: 375, height: 760 } : { width: 1366, height: 900 }),
    hasTouch: options.mobile, isMobile: options.mobile, reducedMotion: 'reduce', serviceWorkers: 'block',
  });
  contexts.push(context);
  const page = await context.newPage();
  page.setDefaultTimeout(WAIT);
  page.setDefaultNavigationTimeout(2 * WAIT);
  const reads: URL[] = [];
  // `holdSearch` 用来把某个搜索词的那条响应卡在半空，构造「旧查询晚到」。
  const held = gate();
  let heldOnce = false;
  /** 被 `holdFirst` 卡住的那条请求：测试要等它真的结束，而不是等"有请求结束"。 */
  const heldRequests: Request[] = [];
  let heldSettled = false;
  let releaseSettled!: () => void;
  const settledDone = new Promise<void>(resolve => { releaseSettled = resolve; });
  const writes: { method: string; path: string; body: unknown }[] = [];
  let rows: MemoryRecord[] = options.memories ?? [FAVORITE, WALK, RETRACTED, ARCHIVED];
  const labeled = new Map<string, { object: MemoryObject; memoryId: string }>();
  if (options.largeBatch) {
    rows.push(...Array.from({ length: 202 }, (_, i) => memory(`mem_sample_${i}`, `批次样本 ${i + 1}`)), OUTSIDE_BATCH);
  }
  await context.route('**/v1/**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const method = request.method();
    if (method === 'GET') {
      reads.push(url);
      if (path === options.fail) return route.fulfill(error('internal', '模拟读取失败', 500));
      switch (path) {
        case '/v1/auth/me':
          return route.fulfill(json({
            schema_version: 'v1', test_mode: false, csrf_token: 'test-csrf', config_revision: 4,
            user: { id: 'u', username: 'test-user', role: 'owner', subject_id: 's', display_name: '测试用户', must_change_password: false },
          }));
        case '/v1/version': return route.fulfill(json({ current: '0.0.0' }));
        case '/v1/sessions': return route.fulfill(json({ sessions: [] }));
        case CORE: return route.fulfill(json({ items: [CORE_ITEM], limit: 20, note: '', char_budget: options.coreBudget ?? null }));
        case CONFIG: return route.fulfill(json(SETTINGS));
        case '/v1/consents': return route.fulfill(json({ schema_version: 'v1', known_scopes: [], consents: [] }));
        case '/v1/memory/purge/status': return route.fulfill(json({ items: [], note: '' }));
        case '/v1/memory/objects': return route.fulfill(json({
          objects: [...labeled.values()].map(({ object }) => object),
        }));
        case LIST: {
          const limit = Number(url.searchParams.get('limit') ?? 50);
          const include = url.searchParams.get('include');
          const q = url.searchParams.get('q');
          const offset = Number(url.searchParams.get('offset') ?? 0);
          const objectId = url.searchParams.get('object_id');
          if (!Number.isInteger(limit) || limit < 1 || limit > 200 ||
              (include !== null && !['retracted', 'archived', 'all'].includes(include)) ||
              (q !== null && q.length > 200) || !Number.isInteger(offset) || offset < 0) {
            return route.fulfill(error('invalid_request', '无效的列表参数', 422));
          }
          const filtered = rows.filter(row =>
            (!objectId || row.memory_id === labeled.get(objectId)?.memoryId) &&
            (!row.retracted || include === 'retracted' || include === 'all') &&
            (!row.archived_at || include === 'archived' || include === 'all'));
          /*
            契约（docs/API-WEB-V1.md「记忆库搜索与导入来源分页」）：`q` 按空白分词，
            每个词都要出现，忽略大小写与全半角；`total` 是全量命中数；
            `has_more = total > offset + limit`；有 `q` 时回显 `offset`。
          */
          const terms = options.ignoreServerSearch || !q
            ? []
            : q.normalize('NFKC').toLowerCase().split(/\s+/u).filter(Boolean);
          const matches = terms.length === 0 ? filtered : filtered.filter(item =>
            terms.every(term => item.text.normalize('NFKC').toLowerCase().includes(term)));
          const total = matches.length;
          const page_ = options.ignoreServerSearch ? matches.slice(0, limit) : matches.slice(offset, offset + limit);
          const payload: Record<string, unknown> = {
            memories: page_, limit, include, total,
            has_more: total > offset + limit, note: '',
          };
          if (terms.length > 0 || options.ignoreServerSearch) payload.offset = options.ignoreServerSearch ? 0 : offset;
          if (terms.length > 0) payload.q = q;
          // 快照在请求到达时取，控制的是它何时返回，不是修改当前服务器状态。
          await options.waitForList?.(request, include);
          if (q && q === options.holdFirst && !heldOnce) {
            heldOnce = true;
            heldRequests.push(request);
            await (options.holdGate ?? held.promise);
            // 落到这里 = serve 端已经放行；浏览器可能还在解析，再让测试等两帧。
            heldSettled = true;
            releaseSettled();
            try {
              return await route.fulfill(json(payload));
            } catch (e) {
              if (!request.failure() && !page.isClosed()) throw e;
              return;
            }
          }
          try {
            return await route.fulfill(json(payload));
          } catch (e) {
            // 中止旧 fetch 也是正确实现；其余拦截错误不能当成通过。
            if (!request.failure() && !page.isClosed()) throw e;
            return;
          }
        }
      }
    } else {
      const body: unknown = request.postDataJSON();
      writes.push({ method, path, body });
      if (method === 'POST' && path.endsWith('/objects') && body && typeof body === 'object'
          && 'kind' in body && typeof body.kind === 'string' && 'name' in body && typeof body.name === 'string') {
        const target = rows.find(record => path === `${LIST}/${record.memory_id}/objects`);
        if (!target || !target.text.includes(body.name)) {
          return route.fulfill(error('invalid_request', '没有原话依据', 422));
        }
        const entity_id = 'ent_browser_object';
        labeled.set(entity_id, {
          memoryId: target.memory_id,
          object: { entity_id, kind: body.kind, name: body.name, aliases: [], count: 1, last_recorded_at: STAMP },
        });
        return route.fulfill(json({ entity_id }));
      }
      if (method === 'POST' && path === `${LIST}/${FAVORITE.memory_id}/supersede` &&
          body && typeof body === 'object' && 'text' in body && typeof body.text === 'string' && body.text) {
        const corrected = { ...memory('mem_corrected', body.text), supersedes: FAVORITE.memory_id };
        rows = [corrected, ...rows.map(row => row.memory_id === FAVORITE.memory_id ?
          { ...row, retracted: true, superseded_by: corrected.memory_id } : row)];
        return route.fulfill(json({ memory_id: corrected.memory_id, supersedes: FAVORITE.memory_id }));
      }
      if (method === 'POST' && path === `${LIST}/${FAVORITE.memory_id}/retract` &&
          body && typeof body === 'object' && 'reason' in body && typeof body.reason === 'string' && body.reason) {
        const reason = body.reason;
        rows = rows.map(row => row.memory_id === FAVORITE.memory_id ?
          { ...row, retracted: true, retract_reason: reason } : row);
        return route.fulfill(json({ memory_id: FAVORITE.memory_id, retracted: true }));
      }
    }
    // 默认拒绝，未声明的 API 不会偷偷落到 Vite 代理、后台或数据库。
    return route.fulfill(error('not_found', `${method} ${path}`, 404));
  });
  await page.goto(`${baseUrl}${TABS[options.start ?? '记忆库']}`, { waitUntil: 'domcontentloaded' });
  const view = options.view ?? 'list';
  if ((options.start ?? '记忆库') === '记忆库' && (view === 'list' || view === 'stars')) {
    const label = view === 'stars' ? '按月查看' : '列表';
    const viewButton = page.getByRole('button', { name: label, exact: true });
    await viewButton.waitFor({ state: 'visible' });
    await viewButton.click();
    await expect.poll(() => viewButton.getAttribute('aria-pressed'), { timeout: WAIT }).toBe('true');
  }
  return { page, reads, writes, heldRequests, heldDone: () => heldSettled, settledDone };
}

const nav = (page: Page) => page.getByRole('navigation', { name: '记忆分区', exact: true });
const tabLink = (page: Page, tab: Tab) => page.getByRole('tab', { name: tab === '记忆库' ? '列表' : tab, exact: true });
const search = (page: Page) => page.getByRole('searchbox', { name: '搜索记忆库', exact: true });
const results = (page: Page) => page.getByTestId('mem-results');
const row = (page: Page, item: { text: string }) => results(page).getByRole('button', { name: item.text });
const detail = (page: Page) => page.getByTestId('mem-inspector');
const detailHeading = (page: Page) => detail(page).getByRole('heading', { name: '记忆详情', exact: true });
const coreText = (page: Page) => page.getByTestId('mem-core').getByText(CORE_ITEM.text, { exact: true });
const privacyControl = (page: Page) => page.getByRole('button', { name: /遗忘全部|(?:清空|清除|删除|清理)全部/ });
const retentionField = (page: Page) => page.getByRole('spinbutton', { name: /^最长保留天数/ })
  .or(page.getByRole('textbox', { name: /^最长保留天数/ }));
const readsAt = (reads: URL[], endpoint: string) => reads.filter(url => url.pathname === endpoint);

async function visible(locator: Locator) {
  await locator.waitFor({ state: 'visible', timeout: WAIT });
}
async function hidden(locator: Locator) {
  await locator.waitFor({ state: 'hidden', timeout: WAIT });
}
async function expectReadableWheelCaption(wheel: Locator) {
  const caption = wheel.locator('.mem-wheel__caption');
  await visible(caption);
  const lines = await caption.evaluate((element) => {
    return element.getBoundingClientRect().height / parseFloat(getComputedStyle(element).lineHeight);
  });
  expect(lines, '月令环说明应在三行内读完').toBeLessThanOrEqual(3.1);
}
async function current(page: Page, name: Tab) {
  await expect.poll(() => `${new URL(page.url()).pathname}${new URL(page.url()).search}`, { timeout: WAIT })
    .toBe(TABS[name]);
  await expect.poll(async () => {
    return tabLink(page, name).getAttribute('aria-selected');
  }, { timeout: WAIT }).toBe('true');
}
async function goToTab(page: Page, name: Tab) {
  const section = name === '记忆库' || name === '核心记忆' ? '记忆库' : '设置与隐私';
  if (!await tabLink(page, name).isVisible()) await nav(page).getByRole('link', { name: section, exact: true }).click();
  await tabLink(page, name).click();
  await current(page, name);
}

function scopeMessage(page: Page) {
  // 范围是可见文本，不接受只放在 aria-label 里的「已加载」。不锁死整句文案。
  return page.getByText(/(?:仅|只|范围|限于|搜索).{0,22}(?:已加载|本批|当前批|当前列表)|(?:已加载|本批|当前批|当前列表).{0,22}(?:内搜索|搜索范围|内查找)/)
    .filter({ visible: true }).first();
}

async function historyToggle(page: Page, name: '显示已撤回' | '显示已归档') {
  const opts = { name, exact: true };
  const control = page.getByRole('checkbox', opts).or(page.getByRole('menuitemcheckbox', opts))
    .or(page.getByRole('switch', opts)).or(page.getByRole('button', opts)).filter({ visible: true });
  if (!await control.isVisible()) await page.getByRole('button', { name: '筛选', exact: true }).click();
  await control.click();
}

function gate() {
  let release!: () => void;
  const promise = new Promise<void>(resolve => { release = resolve; });
  return { promise, release };
}

async function paint(page: Page) {
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
}

async function tabTo(page: Page, target: Locator, description: string) {
  await visible(target);
  for (let steps = 0; steps < 30 && !await target.evaluate(el => el === document.activeElement); steps++) {
    await page.keyboard.press('Tab');
  }
  expect(await target.evaluate(el => el === document.activeElement), description).toBe(true);
}

async function notWiderThanViewport(page: Page, width: number) {
  const widths = await page.evaluate(() => ({
    css: document.documentElement.clientWidth,
    content: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth),
  }));
  expect(widths.css, '应使用指定的 CSS 视口，不能靠缩放把桌面页塞进去').toBe(width);
  expect(widths.content, '页面不应横向溢出').toBeLessThanOrEqual(width + 1);
}
async function notWiderThanMobileViewport(page: Page) {
  await notWiderThanViewport(page, 375);
}


/* ------------------------------------------------------- 星图：虚构记忆夹具 */

function importedMemory(
  id: string,
  text: string,
  created: string,
  occurred: string | null,
  extra: Partial<MemoryRecord> = {},
): MemoryRecord {
  return {
    ...memory(id, text),
    created_at: created,
    import_source: {
      source: 'astrbot_memory_companion',
      record_id: `rec_${id}`,
      memory_type: 'event',
      platform: 'qq',
      session_id: 'session_shared',
      bot_qq: '100200300',
      owner_qq: '100200301',
      occurred_at: occurred,
      created_at: created,
      updated_at: created,
      valid_from: null,
      valid_to: null,
    },
    ...extra,
  };
}

const STAR_DRAWING = importedMemory(
  'star_drawings', '在河畔展馆领取展览明信片',
  '2026-06-01T08:00:00Z', '2024-05-12T10:00:00Z',
  { kind: 'episode', source_event_ids: ['evt_drawings'] },
);
const STAR_POSTER = importedMemory(
  'star_poster', '两年后又看到同一展览的海报',
  '2026-06-02T08:00:00Z', '2026-05-18T10:00:00Z',
  { kind: 'episode', source_event_ids: ['evt_drawings'] },
);
const STAR_MAY_A = importedMemory(
  'star_may_a', '五月喜欢坐在窗边',
  '2026-06-03T08:00:00Z', '2026-05-02T09:00:00Z',
  { kind: 'assertion', source_event_ids: ['evt_may_a'] },
);
const STAR_MAY_B = importedMemory(
  'star_may_b', '五月把杯子换成白色',
  '2026-06-04T08:00:00Z', '2026-05-25T09:00:00Z',
  { kind: 'assertion', source_event_ids: ['evt_may_b'] },
);
const STAR_SAME_PLACE = importedMemory(
  'star_same_place', '河畔展馆五月调整开放时间',
  '2026-06-05T08:00:00Z', '2026-05-10T09:00:00Z',
  { kind: 'assertion', source_event_ids: ['evt_place_only'] },
);
const STAR_UNKNOWN = importedMemory(
  'star_unknown', '小时候做过纸风车',
  '2026-09-01T08:00:00Z', null,
  { kind: 'episode', source_event_ids: ['evt_unknown'] },
);
const STAR_REGULAR: MemoryRecord = {
  ...memory('star_regular', '没有发生时间的普通记忆'),
  created_at: '2026-11-03T10:00:00Z',
  source_event_ids: ['evt_regular'],
};
const STAR_OLD: MemoryRecord = {
  ...memory('star_old', '以前记成周三闭馆'),
  created_at: '2025-01-10T10:00:00Z',
  superseded_by: 'star_new',
  source_event_ids: ['evt_old'],
};
const STAR_NEW: MemoryRecord = {
  ...memory('star_new', '后来纠正为周四闭馆'),
  created_at: '2025-02-10T10:00:00Z',
  supersedes: 'star_old',
  source_event_ids: ['evt_new'],
};
const STAR_DENSE: MemoryRecord[] = Array.from({ length: 12 }, (_, index) => ({
  ...memory(`star_dense_${index}`, `密集记录 ${index + 1}`),
  created_at: '2026-05-05T12:00:00Z',
  source_event_ids: [`evt_dense_${index}`],
}));
const STAR_ROWS: MemoryRecord[] = [
  STAR_DRAWING, STAR_POSTER, STAR_MAY_A, STAR_MAY_B, STAR_SAME_PLACE,
  STAR_UNKNOWN, STAR_REGULAR, STAR_OLD, STAR_NEW, ...STAR_DENSE,
];

const SHOTS = process.env.LING_MEMORY_SHOTS_DIR ?? fileURLToPath(new URL('../../../docs/evidence/memory-star-map/', import.meta.url));

describe('记忆工作区：独立浏览器验收', () => {
  it('旧摘要从列表选择接续窗口，单条整理后可以来回查看本地经历', async () => {
    const { page, writes } = await openWorkspace({
      memories: [FAVORITE, STAR_DRAWING], mobile: true, viewport: { width: 320, height: 760 },
    });
    const root = '/v1/memory/gists';
    const path = root + '/imports/' + STAR_DRAWING.memory_id;
    const windows = [{ id: 'w1', title: '展览', channel: 'web' }, { id: 'w2', title: '旅行', channel: 'web' }];
    const initial = { gist_mode: 'active', state: 'choose', windows, window_id: null, items: [] };
    const record = { id: 'old', title: '领取明信片', revision: 3, kind: 'archive' };
    const related = { id: 'recent', title: '动笔', revision: 1, kind: 'live', via: 'topic', label: '明信片' };
    const status = { edited: false, muted: false, detail: null, source_count: 1 };
    await page.route('**/v1/memory/graph/events/recent-r1', route => route.fulfill(json({
      experience: { ...related, ...status, gist: '傍晚给阿禾写了明信片。' },
    })));
    await page.route('**/v1/memory/gists/**', route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.pathname === path && request.method() === 'POST') {
        writes.push({ path, method: request.method(), body: request.postDataJSON() });
        return route.fulfill(json({ ...initial, state: 'processed', window_id: 'w1', items: [record] }));
      }
      if (url.pathname === path) {
        return route.fulfill(json(url.searchParams.get('window_id') === 'w1'
          ? { ...initial, state: 'ready', window_id: 'w1', scope_ref: 'single' } : initial));
      }
      if (url.pathname + url.search === root + '/old?revision=3') {
        return route.fulfill(json({ ...record, ...status, gist: STAR_DRAWING.text, related: [related] }));
      }
      return route.fallback();
    });
    await row(page, STAR_DRAWING).click();
    const panel = detail(page).getByRole('region', { name: '经历整理' });
    await panel.getByLabel('接续到私聊').selectOption('w1');
    await visible(panel.getByText(/无需调用模型/));
    expect(writes).toEqual([]);
    await panel.getByRole('button', { name: '只整理这一条' }).click();
    await panel.getByRole('button', { name: /查看经历与关联/ }).click();
    expect(writes).toEqual([{ path, method: 'POST', body: { window_id: 'w1', scope_ref: 'single' } }]);
    await panel.getByText('相关经历 · 1').click();
    await panel.getByRole('button', { name: /共同话题.*明信片.*动笔/ }).click();
    await visible(panel.getByText('傍晚给阿禾写了明信片。'));
    await panel.getByRole('button', { name: '返回上一段经历' }).click();
    await visible(panel.getByText(/沿用上面的旧摘要/));
    await notWiderThanViewport(page, 320);
  }, CASE_TIMEOUT);

  it('从记忆详情标记物件后按对象浏览，独立保留其余记录', async () => {
    const record = memory('mem_album', '阿禾把蓝封画册借给她。');
    const { page, reads, writes } = await openWorkspace({
      memories: [FAVORITE, record], viewport: { width: 320, height: 760 }, mobile: true,
    });
    await row(page, record).click();
    await detail(page).getByText('标记对象', { exact: true }).click();
    const form = detail(page).getByRole('form', { name: '标记记忆对象' });
    await form.getByLabel('对象名称').fill('红封画册');
    expect(await form.getByRole('button', { name: '保存对象' }).isEnabled()).toBe(false);
    await form.getByLabel('对象名称').fill('蓝封画册');
    await form.getByLabel('对象类型').selectOption('item');
    await form.getByRole('button', { name: '保存对象' }).click();
    await expect.poll(() => writes).toEqual([{
      method: 'POST', path: '/v1/memory/mem_album/objects', body: { kind: 'item', name: '蓝封画册' },
    }]);
    await detail(page).getByRole('button', { name: '回到列表' }).click();
    await page.getByRole('button', { name: '筛选', exact: true }).click();
    const selector = page.getByLabel('按对象看', { exact: true });
    await expect.poll(() => selector.locator('optgroup[label="物件"] option').count(), { timeout: WAIT }).toBe(1);
    await selector.selectOption('ent_browser_object');
    await visible(row(page, record));
    await expect.poll(() => readsAt(reads, LIST).at(-1)?.searchParams.get('object_id')).toBe('ent_browser_object');
    await expect.poll(() => row(page, FAVORITE).count()).toBe(0);
    await notWiderThanViewport(page, 320);
    await page.getByTestId('mem-object-active').getByRole('button', { name: '清除' }).click();
    await visible(row(page, FAVORITE));
  }, CASE_TIMEOUT);

  it('搜索走服务端：能找到第一页之外的旧条目，计数与翻页如实反映命中量', async () => {
    const { page, reads } = await openWorkspace({ largeBatch: true });
    await visible(row(page, FAVORITE));
    await visible(row(page, WALK));
    const initialReads = readsAt(reads, LIST).map(url => url.search);
    expect(initialReads.length).toBeGreaterThan(0);
    const limit = Number(readsAt(reads, LIST).at(-1)?.searchParams.get('limit') ?? 50);
    const count = page.getByText(new RegExp(`已加载\\s*${limit}\\s*条`)).filter({ visible: true }).first();
    await visible(count);
    await hidden(scopeMessage(page));
    // `largeBatch` 把 OUTSIDE_BATCH 放到了第 203 条：第一页永远看不到它。
    await hidden(row(page, OUTSIDE_BATCH));

    // ① 命中落在第一页之外：只靠本地过滤会找不到，所以这条红就说明没真的接服务端。
    await search(page).fill('纸风车');
    await visible(row(page, OUTSIDE_BATCH));
    await hidden(row(page, FAVORITE));
    await expect.poll(() => readsAt(reads, LIST).at(-1)?.searchParams.get('q'), { timeout: WAIT })
      .toBe('纸风车');
    await visible(page.getByText(/匹配\s*1\s*条/).filter({ visible: true }).first());

    // ② 多词：空格分隔且每个词都要出现。
    await search(page).fill('桂花 茶');
    await visible(row(page, FAVORITE));
    await hidden(row(page, WALK));
    await hidden(row(page, OUTSIDE_BATCH));
    await search(page).fill('桂花 风车');
    await hidden(row(page, FAVORITE));
    await hidden(row(page, OUTSIDE_BATCH));
    await visible(page.getByText(/没有匹配|匹配\s*0\s*条/).filter({ visible: true }).first());
    // 搜索"没有结果"不能被说成"整库没有记忆"。
    await hidden(page.getByText(/(?:全库|整个记忆库|所有记忆).{0,16}(?:无结果|未找到|无匹配|没有|不存在)|(?:它|她)?(?:还)?没有(?:现行)?记忆/)
      .filter({ visible: true }).first());

    // ③ 清空后回到普通列表：最后一次请求与首次进入时同一组参数（不再带 q/offset）。
    await search(page).fill('');
    await visible(row(page, WALK));
    await expect.poll(() => readsAt(reads, LIST).at(-1)?.search, { timeout: WAIT })
      .toBe(initialReads.at(-1));
  }, CASE_TIMEOUT);

  it('命中数超过一页时能继续往后翻，翻页沿用同一搜索结果', async () => {
    const { page, reads } = await openWorkspace({ largeBatch: true });
    await visible(row(page, FAVORITE));
    // 202 条「批次样本」+ 首屏四条之一，命中足够跨页。
    await search(page).fill('批次样本');
    await expect.poll(() => Number(readsAt(reads, LIST).at(-1)?.searchParams.get('q') === '批次样本'), { timeout: WAIT }).toBe(1);
    const firstPage = readsAt(reads, LIST).at(-1)!;
    expect(firstPage.searchParams.get('offset')).toBe('0');
    await expect.poll(() => page.getByTestId('mem-results').getByRole('button').count(), { timeout: WAIT })
      .toBe(Number(firstPage.searchParams.get('limit') ?? 50));

    const more = page.getByTestId('mem-load-more');
    await visible(more);
    const total = Number(await page.getByTestId('mem-list-count').innerText().then(text => /匹配\s*(\d+)\s*条/.exec(text)?.[1] ?? NaN));
    expect(total).toBeGreaterThan(Number(firstPage.searchParams.get('limit') ?? 50));
    // 第一页就要如实说「还有 152 条」：这是 `total - 已取回`，两处口径必须一致。
    await expect.poll(() => page.getByTestId('mem-limit-notice').innerText(), { timeout: WAIT })
      .toContain(`还有 ${total - Number(firstPage.searchParams.get('limit') ?? 50)} 条未取回`);
    await more.click();
    await expect.poll(() => readsAt(reads, LIST).at(-1)?.searchParams.get('offset'), { timeout: WAIT })
      .toBe(firstPage.searchParams.get('limit') ?? '50');
    // 翻页请求必须带上同一个搜索词，不能退回普通列表的第一页。
    expect(readsAt(reads, LIST).at(-1)?.searchParams.get('q')).toBe('批次样本');
    await expect.poll(() => page.getByTestId('mem-results').getByRole('button').count(), { timeout: WAIT })
      .toBeGreaterThan(Number(firstPage.searchParams.get('limit') ?? 50));

    /*
      一页 50 条、命中 202 条，所以要一直翻到底。每一页的 `offset` 都必须等于
      当时已取回的条数——这是"不许跳页也不许重复"的唯一判据。
    */
    for (let round = 0; round < 10; round++) {
      const count = Number(await page.getByTestId('mem-results').getByRole('button').count());
      if (count >= total) break;
      const button = page.getByTestId('mem-load-more');
      await visible(button);
      await button.click();
      await expect.poll(() => Number(readsAt(reads, LIST).at(-1)?.searchParams.get('offset')), { timeout: WAIT })
        .toBe(count);
      await expect.poll(() => page.getByTestId('mem-results').getByRole('button').count(), { timeout: WAIT })
        .toBeGreaterThan(count);
    }
    // 取回条数追平命中数后，「还有多少条」必须消失，不许停在一个假的"还有 0 条"。
    await expect.poll(() => page.getByTestId('mem-list-count').innerText(), { timeout: WAIT })
      .toContain(`已取回 ${total} 条`);
    await hidden(page.getByTestId('mem-limit-notice'));
    // 翻完之后列表里也没有重复行。
    const ids = await page.getByTestId('mem-results').getByRole('button').evaluateAll(
      nodes => nodes.map(node => node.textContent ?? ''),
    );
    expect(new Set(ids).size).toBe(ids.length);
  }, CASE_TIMEOUT);

  /*
    构造方式必须是「**先发的那条**卡住」：卡住后发的那条永远不构成竞态——
    它返回时已经是最新请求，写回本来就不算覆盖。
    这里是慢的「桂花茶」→ 快的「纸风车」，「纸风车」先落地，再放开「桂花茶」。
  */
  it('快速改查询时，先发那条的慢响应不能覆盖后发的结果', async () => {
    const slow = gate();
    const gatePromise = slow;
    const { page, reads, settledDone } = await openWorkspace({
      largeBatch: true, holdFirst: '桂花茶', holdGate: gatePromise.promise,
    });
    const settled = new Set<Request>();
    page.on('requestfinished', request => settled.add(request));
    page.on('requestfailed', request => settled.add(request));
    await visible(row(page, FAVORITE));
    await search(page).fill('桂花茶');
    await expect.poll(() => readsAt(reads, LIST).some(url => url.searchParams.get('q') === '桂花茶'), { timeout: WAIT })
      .toBe(true);
    await search(page).fill('纸风车');
    await expect.poll(() => readsAt(reads, LIST).some(url => url.searchParams.get('q') === '纸风车'), { timeout: WAIT })
      .toBe(true);
    // 新的那条已经落地：列表里是纸风车，不是桂花茶。
    await visible(row(page, OUTSIDE_BATCH));
    await hidden(row(page, FAVORITE));
    // 现在放开那条迟到的「桂花茶」响应：它落地就必须被丢弃。
    slow.release();
    // 必须等**那条慢请求**真的走完（fulfill 之后浏览器收到），否则观察不到覆盖。
    await Promise.race([settledDone, new Promise((_, reject) => setTimeout(() => reject(new Error('慢响应没有走完')), WAIT))]);
    await paint(page);
    await paint(page);
    await expect.poll(() => results(page).innerText().then(text => text.includes(FAVORITE.text)), { timeout: WAIT })
      .toBe(false);
    await visible(row(page, OUTSIDE_BATCH));
    await expect.poll(() => page.getByTestId('mem-search').inputValue(), { timeout: WAIT }).toBe('纸风车');
    await expect.poll(() => page.getByTestId('mem-list-count').innerText(), { timeout: WAIT })
      .toContain('匹配 1 条');
  }, CASE_TIMEOUT);

  it('原生清除按钮清空输入后，列表同步回到普通列表（不是只在 DOM 里清掉）', async () => {
    const { page, reads } = await openWorkspace({ largeBatch: true });
    await visible(row(page, FAVORITE));
    await search(page).fill('纸风车');
    await visible(row(page, OUTSIDE_BATCH));
    expect(readsAt(reads, LIST).at(-1)?.searchParams.get('q')).toBe('纸风车');
    /*
      原生清除装饰（右侧 ×）是浏览器内部绘制的，Playwright 点不到；但 Chromium
      点它会派发 `search` 事件。这里用同样的方式驱动，验的正是那条接线：
      只把 DOM 值清空、不同步状态，下面的断言就会红。
    */
    await search(page).evaluate((el: HTMLInputElement) => {
      el.value = '';
      el.dispatchEvent(new Event('search'));
    });
    await expect.poll(() => readsAt(reads, LIST).at(-1)?.searchParams.get('q'), { timeout: WAIT })
      .toBeNull();
    await visible(row(page, FAVORITE));
    await hidden(row(page, OUTSIDE_BATCH));
    await expect.poll(() => page.getByTestId('mem-search').inputValue(), { timeout: WAIT }).toBe('');
  }, CASE_TIMEOUT);

  /*
    反证：把服务端的 `q`/`offset` 关掉（回到"只按 limit 截断"的旧行为），
    "找到第一页之外的旧条目"必须失败。这就是「必须失败于接线未做」的那一条。
  */
  it('反证：服务端不认 q 时，第一页之外的那条搜不到', async () => {
    const { page } = await openWorkspace({ largeBatch: true, ignoreServerSearch: true });
    await visible(row(page, FAVORITE));
    await search(page).fill('纸风车');
    await paint(page);
    await paint(page);
    await hidden(row(page, OUTSIDE_BATCH));
  }, CASE_TIMEOUT);

  it.each([
    { mobile: false, coreBudget: undefined }, { mobile: true, coreBudget: undefined },
    { mobile: false, coreBudget: 800 }, { mobile: true, coreBudget: 800 },
  ])('核心记忆区分单轮预算和保存长度，窄屏 $mobile，旧预算 $coreBudget', async ({ mobile, coreBudget }) => {
    const { page } = await openWorkspace({ mobile, coreBudget });
    await goToTab(page, '核心记忆');
    await visible(coreText(page));
    const section = page.getByTestId('mem-core');
    await section.getByRole('button', { name: '添加条目' }).click();
    const form = section.getByTestId('mem-core-form');
    await form.locator('input[type=text]').fill('甲');
    const text = form.locator('textarea');
    const save = form.getByRole('button', { name: '保存核心记忆' });
    await text.fill('🌟'.repeat(794));
    await hidden(form.getByText(/含标签和格式已超过/));
    await text.fill('🌟'.repeat(795));
    await (coreBudget ? visible : hidden)(form.getByText(/含标签和格式已超过/));
    expect(await save.isEnabled()).toBe(true);
    await notWiderThanViewport(page, mobile ? 375 : 1366);
    await text.fill('🌟'.repeat(2001));
    await visible(form.getByText(/请缩短后保存/));
    expect(await save.isEnabled()).toBe(false);
    expect(await text.inputValue()).toBe('🌟'.repeat(2001));
  }, CASE_TIMEOUT);

  it('四个分区是可导航的独立目的地，核心只在进入该分区后读取', async () => {
    const { page, reads } = await openWorkspace();
    await visible(row(page, FAVORITE));
    await current(page, '记忆库');
    expect(await tabLink(page, '记忆库').getAttribute('href')).toBe(TABS['记忆库']);
    expect(await tabLink(page, '核心记忆').getAttribute('href')).toBe(TABS['核心记忆']);
    expect(await nav(page).getByRole('link', { name: '设置与隐私' }).getAttribute('href')).toBe(TABS['学习设置']);
    expect(readsAt(reads, CORE)).toHaveLength(0);
    await hidden(privacyControl(page));

    await goToTab(page, '学习设置');
    await expect.poll(() => retentionField(page).inputValue(), { timeout: WAIT }).toBe(String(RETENTION));
    await hidden(row(page, FAVORITE));
    await hidden(coreText(page));
    await hidden(privacyControl(page));
    expect(readsAt(reads, CORE)).toHaveLength(0);

    await goToTab(page, '隐私与清理');
    await visible(privacyControl(page));
    await hidden(retentionField(page));
    await hidden(row(page, FAVORITE));
    expect(readsAt(reads, CORE)).toHaveLength(0);

    await goToTab(page, '核心记忆');
    await visible(coreText(page));
    expect(readsAt(reads, CORE).length).toBeGreaterThan(0);
    await hidden(row(page, FAVORITE));
    await hidden(retentionField(page));
    await hidden(privacyControl(page));

    await page.goBack();
    await expect.poll(() => new URL(page.url()).pathname + new URL(page.url()).search).toBe('/memory');
    await page.goBack();
    await current(page, '隐私与清理');
    await visible(privacyControl(page));
    await page.reload({ waitUntil: 'domcontentloaded' });
    await current(page, '隐私与清理');
    await visible(privacyControl(page));
  }, CASE_TIMEOUT);

  it('记忆子视图保留链接，空格激活焦点所在页签', async () => {
    const { page } = await openWorkspace({ start: '学习设置' });
    const learning = page.getByTestId('mem-subtab-settings');
    const privacy = page.getByTestId('mem-subtab-privacy');
    await learning.press('ArrowRight');
    expect(await privacy.getAttribute('href')).toContain('privacy');
    expect(await privacy.getAttribute('aria-selected')).toBe('false');
    await page.keyboard.press('Space');
    await page.getByRole('tabpanel', { name: '隐私与清理' }).waitFor();
    expect(await privacy.getAttribute('aria-selected')).toBe('true');
    await page.keyboard.press('ArrowLeft');
    await page.keyboard.press('Enter');
    await page.getByRole('tabpanel', { name: '学习设置' }).waitFor();
    expect(await learning.getAttribute('aria-selected')).toBe('true');
  });

  it('学习设置发布每轮带入的旧记忆条数并回显零值', async () => {
    const { page } = await openWorkspace({ start: '学习设置' });
    let published = SETTINGS.memory;
    let draft = published;
    const edits: unknown[] = [];
    let revision = SETTINGS.revision;
    await page.route(`**${CONFIG}`, route => route.fulfill(json({ ...SETTINGS, revision, memory: published })));
    await page.route('**/v1/settings/draft', route => {
      const patch = route.request().postDataJSON().memory;
      edits.push(patch);
      draft = { ...published, ...patch };
      return route.fulfill(json({ revision: revision + 1, validation_errors: [] }));
    });
    await page.route('**/v1/settings/publish', route => {
      revision = route.request().postDataJSON().revision;
      published = draft;
      return route.fulfill(json({ revision }));
    });

    const field = page.getByRole('spinbutton', { name: /^每轮最多带入的旧记忆/ });
    await visible(field);
    expect(await field.inputValue()).toBe('3');
    expect(await field.getAttribute('min')).toBe('0');
    expect(await field.getAttribute('max')).toBe('12');
    const save = page.getByRole('button', { name: '保存并发布' });
    expect(await save.isDisabled()).toBe(true);
    await field.fill('1.5');
    expect(await field.getAttribute('aria-invalid')).toBe('true');
    expect(await save.isDisabled()).toBe(true);
    await field.fill('');
    await field.press('Enter');
    expect(await save.isDisabled()).toBe(true);
    expect(revision).toBe(4);
    await field.fill('0');
    expect(await save.isEnabled()).toBe(true);
    const mode = page.getByRole('combobox', { name: '经历记忆' });
    await mode.selectOption('active');
    const processing = page.getByRole('combobox', { name: '后台整理' });
    await processing.selectOption('pause');
    await page.getByTestId('mem-subtab-privacy').click();
    await expect.poll(() => field.isVisible()).toBe(false);
    const learning = page.getByTestId('mem-subtab-settings');
    expect(await learning.getAttribute('aria-label')).toContain('有未保存修改');
    await learning.click();
    await visible(field);
    expect(await field.inputValue()).toBe('0');
    expect(await processing.inputValue()).toBe('pause');

    await page.getByRole('button', { name: '保存并发布' }).click();
    await expect.poll(() => published.max_injected_memories, { timeout: WAIT }).toBe(0);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await visible(field);
    expect(await field.inputValue()).toBe('0');
    expect(await mode.inputValue()).toBe('active');
    expect(await processing.inputValue()).toBe('pause');
    expect(await mode.locator('option[value="off"]').count()).toBe(0);
    await mode.selectOption('records');
    await page.getByRole('button', { name: '保存并发布' }).click();
    await expect.poll(() => (published as { gist_mode?: string }).gist_mode).toBe('records');
    expect(edits).toEqual([
      { max_injected_memories: 0, gist_mode: 'active', gist_processing: false },
      { gist_mode: 'records' },
    ]);
    expect(published.max_injected_memories).toBe(0);
    expect(await processing.count()).toBe(0);
  }, CASE_TIMEOUT);

  it.each([[375, true], [375, false], [1366, true], [1366, false]] as const)(
    '按同名私聊或群接入核对可用范围，切换后清空旧结果（宽 %i 深色 %s）', async (width, dark) => {
      const { page } = await openWorkspace({ mobile: width === 375 });
      await page.addInitScript(value => localStorage.setItem('ling.theme', value), dark ? 'dark' : 'light');
      const rows = (scope: string) => ['default', 'other'].map((instance, i) => ({
        id: scope + i, title: '美术社的读书笔记和写生讨论', instance, channel: 'onebot', receiver: '10000' + (i + 1),
      }));
      const calls: Array<{ scope: string; window_id?: string }> = [];
      await page.route('**/v1/memory/recall-debug/windows', route => route.fulfill(json({
        windows: rows('priv'), groups: rows('grp'), gist_mode: 'active', budget: 5,
      })));
      await page.route('**/v1/memory/recall-debug', route => {
        const request = route.request().postDataJSON();
        calls.push(request);
        const group = request.scope === 'group';
        return route.fulfill(json({
          ...request, strategy: 'rrf', skipped_reason: null, history_mode: false,
          access: group ? { state: 'group', history: request.window_id === 'grp1' ? 'verified' : 'unavailable',
            originals: 3, other_routes: 1, other_originals: 2 }
            : { state: 'private', mode: 'continuous', directions: 1, cross_device: true,
              imports: { total: 28, proof_missing: 2, not_shared: 14, statements: 1, in_scope: 12 } },
          diagnostics: { assertion_paths: { recent: 1, hot: 0, keyword: 0, entity: 0, union_total: 1 },
            episode_fetched: 0, episode_deduped: 0, filtered_out: 0, absolute_gate_rejected: 1,
            relative_floor_rejected: 0, budget_truncated: 0 },
          hits: [], rendered_evidence: '',
        }));
      });
      await page.goto(baseUrl + '/memory?tab=debug', { waitUntil: 'domcontentloaded' });
      const details = page.getByTestId('recall-debug-access');
      const input = page.getByRole('textbox', { name: '模拟召回消息' });
      const submit = page.getByTestId('recall-debug-submit');
      const choose = page.getByLabel('模拟私聊窗口');
      await visible(choose);
      expect(await choose.inputValue()).toBe('');
      expect(await choose.textContent()).toContain('接收号 100002');
      await input.fill('之前说的绘画时间是哪天？');
      await page.getByTestId('recall-debug-limit').focus();
      await page.keyboard.press('Tab');
      expect(await choose.evaluate(el => document.activeElement === el)).toBe(true);
      await choose.selectOption('priv1');
      await visible(page.locator('.mem-debug__target').filter({ hasText: '接收号 100002 · other · 美术社' }));
      await input.press('Enter');
      await visible(details);
      expect(calls[0]).toMatchObject({ scope: 'private', window_id: 'priv1' });
      expect(await details.innerText()).toMatch(/可用 12 条.*明确陈述 1 条/u);
      expect(await details.innerText()).toContain('原证明失效或不完整 2 条');
      expect(await details.innerText()).toContain('未向此窗口开放 14 条');
      const inspect = async (name: string) => {
        await notWiderThanViewport(page, width);
        for (const control of [details, page.locator('.mem-debug__window')]) {
          expect(await control.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
        }
        if (process.env.LING_WEB_SCREENSHOTS) await page.getByTestId('memory-recall-debugger').screenshot({
          path: process.env.LING_WEB_SCREENSHOTS + '/' + name + '-' + width + '-' + dark + '.png',
        });
      };
      await inspect('recall-private');
      await page.getByTestId('recall-debug-scope-group').press('Enter');
      await hidden(details);
      const group = page.getByLabel('模拟群聊接入');
      expect(await group.inputValue()).toBe('');
      await group.selectOption('grp1');
      await submit.click();
      await visible(details);
      expect(calls[1]).toMatchObject({ scope: 'group', window_id: 'grp1' });
      expect(await details.innerText()).toContain('2 条来自其他 1 个接入');
      await inspect('recall-group');
      await group.selectOption('grp0');
      await hidden(details);
      await submit.click();
      await visible(details);
      expect(await details.innerText()).toContain('本次不引用其他接入的原件');
      expect(await details.innerText()).not.toContain('其他 1 个接入');
      await input.fill('换个问题');
      await hidden(details);
      await page.reload();
      await visible(choose);
      expect(await choose.inputValue()).toBe('');
      await hidden(details);
    }, CASE_TIMEOUT,
  );

  for (const mobile of [false, true]) {
    it(`阶段印象与合并经历分别展开，不提前索取原件（${mobile ? '手机' : '桌面'}）`, async () => {
      const { page } = await openWorkspace({ start: '学习设置', mobile });
      const calls: string[] = [];
      const event = {
        id: 'gist_demo-r3', node_type: 'event', summary: '雨后的夜路', summary_origin: 'gist',
        occurred_start: '2026-05-04', occurred_end: '2026-05-04', source_event_ids: [], source_ids: [],
        source_visibility: 'subject_private', source_window_id: null, confidence: null, source_count: 2,
      };
      const events = ['去桥头散步', '河堤旁的长椅'].map((summary, n) => ({
        ...event, id: `walk-${n}-r1`, summary, sources: [],
        occurred_start: n ? '2026-05-02' : '2026-04-21', occurred_end: n ? '2026-05-02' : '2026-04-21',
      }));
      const gist = '记得对方下班之后偶尔会绕路去看街灯。';
      const theme = {
        id: 'theme-r4', summary_origin: 'period_gist', summary: '河边散步的日子',
        source_visibility: 'subject_private', source_window_id: null,
        event_ids: events.map(e => e.id), topic_terms: [], confidence: null,
        period_start: '2026-04-21', period_end: '2026-05-02',
      };
      const base = { detail: null, muted: false, edited: false, kind: 'period', source_count: 2 };
      await page.route('**/v1/memory**', route => {
        const url = new URL(route.request().url());
        calls.push(url.pathname + url.search);
        if (url.pathname === '/v1/memory/graph') {
          if (url.searchParams.get('part') === 'themes') return route.fulfill(json({
            part: 'themes', state: 'ready', themes: [theme], total_themes: 1,
          }));
          return route.fulfill(json({
            graph_version: 'gist-v1', part: 'events', generated_at: null, state: 'ready',
            events: [event, ...events], total_events: 3, offset: 0, limit: 100, has_more: false,
          }));
        }
        if (url.pathname.endsWith('/themes/theme-r4')) return route.fulfill(json({
          ...theme, events, experience: {
            ...base, id: 'theme', revision: 4, title: theme.summary, relation: 'impression',
            gist: '记得那一阵子经常聊起小河边的风景。', since: theme.period_start,
          },
        }));
        if (url.pathname.endsWith('/events/gist_older-r2')) return route.fulfill(json({
          ...event, id: 'gist_older-r2', sources: [], experience: {
            id: 'gist_older', title: '桥头的路灯', gist: '那次曾停在桥边看水光。', kind: 'live', revision: 2,
            source_count: 1, muted: false, edited: false, detail: null,
          },
        }));
        if (url.pathname.endsWith('/events/gist_demo-r3')) return route.fulfill(json({
          ...event, sources: [], experience: {
            ...base, id: 'gist_demo', revision: 3, title: event.summary, gist, relation: 'merge',
            related: [{ id: 'gist_older', revision: 2, title: '桥头的路灯' }],
          },
        }));
        return route.fallback();
      });
      await page.goto(`${baseUrl}/memory`);
      const star = page.getByTestId('mg-theme-node');
      await visible(star);
      expect(calls.some(path => path.includes('/themes/'))).toBe(false);
      await star.click();
      const themePanel = page.getByTestId('mg-theme-inspector');
      await visible(themePanel);
      if (mobile && await themePanel.getAttribute('data-expanded') === 'false') {
        await page.getByTestId('mg-sheet-toggle').click();
      }
      await visible(themePanel.getByText('记得那一阵子经常聊起小河边的风景。'));
      await visible(themePanel.getByText('去桥头散步'));
      expect(await themePanel.getByRole('button', { name: '只留大意' }).count()).toBe(0);
      expect(calls.some(path => path.includes('/events/'))).toBe(false);
      await themePanel.getByRole('button', { name: '收起详情面板' }).click();
      // The theme is deliberately zoomed on small screens. Return to the overview
      // before selecting an event outside that cluster.
      if (mobile) await page.getByTestId('mg-fit-view').click();
      await page.locator('[data-testid="mg-event-node"][data-event-id="gist_demo-r3"]').click();
      const panel = page.getByTestId('mg-event-inspector');
      await visible(panel);
      if (mobile && await panel.getAttribute('data-expanded') === 'false') {
        await page.getByTestId('mg-sheet-toggle').click();
      }
      await visible(panel.getByText(gist));
      await panel.getByText('整理前的经历').click();
      expect(calls.some(path => path.includes('gist_older'))).toBe(false);
      await panel.getByRole('button', { name: '桥头的路灯' }).click();
      await visible(panel.getByText('那次曾停在桥边看水光。'));
      await panel.getByRole('button', { name: '返回整理后的经历' }).click();
      await visible(panel.getByText(gist));
      expect(calls.some(path => path.includes('/source/'))).toBe(false);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }, CASE_TIMEOUT);

    it(`私聊经历按需分层读取，纠正提交携带修订号（${mobile ? '手机' : '桌面'}）`, async () => {
      const { page } = await openWorkspace({ start: '学习设置', mobile });
      const title = '旧书店外的街道';
      const gist = '下班绕路去看雨后路灯的倒影。';
      const original = '昨晚十点四十七下班，在旧书店外的街道上走了二十分钟。';
      const calls: string[] = [];
      const changes: unknown[] = [];
      const reviews: Array<Record<string, unknown>> = [];
      const scans: Array<{ action: string; run?: string }> = [];
      const event = {
        id: 'gist_demo-r3', node_type: 'event', summary: title, summary_origin: 'gist',
        occurred_start: '2026-05-04', occurred_end: '2026-05-04', source_event_ids: [], source_ids: [],
        source_visibility: 'subject_private', source_window_id: null, confidence: null, source_count: 1,
      };
      await page.route('**/v1/memory**', route => {
        const req = route.request();
        const url = new URL(req.url());
        calls.push(url.pathname + url.search);
        if (url.pathname.endsWith('/gists/history')) {
          if (req.method() === 'GET') return route.fulfill(json({ state: 'idle', eligible: 48, queued: 0, skipped: 0, excluded: { indirect: 3 } }));
          const data = req.postDataJSON();
          scans.push(data);
          return route.fulfill(json({
            state: data.action === 'pause' ? 'paused' : data.action === 'cancel' ? 'cancelled' : 'running',
            run: 'test', queued: 12, skipped: 0,
          }));
        }
        if (url.pathname.endsWith('/gist_demo/impact')) {
          expect(req.postDataJSON()).toMatchObject({ revision: 3, action: 'remove' });
          return route.fulfill(json({ ticket: 'erase', events: 2, shares: 1, turns: 0 }));
        }
        if (url.pathname.endsWith('/gist_demo/retain')) {
          reviews.push(req.postDataJSON());
          return route.fulfill(json({ ticket: 'reviewed', turns: 1 }));
        }
        if (url.pathname === '/v1/memory/graph') {
          if (url.searchParams.get('part') === 'themes') {
            return route.fulfill(json({ part: 'themes', state: 'ready', themes: [], total_themes: 0 }));
          }
          return route.fulfill(json({
            graph_version: 'gist-v1', part: 'events', generated_at: null, state: 'ready',
            events: changes.length ? [] : [event], total_events: changes.length ? 0 : 1,
            offset: 0, limit: 100, has_more: false,
          }));
        }
        if (url.pathname.endsWith('/events/gist_demo-r3')) return route.fulfill(json({
          ...event, sources: [], experience: {
            id: 'gist_demo', revision: 3, title, gist, source_count: 1, muted: false, edited: false, detail: null,
          },
        }));
        if (url.pathname.endsWith('/gist_demo/source/0') && url.search === '?revision=3') {
          return route.fulfill(json({ text: original, role: 'user', at: STAMP }));
        }
        if (url.pathname.endsWith('/gists/gist_demo') && req.method() === 'POST') {
          changes.push(req.postDataJSON());
          return route.fulfill(json({ revision: 4 }));
        }
        return route.fallback();
      });
      await page.goto(`${baseUrl}/memory`);
      const node = page.getByTestId('mg-event-node');
      await visible(node);
      expect(await node.getAttribute('aria-label')).toContain(title);
      await page.getByRole('button', { name: '整理旧记录', exact: true }).click();
      await visible(page.getByText(/还有 48 条私聊/));
      await page.getByText('未纳入的记录').click();
      await visible(page.getByText('间接转述 3 条'));
      expect(scans).toEqual([]);
      for (const name of ['分批整理全部', '暂停', '继续整理', '停止后续批次']) {
        await page.getByRole('button', { name, exact: true }).click();
      }
      await visible(page.getByText('已停止后续批次。'));
      expect(scans).toEqual([{ action: 'start' }, { action: 'pause', run: 'test' },
        { action: 'resume', run: 'test' }, { action: 'cancel', run: 'test' }]);
      await page.getByRole('button', { name: '收起', exact: true }).first().click();
      expect(calls.some(path => /\/events\/|\/source\/|\/memory\?/.test(path))).toBe(false);
      await node.click();
      const panel = page.getByTestId('mg-event-inspector');
      await visible(panel);
      if (mobile && await panel.getAttribute('data-expanded') === 'false') {
        await page.getByTestId('mg-sheet-toggle').click();
      }
      await visible(panel.getByText(gist));
      await visible(panel.getByText('2026-05-04', { exact: true }).first());
      expect(calls.some(path => path.includes('/source/'))).toBe(false);
      await panel.getByRole('button', { name: '核对原话' }).click();
      await visible(panel.getByText(original));
      await panel.getByRole('button', { name: '只留大意' }).click();
      await panel.getByRole('button', { name: '预览影响' }).click();
      await visible(panel.getByRole('button', { name: '确认仅保留大意' }));
      expect(reviews).toEqual([{ revision: 3, title, gist }]);
      await panel.getByRole('button', { name: '取消' }).click();
      expect(reviews).toHaveLength(1);
      await panel.getByRole('button', { name: '移除经历' }).click();
      await visible(panel.getByText(/停用 2 条经历，撤销 1 个待发分享/));
      await panel.getByRole('button', { name: '取消' }).click();
      expect(changes).toEqual([]);
      await panel.getByRole('button', { name: '纠正理解' }).click();
      await panel.getByLabel('大意', { exact: true }).fill('记得那排路灯。');
      await panel.getByRole('button', { name: '保存', exact: true }).click();
      await expect.poll(() => changes.length, { timeout: WAIT }).toBe(1);
      expect(changes[0]).toEqual({ action: 'correct', revision: 3, title, gist: '记得那排路灯。' });
      await visible(page.getByTestId('mg-empty'));
      expect(await page.getByText(original).count()).toBe(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }, CASE_TIMEOUT);
  }

  for (const action of [
    { title: '纠正', endpoint: 'supersede', label: '新的说法', field: 'text', value: '周末改喝乌龙茶' },
    { title: '撤回', endpoint: 'retract', label: '撤回理由', field: 'reason', value: '这不是我的偏好' },
  ] as const) {
    it(`${action.title}：打开和取消不写入，确认后只提交目标记录`, async () => {
      const { page, writes } = await openWorkspace();
      const open = detail(page).getByRole('button', { name: new RegExp(`^${action.title}(?:…|\\.{3})?$`) });
      const input = page.getByRole('textbox', { name: action.label, exact: true });
      const confirm = page.getByRole('button', { name: `确认${action.title}`, exact: true });
      await row(page, FAVORITE).click();
      await visible(detailHeading(page));
      await hidden(confirm);
      await open.click();
      await input.fill(action.value);
      await visible(confirm);
      expect(writes).toEqual([]);

      if (action.field === 'text') {
        await goToTab(page, '学习设置');
        await hidden(input);
        await goToTab(page, '记忆库');
        await visible(input);
        expect(await input.inputValue()).toBe(action.value);
        expect(writes).toEqual([]);
      }

      await page.getByRole('button', { name: new RegExp(`^取消(?:${action.title})?$`) }).click();
      await hidden(confirm);
      await visible(row(page, FAVORITE));
      expect(writes).toEqual([]);

      await open.click();
      await input.fill(action.value);
      const path = `${LIST}/${FAVORITE.memory_id}/${action.endpoint}`;
      const [response] = await Promise.all([
        page.waitForResponse(r => r.request().method() === 'POST' && new URL(r.url()).pathname === path),
        confirm.click(),
      ]);
      expect(response.status()).toBe(200);
      await hidden(confirm);
      await hidden(row(page, FAVORITE));
      await visible(row(page, action.field === 'text' ? { text: action.value } : WALK));
      expect(writes).toEqual([{ method: 'POST', path, body: expect.objectContaining({ [action.field]: action.value }) }]);
    }, CASE_TIMEOUT);
  }

  it('桌面用键盘从搜索进入搜索结果并打开匹配记忆', async () => {
    const { page, reads } = await openWorkspace();
    await visible(row(page, WALK));
    // 不直接 focus 控件、不拿点击代替键盘，也不固定 Tab 次数。
    await tabTo(page, search(page), 'Tab 应能聚焦搜索框');
    await page.keyboard.insertText('河边');
    await hidden(row(page, FAVORITE));
    await tabTo(page, row(page, WALK), 'Tab 应能从搜索框聚焦匹配的列表项');
    await page.keyboard.press('Enter');
    await visible(detailHeading(page));
    await visible(detail(page).getByText(WALK.text, { exact: true }).filter({ visible: true }).first());
    expect(reads.some(url => url.pathname === `${LIST}/${WALK.memory_id}`)).toBe(false);
  }, CASE_TIMEOUT);

  it('375 CSS px 触屏能打开详情并回到仍然可用的列表', async () => {
    const { page } = await openWorkspace({ mobile: true });
    await visible(row(page, FAVORITE));
    await notWiderThanMobileViewport(page);
    await row(page, FAVORITE).tap();
    await visible(detailHeading(page));
    await visible(detail(page).getByText(FAVORITE.text, { exact: true }).filter({ visible: true }).first());
    await notWiderThanMobileViewport(page);
    const back = page.getByRole('button', { name: '回到列表', exact: true });
    await back.tap();
    await hidden(back);
    await visible(row(page, WALK));
    await row(page, WALK).tap();
    await visible(detail(page).getByText(WALK.text, { exact: true }).filter({ visible: true }).first());
    await notWiderThanMobileViewport(page);
  }, CASE_TIMEOUT);

  it('切换历史筛选时，晚到只含撤回记录的响应不能覆盖已经显示的归档结果', async () => {
    const old = gate();
    let held: Request | undefined;
    const { page, reads } = await openWorkspace({
      waitForList: (request, include) => {
        if (include !== 'retracted' || held) return;
        held = request;
        return old.promise;
      },
    });
    const settled = new Set<Request>();
    page.on('requestfinished', request => settled.add(request));
    page.on('requestfailed', request => settled.add(request));
    try {
      await visible(row(page, FAVORITE));
      await hidden(row(page, RETRACTED));
      await hidden(row(page, ARCHIVED));
      await historyToggle(page, '显示已撤回');
      await expect.poll(() => !!held, { timeout: WAIT }).toBe(true);
      await historyToggle(page, '显示已归档');
      await visible(row(page, ARCHIVED));
      await visible(row(page, RETRACTED));
      expect(readsAt(reads, LIST).at(-1)?.searchParams.get('include')).toBe('all');
      old.release();
      await expect.poll(() => !!held && settled.has(held), { timeout: WAIT }).toBe(true);
      await paint(page);
      await visible(row(page, ARCHIVED));
      await visible(row(page, RETRACTED));

      await historyToggle(page, '显示已撤回');
      await hidden(row(page, RETRACTED));
      await visible(row(page, ARCHIVED));
      expect(readsAt(reads, LIST).at(-1)?.searchParams.get('include')).toBe('archived');
      await historyToggle(page, '显示已归档');
      await hidden(row(page, ARCHIVED));
      await visible(row(page, FAVORITE));
      expect(readsAt(reads, LIST).at(-1)?.searchParams.get('include')).toBeNull();
    } finally {
      old.release();
    }
  }, CASE_TIMEOUT);

  for (const failure of [
    { endpoint: LIST, tab: '记忆库' }, { endpoint: CORE, tab: '核心记忆' }, { endpoint: CONFIG, tab: '学习设置' },
  ] as const) {
    it(`${failure.tab}读取失败有提示，不阻塞其他分区`, async () => {
      const { page, reads } = await openWorkspace({ start: failure.tab, fail: failure.endpoint });
      await current(page, failure.tab);
      await expect.poll(() => readsAt(reads, failure.endpoint).length, { timeout: WAIT }).toBeGreaterThan(0);
      const errorHint = page.getByText(/(?:加载|读取|获取|请求).{0,18}(?:失败|出错)|(?:无法|未能).{0,8}(?:加载|读取|获取)|模拟读取失败/)
        .or(page.getByRole('button', { name: /重试/ })).filter({ visible: true }).first();
      await visible(errorHint);
      if (failure.endpoint !== LIST) {
        await goToTab(page, '记忆库');
        await page.getByRole('button', { name: '列表', exact: true }).click();
        await visible(row(page, FAVORITE));
        await row(page, FAVORITE).click();
        await visible(detailHeading(page));
      }
      if (failure.endpoint !== CORE) {
        await goToTab(page, '核心记忆');
        await visible(coreText(page));
      }
      if (failure.endpoint !== CONFIG) {
        await goToTab(page, '学习设置');
        await expect.poll(() => retentionField(page).inputValue(), { timeout: WAIT }).toBe(String(RETENTION));
      }
      await goToTab(page, '隐私与清理');
      await visible(privacyControl(page));
    }, CASE_TIMEOUT);
  }

  it('星图：连续时间轴、同年/跨年弧线、依据连线、未知发生日期与列表共用详情', async () => {
    await mkdir(SHOTS, { recursive: true });
    const { page, reads } = await openWorkspace({
      memories: STAR_ROWS, view: 'stars', viewport: { width: 1440, height: 1000 },
    });
    const canvas = page.getByTestId('mem-star-canvas');
    await visible(canvas);
    /* A 版结构：月令环在左、时间轴在右、详情全宽在下方，且首屏能看到详情标题。 */
    const rail = page.locator('.mem-star-rail');
    const main = page.locator('.mem-star-main');
    const railBox = await rail.boundingBox();
    const mainBox = await main.boundingBox();
    expect(railBox && mainBox).toBeTruthy();
    expect(railBox!.x + railBox!.width).toBeLessThanOrEqual(mainBox!.x + 1);
    expect(Math.abs(railBox!.y - mainBox!.y)).toBeLessThanOrEqual(1);
    // 默认只读图：不弹镜片，也不展开详情；详情是显式深读。
    await hidden(page.getByTestId('mem-focus-lens'));
    await hidden(detail(page));
    const workspaceBox = await page.locator('[data-testid="mem-list"]').boundingBox();
    expect(workspaceBox!.width).toBeGreaterThan(mainBox!.width);
    const card = (id: string) => canvas.locator(`[data-memory-id="${id}"]`);
    const x = async (id: string) => card(id).evaluate((element) => (element.parentElement as HTMLElement).offsetLeft);

    // ⓪ 记忆范围：筛选面板能切全部 / 仅私聊 / 仅群聊。
    await page.getByRole('button', { name: /^筛选/ }).click();
    const scopeSelect = page.locator('#mem-discovery-filters select').filter({ has: page.locator('option[value="group"]') });
    await visible(scopeSelect);
    expect(await scopeSelect.locator('option').allTextContents()).toEqual(['全部记忆', '仅私聊', '仅群聊']);
    await scopeSelect.selectOption('group');
    await visible(page.getByTestId('mem-filter-empty'));
    await scopeSelect.selectOption('all');
    await page.getByRole('button', { name: /^筛选/ }).click();

    // ① 横轴连续：2024-05 → 2026-05 的间隔远大于 2026-05 → 2026-11。
    const longGap = await x('star_poster') - await x('star_drawings');
    const shortGap = await x('star_regular') - await x('star_poster');
    expect(longGap).toBeGreaterThan(shortGap * 3.5);
    expect(longGap).toBeLessThan(shortGap * 5.2);

    // ② 依据各自成线：共享具体事件与纠正链各一条；同地点/同旧会话不连线。
    expect(await canvas.locator('path[data-kind="source"]').count()).toBe(1);
    expect(await canvas.locator('path[data-kind="correction"]').count()).toBe(1);
    expect(await canvas.locator('path[data-kind="source"][data-from="star_same_place"]').count()).toBe(0);
    expect(await canvas.locator('path[data-kind="correction"][data-from="star_same_place"]').count()).toBe(0);
    expect(await canvas.locator('path[data-from="star_drawings"][data-to="star_poster"]').count()).toBe(1);

    // ③ 发生日期未知独立成列，不被记下时间顶替。
    await visible(card('star_unknown'));
    expect(await card('star_unknown').getAttribute('data-date-kind')).toBe('未知');
    expect(await x('star_unknown')).toBeGreaterThan(await x('star_regular'));
    expect(await card('star_drawings').getAttribute('data-date-kind')).toBe('发生');
    expect(await card('star_regular').getAttribute('data-date-kind')).toBe('记下');

    // ④ 月令环区分同年同月与跨年同月。
    const wheel = page.getByTestId('mem-month-wheel');
    await wheel.getByRole('button', { name: /5月（/ }).click();
    await expectReadableWheelCaption(wheel);
    await expect.poll(() => canvas.locator('path[data-month="5"].mem-star-arc--lunar-cross-year').count())
      .toBeGreaterThan(0);
    await expect.poll(() => canvas.locator('path[data-month="5"].mem-star-arc--lunar-same-year').count())
      .toBeGreaterThan(0);
    await visible(canvas.getByText(/5月跨年 2024→2026/).first());
    await visible(canvas.getByText(/2026·5月同月/).first());
    await paint(page);
    await page.screenshot({ path: join(SHOTS, '1440-star.png'), fullPage: true });

    // ⑤ 放大镜：点卡片后强/中关联保留，弱关联淡出；同地点不误连。
    await card('star_drawings').click();
    const lens = page.getByTestId('mem-focus-lens');
    await visible(lens);
    expect(await canvas.locator('[data-memory-id="star_poster"].mem-star-node--link-strong').count()).toBe(1);
    expect(await canvas.locator('[data-memory-id="star_unknown"].mem-star-node--dim').count()).toBe(1);
    const lensText = await lens.innerText();
    expect(lensText).toContain('同源事件');
    expect(lensText).toMatch(/同一天|相邻三天|同月/);
    const lensBox = await lens.boundingBox();
    const strongBox = await card('star_poster').boundingBox();
    const drawingBox = await card('star_drawings').boundingBox();
    expect(lensBox && strongBox && drawingBox).toBeTruthy();
    // 镜片贴在选中卡片下方/上方，不能盖住强关联卡片。
    const overlapsStrong = !(lensBox!.x + lensBox!.width <= strongBox!.x
      || strongBox!.x + strongBox!.width <= lensBox!.x
      || lensBox!.y + lensBox!.height <= strongBox!.y
      || strongBox!.y + strongBox!.height <= lensBox!.y);
    expect(overlapsStrong).toBe(false);
    await paint(page);
    await page.screenshot({ path: join(SHOTS, '1440-star-lens.png'), fullPage: true });

    // ⑥ 关闭镜片恢复全图；再点卡片重新聚焦。
    await lens.getByRole('button', { name: '收起放大镜' }).click();
    await hidden(lens);
    expect(await canvas.locator('.mem-star-node--dim').count()).toBe(0);
    await card('star_drawings').click();
    await visible(lens);
    expect(await canvas.locator('.mem-star-node--dim').count()).toBeGreaterThan(0);

    // ⑦ 点“看完整详情”进入既有详情、来源与分镜。
    await lens.getByRole('button', { name: /看完整详情/ }).click();
    const inspector = detail(page);
    await visible(detailHeading(page));
    const detailText = await inspector.innerText();
    expect(detailText).toContain(STAR_DRAWING.text);
    expect(detailText).toContain('2024-05-12');
    expect(detailText).toContain('2026-06-01');
    expect(detailText).toContain('发生时间');
    expect(detailText).toContain('记下时间');
    const micro = inspector.getByTestId('mem-microscope');
    await visible(micro);
    await micro.getByRole('button', { name: /全景分镜/ }).click();
    const theater = page.getByRole('dialog', { name: '记忆全景分镜' });
    await visible(theater);
    const theaterText = await theater.innerText();
    expect(theaterText).toContain(STAR_DRAWING.text);
    expect(theaterText).toContain('evt_drawings');
    await paint(page);
    await page.screenshot({ path: join(SHOTS, '1440-theater.png'), fullPage: true });
    const theaterOpen = micro.getByRole('button', { name: /全景分镜/ });
    await page.keyboard.press('Escape');
    await hidden(theater);
    expect(await theaterOpen.evaluate((button) => document.activeElement === button)).toBe(true);

    // ⑥ 详情内的关联跳读仍走既有路径，只换详情、不依赖星图镜片。
    await inspector.getByTestId('mem-microscope').getByRole('button', { name: /同源事件.*两年后又看到/ }).click();
    await visible(inspector.getByText(STAR_POSTER.text, { exact: true }).filter({ visible: true }).first());
    // 纠正链要从旧说法那条进入，不能拿海报的详情去找纠正按钮。
    await card('star_old').click();
    await visible(lens);
    await lens.getByRole('button', { name: /看完整详情/ }).click();
    await visible(inspector.getByText(STAR_OLD.text, { exact: true }).filter({ visible: true }).first());
    await inspector.getByTestId('mem-microscope').getByRole('button', { name: /纠正链.*周四闭馆/ }).click();
    await visible(inspector.getByText(STAR_NEW.text, { exact: true }).filter({ visible: true }).first());

    // ⑦ 星图点卡片先换镜片，不偷换详情；详情入口仍保留编辑能力。
    await lens.getByRole('button', { name: /看完整详情/ }).click();
    await visible(inspector.getByRole('button', { name: '纠正…', exact: true }));
    await inspector.getByRole('button', { name: '纠正…', exact: true }).click();
    await visible(inspector.getByRole('form', { name: '纠正这条记忆' }));
    await inspector.getByRole('button', { name: '取消', exact: true }).click();
    expect(await inspector.getByRole('button', { name: /^遗忘/ }).count()).toBe(0);

    // ⑧ 搜索走服务端，星图与列表共享同一批结果；切回列表仍保留选中详情。
    await search(page).fill('纸风车');
    await expect.poll(() => readsAt(reads, LIST).at(-1)?.searchParams.get('q'), { timeout: WAIT }).toBe('纸风车');
    await visible(card('star_unknown'));
    await hidden(card('star_drawings'));
    await page.getByRole('button', { name: '列表', exact: true }).click();
    await visible(row(page, STAR_UNKNOWN));
    await hidden(row(page, STAR_DRAWING));
    await page.getByRole('button', { name: '按月查看', exact: true }).click();
    await visible(card('star_unknown'));

    // ⑨ 本地筛选只收窄视图，不重发搜索；清除后回到全量星图。
    await search(page).fill('');
    await visible(card('star_drawings'));
    await page.getByRole('button', { name: '事实与线索', exact: true }).click();
    await hidden(card('star_drawings'));
    await visible(card('star_may_a'));
    await page.getByRole('button', { name: '全部', exact: true }).click();
    await visible(card('star_drawings'));
  }, 90_000);

  it('星图 375 / 320：画布内部平移、详情可读、返回把焦点还给卡片', async () => {
    await mkdir(SHOTS, { recursive: true });
    for (const width of [375, 320] as const) {
      const { page } = await openWorkspace({
        memories: STAR_ROWS, view: 'stars', mobile: true,
        viewport: { width, height: 760 },
      });
      const canvas = page.getByTestId('mem-star-canvas');
      await visible(canvas);
      await notWiderThanViewport(page, width);
      const tabs = page.locator('.mem-tabs');
      expect(await tabs.locator('.mem-tab').count()).toBe(5);
      expect(await tabs.evaluate((node) => node.getBoundingClientRect().height)).toBeGreaterThan(30);
      const rail = page.locator('.mem-star-rail');
      const main = page.locator('.mem-star-main');
      const railBox = await rail.boundingBox();
      const mainBox = await main.boundingBox();
      expect(railBox && mainBox).toBeTruthy();
      expect(railBox!.y + railBox!.height).toBeLessThanOrEqual(mainBox!.y + 1);
      expect(await rail.getByText('十二月令环', { exact: true }).count()).toBeLessThanOrEqual(1);
      await expectReadableWheelCaption(page.getByTestId('mem-month-wheel'));
      const viewport = page.getByRole('region', { name: '按月查看记忆' });
      const scroll = await viewport.evaluate((element) => ({
        client: element.clientWidth,
        content: element.scrollWidth,
      }));
      expect(scroll.content).toBeGreaterThan(scroll.client);
      await paint(page);
      await page.screenshot({ path: join(SHOTS, `${width}-star.png`), fullPage: true });

      const card = page.locator('[data-memory-id="star_drawings"]');
      await card.click();
      await visible(detailHeading(page));
      await visible(detail(page).getByText(STAR_DRAWING.text, { exact: true }).filter({ visible: true }).first());
      await notWiderThanViewport(page, width);
      await paint(page);
      await page.screenshot({ path: join(SHOTS, `${width}-detail.png`), fullPage: true });
      const back = page.getByRole('button', { name: '回到按月查看', exact: true });
      await back.tap();
      await hidden(back);
      await visible(canvas);
      expect(await card.evaluate((element) => document.activeElement === element)).toBe(true);
    }
  }, 90_000);
});

describe('记忆星云', () => {
  it.each([
    ['事件', 404, '保留其他记忆'],
    ['主题', 404, '保留其他记忆'],
    ['事件', 403, '停止读取'],
    ['事件', 404, '整页失效'],
  ] as const)('星图重新核对旧%s的可见范围（%i，%s）', async (kind, status, outcome) => {
    const { page } = await openWorkspace({ start: '学习设置' });
    const events = ['旧档中的街景', '旧档中的河岸', '仍在的画册'].map((summary, i) => ({
      id: 'e' + i, summary, summary_origin: 'gist', source_visibility: 'subject_private',
      source_window_id: null, confidence: null, source_count: 1, source_ids: [], source_event_ids: [],
      occurred_start: '2026-06-12', occurred_end: '2026-06-12',
    }));
    const theme = {
      id: 'album', summary: '旧档中的散步', summary_origin: 'period_gist', event_ids: ['e0', 'e1'],
      topic_terms: [], confidence: null, period_start: '2026-06-12', period_end: '2026-06-12',
      source_window_id: null, source_visibility: 'subject_private',
    };
    const requests: string[] = [];
    let changed = false;
    await page.route('**/v1/memory/graph**', route => {
      const url = new URL(route.request().url());
      const part = url.searchParams.get('part');
      const snapshot = changed ? 'current' : 'previous';
      const rows = changed ? events.slice(-1) : events;
      requests.push(part ? part + ':' + (url.searchParams.get('snapshot') ?? 'new') : url.pathname);
      if (changed && part === 'events' && outcome === '整页失效') {
        return route.fulfill(error('not_found', '记忆库暂时不可用', 404));
      }
      if (part === 'events') return route.fulfill(json({
        graph_version: 'gist-v1', part, state: 'ready', generated_at: null, snapshot,
        events: rows, total_events: rows.length, limit: 100, offset: 0, has_more: false,
      }));
      if (part === 'themes') {
        const themes = !changed && kind === '主题' ? [theme] : [];
        return route.fulfill(json({
          part, state: 'ready', themes, total_themes: themes.length,
          points: rows.map(e => [e.id, e.occurred_start, e.summary]),
        }));
      }
      changed = true;
      return route.fulfill(error(status === 404 ? 'not_found' : 'forbidden', '当前无法查阅', status));
    });
    await page.goto(baseUrl + '/memory');
    await visible(page.locator('.mg-linear-sky .mg-viewport'));
    const selected = kind === '事件' ? 'mg-event-node' : 'mg-theme-node';
    const node = page.getByTestId(selected).filter({ hasText: kind === '事件' ? '街景' : '散步' });
    await visible(node);
    expect(requests.at(-1)).toBe('themes:previous');
    requests.length = 0;
    await node.click();
    const expected = ['/v1/memory/graph/' + (kind === '事件' ? 'events/e0' : 'themes/album')];
    if (status === 403) {
      await visible(page.getByTestId('mg-error').getByText('当前账号无权读取记忆星图'));
      expect(await page.getByTestId('mg-event-node').count()).toBe(0);
    } else if (outcome === '整页失效') {
      expected.push('events:new');
      await visible(page.getByTestId('mg-error').getByText('记忆库暂时不可用'));
      expect(await page.getByTestId('mg-event-node').count()).toBe(0);
    } else {
      expected.push('events:new', 'themes:current');
      await expect.poll(() => requests, { timeout: WAIT }).toEqual(expected);
      await visible(page.getByTestId('mg-event-node').filter({ hasText: '仍在的画册' }));
      expect(await page.getByTestId('mg-error').count()).toBe(0);
    }
    expect(await page.getByText(/旧档中的/).count()).toBe(0);
    expect(await page.getByTestId(/mg-(event|theme)-inspector/).count()).toBe(0);
    expect(requests).toEqual(expected);
  }, CASE_TIMEOUT);

  for (const width of [1440, 390, 320]) {
    it(`线性缩放、跨页检索、跨组和时间定位（${width}）`, async () => {
      const mobile = width < 600;
      const { page } = await openWorkspace({
        start: '学习设置', mobile, viewport: { width, height: mobile ? 844 : 930 },
      });
      const errors: string[] = [];
      page.on('pageerror', error => errors.push(error.message));
      const events = Array.from({ length: 10_000 }, (_, i) => {
        const day = `${2026 - i % 4}-${String(1 + Math.floor(i / 4) % 12).padStart(2, '0')}-09`;
        const title = i === 7724 ? '相机修好后去河湾书店取书' : '傍晚的街景摄影练习 ' + i;
        return {
          id: 'walk-' + i, summary: title, summary_origin: 'gist', source_visibility: 'subject_private',
          source_window_id: null, confidence: null, source_count: 1, source_ids: [], source_event_ids: [],
          occurred_start: day, occurred_end: day, sources: [],
        };
      });
      const pointers = new Map(events.map(e => [e.id, e]));
      const group = (id: string, summary: string, origin: string, ids: string[]) => ({
        id, summary, summary_origin: origin, event_ids: ids, topic_terms: [], confidence: null,
        period_start: '2023-01-09', period_end: '2026-12-09',
        source_window_id: null, source_visibility: 'subject_private',
      });
      const places = ['老街', '河岸', '海边', '钟楼', '小岛', '书店', '城南', '湿地', '灯塔', '山里', '湖畔'];
      const stories = ['的夏夜录音', '的手绘地图', '的第一场雪', '的萤火虫', '的旧相册', '的散步日记',
        '的晨雾', '的雨声投稿', '的夜市', '的胶片冲洗', '的咖啡店', '的屋顶花园', '的周末集市'];
      const themes = Array.from({ length: 1200 }, (_, i) => group(
        'rain-' + i, i === 965 ? '修理老相机' : places[i % places.length]! + stories[i % stories.length]!, 'period_gist',
        events.slice(i * 8, i * 8 + 8).map(e => e.id),
      ));
      themes.push(group('shop', '河湾书店搬迁', 'followup', ['walk-7724', 'walk-9999']));
      themes.push(group('object', '老相机', 'shared_object', ['walk-7724', 'walk-2']));
      themes.push(group('topic', '摄影', 'shared_topic', events.slice(0, 1049).map(e => e.id)));
      const calls: URL[] = [];
      await page.route('**/v1/memory/graph**', route => {
        const url = new URL(route.request().url());
        calls.push(url);
        if (url.searchParams.get('part') === 'events') return route.fulfill(json({
          graph_version: 'gist-v1', part: 'events', generated_at: null, state: 'ready', snapshot: 'range',
          events: events.slice(0, 100), total_events: events.length, offset: 0, limit: 100, has_more: true,
        }));
        if (url.searchParams.get('part') === 'themes') return route.fulfill(json({
          part: 'themes', state: 'ready', themes, total_themes: themes.length,
          points: events.map(e => [e.id, e.occurred_start, e.summary]),
        }));
        const key = url.pathname.split('/').pop()!;
        const cloud = themes.find(g => g.id === key);
        if (cloud) return route.fulfill(json({ ...cloud, events: cloud.event_ids.map(id => pointers.get(id)) }));
        if (pointers.has(key)) return route.fulfill(json(pointers.get(key)));
        return route.fallback();
      });
      if (width === 320) await page.addInitScript(() => localStorage.setItem('ling.theme','dark'));
      await page.goto(baseUrl + '/memory');
      const stage = page.locator('.mg-linear-sky .mg-viewport');
      await visible(stage);
      const stats = page.getByTestId('mg-stats');
      expect(await stats.innerText()).toContain('10,000 件记忆');
      expect(calls.every(url => url.pathname === '/v1/memory/graph')).toBe(true);
      const scope = calls.filter(url => url.searchParams.get('part') === 'themes');
      expect(scope.map(url => url.searchParams.get('atlas'))).toEqual(['true']);
      expect(scope[0]!.searchParams.get('snapshot')).toBe('range');
      await visible(page.getByTestId('mg-theme-node').first());
      expect(await stage.locator('button').count()).toBeLessThan(50);
      expect(await stage.evaluate(el => getComputedStyle(el).backgroundImage)).toBe('none');
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      await stage.scrollIntoViewIfNeeded();
      const zoom = async () => Number(await stage.getAttribute('data-zoom'));
      const rect = (await stage.boundingBox())!;
      const x = Math.floor(rect.width * .45);
      const y = Math.floor(rect.height * .4);
      if (mobile) {
        const touch = await page.context().newCDPSession(page);
        const fingers = (delta: number) => [-1, 1].map((sign, id) => ({
          id, x: rect.x + x + delta * sign, y: rect.y + y,
        }));
        await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: fingers(35) });
        await touch.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: fingers(70) });
        await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
        await expect.poll(zoom).toBeCloseTo(2, 1);
        await touch.detach();
      } else {
        for (const scale of [1.5, 2, 2.5]) {
          await stage.dispatchEvent('wheel', {
            clientX: rect.x + x, clientY: rect.y + y, deltaY: -100, cancelable: true,
          });
          await expect.poll(zoom).toBe(scale);
          expect(Number(await stage.getAttribute('data-tx')) + x * scale).toBeCloseTo(x, 0);
          expect(Number(await stage.getAttribute('data-ty')) + y * scale).toBeCloseTo(y, 0);
        }
      }
      await stage.press('0');
      await stage.getByRole('button', { name: '放大' }).click();
      expect(await zoom()).toBe(2);
      await stage.press('+');
      expect(await zoom()).toBe(3);
      await stage.getByRole('slider').press('ArrowRight');
      expect(await zoom()).toBeCloseTo(3.01, 2);
      await stage.press('0');
      expect(await zoom()).toBe(1);
      if (!mobile) {
        await stage.getByRole('button', {name:'进入全屏'}).click();
        await visible(stage.getByRole('button', {name:'退出全屏'}));
        await stage.getByRole('button', {name:'退出全屏'}).click();
        await visible(stage.getByRole('button', {name:'进入全屏'}));
      }
      await stage.getByRole('button', {name:'切换至暖白底色'}).click();
      const input = page.getByTestId('mg-theme-search');
      await input.fill('相机修好后');
      const match = page.getByTestId('mg-event-node');
      await visible(match);
      expect(await match.innerText()).toContain(events[7724]!.summary);
      await match.click();
      const panel = page.getByTestId('mg-event-inspector');
      await visible(panel);
      if (mobile && await panel.getAttribute('data-expanded') === 'false') await panel.getByTestId('mg-sheet-toggle').click();
      await visible(panel.getByText('相机修好后去河湾书店取书', {exact:true}));
      await visible(panel.getByText('按经历 · 修理老相机'));
      await visible(panel.getByText('按经历 · 河湾书店搬迁'));
      await visible(panel.getByText('按对象 · 老相机'));
      await panel.getByText('本次隐藏关联').first().click();
      await stats.getByText(/撤销隐藏关联/).click();
      await input.fill('');
      await stats.getByText('1 件跨组').click();
      await page.getByTestId('mg-view-list').click();
      await visible(page.getByTestId('mg-atlas-list').getByText(/相机修好后/));
      await page.getByTestId('mg-view-star').click();
      await page.getByRole('tab', {name:'按话题'}).click();
      await input.fill('摄影');
      const photo = page.getByTestId('mg-theme-node').filter({hasText:'摄影'});
      await visible(photo);
      await photo.click();
      const cloud = page.getByTestId('mg-theme-inspector');
      await visible(cloud);
      if (mobile && await cloud.getAttribute('data-expanded') === 'false') await cloud.getByTestId('mg-sheet-toggle').click();
      await visible(cloud.getByText(/共同话题 ·/));
      expect(calls.find(url => url.pathname.endsWith('/themes/topic'))?.searchParams.get('include_sources')).toBe('false');
      await visible(cloud.getByTestId('mg-theme-event-item').first());
      expect(await cloud.getByTestId('mg-theme-event-item').count()).toBe(8);
      await cloud.getByRole('button', {name:/2023 年/}).click();
      await cloud.getByRole('button', {name:/^3 月/}).click();
      await cloud.getByRole('button', {name:'下一页'}).click();
      expect(await cloud.getByTestId('mg-theme-event-item').first().innerText()).toContain('2023');
      await cloud.getByRole('button', {name:'收起详情面板'}).click();
      expect(await zoom()).toBe(1);
      expect(errors).toEqual([]);
    }, CASE_TIMEOUT);
  }
});

it('少量独立记忆在纯色星图中展示完整标题，检索时间片段仍能定位两条记录', async () => {
  const { page } = await openWorkspace({ start:'学习设置', viewport:{width:1440, height:930} });
  const titles = [
    '散步时在河堤遇见小橘', '散步时拍下山坡的晚霞', '多休息两天再去爬山', '多休息一会儿再回信',
    '第二天到书店取画册', '第二天晚饭后去修相机', '周三下午两点去看牙', '周五下午两点送洗窗帘',
    '提醒别把胶片留在车里', '提醒别忘给小橘添水', '凌晨五点出发等日出', '凌晨五点坐首班车回家',
    '吃午饭前给画册包书皮', '吃午饭后在阳台晒太阳', '在旧书店预订植物画册', '旧书店阁楼的木窗',
  ];
  const events = titles.map((summary,i) => ({
    id:'e'+i, summary, summary_origin:'gist', source_visibility:'subject_private',
    source_window_id:null, confidence:null, source_count:1, source_ids:[], source_event_ids:[],
    occurred_start:'2026-06-' + (26-i), occurred_end:'2026-06-' + (26-i),
  }));
  await page.route('**/v1/memory/graph**', route => {
    const part = new URL(route.request().url()).searchParams.get('part');
    return route.fulfill(json(part==='events' ? {
      graph_version:'gist-v1', part, state:'ready', generated_at:null,
      events, total_events:events.length, limit:100, offset:0, has_more:false,
    } : {
      part, state:'ready', themes:[], total_themes:0,
      points:events.map(e=>[e.id,e.occurred_start,e.summary]),
    }));
  });
  await page.addInitScript(()=>localStorage.setItem('ling.theme','dark'));
  await page.goto(baseUrl+'/memory');
  const stage = page.locator('.mg-linear-sky .mg-viewport');
  await visible(stage);
  expect(await stage.getAttribute('data-visible')).toBe('16');
  expect(await page.getByTestId('mg-theme-node').count()).toBe(0);
  const captions = await stage.locator('.mg-map-caption b').allTextContents();
  expect(captions.length).toBeGreaterThan(8);
  expect(captions.every(title=>titles.includes(title))).toBe(true);
  await page.getByTestId('mg-theme-search').fill('下午两');
  await expect.poll(()=>stage.locator('.mg-map-caption b').allTextContents())
    .toEqual(expect.arrayContaining(titles.slice(6,8)));
  expect(await stage.getAttribute('data-visible')).toBe('2');
}, CASE_TIMEOUT);
