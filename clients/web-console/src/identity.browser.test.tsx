/**
 * 关系页（`/relationships`）的**真实浏览器**回归：卡死、合并、分页、窄屏。
 *
 * 背景（`shots/diag-relations-freeze-2026-11-09.md`）：用户反馈「点开关系页就卡死，
 * 刷新也刷不动」。根因不是接口慢（2000 条 16.8 ms），而是页面给**每张卡片**都渲染
 * 一个含全部候选的 `<select>` —— n 条关系 = n² 个 `<option>`，2000 条 = **4,023,210
 * 个 DOM 元素 / 289 MB**，SSR 就要 10.5 s，浏览器再建 400 万节点必卡死。
 *
 * 这个文件钉住两类性质，**必须在真浏览器里**量（SSR 量不到布局，也量不到
 * "点一下之后还剩多少个节点"）：
 *
 * A. 不卡死（原报告 `shots/diag-relations-freeze-2026-11-09.md` 的回归）：
 *    首屏只渲染一页；整页**没有** `<option>` / `<select>`；元素数有预算；
 *    翻页按 `offset` 续取、到底说「没有更多了」；375 / 1440 都不横向溢出。
 *
 * B. 图六的关系页（本文件后半部分）：
 *    1. **姓名是列表首要信息**，平台与账号数只做扫读；完整外部 ID 只在详情出现；
 *    2. **同名的人能用平台 + 账号区分**，不需要名字不同；
 *    3. 合并走**确认面板**，面板里同时看得到源、目标与双方账号；候选搜索
 *       **跨分页**（人不在首屏也搜得到）；
 *    4. 合并后**目标自然人能直接改名**；拆开还原；刷新后状态都还在。
 *
 * `/v1/**` 全部由 `page.route` 模拟（不碰真后端、不写库），与
 * `life-timeline.browser.test.tsx` 同一套做法。没有 playwright 浏览器时这一组
 * 标成 skipped 而不是静默 passed。
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from 'vitest';
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';
import type { ReflectionScope, RelationshipReflection } from './types';

const { version }: { version: string } = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));
const ROOT = fileURLToPath(new URL('..', import.meta.url));
/** 与后端 `SUBJECTS_LIMIT_DEFAULT` 一致。 */
const PAGE_SIZE = 50;
/** 造 2000 条关系（报告里出事的那一档）：**分页后端只给 50 条**，前端只渲染这一页。 */
const TOTAL_SUBJECTS = 2000;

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
  console.warn(`[identity.browser] 跳过：${launchError}`);
  ctx.skip();
  return true;
}

/* ------------------------------------------------------------ 模拟数据 */

const USER = {
  id: 'user-1',
  username: 'demo-user',
  role: 'owner',
  subject_id: 'subj_0000',
  display_name: '主人',
  must_change_password: false,
};

interface FakeSubject {
  subject_id: string;
  display_name: string;
  trust_level: string;
  merged_into: string | null;
  accounts: {
    account_id: string;
    connector_instance: string;
    external_account_id: string;
    proof: string;
    revoked: boolean;
    group_records?: { group_id: string; number: string; window_id: string }[];
  }[];
}

/** 2000 个人，昵称故意长一点 + 带长账号 id（375px 下最容易撑破的就是这两处）。 */
const SUBJECTS: FakeSubject[] = Array.from({ length: TOTAL_SUBJECTS }, (_, i) => {
  const suffix = String(i).padStart(4, '0');
  const accounts = [
    {
      account_id: `acc_${suffix}_0`,
      connector_instance: 'napcat-2',
      external_account_id: `${30000000 + i * 10}`,
      proof: 'proven',
      revoked: false,
    },
  ];
  if (i % 5 === 0) {
    accounts.push({
      account_id: `acc_${suffix}_1`,
      connector_instance: 'napcat-2',
      external_account_id: `${30000000 + i * 10 + 1}`,
      proof: 'pending',
      revoked: false,
    });
  }
  return {
    subject_id: `subj_${suffix}`,
    // 长昵称：验证卡片头在 375px 会换行而不是横向溢出
    display_name: i === 0 ? '主人' : `诊断用户${suffix}（一个非常长的群昵称用来压窄屏）`,
    trust_level: i === 0 ? 'owner' : 'known',
    merged_into: null,
    accounts,
  };
});

/** 当前这次测试的"数据库"状态：合并会改它，刷新后要能看到。 */
let store: FakeSubject[] = [];

function resetStore(base: FakeSubject[] = SUBJECTS): void {
  store = base.map((row) => ({ ...row, accounts: row.accounts.map((a) => ({ ...a })) }));
}

function pageOf(query: URLSearchParams): { status: number; body: unknown } {
  const limit = Math.min(Number(query.get('limit') ?? PAGE_SIZE) || PAGE_SIZE, 200);
  const offset = Math.max(Number(query.get('offset') ?? 0) || 0, 0);
  const q = (query.get('q') ?? '').trim();
  let rows = store;
  if (q) {
    const needle = q.toLowerCase();
    rows = store.filter((row) =>
      [row.display_name, row.subject_id, ...row.accounts.map((a) => a.external_account_id)]
        .join('\n')
        .toLowerCase()
        .includes(needle),
    );
  }
  const page = rows.slice(offset, offset + limit).map((row) => ({
    ...row,
    can_rename: !row.merged_into,
    // 服务端字段：有多少身份并入这一行。成员可能不在本页，所以必须由服务端给。
    merged_member_count: store.filter((other) => other.merged_into === row.subject_id).length,
    // 身份数 ≠ 账号数：一个被并入的身份可能挂好几个号。
    merged_member_account_count: store
      .filter((other) => other.merged_into === row.subject_id)
      .reduce((sum, other) => sum + other.accounts.length, 0),
  }));
  return {
    status: 200,
    body: {
      schema_version: 'v1',
      subjects: page,
      limit,
      offset,
      total: rows.length,
      has_more: offset + page.length < rows.length,
      q: q || null,
    },
  };
}

interface ApiCall {
  path: string;
  query: Record<string, string>;
}

interface Harness {
  page: Page;
  calls: ApiCall[];
  allowDetails: () => void;
}

/**
 * 打开关系页并等到"首屏定下来"。
 *
 * 等的是**三种终态之一**（有卡片 / 空态提示），而不是固定等卡片：空库时
 * 一张卡片都不会有，`waitFor` 卡片会直接超时——那正是空态用例要覆盖的场景。
 */
async function openRelations(
  viewport: { width: number; height: number },
  options: { expectEmpty?: boolean; failDetail?: boolean; emptyInteractions?: boolean; dark?: boolean } = {},
): Promise<Harness> {
  if (!browser || launchError) throw new Error(launchError ?? '浏览器未启动');
  const context = await browser.newContext({ viewport, reducedMotion: 'reduce' });
  contexts.push(context);
  const page = await context.newPage();
  if (options.dark) await page.addInitScript(() => localStorage.setItem('ling.theme', 'dark'));
  const calls: ApiCall[] = [];
  let failDetail = options.failDetail ?? false;
  const settings = new Map<string, unknown>();

  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    const pathname = url.pathname;
    const method = route.request().method();

    if (pathname === '/v1/relationship/groups') {
      const items = ['北门', '南门'].map((account, i) => ({
        id: 'room' + i, name: '山风画室', channel: 'onebot', account, number: '100200300', instance: 'bot' + i,
      }));
      return route.fulfill(json({ items, next: null }));
    }
    if (pathname.startsWith('/v1/relationship/settings/')) {
      if (method === 'PUT') {
        settings.set(pathname, { ...route.request().postDataJSON(), revision: 'v2', legacy: null });
      }
      return route.fulfill(json(settings.get(pathname) ?? {
        revision: 'v1', relationship: '', impression: '', legacy: null,
      }));
    }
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
    if (pathname === '/v1/version') return route.fulfill(json({ current: version }));
    if (pathname === '/v1/persona') return route.fulfill(json({ name: '灵', display_name: '灵' }));
    if (pathname === '/v1/sessions') return route.fulfill(json({ sessions: [] }));

    if (pathname === '/v1/accounts/subjects' && method === 'GET') {
      calls.push({ path: pathname, query: Object.fromEntries(url.searchParams) });
      const result = pageOf(url.searchParams);
      return route.fulfill(json(result.body, result.status));
    }
    if (/^\/v1\/accounts\/subjects\/[^/]+\/details$/.test(pathname) && method === 'GET') {
      calls.push({ path: pathname, query: Object.fromEntries(url.searchParams) });
      const subjectId = decodeURIComponent(pathname.split('/')[4] ?? '');
      const section = url.searchParams.get('section');
      if (failDetail && section === 'memories') {
        return route.fulfill(json({ error: { code: 'internal', message: '暂时无法读取记忆', detail: 'private-upstream-detail' } }, 503));
      }
      if (!store.some((row) => row.subject_id === subjectId)) return route.fulfill(json({
        error: { code: 'not_found', message: '身份不存在' },
      }, 404));
      const isSelf = subjectId === 'subj_0000';
      const cursor = url.searchParams.get('cursor');
      if (section === 'accounts') {
        /*
         * 真实后端按 `subject_group` 返回**整组**账号：目标自己的 + 已并入它的
         * 那些身份的。模拟接口早先只回自己那一行，于是"详情里有几个账号"这件事
         * 在测试里永远看不到并入的部分——徽标与详情的一致性就没法验。
         */
        const groupIds = new Set<string>([subjectId]);
        for (const row of store) {
          if (row.merged_into === subjectId) groupIds.add(row.subject_id);
        }
        const items = store
          .filter((row) => groupIds.has(row.subject_id))
          .flatMap((row) => row.accounts.map((account) => ({ ...account, subject_id: row.subject_id })));
        return route.fulfill(json({ section, access: 'full', items, next_cursor: null }));
      }
      if (section === 'interactions') {
        const items = isSelf && !options.emptyInteractions
          ? [{ event_id: 'event-a', kind: 'warmth', origin: 'user_statement', occurred_at: '2026-01-01T00:00:00Z' }]
          : [];
        return route.fulfill(json({ section, access: isSelf ? 'full' : 'restricted', items, next_cursor: null }));
      }
      const items = isSelf
        ? [{ memory_id: cursor ? 'memory-b' : 'memory-a', text: cursor ? '第二条记忆' : '第一条记忆', kind: 'assertion', visibility: 'subject_private', created_at: null, valid_until: null }]
        : [{ memory_id: 'memory-public', text: '第二个人的公开记忆', kind: 'assertion', visibility: 'public', created_at: null, valid_until: null }];
      return route.fulfill(json({ section, access: isSelf ? 'full' : 'public',
        subject_name: store.find((row) => row.subject_id === subjectId)?.display_name,
        items, next_cursor: isSelf && !cursor ? 'next' : null }));
    }
    if (pathname.startsWith('/v1/accounts/subjects/') && pathname.endsWith('/impact') && method === 'GET') {
      const sourceId = decodeURIComponent(pathname.split('/')[4] ?? '');
      const source = store.find(row => row.subject_id === sourceId)!;
      const split = !url.searchParams.has('target_id');
      const target = store.find(row => row.subject_id === (url.searchParams.get('target_id') ?? source.merged_into))!;
      calls.push({ path: pathname, query: Object.fromEntries(url.searchParams) });
      return route.fulfill(json({
        source_accounts: source.accounts.map(a => [a.account_id, a.proof, a.revoked]),
        target_accounts: target.accounts.map(a => [a.account_id, a.proof, a.revoked]),
        source_id: sourceId, target_id: target.subject_id, source_name: source.display_name,
        target_name: target.display_name, action: split ? 'split' : 'merge',
        people: 1, accounts: source.accounts.length, pending: 1, directions: 2, windows: 3, logins: 1,
        revoked_paths: split ? 1 : 0, restored_memories: split ? 7 : 0, revision: sourceId + '-' + target.subject_id,
      }));
    }
    if (pathname === '/v1/accounts/subjects/merge' && method === 'POST') {
      const body = JSON.parse(route.request().postData() ?? '{}') as {
        source_id: string;
        target_id: string;
      };
      const source = store.find((row) => row.subject_id === body.source_id);
      expect(route.request().headers()['if-match']).toBe('"' + body.source_id + '-' + body.target_id + '"');
      if (source) source.merged_into = body.target_id;
      return route.fulfill(json({ source_id: body.source_id, target_id: body.target_id, moved: 0 }));
    }
    if (/^\/v1\/accounts\/subjects\/[^/]+$/.test(pathname) && method === 'PATCH') {
      const subjectId = decodeURIComponent(pathname.split('/')[4] ?? '');
      const subject = store.find((row) => row.subject_id === subjectId);
      if (!subject || subject.merged_into) {
        return route.fulfill(json({ error: { code: 'conflict', message: '请选择合并后的自然人' } }, 409));
      }
      const body = route.request().postDataJSON() as { display_name: string };
      subject.display_name = body.display_name;
      return route.fulfill(json({ subject_id: subjectId, display_name: subject.display_name }));
    }
    if (/^\/v1\/accounts\/subjects\/[^/]+\/unmerge$/.test(pathname) && method === 'POST') {
      const sourceId = decodeURIComponent(pathname.split('/')[4] ?? '');
      const source = store.find((row) => row.subject_id === sourceId);
      const was = source?.merged_into ?? null;
      expect(route.request().headers()['if-match']).toBe('"' + sourceId + '-' + was + '"');
      if (source) source.merged_into = null;
      return route.fulfill(
        json({ source_id: sourceId, was_merged_into: was, restored_memories: 7 }),
      );
    }
    if (pathname.startsWith('/v1/')) {
      return route.fulfill(json({ error: { code: 'not_found', message: pathname } }, 404));
    }
    return route.continue();
  });

  await page.goto(`${baseUrl}/relationships`, { waitUntil: 'domcontentloaded' });
  const settled = options.expectEmpty
    ? page.getByTestId('subjects-empty')
    : page.locator('[data-testid="subject-card"]').first();
  await settled.waitFor();
  return { page, calls, allowDetails: () => { failDetail = false; } };
}

function json(body: unknown, status = 200): { status: number; contentType: string; body: string } {
  return { status, contentType: 'application/json', body: JSON.stringify(body) };
}

async function domStats(page: Page): Promise<{
  elements: number;
  options: number;
  selects: number;
  cards: number;
}> {
  return page.evaluate(() => ({
    elements: document.querySelectorAll('*').length,
    options: document.querySelectorAll('option').length,
    selects: document.querySelectorAll('select').length,
    cards: document.querySelectorAll('[data-testid="subject-card"]').length,
  }));
}

interface Widths {
  client: number;
  scroll: number;
}

async function assertNoHorizontalOverflow(page: Page, label: string): Promise<void> {
  const widths = await page.evaluate(() => {
    const measure = (element: Element | null): { client: number; scroll: number } => {
      if (!element) return { client: 0, scroll: 0 };
      const box = element as HTMLElement;
      return { client: box.clientWidth, scroll: box.scrollWidth };
    };
    return {
      documentElement: measure(document.documentElement),
      body: measure(document.body),
      page: measure(document.querySelector('.app-main .page')),
      editingCard: measure(document.querySelector('.account-card--editing')),
    };
  });
  const parts = Object.entries(widths).map(([key, value]) => `${key} ${value.scroll}/${value.client}`);
  console.info(`[identity.browser] ${label}: ${parts.join(', ')}`);
  const doc = widths.documentElement as Widths;
  expect(doc.scroll, `${label} documentElement 横向溢出`).toBeLessThanOrEqual(doc.client);
  const body = widths.body as Widths;
  expect(body.scroll, `${label} body 横向溢出`).toBeLessThanOrEqual(body.client);
}

/* ------------------------------------------------------------ 断言 */

// 每个用例都起一次真 Chromium + 真 Vite 模块加载 + 多轮交互（默认 5s 不够）。
const TEST_TIMEOUT = 30_000;

describe('关系页：不再卡死（真浏览器）', () => {
  it('按需展开详情、独立翻页并切换不同人的内容', async (ctx) => {
    if (skip(ctx)) return;
    resetStore();
    store[0]!.accounts[0]!.group_records = [{ group_id: 'orchard', number: '95556', window_id: 'here' }];
    const { page, calls } = await openRelations({ width: 1440, height: 900 });
    const detailSections = () => [...new Set(calls
      .filter((call) => call.path.endsWith('/details'))
      .map((call) => call.query.section))];
    await page.getByTestId('dossier-tab-accounts').click();
    const detail = page.getByTestId('subject-detail');
    await expect.poll(() => detail.getByLabel('关联账号').locator('.identity-detail__row').count()).toBe(2);
    expect(detailSections()).toEqual(['accounts']);
    const shortcut = detail.getByRole('link', { name: '查看在群 95556 的发言' });
    expect(await shortcut.getAttribute('href')).toBe('/s/here?group=orchard&speaker=acc_0000_0');

    await page.getByTestId('dossier-tab-events').click();
    await expect.poll(() => detail.innerText()).toContain('温暖的互动');
    expect(detailSections()).toEqual(['accounts', 'interactions']);

    await page.getByTestId('dossier-tab-memories').click();
    await expect.poll(() => detail.innerText()).toContain('第一条记忆');
    expect(detailSections()).toEqual(['accounts', 'interactions', 'memories']);
    await detail.getByRole('button', { name: '加载更多记忆' }).click();
    await expect.poll(async () => detail.innerText()).toContain('第二条记忆');
    expect(calls.at(-1)?.query.cursor).toBe('next');

    await page.getByTestId('detail-open').nth(1).click();
    await expect.poll(async () => detail.innerText()).toContain('第二个人的公开记忆');
    expect(await detail.innerText()).toContain('仅显示公开记忆');
    expect(await detail.innerText()).not.toContain('第一条记忆');
    await page.getByTestId('dossier-tab-events').click();
    await expect.poll(() => detail.innerText()).toContain('仅本人可查看关系事件');
    expect(await page.getByTestId('subject-detail').count()).toBe(1);
  }, TEST_TIMEOUT);

  it('列表用「有未验证」扫读，详情按证明状态区分已证明 / 待验证 / 状态未知', async (ctx) => {
    if (skip(ctx)) return;
    const subject = SUBJECTS[0];
    const template = subject?.accounts[0];
    if (!subject || !template) throw new Error('缺少测试账号');
    const proofs = ['admin', 'proven', 'pending', 'unknown'];
    resetStore([{
      ...subject,
      accounts: proofs.map((proof) => ({
        ...template,
        account_id: `account-${proof}`,
        external_account_id: `account-${proof}`,
        proof,
      })),
    }]);
    const { page } = await openRelations({ width: 1440, height: 900 });
    const card = page.getByTestId('subject-card').first();

    // 列表层：只给一个"有未验证"的扫读徽标，不逐条铺 ID 与证明
    expect(await card.getByTestId('unverified-badge').count()).toBe(1);
    expect(await card.innerText()).not.toContain('account-pending');

    await card.getByTestId('detail-open').click();
    await page.getByTestId('dossier-tab-accounts').click();
    const detail = page.getByTestId('subject-detail');
    await expect.poll(async () => detail.getByLabel('关联账号').locator('.identity-detail__row').count()).toBe(4);

    const expected: Array<[string, string, string]> = [
      ['admin', '已证明', 'badge badge--ok'],
      ['proven', '已证明', 'badge badge--ok'],
      ['pending', '待验证', 'badge badge--warn'],
      ['unknown', '状态未知', 'badge badge--muted'],
    ];
    for (const [proof, label, cls] of expected) {
      const row = detail.getByLabel('关联账号').locator('.identity-detail__row').filter({ hasText: `account-${proof}` });
      expect(await row.innerText()).toContain(label);
      // 三档必须**在样式上**可分：同一个灰徽章等于把"未知"说成"还在等"。
      expect(await row.locator(`.${cls.replaceAll(' ', '.')}`).count()).toBe(1);
    }
    // 详情里给出"未验证意味着什么"，而不是只贴标签
    expect(await detail.innerText()).toContain('个账号还没有验证');
  }, TEST_TIMEOUT);

  it('没有关系事件时说明统计范围和空态', async (ctx) => {
    if (skip(ctx)) return;
    resetStore();
    const { page } = await openRelations({ width: 1440, height: 900 }, { emptyInteractions: true });
    await page.getByTestId('dossier-tab-events').click();
    const section = page.getByTestId('subject-detail').getByLabel('近期关系事件');
    await expect.poll(async () => section.innerText()).toContain('暂无可显示的关系事件');
    expect(await section.innerText()).toContain('可追溯到本人未撤回私聊的关系事件');
  }, TEST_TIMEOUT);

  it('个人档案 → 相关记忆按 ID 而非同名正文；换页、刷新、清除后可后退', async (ctx) => {
    if (skip(ctx)) return;
    resetStore(SUBJECTS.slice(0, 2).map((person) => ({ ...person, display_name: '同名' })));
    const { page, calls } = await openRelations({ width: 375, height: 812 });
    const unfiltered: string[] = [];
    page.on('request', (request) => {
      if (new URL(request.url()).pathname === '/v1/memory') unfiltered.push(request.url());
    });
    await page.getByTestId('detail-open').first().click();
    await page.getByTestId('dossier-tab-profile').click();
    await page.getByRole('button', { name: '查看相关记忆' }).click();
    const heading = page.getByRole('heading', { name: /自然人筛选：同名/ });
    await heading.waitFor();
    expect(new URL(page.url()).searchParams.get('subject')).toBe('subj_0000');
    expect(new URL(page.url()).searchParams.has('q')).toBe(false);
    await page.getByRole('button', { name: '加载更多记忆' }).click();
    await page.getByText('第二条记忆', { exact: true }).waitFor();
    expect(calls.some((c) => c.path.endsWith('/subj_0000/details') && c.query.cursor === 'next')).toBe(true);
    await page.reload();
    await page.getByText('第一条记忆', { exact: true }).waitFor();
    expect(await page.getByText('第二个人的公开记忆').count()).toBe(0);
    await page.getByRole('button', { name: '刷新相关记忆' }).click();
    await heading.waitFor();
    expect(unfiltered).toEqual([]);
    await page.getByRole('button', { name: '清除自然人筛选' }).click();
    await expect.poll(() => unfiltered.length).toBeGreaterThan(0);
    expect(new URL(page.url()).searchParams.has('subject')).toBe(false);
    await page.goBack();
    await heading.waitFor();
  }, TEST_TIMEOUT);

  it('未知、空白、重复的自然人 ID 不回退到全部记忆', async (ctx) => {
    if (skip(ctx)) return;
    resetStore();
    const { page } = await openRelations({ width: 1440, height: 900 });
    const paths: string[] = [];
    page.on('request', (request) => { paths.push(new URL(request.url()).pathname); });
    for (const query of ['subject=', 'subject=subj_0000&subject=subj_0001']) {
      await page.goto(`${baseUrl}/memory?tab=list&${query}`);
      await page.getByText('无效的自然人筛选。', { exact: false }).last().waitFor();
    }
    await page.goto(`${baseUrl}/memory?tab=list&subject=missing`);
    await page.getByRole('button', { name: '重试', exact: true }).waitFor();
    expect(paths).toContain('/v1/accounts/subjects/missing/details');
    expect(paths).not.toContain('/v1/memory');
    expect(await page.getByText('第一条记忆', { exact: true }).count()).toBe(0);
  }, TEST_TIMEOUT);

  it('详情某一部分失败时保留其他部分并可重试', async (ctx) => {
    if (skip(ctx)) return;
    resetStore();
    const { page, allowDetails } = await openRelations({ width: 1440, height: 900 }, { failDetail: true });
    const detail = page.getByTestId('subject-detail');
    await page.getByTestId('dossier-tab-memories').click();
    await expect.poll(() => detail.innerText()).toContain('暂时无法读取记忆');
    expect(await detail.innerText()).not.toContain('private-upstream-detail');
    await page.getByTestId('dossier-tab-events').click();
    await expect.poll(() => detail.innerText()).toContain('温暖的互动');
    await page.getByTestId('dossier-tab-memories').click();
    expect(await detail.innerText()).toContain('暂时无法读取记忆');
    allowDetails();
    await detail.getByRole('button', { name: '重试' }).click();
    await expect.poll(async () => detail.innerText()).toContain('第一条记忆');
  }, TEST_TIMEOUT);

  for (const width of [375, 1440]) {
    it(`${width} 宽度下展开详情不会横向溢出`, async (ctx) => {
      if (skip(ctx)) return;
      resetStore();
      const { page } = await openRelations({ width, height: 900 });
      if (width === 375) await page.getByTestId('detail-open').first().click();
      await page.getByTestId('dossier-tab-memories').click();
      await expect.poll(async () => page.getByTestId('subject-detail').innerText()).toContain('第一条记忆');
      await assertNoHorizontalOverflow(page, `${width} 详情`);
    }, TEST_TIMEOUT);
  }

  it('首屏只渲染一页，整页没有 <option> / <select>，元素数在预算内', async (ctx) => {
    if (skip(ctx)) return;
    resetStore();
    const { page, calls } = await openRelations({ width: 1440, height: 900 });

    // 1. 接口只取一页：不带 offset 的首次请求，limit=50
    const first = calls[0];
    expect(first, '首屏没有请求关系接口').toBeDefined();
    expect(first?.path).toBe('/v1/accounts/subjects');
    expect(first?.query.limit).toBe(String(PAGE_SIZE));

    // 2. 卡片数 = 一页（2000 条里的 50 条），不是 2000
    const stats = await domStats(page);
    console.info(`[identity.browser] 2000 条关系 → 首屏 DOM ${stats.elements} 元素`);
    expect(stats.cards).toBe(PAGE_SIZE);
    /*
     * 预算按**这一版**的行结构重算，不是从旧数字抄来的。
     *
     * 每行新增的平台徽标（平台名 + 计数各一个元素）与三个按钮，
     * 都是图六要求的信息（平台扫读、操作目标可见）——预算要跟着需求走，
     * 但不能取消：它防的是"每条候选都渲染进首屏"这一类回归。
     */
    expect(stats.elements).toBeLessThan(1400);

    // 3. **核心断言**：一个 <option> / <select> 都没有
    expect(stats.options).toBe(0);
    expect(stats.selects).toBe(0);

    // 4. 双栏工作台：左侧每一行都能点开档案，右侧当前选中自然人有「合并…」入口
    expect(await page.getByTestId('detail-open').count()).toBe(PAGE_SIZE);
    expect(await page.getByTestId('subject-dossier').getByTestId('merge-open').count()).toBe(1);
  }, TEST_TIMEOUT);

  it('合并面板一次只开一个；取消后回到零个弹层，并回到原记录', async (ctx) => {
    if (skip(ctx)) return;
    resetStore();
    const { page } = await openRelations({ width: 1440, height: 900 });

    const rows = page.getByTestId('subject-card');
    await rows.nth(0).getByTestId('detail-open').click();
    await page.getByTestId('subject-dossier').getByTestId('merge-open').click();
    await page.getByTestId('merge-confirm').waitFor();
    expect(await page.getByTestId('merge-confirm').count()).toBe(1);

    // 关掉第一张，换第二个人：仍然只有一个面板，而且标题里是第二个人
    await page.getByTestId('merge-confirm').getByRole('button', { name: '取消' }).click();
    await expect.poll(async () => page.getByTestId('merge-confirm').count()).toBe(0);
    await rows.nth(1).getByTestId('detail-open').click();
    await page.getByTestId('subject-dossier').getByTestId('merge-open').click();
    await page.getByTestId('merge-confirm').waitFor();
    expect(await page.getByTestId('merge-confirm').count()).toBe(1);

    await page.getByTestId('merge-confirm').getByRole('button', { name: '取消' }).click();
    await expect.poll(async () => page.getByTestId('merge-confirm').count()).toBe(0);

    // 取消不改数据：没有任何卡片被并进去
    expect(await page.getByTestId('merged-badge').count()).toBe(0);
    // 取消后仍能定位到原记录（它在页面上且可见）
    const second = page.getByTestId('subject-card').nth(1);
    expect(await second.isVisible()).toBe(true);
  }, TEST_TIMEOUT);

  it('合并确认同时展示源、目标与双方账号，合并后目标可直接改名，拆开还原', async (ctx) => {
    if (skip(ctx)) return;
    resetStore();
    const { page } = await openRelations({ width: 1440, height: 900 });

    const sourceCard = page.getByTestId('subject-card').first();
    const sourceName = (await sourceCard.getByTestId('person-name').innerText()).trim();
    await sourceCard.getByTestId('detail-open').click();
    await page.getByTestId('subject-dossier').getByTestId('merge-open').click();

    const dialog = page.getByTestId('merge-confirm');
    await dialog.waitFor();

    // 源在面板里就是刚才点的那个人
    expect(await dialog.getByTestId('merge-confirm-source').innerText()).toContain(sourceName);

    // 选目标：面板里的候选是按钮，不是 <select>
    const targetOption = dialog.getByTestId('merge-candidate').nth(1);
    const targetName = (await targetOption.locator('.merge-candidates__name').innerText()).trim();
    await targetOption.click();

    // 目标一侧接着就是它的账号：确认依据是账号，不是名字
    const targetParty = dialog.getByTestId('merge-confirm-target');
    await expect.poll(async () => targetParty.innerText()).toContain(targetName);
    const targetIds = await targetParty.locator('.merge-dialog__id').allInnerTexts();
    expect(targetIds.length).toBeGreaterThan(0);
    // 确认面板里是**完整**外部 ID（列表上的缩写在这里不够核对）
    for (const id of targetIds) expect(id).toMatch(/^\d+$/);

    await dialog.getByTestId('merge-confirm-ok').click();
    await page.getByTestId('identity-message').waitFor();
    expect(await page.getByTestId('identity-message').innerText()).toContain('已把');

    // 刷新（= 用户按 F5）：指针在库里，页面重新读出来仍是同一个人
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.locator('[data-testid="subject-card"]').first().waitFor();
    const mergedTarget = page
      .getByTestId('subject-card')
      .filter({ hasText: targetName })
      .first();
    await mergedTarget.waitFor();
    /*
     * 合并后：目标那一行显示「已并入 N 个号」（数量来自服务端），
     * 被并入的记录在「已并入」那一段里自己占一行、写着并入了谁。
     *
     * 不把成员折进目标行是有意的：成员可能在别的页，折进去会让"整页浏览"
     * 与"搜索只命中目标"两种情形显示成两样。
     */
    expect(await mergedTarget.getByTestId('merged-members-badge').count()).toBe(1);
    const mergedSection = page.getByLabel('已并入的身份');
    await mergedSection.waitFor();
    const mergedRow = mergedSection.getByTestId('subject-card').first();
    expect(await mergedRow.getByTestId('merged-badge').innerText()).toContain(targetName);
    expect(await mergedRow.innerText()).toContain(sourceName);
    await mergedRow.getByTestId('detail-open').click();
    expect(await page.getByTestId('subject-dossier').getByTestId('unmerge-button').count()).toBe(1);

    // 合并后的目标自然人可以直接改名
    await mergedTarget.getByTestId('detail-open').click();
    await page.getByTestId('subject-dossier').getByTestId('rename-open').click();
    const renameDialog = page.getByTestId('rename-dialog');
    await renameDialog.waitFor();
    await renameDialog.getByTestId('rename-input').fill('两个账号的共同姓名');
    await renameDialog.getByTestId('rename-save').click();
    // 改名后：目标行（独立的人）出现新姓名。用 person-list 限定，避免命中
    // 「已并入」那一段里写着同一目标姓名的成员行。
    const renamedTarget = page.getByTestId('person-list')
      .getByTestId('subject-card')
      .filter({ hasText: '两个账号的共同姓名' })
      .first();
    await renamedTarget.waitFor();
    expect(await renamedTarget.getByTestId('person-name').innerText()).toBe('两个账号的共同姓名');

    // 拆开还原：源从「已并入」那一段消失，重新成为独立的人
    await mergedRow.getByTestId('detail-open').click();
    await page.getByTestId('subject-dossier').getByTestId('unmerge-button').click();
    const splitImpact = dialog.getByTestId('subject-change-impact');
    expect(await splitImpact.innerText()).toContain('7 条记忆');
    expect(await splitImpact.innerText()).toContain('解除 1 条接收路径的证明');
    await dialog.getByRole('button', { name: '确认拆开' }).click();
    await page.getByTestId('identity-message').waitFor();
    expect(await page.getByTestId('identity-message').innerText()).toContain('已拆开');
    await expect.poll(async () => page.getByTestId('merged-badge').count()).toBe(0);
    await page.getByTestId('person-list').getByTestId('subject-card')
      .filter({ hasText: sourceName }).first().waitFor();
  }, TEST_TIMEOUT);

  it('「加载更多」按 offset 续页，到底显示「没有更多了」', async (ctx) => {
    if (skip(ctx)) return;
    // 用 120 条：两页多一点，翻到底只要 3 次点击
    resetStore(SUBJECTS.slice(0, 120));
    const { page, calls } = await openRelations({ width: 1440, height: 900 });

    expect(await page.locator('[data-testid="subject-card"]').count()).toBe(PAGE_SIZE);
    expect(await page.getByTestId('no-more').count()).toBe(0);

    await page.getByTestId('load-more').click();
    await expect.poll(async () => page.locator('[data-testid="subject-card"]').count()).toBe(100);
    expect(calls.at(-1)?.query.offset).toBe(String(PAGE_SIZE));

    await page.getByTestId('load-more').click();
    await expect.poll(async () => page.locator('[data-testid="subject-card"]').count()).toBe(120);

    // 到底：按钮消失，换成"没有更多了"
    await page.getByTestId('no-more').waitFor();
    expect(await page.getByTestId('load-more').count()).toBe(0);
    expect(await page.getByTestId('subjects-count').innerText()).toContain('120 人');

    const stats = await domStats(page);
    expect(stats.options).toBe(0);
    console.info(`[identity.browser] 120 人翻到底：${stats.elements} 元素`);
  }, TEST_TIMEOUT);

  it('搜索走服务端 q，能搜到首屏没加载的人', async (ctx) => {
    if (skip(ctx)) return;
    resetStore();
    const { page, calls } = await openRelations({ width: 1440, height: 900 });

    // subj_0199 在第 4 页，首屏根本取不到它
    await page.getByTestId('subjects-search').fill('subj_0199');
    await page.getByTestId('subjects-search').press('Enter');

    await expect.poll(async () => page.locator('[data-testid="subject-card"]').count()).toBe(1);
    const last = calls.filter((call) => call.path === '/v1/accounts/subjects').at(-1);
    expect(last?.query.q).toBe('subj_0199');
    expect(last?.query.offset).toBe('0');
    expect(await page.getByTestId('subjects-count').innerText()).toContain('1 人');
    // 搜到的是那个人本身，而不是"当前页里碰巧含这几个字的"
    expect(await page.locator('[data-testid="subject-card"]').first().getAttribute('data-subject-id'))
      .toBe('subj_0199');
  }, TEST_TIMEOUT);

  it('合并候选跨分页：目标不在首屏，也能搜到并选上', async (ctx) => {
    if (skip(ctx)) return;
    resetStore();
    const { page, calls } = await openRelations({ width: 1440, height: 900 });

    await page.getByTestId('merge-open').first().click();
    const dialog = page.getByTestId('merge-confirm');
    await dialog.waitFor();

    // 首屏候选里不该有第 4 页的人
    const beforeIds = await dialog.getByTestId('merge-candidate').count();
    expect(beforeIds).toBeLessThanOrEqual(PAGE_SIZE);

    await dialog.getByTestId('merge-candidate-search').fill('subj_0199');
    await expect.poll(async () => dialog.getByTestId('merge-candidate').count()).toBe(1);

    // 这一次搜索是**跨全部人**的服务端查询，不是本地过滤
    const searchCalls = calls.filter((call) => call.path === '/v1/accounts/subjects' && call.query.q === 'subj_0199');
    expect(searchCalls.length).toBeGreaterThan(0);
    expect(await dialog.getByTestId('merge-candidates-count').innerText()).toContain('共 1 人');

    await dialog.getByTestId('merge-candidate').first().click();
    // 目标一侧显示**姓名 + 账号**（subj_0199 是第 200 个人：30000000 + 199*10 = 30001990）
    const targetPartyText = async () => dialog.getByTestId('merge-confirm-target').innerText();
    await expect.poll(targetPartyText).toContain('诊断用户0199');
    expect(await targetPartyText()).toContain('30001990');
    await expect.poll(() => dialog.getByTestId('merge-confirm-ok').isEnabled()).toBe(true);
  }, TEST_TIMEOUT);

  it('同名的人用平台与账号区分，不靠名字', async (ctx) => {
    if (skip(ctx)) return;
    const template = SUBJECTS[0];
    if (!template) throw new Error('缺少测试数据');
    // 两个人同名「小明」，挂在不同平台的不同账号上
    const twins = [
      {
        ...template,
        subject_id: 'twin_a',
        display_name: '小明',
        accounts: [{
          account_id: 'twin_a_1',
          connector_instance: 'napcat-2',
          external_account_id: '11000001',
          proof: 'proven',
          revoked: false,
        }],
      },
      {
        ...template,
        subject_id: 'twin_b',
        display_name: '小明',
        accounts: [{
          account_id: 'twin_b_1',
          connector_instance: 'onebot-default',
          external_account_id: '22000002',
          proof: 'pending',
          revoked: false,
        }],
      },
    ];
    resetStore(twins);
    const { page } = await openRelations({ width: 1440, height: 900 });

    const cards = page.getByTestId('subject-card');
    expect(await cards.count()).toBe(2);
    // 两个名字一样
    expect(await cards.nth(0).getByTestId('person-name').innerText()).toBe('小明');
    expect(await cards.nth(1).getByTestId('person-name').innerText()).toBe('小明');

    // 但扫读信息不同：平台徽标 + 同名区分提示
    const firstText = await cards.nth(0).getByTestId('person-platforms').innerText();
    const secondText = await cards.nth(1).getByTestId('person-platforms').innerText();
    expect(firstText).toContain('napcat');
    expect(secondText).toContain('onebot');
    expect(await cards.nth(0).getByTestId('same-name-hint').innerText()).toContain('…0001');
    expect(await cards.nth(1).getByTestId('same-name-hint').innerText()).toContain('…0002');

    // 合并确认里也一样能分开
    await cards.nth(0).getByTestId('detail-open').click();
    await page.getByTestId('subject-dossier').getByTestId('merge-open').click();
    const dialog = page.getByTestId('merge-confirm');
    await dialog.waitFor();
    const option = dialog.getByTestId('merge-candidate').first();
    expect(await option.innerText()).toContain('onebot');
    await option.click();
    expect(await dialog.getByTestId('merge-confirm-target').innerText()).toContain('22000002');
  }, TEST_TIMEOUT);

  it('一个被并入的身份挂两个账号时，列表说清身份数与账号数', async (ctx) => {
    if (skip(ctx)) return;
    /*
     * 验收抓到的真实矛盾：一个被并入的身份挂了两个号时，徽标写「已并入 1 个号」，
     * 详情里却列出两个账号。数字没错（数的是**身份**），错的是把它说成了"号"。
     *
     * 这条同时验证两种形状，因为只报单一数字的实现无法同时满足它们：
     * - 情形 A：1 个身份、2 个账号 → 徽标必须两个数都写出来；
     * - 情形 B：2 个身份、2 个账号 → 徽标只写身份数（账号数相等时重复无益）。
     */
    const template = SUBJECTS[0];
    if (!template) throw new Error('缺少测试数据');
    const account = (id: string, external: string) => ({
      account_id: id,
      connector_instance: 'napcat-2',
      external_account_id: external,
      proof: 'proven',
      revoked: false,
    });

    // 情形 A：保留者 + 一个挂两个号的被并入身份
    resetStore([
      {
        ...template,
        subject_id: 'keeper_a',
        display_name: '保留者甲',
        merged_into: null,
        accounts: [account('keeper_a_1', '11110001')],
      },
      {
        ...template,
        subject_id: 'member_a',
        display_name: '并入者甲',
        merged_into: 'keeper_a',
        accounts: [account('member_a_1', '22220001'), account('member_a_2', '22220002')],
      },
    ]);
    {
      const { page } = await openRelations({ width: 1440, height: 900 });
      const keeper = page.locator('[data-testid="subject-card"][data-subject-id="keeper_a"]');
      await keeper.waitFor();
      const badge = (await keeper.getByTestId('merged-members-badge').innerText()).trim();
      expect(badge).toContain('1 个身份');
      expect(badge).toContain('2 个账号');
      // 详情里确实是两个账号——徽标的数字必须和它一致，而不是各说各的
      await keeper.getByTestId('detail-open').click();
      await page.getByTestId('dossier-tab-accounts').click();
      const detail = page.getByTestId('subject-detail');
      await expect.poll(async () => detail.getByLabel('关联账号').locator('.identity-detail__row').count())
        .toBe(3);
      // 关掉页面（每个用例一个新 context）
      await page.close();
    }

    // 情形 B：两个被并入的身份，各挂一个号（账号数 = 身份数）
    resetStore([
      {
        ...template,
        subject_id: 'keeper_b',
        display_name: '保留者乙',
        merged_into: null,
        accounts: [account('keeper_b_1', '33330001')],
      },
      {
        ...template,
        subject_id: 'member_b1',
        display_name: '并入者乙一',
        merged_into: 'keeper_b',
        accounts: [account('member_b1_1', '44440001')],
      },
      {
        ...template,
        subject_id: 'member_b2',
        display_name: '并入者乙二',
        merged_into: 'keeper_b',
        accounts: [account('member_b2_1', '44440002')],
      },
    ]);
    {
      const { page } = await openRelations({ width: 1440, height: 900 });
      const keeper = page.locator('[data-testid="subject-card"][data-subject-id="keeper_b"]');
      await keeper.waitFor();
      const badge = (await keeper.getByTestId('merged-members-badge').innerText()).trim();
      expect(badge).toContain('2 个身份');
      // 两个数相等时不重复写账号数
      expect(badge).not.toContain('个账号');
      await page.close();
    }
  }, TEST_TIMEOUT);

  it('关闭弹层后回到原来的记录：滚动可见，且焦点落回那一行', async (ctx) => {
    if (skip(ctx)) return;
    /*
     * 这条钉住"回到原记录"的**可观测效果**，而且必须从**远离那一行的地方**关闭。
     *
     * 为什么强调这一点：我第一版测试是点该行自己的「详情」按钮来关详情的，
     * 而那个按钮本来就在那一行里——焦点天然就在行内，于是**任何实现**都能
     * 通过（把 `focus()` 退回成对 div 的空操作，测试照样绿）。这说明那条断言
     * 测的是点击动作自身的副作用，与 `returnTo` 无关。
     *
     * 所以改成：从改名弹层（模态、位于页面顶层）里点取消关闭。此时
     * `document.activeElement` 在弹层内部，关闭后浏览器会把它清回 body——
     * 焦点**必须**由 `returnTo` 逻辑重新带回原记录所在的行，否则这条会红。
     */
    resetStore();
    const { page } = await openRelations({ width: 1440, height: 700 });

    const card = page.getByTestId('subject-card').nth(20);
    await card.scrollIntoViewIfNeeded();
    const subjectId = await card.getAttribute('data-subject-id');
    expect(subjectId).toBeTruthy();

    // 选中该行并打开改名弹层，再从弹层里取消
    await card.getByTestId('detail-open').click();
    await page.getByTestId('subject-dossier').getByTestId('rename-open').click();
    const dialog = page.getByTestId('rename-dialog');
    await dialog.waitFor();
    // 关闭前焦点在弹层内部（不是在列表行里）——这是这条测试的前提
    const beforeFocus = await page.evaluate(() => {
      const active = document.activeElement;
      return {
        insideDialog: Boolean(active?.closest?.('[data-testid="rename-dialog"]')),
        rowId: active?.closest?.('[data-subject-id]')?.getAttribute('data-subject-id') ?? null,
      };
    });
    expect(beforeFocus.insideDialog, '焦点应当已经在弹层内部').toBe(true);
    expect(beforeFocus.rowId, '关闭前焦点不应已经在原记录行里').toBeNull();

    await dialog.getByRole('button', { name: '取消' }).click();
    await expect.poll(async () => page.getByTestId('rename-dialog').count()).toBe(0);

    await expect.poll(() => page.evaluate((id) => {
      const active = document.activeElement;
      const row = active?.closest?.('[data-subject-id]') ?? null;
      const target = document.querySelector(`[data-subject-id="${CSS.escape(id as string)}"]`);
      let inView = false;
      if (target) {
        const rect = target.getBoundingClientRect();
        inView = rect.top >= 0 && rect.bottom <= window.innerHeight;
      }
      return {
        rowSubjectId: row?.getAttribute('data-subject-id') ?? null,
        inView,
        tag: active?.tagName ?? null,
      };
    }, subjectId)).toEqual({ inView: true, rowSubjectId: subjectId, tag: 'BUTTON' });
  }, TEST_TIMEOUT);

  it('搜索只命中被并入的记录时，说"目标不在结果里"而不是"找不到目标"', async (ctx) => {
    if (skip(ctx)) return;
    /*
     * 真实里会遇到：合并之后按源的账号搜索，结果里只有源自己——目标在不同
     * 页、或没被这次搜索命中。此时页面**不能**说"找不到目标"（目标存在），
     * 也不能把它悄悄折进某个看着像的行。它要如实说明并保留拆开入口。
     */
    const template = SUBJECTS[0];
    if (!template) throw new Error('缺少测试数据');
    resetStore([
      {
        ...template,
        subject_id: 'target_x',
        display_name: '目标本人',
        merged_into: null,
        accounts: [{
          account_id: 'target_x_1',
          connector_instance: 'napcat-2',
          external_account_id: '77000001',
          proof: 'proven',
          revoked: false,
        }],
      },
      {
        ...template,
        subject_id: 'source_x',
        display_name: '被并入的人',
        // 目标在一次搜索里不一定被返回；这里模拟"服务端只给了源"
        merged_into: 'target_x',
        accounts: [{
          account_id: 'source_x_1',
          connector_instance: 'onebot-default',
          external_account_id: '88000002',
          proof: 'pending',
          revoked: false,
        }],
      },
    ]);
    const { page } = await openRelations({ width: 1440, height: 900 });

    // 搜索只命中源（昵称只在源上）
    await page.getByTestId('subjects-search').fill('被并入的人');
    await page.getByTestId('subjects-search').press('Enter');
    await expect.poll(async () => page.getByTestId('subject-card').count()).toBe(1);

    const orphanSection = page.getByLabel('目标不在本次结果中的并入记录');
    await orphanSection.waitFor();
    const text = await orphanSection.innerText();
    expect(text).toContain('目标这次没有出现在结果里');
    // 不能出现"找不到目标"这种把事情说死的判断
    expect(text).not.toContain('找不到目标');
    // 并入对象仍要照实写出来（id 是核对依据）
    expect(text).toContain('target_x');
    // 拆开与详情都可用：不能因为"没有目标行"就失去操作
    const row = orphanSection.getByTestId('subject-card').first();
    expect(await row.getByTestId('detail-open').count()).toBe(1);
    await row.getByTestId('detail-open').click();
    expect(await page.getByTestId('subject-dossier').getByTestId('unmerge-button').count()).toBe(1);
    expect(await row.getAttribute('data-subject-id')).toBe('source_x');
  }, TEST_TIMEOUT);

  it('空态与「只有 1 条」都不渲染下拉，且只有 1 人时合并面板仍可搜索', async (ctx) => {
    if (skip(ctx)) return;
    resetStore([]);
    const { page } = await openRelations({ width: 1440, height: 900 }, { expectEmpty: true });
    expect(await page.getByTestId('subjects-empty').innerText()).toContain('还没有认识任何人');
    expect(await page.locator('[data-testid="subject-card"]').count()).toBe(0);
    expect(await page.locator('option').count()).toBe(0);

    // 只有一个人：能打开合并面板，里面明确说已加载的人里没有目标
    resetStore(SUBJECTS.slice(0, 1));
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.locator('[data-testid="subject-card"]').first().waitFor();
    expect(await page.getByTestId('subjects-empty').count()).toBe(0);
    expect(await page.locator('option').count()).toBe(0);
    await page.getByTestId('merge-open').click();
    const dialog = page.getByTestId('merge-confirm');
    await dialog.waitFor();
    expect(await dialog.getByTestId('merge-candidates-empty').count()).toBe(1);
    // 没有目标就不能提交
    expect(await dialog.getByTestId('merge-confirm-ok').isDisabled()).toBe(true);
  }, TEST_TIMEOUT);
});

describe('关系页：375 / 1440 不横向溢出', () => {
  for (const width of [375, 1440]) {
    it(`${width}px：只读状态与展开状态都不溢出`, async (ctx) => {
      if (skip(ctx)) return;
      resetStore();
      const { page } = await openRelations({ width, height: 900 });

      await assertNoHorizontalOverflow(page, `${width} 只读`);
      // 列表不能被父级 flex 压缩后用 overflow:hidden 裁掉后续行。
      // scrollIntoView 会滚动 hidden 容器，单独做命中测试检测不到这种裁切。
      const listSizes = await page.locator('.identity-list').evaluateAll((lists) =>
        lists.map((list) => ({ visible: list.clientHeight, content: list.scrollHeight })),
      );
      expect(listSizes.length).toBeGreaterThan(0);
      for (const size of listSizes) {
        expect(size.content, `${width}px 人员列表不能被纵向裁切`).toBeLessThanOrEqual(size.visible + 1);
      }
      const lastCard = page.getByTestId('subject-card').last();
      await lastCard.scrollIntoViewIfNeeded();
      const reachable = await lastCard.evaluate((element) => {
        const rect = element.getBoundingClientRect();
        const centerX = rect.left + rect.width / 2;
        const centerY = rect.top + rect.height / 2;
        const hit = document.elementFromPoint(centerX, centerY);
        return hit !== null && element.contains(hit);
      });
      expect(reachable).toBe(true);


      // 打开第一张的合并面板：候选是 49 个按钮（含长昵称）+
      // 两块"源/目标 + 完整账号 ID"——最窄视口下最容易撑破的组合。
      if (width === 375) await page.getByTestId('detail-open').first().click();
      await page.getByTestId('merge-open').first().click();
      const dialog = page.getByTestId('merge-confirm');
      await dialog.waitFor();
      await dialog.getByTestId('merge-candidate').first().click();
      await expect.poll(async () => dialog.getByTestId('merge-confirm-target').innerText()).toContain('保留的一方');
      await assertNoHorizontalOverflow(page, `${width} 展开合并`);

      // 面板本身也不能横向溢出（它是独立于 .page 的顶层元素）
      const dialogWidths = await dialog.evaluate((element) => ({
        client: element.clientWidth,
        scroll: element.scrollWidth,
      }));
      console.info(`[identity.browser] ${width} 合并面板: ${dialogWidths.scroll}/${dialogWidths.client}`);
      expect(dialogWidths.scroll, `${width}px 合并面板横向溢出`).toBeLessThanOrEqual(dialogWidths.client + 1);
    }, TEST_TIMEOUT);
  }
});

it('keeps natural-person forms, birthday precision and chat permissions distinct', async (ctx) => {
  if (skip(ctx)) return;
  resetStore();
  const { page } = await openRelations({ width: 1440, height: 900 });
  const profile = {
    subject_id: 'subj_0000', display_name: '主人', revision: 0, generation: 0, auto_organize: true,
    facts_source: null as string | null, facts_editable: true, observed: null,
    facts: { birthday: null as string | null, gender: null as string | null,
      aliases: [] as string[], use_in_private_chat: [] as string[] },
    actor_view: { relationship: '', impression: '', affinity: 0 } as { relationship: string; impression: string; affinity: number } | null,
  };
  const writes: unknown[] = [];
  await page.route('**/v1/accounts/subjects/subj_0000/profile', async (route) => {
    if (route.request().method() === 'PATCH') {
      const body = route.request().postDataJSON() as {
        facts: typeof profile.facts;
      };
      writes.push(body);
      Object.assign(profile, { facts: body.facts,
        facts_source: 'self', revision: profile.revision + 1 });
    }
    return route.fulfill(json(profile));
  });
  await page.getByTestId('dossier-tab-profile').click();
  await page.getByLabel('生日', { exact: true }).fill('02-29');
  await page.getByLabel('性别', { exact: true }).fill('本人自定');
  await page.getByLabel('别名（每行一个）').fill('本人称呼\n小号昵称');
  expect(await page.getByLabel('关系', { exact: true }).count()).toBe(0);
  expect(await page.getByText(/Ling 自动整理|仅用于QQ 私聊/).count()).toBe(0);
  await page.getByText('私聊资料授权').click();
  expect(await page.getByLabel('好感', { exact: true }).count()).toBe(0);
  expect(await page.getByLabel('允许在我的私聊参考生日').isChecked()).toBe(false);
  await page.getByLabel('允许在我的私聊参考生日').check();
  await page.getByRole('button', { name: '保存个人档案' }).click();
  await page.getByText('档案已保存。').waitFor();
  expect(writes).toEqual([{
    revision: 0, generation: 0,
    facts: { birthday: '02-29', gender: '本人自定', aliases: ['本人称呼', '小号昵称'],
      use_in_private_chat: ['birthday'] },
  }]);
  await page.reload();
  await page.getByTestId('dossier-tab-profile').click();
  await expect.poll(() => page.getByLabel('生日', { exact: true }).inputValue()).toBe('02-29');
  await page.getByText('私聊资料授权').click();
  expect(await page.getByLabel('允许在我的私聊参考生日').isChecked()).toBe(true);
  expect(await page.getByLabel('允许在我的私聊参考性别').isChecked()).toBe(false);
  await page.setViewportSize({ width: 390, height: 844 });
  await assertNoHorizontalOverflow(page, '390px 自然人档案');
}, TEST_TIMEOUT);

/* ------------------------------------------------------------ 主观看法 */
const REFLECTIONS = '/v1/relationship/reflections';
const viewScopes: ReflectionScope[] = [
  { scope_id: 'web', subject_id: USER.subject_id, subject_name: '小麦', kind: 'person',
    window_id: 'desk', window_title: '在书房聊天', channel: 'web' },
  { scope_id: 'bot', subject_id: USER.subject_id, subject_name: '小麦', kind: 'person',
    window_id: 'mobile', window_title: '外出时', channel: 'onebot' },
  { scope_id: 'club', subject_id: null, subject_name: '小麦', kind: 'group',
    window_id: 'reading', window_title: '读书会', channel: 'onebot' },
];

function viewData(): RelationshipReflection {
  const quote = { message_id: 'day1', window_id: 'desk', speaker: '小麦',
    text: '读到好玩的段落，我就会抄到本子上。', can_forget: true };
  return {
    scope_id: 'web', can_clear: true,
    current: {
      revision: 'r2', created_at: '2026-12-12T10:12:00Z', reason: 'exchange',
      change: '这次他把摘录拿给我看，我才注意到他是在等合适的时候。',
      nodes: [{ name: '分享的方式', text: '我愿意和他聊些什么。\n我想和他交换最近喜欢的句子。',
        meaning: '我愿意和他聊些什么。', view: '我想和他交换最近喜欢的句子。', children: [
        { name: '读书时', text: '我很熟悉他摘录的习惯。\n还不知道他是否喜欢一起写。',
          view: '我很熟悉他摘录的习惯。', uncertainty: '还不知道他是否喜欢一起写。', children: [] },
      ] }],
      evidence: [
        quote,
        { ...quote, message_id: 'reply', speaker: 'Ling', text: '等你下次翻到那一页。', can_forget: false },
        { ...quote, message_id: 'other', window_id: 'mobile', text: '另一个窗口的内容' },
      ],
    },
    history: [{ revision: 'r1', created_at: '2026-12-10T12:30:00Z', reason: 'reread',
      nodes: [{ name: '初印象', text: '他可能只是随手记两句。', children: [] }],
      evidence: [{ ...quote, message_id: 'earlier', text: '我的摘录本快写完了。' }] }],
  };
}

async function mockViews(page: Page) {
  const state = {
    web: viewData(), scopes: viewScopes,
    writes: [] as string[], reads: [] as string[], writeStatus: 200, readStatus: 200,
  };
  await page.route('**/v1/relationship/reflections**', async (route) => {
    const url = new URL(route.request().url());
    if (route.request().method() !== 'GET') {
      state.writes.push(`${route.request().method()} ${url.pathname}${url.search}`);
      if (state.writeStatus !== 200) return route.fulfill(json({ error: { code: 'conflict' } }, state.writeStatus));
      if (url.pathname.endsWith('/sources/earlier')) state.web.history = [];
      if (url.pathname.endsWith('/web')) state.scopes = state.scopes.filter((item) => item.scope_id !== 'web');
      return route.fulfill(json({ ok: true }));
    }
    state.reads.push(url.pathname);
    if (url.pathname === REFLECTIONS) return route.fulfill(json({ scopes: state.scopes }));
    if (state.readStatus !== 200) return route.fulfill(json({ error: { code: 'forbidden' } }, state.readStatus));
    if (url.pathname === REFLECTIONS + '/web') return route.fulfill(json(state.web));
    const scope = viewScopes.find((item) => url.pathname === REFLECTIONS + '/' + item.scope_id);
    if (!scope) return route.fulfill(json({}, 404));
    const club = scope.kind === 'group';
    return route.fulfill(json({
      scope_id: scope.scope_id, can_clear: false, history: [],
      current: {
        revision: 'r2', created_at: '2026-12-12T09:40:00Z', reason: 'exchange',
        nodes: [{ name: club ? '讨论习惯' : '散步时', text: club ? '大家先聊喜欢的句子。' : '他很少边走边看书。', children: [] }],
        evidence: club ? [{ message_id: 'notice', window_id: scope.window_id, speaker: '主持人',
          text: '我们先分享摘录吧。', can_forget: false }] : [],
      },
    }));
  });
  return state;
}

function pendingView() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

describe('关系页 · Ling 的看法', () => {
  beforeEach(() => resetStore(SUBJECTS.slice(0, 1)));

  for (const width of [1440, 375, 320]) {
    it(`${width} 对照手填起点、后来理解和独立认识，切换会话不复用旧设定`, async (ctx) => {
      if (skip(ctx)) return;
      const { page } = await openRelations({ width, height: 900 });
      page.setDefaultTimeout(5000);
      const state = await mockViews(page);
      const current = state.web.current!;
      const initial = '他以前喜欢自己读，最近还不确定。';
      const now = '我想等他读完这一段，再陪他一起读下去。';
      current.starting_point = {
        relationship: '我们曾一起写校刊。', impression: initial,
        nodes: [{ name: '一起读书', text: now, children: [] }],
        change: '他愿意分享喜欢的句子了。', message_ids: ['day1'],
      };
      if (width === 320) {
        current.nodes = [];
        delete current.change;
      }
      await page.getByRole('tab', { name: 'Ling 的看法' }).click();
      const panel = page.getByRole('tabpanel', { name: 'Ling 的看法' });
      await panel.getByText(now).waitFor();
      expect(await panel.getByText(initial, { exact: false }).count()).toBe(1);
      expect(await panel.getByText('清空当前看法').count()).toBe(1);
      expect(await panel.getByText('单凭相处形成的看法').count()).toBe(width === 320 ? 0 : 1);
      await panel.getByText('查看依据 · 2 条').click();
      expect(await panel.getByText(/对照起点时参考/).count()).toBe(1);
      await assertNoHorizontalOverflow(page, `${width} 起点和后来的看法`);
      if (process.env.LING_RELATIONSHIP_SHOT_DIR) {
        await page.screenshot({ path: `${process.env.LING_RELATIONSHIP_SHOT_DIR}/starting-${width}.png`, fullPage: true });
      }
      await panel.getByLabel('切换修订版本').selectOption('r1');
      await panel.getByText('初印象').waitFor();
      expect(await panel.getByText(initial, { exact: false }).count()).toBe(0);
      await panel.getByRole('button', { name: /小麦.*群聊/ }).click();
      await panel.getByText('大家先聊喜欢的句子。').waitFor();
      expect(await panel.getByText(now).count()).toBe(0);
    }, TEST_TIMEOUT);

    it(`${width} 同名人群分开、按会话和修订查看层级与原话`, async (ctx) => {
      if (skip(ctx)) return;
      const { page } = await openRelations({ width, height: width === 375 ? 812 : 900 });
      const state = await mockViews(page);
      await page.getByRole('tab', { name: 'Ling 的看法' }).click();
      const panel = page.getByRole('tabpanel', { name: 'Ling 的看法' });
      await panel.getByText('分享的方式').waitFor();
      expect(new URL(page.url()).searchParams.get('tab')).toBe('views');
      expect([...new Set(state.reads)]).toEqual([REFLECTIONS, REFLECTIONS + '/web']);
      expect(await panel.locator('li li').innerText()).toContain('读书时');
      expect(await panel.getByText('我想和他交换最近喜欢的句子。', { exact: true }).count()).toBe(1);
      expect(await panel.getByText('我愿意和他聊些什么。').count()).toBe(1);
      expect(await panel.getByText('还不知道他是否喜欢一起写。').count()).toBe(1);
      expect(await panel.getByText('这次他把摘录拿给我看', { exact: false }).count()).toBe(1);
      expect(await panel.getByText('初印象').count()).toBe(0);
      expect(await panel.locator('article input, article textarea, [contenteditable=true]').count()).toBe(0);
      if (process.env.LING_RELATIONSHIP_SHOT_DIR) {
        await page.screenshot({ path: `${process.env.LING_RELATIONSHIP_SHOT_DIR}/p2-views-summary-${width}.png` });
      }
      const compare = panel.getByRole('button', { name: '对照较早版本' });
      await compare.click();
      await panel.getByText('初印象').waitFor();
      expect(await panel.getByText('分享的方式').count()).toBe(1);
      expect(await panel.getByText('我的摘录本快写完了。').count()).toBe(0);
      await assertNoHorizontalOverflow(page, `${width} 看法版本对照`);
      if (process.env.LING_RELATIONSHIP_SHOT_DIR) {
        await page.screenshot({ path: `${process.env.LING_RELATIONSHIP_SHOT_DIR}/p2-views-compare-${width}.png`, fullPage: true });
      }
      await panel.getByRole('button', { name: '收起对照' }).click();
      expect(await panel.getByText('初印象').count()).toBe(0);
      await panel.getByText('查看依据 · 2 条').click();
      await panel.getByText('读到好玩的段落，我就会抄到本子上。').waitFor();
      expect(await panel.getByText('另一个窗口的内容').count()).toBe(0);
      expect(await panel.getByRole('link', { name: '前往原话' }).first().getAttribute('href')).toBe('/chat/desk?message=day1');
      expect(await panel.getByRole('button', { name: '遗忘这轮对话' }).count()).toBe(1);
      await assertNoHorizontalOverflow(page, `${width} 看法与原话`);
      if (process.env.LING_RELATIONSHIP_SHOT_DIR) {
        await page.screenshot({ path: `${process.env.LING_RELATIONSHIP_SHOT_DIR}/p2-views-${width}.png`, fullPage: true });
      }
      await panel.getByLabel('切换修订版本').selectOption('r1');
      await panel.getByText('初印象').waitFor();
      expect(await panel.getByText('分享的方式').count()).toBe(0);
      expect(await panel.getByText('清空当前看法').count()).toBe(0);
      await panel.getByLabel('选择来源会话').selectOption('bot');
      await panel.getByText('他很少边走边看书。').waitFor();
      expect(await panel.getByText('还不知道他是否喜欢一起写。').count()).toBe(0);
      expect(await panel.getByText('这次他把摘录拿给我看', { exact: false }).count()).toBe(0);
      expect(await compare.count()).toBe(0);
      await panel.getByText('目前没有可查看的依据。').waitFor();
      expect(await panel.getByText('初印象').count()).toBe(0);
      await panel.getByRole('button', { name: /小麦.*群聊/ }).click();
      await panel.getByText('大家先聊喜欢的句子。').waitFor();
      await panel.getByText('查看依据 · 1 条').click();
      expect(await panel.getByRole('link', { name: '前往原话' }).getAttribute('href')).toBe('/s/reading?message=notice');
      expect(await panel.getByText(/遗忘这轮对话|清空当前看法/).count()).toBe(0);
      await panel.getByRole('searchbox').fill('外出时');
      await panel.getByText('散步时').waitFor();
      await page.getByRole('tab', { name: '人物名册' }).click();
      expect(await page.getByText('散步时').count()).toBe(0);
      await page.getByTestId('subject-card').first().waitFor();
    }, TEST_TIMEOUT);
  }

  it('先确认，再按来源所属修订遗忘或清空当前看法，重新读取结果', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openRelations({ width: 375, height: 812 });
    const state = await mockViews(page);
    await page.getByTestId('relationships-views').click();
    await page.getByLabel('切换修订版本').selectOption('r1');
    await page.getByText('查看依据 · 1 条').click();
    await page.getByText('遗忘这轮对话').click();
    const dialog = page.getByRole('dialog');
    await dialog.getByText('遗忘这轮对话及其衍生记忆？').waitFor();
    expect(await dialog.innerText()).toContain('我的摘录本快写完了。');
    await dialog.getByText('取消').click();
    expect(state.writes).toEqual([]);
    await page.getByText('遗忘这轮对话').click();
    await dialog.getByText('确认遗忘').click();
    await page.getByText('已遗忘这轮对话及其衍生记忆。').waitFor();
    await page.getByText('分享的方式').waitFor();
    expect(state.writes).toEqual([`DELETE ${REFLECTIONS}/web/sources/earlier?revision=r1`]);
    expect(await page.getByLabel('切换修订版本').count()).toBe(0);
    expect(await page.getByText('我的摘录本快写完了。').count()).toBe(0);
    await page.getByText('清空当前看法').click();
    expect(await dialog.innerText()).toContain('保留聊天记录和单独填写的关系设定');
    await assertNoHorizontalOverflow(page, '375 清空确认');
    await dialog.getByText('确认清空').click();
    await page.getByText('已清空所选会话的看法。').waitFor();
    await page.getByText('请选择要查看的人物或群聊。').waitFor();
    expect(state.writes[1]).toBe(`DELETE ${REFLECTIONS}/web?revision=r2`);
    expect(state.reads.filter((path, i) => path !== state.reads[i - 1])).toEqual(
      [REFLECTIONS, REFLECTIONS + '/web', REFLECTIONS, REFLECTIONS + '/web', REFLECTIONS],
    );
    expect(await page.getByText('分享的方式').count()).toBe(0);
  }, TEST_TIMEOUT);

  it('写入冲突和重新读取失败均不回显旧证据，范围不符时拒绝显示', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openRelations({ width: 1000, height: 800 });
    const state = await mockViews(page);
    state.writeStatus = 409;
    await page.getByTestId('relationships-views').click();
    await page.getByText('查看依据 · 2 条').click();
    await page.getByText('清空当前看法').click();
    await page.getByRole('dialog').getByText('确认清空').click();
    await page.getByText('看法已更新，请重新读取后再操作。').waitFor();
    expect(await page.getByText(/读到好玩的段落|已清空所选会话/).count()).toBe(0);
    state.readStatus = 403;
    await page.getByRole('button', { name: '重新读取' }).click();
    await page.getByText('这份看法已不可用，或当前账号无权查看。').waitFor();
    state.readStatus = 200;
    state.web.scope_id = 'mismatch';
    await page.getByRole('button', { name: '重新读取' }).click();
    await page.getByText('未能确认最新状态，请重新读取。').waitFor();
    expect(await page.getByText('分享的方式').count()).toBe(0);
    state.web.scope_id = 'web';
    await page.getByRole('button', { name: '重新读取' }).click();
    await page.getByText('分享的方式').waitFor();
    expect(state.writes).toEqual([`DELETE ${REFLECTIONS}/web?revision=r2`]);
  }, TEST_TIMEOUT);

  it('切换后迟到的请求不覆盖新窗口', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openRelations({ width: 1000, height: 800 });
    const state = await mockViews(page);
    const late = pendingView();
    const started = pendingView();
    const released = pendingView();
    await page.route('**/v1/relationship/reflections/web', async (route) => {
      started.resolve();
      await late.promise;
      await route.fulfill(json(state.web));
      released.resolve();
    });
    await page.getByTestId('relationships-views').click();
    await started.promise;
    await page.getByRole('button', { name: /小麦.*群聊/ }).click();
    await page.getByText('讨论习惯').waitFor();
    late.resolve();
    await released.promise;
    await page.evaluate(() => new Promise<void>((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
    expect(await page.getByText('讨论习惯').isVisible()).toBe(true);
    expect(await page.getByText('分享的方式').count()).toBe(0);
  }, TEST_TIMEOUT);

  it('普通成员深链没有查看入口也不拉取目录，主人同址可见空态并刷新', async (ctx) => {
    if (skip(ctx)) return;
    const { page } = await openRelations({ width: 1000, height: 800 });
    const state = await mockViews(page);
    const auth = '**/v1/auth/me';
    await page.route(auth, (route) => route.fulfill(json({
      user: { ...USER, role: 'member' }, schema_version: 'v1', config_revision: 1, test_mode: false, csrf_token: 'csrf',
    })));
    await page.goto(`${baseUrl}/relationships?tab=views`);
    await page.getByTestId('subject-card').first().waitFor();
    expect(await page.getByTestId('relationships-views').count()).toBe(0);
    expect(state.reads).toEqual([]);
    await page.unroute(auth);
    state.scopes = [];
    await page.reload();
    await page.getByText('暂无可查看的对象。').waitFor();
    expect(state.reads).toContain(REFLECTIONS);
    state.scopes = viewScopes;
    state.web.current = null;
    await page.getByRole('complementary', { name: '看法对象' }).getByText('刷新').click();
    await page.getByText('这个会话目前没有可读的看法。').waitFor();
    expect(await page.getByText('初印象').count()).toBe(0);
    await page.getByLabel('切换修订版本').selectOption('r1');
    await page.getByText('初印象').waitFor();
  }, TEST_TIMEOUT);
});

describe('关系设定', () => {
  beforeEach(() => resetStore(SUBJECTS.slice(0, 2)));

  it('按需读取已生效的反思设置，区分独处回看、额外额度和未启用', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openRelations({ width: 320, height: 880 });
    page.setDefaultTimeout(4000);
    let reads = 0;
    await page.route('**/v1/settings/config', async route => {
      const index = reads++;
      if (index === 3) return route.fulfill(json({ error: { code: 'unavailable' } }, 503));
      return route.fulfill(json({
        model_routing: { reflection_daily_limit: index === 0 ? 0 : 4 },
        profile_resolutions: [{ profile: 'reflection', enabled: index !== 2,
          effective: index !== 2 ? { model_id: 'studio', provider_id: 'test' } : null }],
      }));
    });
    await page.getByTestId('detail-open').first().click();
    const form = page.getByRole('form');
    const toggle = form.getByText('她什么时候会回看？');
    await toggle.waitFor();
    expect(reads).toBe(0);
    for (const hint of [/聊天后不额外请求模型.*独处时/, /共用 4 次/, /跟随可用的记忆提炼模型/, /暂时读不到/]) {
      await toggle.click();
      await form.getByText(hint).waitFor();
      const settings = form.getByRole('link', { name: '模型与生成' });
      expect(await settings.getAttribute('href')).toBe('/settings/model');
      expect(await settings.getAttribute('target')).toBe('_blank');
      await assertNoHorizontalOverflow(page, '反思入口');
      await toggle.click();
      await settings.waitFor({ state: 'detached' });
    }
    expect(reads).toBe(4);
  }, TEST_TIMEOUT);

  for (const width of [1440, 960, 768, 390, 320]) {
    it(`${width}px 选人、同名群、切回草稿并清空`, async ctx => {
      if (skip(ctx)) return;
      const { page } = await openRelations({ width, height: 880 });
      page.setDefaultTimeout(4000);
      const mobile = width <= 900;
      const back = page.getByRole('button', { name: '返回名册' });
      const form = page.getByRole('form');
      const relation = form.getByLabel('关系', { exact: true });
      const impression = form.getByLabel('印象', { exact: true });
      const save = form.getByRole('button', { name: '保存', exact: true });
      const first = page.getByTestId('detail-open').first();
      await first.click();
      expect(await page.getByTestId('dossier-tab-notes').getAttribute('aria-selected')).toBe('true');
      await relation.waitFor();
      expect(await form.locator('textarea').count()).toBe(2);
      await relation.fill('我们是从小一起画画的朋友。');
      await impression.fill('他把没画完的稿子给我看，多半是想听我挑毛病。');
      await form.getByText(/相处起点/).waitFor();
      if (process.env.LING_RELATIONSHIP_SHOT_DIR) {
        await page.screenshot({ path: `${process.env.LING_RELATIONSHIP_SHOT_DIR}/author-${width}.png`, fullPage: true });
      }
      await assertNoHorizontalOverflow(page, '人物设定');
      if (mobile) await back.click();
      await page.getByTestId('detail-open').nth(1).click();
      expect(await relation.inputValue()).toBe('');
      await page.getByTestId('relationships-groups').click();
      const search = page.getByLabel('搜群名、群号或接收账号');
      await search.fill('山风');
      await search.press('Enter');
      await page.locator('[data-group="room0"]').click();
      await form.getByText(/只用于这个群/).waitFor();
      await relation.fill('常来的画室');
      await save.click();
      await form.getByText('已保存').waitFor();
      await assertNoHorizontalOverflow(page, '群聊设定');
      if (mobile) await back.click();
      expect(await search.inputValue()).toBe('山风');
      await page.locator('[data-group="room1"]').click();
      expect(await relation.inputValue()).toBe('');
      await mockViews(page);
      await page.getByTestId('relationships-views').click();
      await page.getByText('当前对象暂无可查看的内容。').waitFor();
      expect(await page.getByText('这个会话目前没有可读的看法。').count()).toBe(0);
      await page.getByTestId('relationships-people').click();
      if (mobile) await back.click();
      await first.click();
      expect(await relation.inputValue()).toBe('我们是从小一起画画的朋友。');
      await save.click();
      await form.getByText('已保存').waitFor();
      await relation.fill('');
      await save.click();
      await form.getByText('已保存').waitFor();
      await impression.fill('');
      await save.click();
      await page.getByRole('dialog').getByText(/单凭相处形成的看法和聊天记录/).waitFor();
      await page.getByRole('dialog').getByText('清空设定').click();
      await form.getByText('已保存').waitFor();
      await page.goto(baseUrl + '/relationships?tab=groups&group=room0');
      expect(await relation.inputValue()).toBe('常来的画室');
    }, TEST_TIMEOUT);
  }

  it('旧备注先复制，遇到版本冲突可核对最新内容，失效的目标不代选', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openRelations({ width: 1440, height: 900 });
    page.setDefaultTimeout(4000);
    const writes: unknown[] = [];
    await page.route('**/v1/relationship/settings/person/subj_0000', async route => {
      if (route.request().method() === 'PUT') {
        writes.push(route.request().postDataJSON());
        return route.fulfill(json({ error: { code: 'conflict' } }, 409));
      }
      return route.fulfill(json(writes.length ? {
        revision: 'new', relationship: '新设定', impression: '', legacy: null,
      } : {
        revision: 'old', relationship: '', impression: '',
        legacy: { relationship: '旧友', impression: '有耐心', affinity: 0 },
      }));
    });
    await page.reload();
    await page.getByText('旧版备注').click();
    await page.getByText('复制到草稿').click();
    const form = page.getByRole('form');
    expect(await form.getByLabel('关系', { exact: true }).inputValue()).toBe('旧友');
    await form.getByRole('button', { name: '保存', exact: true }).click();
    expect(writes).toEqual([]);
    await page.getByRole('dialog').getByRole('button', { name: '保存' }).click();
    await form.getByText(/最新关系.*新设定/).waitFor();
    expect(writes).toEqual([{ revision: 'old', relationship: '旧友', impression: '有耐心' }]);
    expect(await form.getByLabel('印象', { exact: true }).inputValue()).toBe('有耐心');
    await form.getByText('撤销修改').click();
    expect(await form.getByLabel('关系', { exact: true }).inputValue()).toBe('新设定');
    await page.goto(baseUrl + '/relationships?subject=removed');
    await page.getByText(/指定人物已不可用/).waitFor();
    expect(await page.getByTestId('subject-dossier').count()).toBe(0);
    await page.goto(baseUrl + '/relationships?tab=groups&group=removed');
    await page.getByText(/指定群聊已不可用/).waitFor();
    expect(await form.count()).toBe(0);
  }, TEST_TIMEOUT);

  it('仅重绑账号需要时可重新授权，沿用服务器上的有效期', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openRelations({ width: 390, height: 844 });
    const writes: unknown[] = [];
    const scope = 'memory.cross_device';
    await page.route('**/v1/consents', async route => {
      if (route.request().method() === 'PUT') {
        writes.push(route.request().postDataJSON());
        return route.fulfill(json({ scope, granted: true, revision: 8 }));
      }
      return route.fulfill(json({
        consents: [{ scope, granted: true, revision: 7 + writes.length,
          valid_until: '2030-04-01T00:00:00Z', needs_reconfirmation: !writes.length }],
        known_scopes: [scope], defaults: {},
      }));
    });
    await page.goto(baseUrl + '/settings/privacy');
    const renew = page.getByRole('button', { name: '重新授权' });
    await renew.waitFor({ timeout: 4000 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await renew.click();
    await page.getByText('已授予「跨设备记忆召回」').waitFor();
    await page.getByRole('button', { name: '撤回', exact: true }).waitFor();
    expect(await renew.count()).toBe(0);
    expect(writes).toEqual([{ scope, granted: true, renew_revision: 7 }]);
  }, TEST_TIMEOUT);

  it('只允许已开启的本人在权限与隐私中停止并清除整理', async ctx => {
    if (skip(ctx)) return;
    const { page } = await openRelations({ width: 1440, height: 900 });
    const writes: unknown[] = [];
    let enabled = true;
    await page.route('**/v1/accounts/subjects/subj_0000/profile', async route => {
      if (route.request().method() === 'PATCH') {
        writes.push(route.request().postDataJSON());
        enabled = false;
      }
      return route.fulfill(json({ auto_organize: enabled, revision: 3, generation: 0 }));
    });
    page.once('dialog', dialog => void dialog.accept());
    await page.goto(baseUrl + '/settings/privacy');
    const stop = page.getByText('停止并清除我的私聊档案整理');
    await stop.click();
    await stop.waitFor({ state: 'hidden' });
    expect(writes).toEqual([{ revision: 3, generation: 0, auto_organize: false }]);
  }, TEST_TIMEOUT);
});

it('选择慢响应的人物后换人，返回时只在离开关系页前确认', async ctx => {
  if (skip(ctx)) return;
  resetStore(SUBJECTS.slice(0, 2));
  const { page } = await openRelations({ width: 1440, height: 900 });
  page.setDefaultTimeout(4500);
  let finish: () => void = () => {};
  const pending = new Promise<void>(resolve => { finish = resolve; });
  await page.route('**/v1/relationship/settings/person/subj_0001', async route => {
    await pending;
    await route.fulfill(json({ revision: 'b', relationship: '另一个人的关系', impression: '', legacy: null }));
  });
  const field = page.getByRole('form').getByLabel('关系', { exact: true });
  await field.fill('第一份草稿');
  await page.getByTestId('detail-open').nth(1).click();
  await page.getByText('正在读取设定…').waitFor();
  await page.getByTestId('detail-open').first().click();
  finish();
  expect(await field.inputValue()).toBe('第一份草稿');
  await page.getByTestId('relationships-groups').click();
  await page.goBack();
  expect(await field.inputValue()).toBe('第一份草稿');
  const leave = page.getByRole('button', { name: '查看相关记忆' });
  const dialogs: string[] = [];
  page.on('dialog', dialog => {
    dialogs.push(dialog.message());
    if (dialogs.length === 1) void dialog.dismiss();
    else void dialog.accept();
  });
  await leave.click();
  expect(await field.inputValue()).toBe('第一份草稿');
  await leave.click();
  await page.waitForURL('**/memory?**');
  expect(dialogs).toHaveLength(2);
}, TEST_TIMEOUT);


describe('已核实群的共享设定', () => {
  beforeEach(() => resetStore());
  for (const width of [375, 1280]) for (const dark of [false, true]) {
    it(`同群对照、冲突和独立编辑 ${width} / ${dark}`, async ctx => {
      if (skip(ctx)) return;
      const { page } = await openRelations({ width, height: 860 });
      page.setDefaultTimeout(5000);
      const items = ['北门', '南门'].map((account, i) => ({
        id: 'room' + i, name: '山风画室', channel: 'onebot', account, number: '100200300', instance: 'bot' + i,
        receiver: '10001' + i, group_id: 'g1',
      }));
      let shared = { relationship: null, impression: null, advice: null };
      let stale = true;
      const changes: unknown[] = [];
      await page.route('**/v1/relationship/groups*', route => route.fulfill(json({ items, next: null })));
      await page.route('**/v1/groups/g1/context/*', async route => {
        if (route.request().method() === 'PUT') {
          const { revision, ...values } = route.request().postDataJSON();
          changes.push({ revision, ...values });
          if (stale) { stale = false; return route.fulfill(json({ code: 'conflict' }, 409)); }
          shared = values;
        }
        return route.fulfill(json({
          group: 'g1', window: route.request().url().split('/').pop(), persona: '小岚', shared,
          revision: stale ? 'one' : 'two', accounts: items.map((row, i) => ({
            window: row.id, instance: row.instance, receiver: row.receiver,
            relationship: i ? '同学' : '棋友', impression: i ? '热闹' : '安静', advice: i ? '' : '周末下棋',
          })),
        }));
      });
      await page.addInitScript(value => localStorage.setItem('ling.theme', value), dark ? 'dark' : 'light');
      await page.goto(baseUrl + '/relationships?tab=groups&group=room1');
      const account = page.getByLabel('编辑接收账号');
      await account.waitFor();
      expect(await account.inputValue()).toBe('room1');
      expect(await page.locator('[data-group]').count()).toBe(1);
      await account.selectOption('room0');
      await page.getByRole('button', { name: '对照各号设定' }).click();
      const modal = page.getByRole('dialog');
      const copy = modal.getByRole('button', { name: '采用 100011 的关系背景' });
      await copy.focus();
      await page.keyboard.press('Enter');
      expect(await modal.getByLabel('共享关系背景', { exact: true }).inputValue()).toBe('同学');
      await assertNoHorizontalOverflow(page, '同群对照');
      expect(await modal.evaluate(e => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(1);
      if (process.env.LING_WEB_SCREENSHOTS) await page.screenshot({
        path: `${process.env.LING_WEB_SCREENSHOTS}/context-${width}-${dark}.png`,
      });
      const preview = modal.getByRole('button', { name: '核对改动' });
      const submit = modal.getByRole('button', { name: '保存共享设定' });
      await preview.click();
      await submit.click();
      await modal.getByText(/人设或设定已变化/).waitFor();
      await modal.getByRole('button', { name: /重新读取/ }).click();
      await copy.click();
      const field = modal.getByRole('radiogroup', { name: '群聊背景适用范围' });
      await field.getByRole('radio', { name: '全群共享' }).check();
      await preview.click();
      await modal.getByText(/全部清空/).waitFor();
      await submit.click();
      await page.getByText(/关系背景、群聊背景已共享/).waitFor();
      expect(changes).toEqual([
        { revision: 'one', relationship: '同学', impression: null, advice: null },
        { revision: 'two', relationship: '同学', impression: null, advice: '' },
      ]);
    }, 30000);
  }
});


it.each([[375, true], [375, false], [1366, true], [1366, false]] as const)(
  '合并预览只允许确认当前目标，变化后重新核对（宽 %i 深色 %s）', async (width, dark) => {
    resetStore(SUBJECTS.slice(0, 5));
    const { page, calls } = await openRelations({ width, height: 820 }, { dark });
    const outgoing: string[] = [];
    await page.route('**/v1/accounts/subjects/merge', route => {
      outgoing.push(route.request().headers()['if-match'] ?? '');
      return route.fulfill(json({ error: { code: 'conflict', message: '账号已变化，请重新核对' } }, 409));
    });
    await page.getByTestId('detail-open').first().click();
    await page.getByTestId('merge-open').first().press('Enter');
    const dialog = page.getByTestId('merge-confirm');
    const candidate = dialog.getByTestId('merge-candidate');
    const confirm = dialog.getByTestId('merge-confirm-ok');
    const impact = dialog.getByTestId('subject-change-impact');
    await candidate.nth(0).press('Enter');
    await impact.waitFor();
    const first = calls.filter(call => call.path.endsWith('/impact')).at(-1)!.query.target_id;
    await candidate.nth(1).press('Enter');
    await expect.poll(() => calls.filter(call => call.path.endsWith('/impact')).length).toBe(2);
    const second = calls.filter(call => call.path.endsWith('/impact')).at(-1)!.query.target_id;
    expect(first).not.toBe(second);
    expect(await impact.innerText()).toContain('3 个私聊窗口和 2 个已选接续方向');
    await confirm.scrollIntoViewIfNeeded();
    expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    if (process.env.LING_WEB_SCREENSHOTS) await dialog.screenshot({
      path: process.env.LING_WEB_SCREENSHOTS + '/person-' + width + '-' + dark + '.png',
    });
    await confirm.press('Enter');
    await dialog.getByTestId('merge-confirm-error').waitFor();
    expect(outgoing).toHaveLength(1);
    expect(outgoing[0]).toContain(second);
    expect(await confirm.isDisabled()).toBe(true);
    await dialog.getByRole('button', { name: '重新核对' }).press('Enter');
    await impact.waitFor();
    expect(await confirm.isEnabled()).toBe(true);
    await page.keyboard.press('Escape');
    await dialog.waitFor({ state: 'hidden' });
    expect(outgoing).toHaveLength(1);
  }, TEST_TIMEOUT,
);
