/**
 * 独立浏览器验收：记忆库 → 导入旧记忆。
 *
 * 判据见 docs/evidence/astrbot-memory-import-web-acceptance.md；这里只测
 * **公开行为**（可访问名称、testid、真实发出的请求），不读内部状态。
 *
 * 全部 /v1 请求由 route 拦截，未知路由一律 404 —— 任何未声明的调用都不会
 * 悄悄落到真实后端。
 */
import { createHash } from 'node:crypto';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import react from '@vitejs/plugin-react';
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const WAIT = 8_000;
const CASE_TIMEOUT = 60_000;
const STAMP = '2026-09-01T10:00:00Z';
const SOURCE = 'astrbot_memory_companion';

let server: ViteDevServer | undefined;
let browser: Browser;
let cacheDir: string | undefined;
let baseUrl: string;
let largeFile: { name: string; path: string; bytes: number; digest: string };
const contexts: BrowserContext[] = [];

beforeAll(async () => {
  cacheDir = await mkdtemp(join(tmpdir(), 'ling-import-vite-'));
  const archive = buildLargeArchive();
  const name = 'ling-memories-large.jsonl';
  const path = join(cacheDir, name);
  await writeFile(path, archive);
  largeFile = { name, path, bytes: archive.length, digest: createHash('sha256').update(archive).digest('hex') };
  server = await createServer({
    root: ROOT, configFile: false, plugins: [react()], cacheDir, logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0 },
  });
  await server.listen();
  const address = server.httpServer?.address();
  if (!address || typeof address === 'string') throw new Error('Vite 未给出测试端口');
  baseUrl = `http://127.0.0.1:${address.port}`;
  browser = await chromium.launch();
}, 120_000);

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

const json = (body: unknown, status = 200) => ({ status, json: body });
const apiError = (code: string, message: string, status: number, detail: string | null = null) => json({
  schema_version: 'v1',
  error: { code, message, retriable: status >= 500, detail, trace_id: 'trace-mock' },
}, status);

function memory(id: string, text: string, importSource?: Record<string, unknown>) {
  return {
    memory_id: id, text, kind: 'assertion', origin: 'user_statement', visibility: 'subject_private',
    confidence: 0.8, retracted: false, retract_reason: null, supersedes: null, superseded_by: null,
    source_event_ids: [`evt_${id}`], valid_until: null, created_at: STAMP, archived_at: null,
    ...(importSource ? { import_source: importSource } : {}),
  };
}

const DESTINATION = { subject_id: 'subj_owner', display_name: '小林', qq: '100200300', bot_qq: '200300400' };

function preview(overrides: Record<string, unknown> = {}) {
  return {
    total: 5, accepted: 5, duplicates: 0, skipped: 0, skip_reasons: {},
    destination: DESTINATION,
    sample: [
      { source_id: 'mm_1', kind: 'episode', text: '深夜聊项目进度', occurred_at: '2026-08-30T21:15:00Z', created_at: STAMP, valid_until: null },
      { source_id: 'mm_2', kind: 'assertion', text: '不吃香菜', occurred_at: null, created_at: STAMP, valid_until: null },
    ],
    confirmation_token: '1700000000.deadbeef',
    expires_at: '2026-11-21T11:14:00Z',
    ...overrides,
  };
}

interface MockOptions {
  mobile?: boolean;
  dark?: boolean;
  memories?: ReturnType<typeof memory>[];
  previewBody?: Record<string, unknown>;
  groupPreviewBody?: Record<string, unknown>;
  commitBody?: Record<string, unknown>;
  commitError?: { detail: string; status: number; code: string; message: string };
  previewError?: { detail: string; status: number; code: string; message: string };
  bindingChoices?: boolean;
  sourceChoices?: Array<{ owner_qq: string; bot_qq: string; persona_id?: string }>;
  morePages?: boolean;
  waitForPage?: (offset: number) => Promise<void>;
}

async function open(options: MockOptions = {}) {
  const context = await browser.newContext({
    viewport: options.mobile ? { width: 375, height: 760 } : { width: 1366, height: 900 },
    hasTouch: options.mobile, isMobile: options.mobile, reducedMotion: 'reduce', serviceWorkers: 'block',
  });
  contexts.push(context);
  const page = await context.newPage();
  if (options.dark) await page.addInitScript(() => localStorage.setItem('ling.theme', 'dark'));
  page.setDefaultTimeout(WAIT);
  const reads: URL[] = [];
  const imports: {
    path: string; contentType: string | null; token: string | null; bytes: number; digest: string;
    ownerQq: string | null; botQq: string | null; includeGroup: boolean;
    persona: string; library: string; window: string | null; binding?: string;
  }[] = [];

  await context.route('**/v1/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (request.method() === 'POST' && path.startsWith('/v1/memory/import/')) {
      const includeGroup = url.searchParams.get('include_group') === 'true';
      const body = request.postDataBuffer();
      imports.push({
        path,
        includeGroup,
        contentType: request.headers()['content-type'] ?? null,
        token: request.headers()['x-ling-import-token'] ?? null,
        ownerQq: request.headers()['x-ling-import-owner-qq'] ?? null,
        botQq: request.headers()['x-ling-import-bot-qq'] ?? null,
        persona: decodeURIComponent(request.headers()['x-ling-import-persona'] ?? ''),
        library: decodeURIComponent(request.headers()['x-ling-import-library'] ?? ''),
        window: url.searchParams.get('window_id'),
        ...(url.searchParams.has('binding_id') ? { binding: url.searchParams.get('binding_id')! } : {}),
        bytes: body?.length ?? 0,
        /*
         * 摘要而非"字节数相同"：两次请求同样大小、内容不同也算不同文件。
         * 有了它，"重试发的是同一份 File"才是一条真断言。
         */
        digest: body ? createHash('sha256').update(body).digest('hex') : '',
      });
      if (path.endsWith('/preview')) {
        if (options.previewError) {
          const e = options.previewError;
          return route.fulfill(apiError(e.code, e.message, e.status, e.detail));
        }
        if (options.sourceChoices && !request.headers()['x-ling-import-owner-qq']) {
          return route.fulfill(json({ sources: options.sourceChoices }));
        }
        if (options.bindingChoices && !url.searchParams.get('binding_id')) {
          return route.fulfill(json({ bindings: [
            { id: 'one', namespace: 'first', receiver: '550001', account: DESTINATION.qq },
            { id: 'two', namespace: 'second', receiver: '550002', account: DESTINATION.qq },
          ] }));
        }
        const windowId = url.searchParams.get('window_id');
        return route.fulfill(json(preview({
          ...(includeGroup && options.groupPreviewBody ? options.groupPreviewBody : options.previewBody),
          ...(windowId ? { window_id: windowId, confirmation_token: 'selected-window' } : {}),
        })));
      }
      if (options.commitError) {
        const e = options.commitError;
        return route.fulfill(apiError(e.code, e.message, e.status, e.detail));
      }
      return route.fulfill(json({
        total: 5, imported: 5, duplicates: 0, skipped: 0, skip_reasons: {},
        destination: DESTINATION, ...options.commitBody,
      }));
    }
    if (request.method() === 'GET') {
      reads.push(url);
      switch (path) {
        case '/v1/auth/me':
          return route.fulfill(json({
            schema_version: 'v1', test_mode: false, csrf_token: 't', config_revision: 1,
            user: { id: 'u', username: 'test', role: 'owner', subject_id: 'subj_owner', display_name: '小林', must_change_password: false },
          }));
        case '/v1/version': return route.fulfill(json({ current: '0.0.0' }));
        case '/v1/sessions': return route.fulfill(json({ sessions: [] }));
        case '/v1/memory/purge/status': return route.fulfill(json({ items: [], note: '' }));
        case '/v1/memory': {
          const limit = Number(url.searchParams.get('limit') ?? 50);
          const source = url.searchParams.get('source');
          const offset = Number(url.searchParams.get('offset') ?? 0);
          const rows = options.memories ?? [];
          if (source && ![SOURCE, 'astrbot_livingmemory', 'astrbot'].includes(source)) {
            return route.fulfill(apiError('invalid_request', '来源不支持', 422));
          }
          await options.waitForPage?.(offset);
          const sliced = rows.slice(offset, offset + limit);
          const hasMore = options.morePages ? offset + limit < rows.length + limit : rows.length > offset + limit;
          return route.fulfill(json({
            memories: sliced, limit, include: null, total: options.morePages ? rows.length + limit : rows.length,
            has_more: hasMore, note: '', ...(source ? { source, offset } : {}),
          }));
        }
      }
    }
    return route.fulfill(apiError('not_found', `${request.method()} ${path}`, 404));
  });

  // The first navigation also compiles the Vite test bundle on a cold runner.
  await page.goto(`${baseUrl}/memory?tab=content`, { waitUntil: 'domcontentloaded', timeout: 30_000 });
  await page.getByRole('button', { name: '列表', exact: true }).click();
  await page.getByTestId('mem-import-entry').waitFor({ state: 'visible' });
  return { page, reads, imports };
}

/** 上传给 Playwright 的文件；buffer 用 `Buffer<ArrayBuffer>`，与 setInputFiles 的声明一致。 */
interface UploadFile {
  name: string;
  mimeType: string;
  buffer: Buffer<ArrayBuffer>;
}

const FILE: UploadFile = {
  name: 'old-memories.jsonl',
  mimeType: 'application/x-ndjson',
  buffer: Buffer.from('{"format":"ling-astrbot-memory-jsonl"}\n'),
};

/*
 * 合成大档案：**大于 32 MiB 且远多于 5000 条**。
 *
 * 这两个数字不是随便取的：32 MiB 是应用 `max_body_bytes` 的默认值（原来 nginx
 * 的 `client_max_body_size 32m`），5000 是旧的记录总数上限。后端解除后，前端
 * 不该再用它们拒绝文件——所以这份档案必须在界面上走通，而不是只当作被拦的样本。
 *
 * 生成方式：先铺满 > 5000 条合法记录，再用填充行把它撑过 32 MiB（服务端按
 * `total = accepted + duplicates + skipped` 计，填充行落到 `invalid_record`）。
 */
const RECORD_COUNT = 5_100;
const TARGET_BYTES = 32 * 1024 * 1024 + 256 * 1024;
const SIZE_TEXT = `${(TARGET_BYTES / (1024 * 1024)).toFixed(1)} MB`;

function buildLargeArchive(): Buffer {
  const header = `${JSON.stringify({ format: 'ling-astrbot-memory-jsonl', version: 1 })}\n`;
  const records: string[] = [];
  for (let index = 0; index < RECORD_COUNT; index += 1) {
    records.push(`${JSON.stringify({
      record_id: `mm_${index}`, memory_type: 'manual_memory', platform: 'aiocqhttp',
      owner_qq: '100200300', bot_qq: '200300400', session_id: 'aiocqhttp:FriendMessage:100200300',
      text: `合成记忆 ${index}`, created_at: STAMP, valid_from: null, valid_to: null,
    })}\n`);
  }
  const body = Buffer.from(header + records.join(''), 'utf8');
  // 填充行是合法 JSON 但不满足记录 schema：服务端计入 invalid_record，不会伪装成可导入。
  const filler = '{}\n';
  const count = Math.ceil((TARGET_BYTES - body.length) / filler.length);
  return Buffer.concat([body, Buffer.alloc(count * filler.length, filler)]);
}

async function previewFile(page: Page, file: UploadFile | string = FILE) {
  await page.getByTestId('mem-import-entry').click();
  await page.getByTestId('import-file-input').setInputFiles(file);
  await page.getByTestId('import-panel').waitFor({ state: 'visible' });
}

describe('导入旧记忆', () => {
  it('只有新增的遗忘标记也会说明影响并等候确认', async () => {
    const counts = { formats: { portable: 1, livingmemory: 1 }, total: 2, skipped: 2,
      skip_reasons: { forgotten: 2 }, duplicates: 0, linked_sources: 2, inherited_forgets: 2 };
    const { page, imports } = await open({
      previewBody: { ...counts, accepted: 0, sample: [] },
      commitBody: { ...counts, imported: 0, queued: 0 },
    });
    await previewFile(page);
    await page.getByText(/2 个沿用遗忘选择，仅保存不含正文的标记/).waitFor();
    expect(imports).toHaveLength(1);
    await page.getByRole('button', { name: '补充同源编号' }).click();
    await page.getByText(/其中 2 个已沿用遗忘选择/).waitFor();
    expect(imports).toHaveLength(2);
  }, CASE_TIMEOUT);

  it.each([{ mobile: true, dark: true }, { mobile: false, dark: false }])(
    '两插件混合上传可区分人格、来源库与接续窗口 $mobile $dark', async ({ mobile, dark }) => {
      const identity = { owner_qq: DESTINATION.qq, bot_qq: DESTINATION.bot_qq };
      const formats = { portable: 1, livingmemory: 1 };
      const { page, reads, imports } = await open({
        mobile, dark, sourceChoices: [{ ...identity, persona_id: '晚风' }, { ...identity, persona_id: '春雨' }],
        previewBody: {
          formats, total: 6, accepted: 4, duplicates: 2, changed: 1, linked_sources: 1, withdrawn: 1,
          source_persona: '春雨', library: '旧日笔记', experiences: 3, needs_model: 1,
          gist_mode: 'active', can_consolidate: true, window_id: null,
          windows: [{ id: 'chat-1', title: '日常', channel: 'web' }, { id: 'chat-2', title: '旅行', channel: 'web' }],
        },
        commitBody: { formats, imported: 4, queued: 3, needs_model: 1, withdrawn: 1, linked_sources: 1 },
      });
      const files = [
        { name: '回忆.jsonl', mimeType: 'application/x-ndjson', buffer: Buffer.from('旧书店\r\n') },
        { name: '生活.json', mimeType: 'application/json', buffer: Buffer.from('山雀🌿') },
      ];
      const manifest = { format: 'ling-astrbot-files', version: 1, sizes: files.map(f => f.buffer.length) };
      const expected = createHash('sha256').update(JSON.stringify(manifest) + '\n')
        .update(files[0]!.buffer).update(files[1]!.buffer).digest('hex');
      await page.getByTestId('mem-import-entry').click();
      await page.getByText('区分不同的来源库').click();
      await page.getByLabel('来源库名称（可选）').fill('旧日笔记');
      await page.getByTestId('import-file-input').setInputFiles(files);
      await page.getByLabel('QQ 私聊来源').selectOption('1');
      await page.getByRole('button', { name: '预览导入' }).click();
      await page.getByLabel('接续到私聊').selectOption('chat-2');
      await page.getByText(/3 条私聊摘要将在后台/).waitFor();
      const panel = page.getByTestId('import-panel');
      expect(await panel.innerText()).toContain('1 条长摘要');
      expect(await panel.innerText()).toContain('保留当前库中的内容');
      expect(await panel.innerText()).toContain('退出使用');
      expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
      if (process.env.LING_MEMORY_SHOTS_DIR) {
        await panel.screenshot({ path: join(process.env.LING_MEMORY_SHOTS_DIR, 'import-' + (mobile ? 'phone' : 'desktop') + '.png') });
      }
      await page.getByTestId('import-confirm').click();
      await page.getByText('3 条私聊摘要已排队。').waitFor();
      expect(imports).toHaveLength(4);
      expect(imports.every(i => i.digest === expected && i.library === '旧日笔记')).toBe(true);
      expect(imports.at(-1)).toMatchObject({ window: 'chat-2', persona: '春雨', token: 'selected-window' });
      await page.getByTestId('import-view-imported').click();
      await expect.poll(() => reads.some(url => url.searchParams.get('source') === 'astrbot')).toBe(true);
    }, CASE_TIMEOUT,
  );

  it('文件已导入过时可以直接定位原有记录，不重复提交', async () => {
    const { page, reads, imports } = await open({
      mobile: true, previewBody: { total: 2, accepted: 0, duplicates: 2, skipped: 0, skip_reasons: {},
        confirmation_token: null, expires_at: null, sample: [], formats: { livingmemory: 1 },
        gist_mode: 'active', can_consolidate: true },
    });
    await previewFile(page);
    await page.getByRole('button', { name: '去星图整理旧记录' }).waitFor();
    await page.getByRole('button', { name: '查看已导入记录' }).click();
    await expect.poll(() => reads.some(url => url.searchParams.get('source') === 'astrbot')).toBe(true);
    expect(imports).toHaveLength(1);
  }, CASE_TIMEOUT);

  it('群聊经单独预览后才随同一份文件提交', async () => {
    const { page, imports } = await open({
      previewBody: { total: 2, accepted: 1, skipped: 1, skip_reasons: { group_not_selected: 1 } },
      groupPreviewBody: { total: 2, accepted: 2, scope_counts: { private: 1, group: 1 },
        confirmation_token: 'group-token' },
      commitBody: { imported: 2 },
    });
    await previewFile(page);
    await page.getByRole('button', { name: '将群聊加入预览' }).click();
    expect(await page.getByTestId('import-scope-counts').innerText()).toContain('群聊 1 条');
    await page.getByTestId('import-confirm').click();
    await expect.poll(() => imports.map(call => call.includeGroup), { timeout: WAIT }).toEqual([false, true, true]);
    expect(new Set(imports.map(call => call.digest)).size).toBe(1);
    expect(imports.at(-1)?.token).toBe('group-token');
  }, CASE_TIMEOUT);

  it('A1/B1/B2/B3/B4：空库也有入口，预览先讲清目标、来源与可导入条数', async () => {
    const { page, imports } = await open({ memories: [] });
    expect(await page.getByTestId('mem-import-entry').isVisible()).toBe(true);
    await previewFile(page);
    expect(await page.getByTestId('import-accepted-value').innerText()).toContain('5');
    expect(await page.getByTestId('import-destination-name').innerText()).toContain('小林');
    expect(await page.getByTestId('import-destination-name').innerText()).toContain('subj_owner');
    const pair = await page.getByTestId('import-source-pair').innerText();
    expect(pair).toContain('100200300');
    expect(pair).toContain('200300400');
    expect(await page.getByTestId('import-sample').count()).toBe(2);
    // 请求体必须是文件原始字节，且 Content-Type 正确
    const [firstImport] = imports;
    expect(firstImport?.contentType).toBe('application/x-ndjson');
    expect(firstImport?.bytes).toBe(FILE.buffer.length);
  }, CASE_TIMEOUT);

  it('原生导出自动预览，确认沿用服务端识别的来源和原始文件', async () => {
    const { page, imports } = await open({ mobile: true });
    await previewFile(page, {
      name: 'memory-companion-export.jsonl',
      mimeType: 'text/plain',
      buffer: Buffer.from('{"record_type":"header","format":"astrbot-memory-jsonl","version":1}\n'),
    });
    await page.getByTestId('import-confirm').click();
    expect(await page.getByTestId('import-result').innerText()).toContain('5');
    expect(imports).toHaveLength(2);
    expect(imports[0]).toMatchObject({ ownerQq: null, botQq: null });
    expect(imports[1]).toMatchObject({
      ownerQq: DESTINATION.qq, botQq: DESTINATION.bot_qq, digest: imports[0]?.digest,
      token: '1700000000.deadbeef',
    });
  }, CASE_TIMEOUT);

  it('同一人有多个接收号时，先选证明，再按同一份证明提交', async () => {
    const { page, imports } = await open({
      mobile: true, dark: true, bindingChoices: true,
      previewBody: { binding_id: 'two', binding_namespace: 'second' },
    });
    await previewFile(page);
    const select = page.getByRole('combobox', { name: '选择本次导入使用的本人证明' });
    expect(await select.inputValue()).toBe('');
    await select.selectOption('two');
    await page.getByRole('button', { name: '预览导入' }).click();
    await page.getByText('本次使用 second 的本人证明').waitFor();
    await page.getByTestId('import-confirm').click();
    await page.getByTestId('import-result').waitFor();
    expect(imports.map(i => i.binding)).toEqual([undefined, 'two', 'two']);
    expect(new Set(imports.map(i => i.digest)).size).toBe(1);
  }, CASE_TIMEOUT);

  it('多组匹配时从档案中的来源选择一组', async () => {
    const { page, imports } = await open({
      mobile: true,
      sourceChoices: [
        { owner_qq: DESTINATION.qq, bot_qq: '200300401' },
        { owner_qq: DESTINATION.qq, bot_qq: DESTINATION.bot_qq },
      ],
    });
    await previewFile(page);
    const source = page.getByRole('combobox', { name: 'QQ 私聊来源' });
    await source.selectOption({ label: `${DESTINATION.qq} → ${DESTINATION.bot_qq}（旧 Bot）` });
    await page.getByRole('button', { name: '预览导入' }).click();
    expect(await page.getByTestId('import-accepted-value').innerText()).toBe('5');
    expect(imports).toHaveLength(2);
    expect(imports[1]).toMatchObject({ ownerQq: DESTINATION.qq, botQq: DESTINATION.bot_qq, digest: imports[0]?.digest });
  }, CASE_TIMEOUT);

  it('413 指向反代上传配置，并保留已选文件以便重试', async () => {
    const { page, imports } = await open({
      previewError: {
        code: 'invalid_request', status: 413,
        detail: 'Content-Length=135668433 超过上限 33554432 字节',
        message: '请求体过大',
      },
    });
    await previewFile(page, largeFile.path);
    const error = await page.getByTestId('import-error').innerText();
    expect(await page.getByTestId('import-error').getAttribute('data-error-detail')).toBe('invalid_request');
    expect(error).toContain('上传上限');
    expect(error).toContain('client_max_body_size');
    // 不再教人用 --limit 强制拆分：后端已解除总量限制，问题在入口反代。
    expect(error).not.toContain('--limit');
    expect(error).not.toContain('8 MiB');
    expect(error).not.toContain('5000');
    // 文件保留：名字与真实大小仍在，且能一步重试
    expect(await page.getByTestId('import-retained-name').innerText()).toBe(largeFile.name);
    expect(await page.getByTestId('import-retained-meta').innerText()).toContain(SIZE_TEXT);
    const retry = page.getByRole('button', { name: '再试一次' });
    expect(await retry.isEnabled()).toBe(true);

    /*
     * 等的是**浏览器真正发出的第二个请求**，不是"过一会儿再看数组长度"。
     *
     * 原来的写法用 `expect.poll(() => imports.length)`：默认只等 1 秒，而全量
     * 并发时第二次要重发 33 MiB，一秒内到不了服务端，于是"单跑通过、组合失败"。
     * 这类失败说明的是测量窗口，不是重试没发出去；所以换成事件等待，
     * 并且**保留"第二次确实发了同一份文件"这条断言**——它是这条用例的重点。
     */
    const secondRequest = page.waitForRequest(
      (request) => request.method() === 'POST' && new URL(request.url()).pathname.endsWith('/preview'),
      { timeout: WAIT },
    );
    await retry.click();
    const sent = await secondRequest;

    // 第二次请求体与已选文件逐字节相同（摘要比对，不是"大小相同"）
    const body = sent.postDataBuffer();
    expect(body?.length).toBe(largeFile.bytes);
    expect(createHash('sha256').update(body ?? Buffer.alloc(0)).digest('hex')).toBe(largeFile.digest);
    // mock 侧也收到了两次预览，且两次摘要一致
    await expect.poll(() => imports.filter((call) => call.path.endsWith('/preview')).length, { timeout: WAIT }).toBe(2);
    const previews = imports.filter((call) => call.path.endsWith('/preview'));
    expect(previews[0]?.digest).toBe(previews[1]?.digest);
    expect(previews[1]?.bytes).toBe(largeFile.bytes);
    expect(previews[1]?.contentType).toBe('application/x-ndjson');
  }, CASE_TIMEOUT);

  it('C1：重复与跳过放在次一级；D1：零条时没有确认按钮并给出下一步', async () => {
    const { page } = await open({
      memories: [],
      previewBody: {
        accepted: 0, total: 6, duplicates: 0, skipped: 6,
        skip_reasons: { outside_private_pair: 6 },
        confirmation_token: null, expires_at: null, sample: [],
      },
    });
    await previewFile(page);
    expect(await page.getByTestId('import-confirm').count()).toBe(0);
    const zero = await page.getByTestId('import-zero').innerText();
    expect(zero).toContain('私聊');
    expect(zero).toContain('QQ 绑定');
    expect(await page.getByTestId('import-secondary').isVisible()).toBe(true);
    expect(await page.getByTestId('import-skip-reasons').innerText()).toContain('不属于所选 QQ 私聊');
  }, CASE_TIMEOUT);

  it('E1：显示服务端 imported，而不是预览的 accepted', async () => {
    const { page, imports } = await open({
      memories: [],
      previewBody: { accepted: 5 },
      commitBody: { imported: 4, duplicates: 1 },
    });
    await previewFile(page);
    await page.getByTestId('import-confirm').click();
    await page.getByTestId('import-result-imported').waitFor();
    const imported = await page.getByTestId('import-result-imported').innerText();
    expect(imported).toContain('4');
    expect(imported).not.toContain('5');
    expect(await page.getByTestId('import-result-duplicates').innerText()).toContain('1');
    // 确认请求必须带令牌
    const commit = imports.find((call) => call.path.endsWith('/commit'));
    expect(commit?.token).toBe('1700000000.deadbeef');
    expect(await page.getByTestId('import-accepted-diff').innerText()).toContain('预览时可导入 5 条');
  }, CASE_TIMEOUT);

  it('F1/F2：查看 AstrBot 记忆切到来源，并且能按 offset 翻页', async () => {
    const rows = Array.from({ length: 3 }, (_, i) => memory(`mem_${i}`, `导入条目 ${i}`, {
      source: SOURCE, record_id: `mm_${i}`, memory_type: 'manual_memory', platform: 'aiocqhttp',
      session_id: 'aiocqhttp:FriendMessage:100200300', bot_qq: '200300400', owner_qq: '100200300',
      occurred_at: null, created_at: STAMP, updated_at: STAMP, valid_from: null, valid_to: null,
    }));
    const { page } = await open({ memories: rows, morePages: true });
    await previewFile(page);
    await page.getByTestId('import-confirm').click();
    await page.getByTestId('import-view-imported').waitFor();
    const readSource = async (button: string) => {
      const [response] = await Promise.all([
        page.waitForResponse((r) => {
          const url = new URL(r.url());
          return r.request().method() === 'GET' && url.pathname === '/v1/memory' && url.searchParams.get('source') === SOURCE;
        }),
        page.getByTestId(button).click(),
      ]);
      expect(response.ok()).toBe(true);
      return new URL(response.url()).searchParams;
    };
    const first = await readSource('import-view-imported');
    expect(first.get('view')).toBe('library');
    expect(first.get('offset')).toBe('0');
    expect(await page.getByTestId('mem-source').inputValue()).toBe(SOURCE);

    const next = await readSource('mem-load-more');
    expect(next.get('offset')).toBe('3');
  }, CASE_TIMEOUT);

  it('刷新第一页会结束旧翻页状态，下一次仍能加载剩余记忆', async () => {
    const rows = Array.from({ length: 52 }, (_, index) => memory(`mem_${index}`, `导入条目 ${index}`));
    let release!: () => void;
    const held = new Promise<void>((resolve) => { release = resolve; });
    const { page, reads } = await open({
      memories: rows,
      async waitForPage(offset) {
        if (offset > 0) await held;
      },
    });
    await page.getByRole('button', { name: '筛选', exact: true }).click();
    await page.getByTestId('mem-source').selectOption(SOURCE);
    const more = page.getByTestId('mem-load-more');
    await more.click();
    try {
      await expect.poll(() => reads.some((url) => url.searchParams.get('offset') === '50')).toBe(true);
      const firstPage = page.waitForResponse((response) => {
        const url = new URL(response.url());
        return response.ok() && url.pathname === '/v1/memory' && url.searchParams.get('offset') === '0';
      });
      await page.getByRole('button', { name: '刷新记忆库', exact: true }).click();
      await firstPage;
      await expect.poll(() => more.isEnabled()).toBe(true);
    } finally {
      release();
    }
    expect(await page.getByTestId('mem-results').locator('li').count()).toBe(50);
    await more.click();
    await expect.poll(() => page.getByTestId('mem-results').locator('li').count()).toBe(52);
    expect(await more.count()).toBe(0);
  }, CASE_TIMEOUT);

  it('零新增时分别报告重复和跳过', async () => {
    const { page } = await open({
      previewBody: { total: 3, accepted: 1, skipped: 2, skip_reasons: { expired: 2 } },
      commitBody: { total: 3, imported: 0, duplicates: 1, skipped: 2, skip_reasons: { expired: 2 } },
    });
    await previewFile(page);
    await page.getByTestId('import-confirm').click();
    expect(await page.getByTestId('import-result-duplicates').innerText()).toBe('1');
    expect(await page.getByTestId('import-result-skipped').innerText()).toBe('2');
    const result = await page.getByTestId('import-zero-result').innerText();
    expect(result).toContain('可展开查看跳过原因');
    expect(result).not.toContain('已经在库里了');
  }, CASE_TIMEOUT);

  it('G1/G2：详情显示来自 AstrBot；occurred_at 为空时不伪造发生时间', async () => {
    const rows = [memory('mem_imported', '不吃香菜', {
      source: SOURCE, record_id: 'mm_2', memory_type: 'manual_memory', platform: 'aiocqhttp',
      session_id: 'aiocqhttp:FriendMessage:100200300', bot_qq: '200300400', owner_qq: '100200300',
      occurred_at: null, created_at: STAMP, updated_at: STAMP, valid_from: null, valid_to: null,
    })];
    const { page } = await open({ memories: rows });
    await page.getByTestId('mem-results').locator('button.mem-record').first().click();
    await page.getByTestId('mem-import-source').waitFor();
    expect(await page.getByTestId('mem-import-source').innerText()).toContain('来自 AstrBot');
    const times = await page.getByTestId('mem-import-times').innerText();
    expect(times).toContain('原创建时间');
    expect(times).not.toContain('发生时间');
  }, CASE_TIMEOUT);

  it('H1：预览失效时保留文件，一步重新预览', async () => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 }, reducedMotion: 'reduce' });
    contexts.push(context);
    const page = await context.newPage();
    page.setDefaultTimeout(WAIT);
    let previewCalls = 0;
    const sentTokens: (string | undefined)[] = [];
    await context.route('**/v1/**', async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      if (request.method() === 'POST' && url.pathname.endsWith('/preview')) {
        previewCalls += 1;
        return route.fulfill(json(preview({ confirmation_token: `token-${previewCalls}` })));
      }
      if (request.method() === 'POST' && url.pathname.endsWith('/commit')) {
        sentTokens.push(request.headers()['x-ling-import-token']);
        if (sentTokens.at(-1) === 'token-1') {
          return route.fulfill(apiError('conflict', '预览已失效，请重新预览', 409, 'preview_invalid'));
        }
        return route.fulfill(json({ total: 5, imported: 5, duplicates: 0, skipped: 0, skip_reasons: {}, destination: DESTINATION }));
      }
      if (request.method() === 'GET') {
        if (url.pathname === '/v1/auth/me') {
          return route.fulfill(json({
            schema_version: 'v1', test_mode: false, csrf_token: 't', config_revision: 1,
            user: { id: 'u', username: 'test', role: 'owner', subject_id: 'subj_owner', display_name: '小林', must_change_password: false },
          }));
        }
        if (url.pathname === '/v1/memory') {
          return route.fulfill(json({ memories: [], limit: 50, include: null, total: 0, has_more: false, note: '' }));
        }
        if (url.pathname === '/v1/version') return route.fulfill(json({ current: '0.0.0' }));
        if (url.pathname === '/v1/sessions') return route.fulfill(json({ sessions: [] }));
        if (url.pathname === '/v1/memory/purge/status') return route.fulfill(json({ items: [], note: '' }));
      }
      return route.fulfill(apiError('not_found', 'unknown', 404));
    });
    await page.goto(`${baseUrl}/memory?tab=content`, { waitUntil: 'domcontentloaded' });
    await page.getByTestId('mem-import-entry').click();
    await page.getByTestId('import-file-input').setInputFiles(FILE);
    await page.getByTestId('import-confirm').click();
    await page.getByTestId('import-error').waitFor();
    expect(await page.getByTestId('import-error').getAttribute('data-error-detail')).toBe('preview_invalid');
    expect(await page.getByTestId('import-confirm').count()).toBe(0);
    expect(await page.getByTestId('import-expiry').count()).toBe(0);
    const before = previewCalls;
    // 不需要重新选文件：点「重新预览」就够
    await page.getByRole('button', { name: '重新预览' }).click();
    await page.getByTestId('import-confirm').waitFor();
    expect(previewCalls).toBe(before + 1);
    await page.getByTestId('import-confirm').click();
    await page.getByTestId('import-result-imported').waitFor();
    expect(sentTokens).toEqual(['token-1', 'token-2']);
  }, CASE_TIMEOUT);

  /*
   * 大档案走完整流程。判据：**两次请求的字节都等于文件真实大小**（同一份 File，
   * 不经文本中转），且预览/确认/重复预览三次都能完成。
   *
   * 这条能证明：前端没有按 32 MiB 或 5000 条拒绝，也没有把 File 读成文本再发。
   * 不能证明：服务端真的把 5xx 万条都收下了——路由是 mock 的，计数是假数。
   */
  it('大档案（>32 MiB、>5000 条）能走完预览、确认与重复预览', async () => {
    /*
     * 断言的是**实际发出的请求体字节**（`open()` 里已经收集），不是
     * Content-Length 头：Playwright 转发 File 时是 chunked，没有这个头。
     */
    const { page, imports } = await open({
      memories: [],
      previewBody: {
        total: 60_000, accepted: 5_100, duplicates: 40_000, skipped: 4_900,
        skip_reasons: { invalid_record: 4_900 }, sample: [],
      },
      commitBody: { total: 60_000, imported: 5_100, duplicates: 40_000, skipped: 4_900, skip_reasons: { invalid_record: 4_900 } },
    });

    await previewFile(page, largeFile.path);
    expect(await page.getByTestId('import-accepted-value').innerText()).toContain('5100');
    expect(await page.getByTestId('import-file-name').innerText()).toBe(largeFile.name);
    expect(await page.getByTestId('import-file').innerText()).toContain(SIZE_TEXT);

    await page.getByTestId('import-confirm').click();
    await page.getByTestId('import-result-imported').waitFor();
    expect(await page.getByTestId('import-result-imported').innerText()).toContain('5100');

    // 重复预览：从结果页关掉再选同一份文件，预览仍然可用（预览只读）
    await page.getByRole('button', { name: '关闭', exact: true }).click();
    await page.getByTestId('mem-import-entry').click();
    await page.getByTestId('import-file-input').setInputFiles(largeFile.path);
    await page.getByTestId('import-accepted-value').waitFor();
    expect(await page.getByTestId('import-accepted-value').innerText()).toContain('5100');

    // 三次请求都发的是用户选中的同一份 File，字节等于文件真实大小
    const calls = imports.map((call) => ({ path: call.path, bytes: call.bytes }));
    expect(calls).toEqual([
      { path: '/v1/memory/import/preview', bytes: largeFile.bytes },
      { path: '/v1/memory/import/commit', bytes: largeFile.bytes },
      { path: '/v1/memory/import/preview', bytes: largeFile.bytes },
    ]);
    expect(largeFile.bytes).toBeGreaterThan(32 * 1024 * 1024);
  }, CASE_TIMEOUT);

  /*
   * 等待状态与防连点。
   *
   * 判据：预览请求挂起时界面**明说在做什么**（不是假百分比），且连点只发一次
   * 确认请求。能证明：点击去重与等待文案生效。不能证明：真实网速下的观感。
   */
  it('等待时说明在做什么，连点不会发出多份请求', async () => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 }, reducedMotion: 'reduce' });
    contexts.push(context);
    const page = await context.newPage();
    page.setDefaultTimeout(WAIT);
    let previewCalls = 0;
    let commitCalls = 0;
    let reportCommitStarted!: () => void;
    let releasePreview!: () => void;
    let releaseCommit!: () => void;
    const commitStarted = new Promise<void>((resolve) => { reportCommitStarted = resolve; });
    const previewGate = new Promise<void>((resolve) => { releasePreview = resolve; });
    const commitGate = new Promise<void>((resolve) => { releaseCommit = resolve; });

    await context.route('**/v1/**', async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      if (request.method() === 'POST' && url.pathname.endsWith('/preview')) {
        previewCalls += 1;
        await previewGate;
        return route.fulfill(json(preview()));
      }
      if (request.method() === 'POST' && url.pathname.endsWith('/commit')) {
        commitCalls += 1;
        reportCommitStarted();
        await commitGate;
        return route.fulfill(json({ total: 5, imported: 5, duplicates: 0, skipped: 0, skip_reasons: {}, destination: DESTINATION }));
      }
      if (request.method() === 'GET') {
        if (url.pathname === '/v1/auth/me') {
          return route.fulfill(json({
            schema_version: 'v1', test_mode: false, csrf_token: 't', config_revision: 1,
            user: { id: 'u', username: 'test', role: 'owner', subject_id: 'subj_owner', display_name: '小林', must_change_password: false },
          }));
        }
        if (url.pathname === '/v1/memory') {
          return route.fulfill(json({ memories: [], limit: 50, include: null, total: 0, has_more: false, note: '' }));
        }
        if (url.pathname === '/v1/version') return route.fulfill(json({ current: '0.0.0' }));
        if (url.pathname === '/v1/sessions') return route.fulfill(json({ sessions: [] }));
        if (url.pathname === '/v1/memory/purge/status') return route.fulfill(json({ items: [], note: '' }));
      }
      return route.fulfill(apiError('not_found', 'unknown', 404));
    });

    await page.goto(`${baseUrl}/memory?tab=content`, { waitUntil: 'domcontentloaded' });
    await page.getByTestId('mem-import-entry').click();
    await page.getByTestId('import-file-input').setInputFiles(largeFile.path);

    // 预览挂起：要说明在等什么，且不出现伪造的百分比
    const busy = page.getByTestId('import-busy');
    await busy.waitFor();
    const busyText = await busy.innerText();
    expect(busyText).toContain('正在上传并读取这份文件');
    expect(busyText).toContain(SIZE_TEXT);
    expect(busyText).not.toMatch(/\d+\s*%/);
    // 挂起期间文件选择器不可用：避免这一份还没回来就换另一份
    expect(await page.getByTestId('import-file-input').isDisabled()).toBe(true);

    releasePreview();
    await page.getByTestId('import-confirm').waitFor();
    expect(previewCalls).toBe(1);

    /*
     * 连点：在**同一帧**里派发两次 click，早于 React 把按钮改成 disabled。
     *
     * 为什么必须同一帧：等按钮 disabled 之后再点，浏览器会直接丢掉事件，
     * 那时"只发一份请求"是被 disabled 保证的，跟 ref 守卫无关——这样的断言
     * 去掉守卫仍然是绿的（已用变异确认）。真正要拦的是两次点击都读到旧状态
     * 的那个窗口，所以这里用 `page.evaluate` 在同一个任务里连派两次。
     */
    const confirm = page.getByTestId('import-confirm');
    await confirm.evaluate((node: HTMLElement) => {
      node.click();
      node.click();
      node.click();
    });
    const busyCommit = page.getByTestId('import-busy');
    await busyCommit.waitFor();
    expect(await busyCommit.innerText()).toContain('正在写入记忆库');
    await commitStarted;
    expect(await page.getByTestId('import-confirm').isDisabled()).toBe(true);

    releaseCommit();
    await page.getByTestId('import-result-imported').waitFor();
    expect(commitCalls).toBe(1);
    // 结果页如实显示 import 数
    expect(await page.getByTestId('import-result-imported').innerText()).toContain('5');
  }, CASE_TIMEOUT);

  /*
   * 重复占主导 vs 跳过占主导：零可导入时给的下一步必须不同。
   *
   * 两种输入在「可导入 0」这点上结果相同，只有"下一步做什么"能区分它们，
   * 所以这里断言的是 headline 文本，而不是条数。
   */
  /*
   * 零可导入时，重复与跳过是两类必须分别陈述的事实。
   *
   * 这里的四组输入刻意让「可导入 0」在所有情况下都成立——那样只有文案能区分
   * 实现好坏。第一组与第二组的差别**只在于有无跳过**，正是被推翻的那种实现
   * （按数量比大小）会把它们混为一谈的地方。
   */
  it('零可导入时分别陈述重复与跳过，不把混合结果说成"都已经导入过"', async () => {
    const cases = [
      {
        name: '纯重复',
        body: {
          total: 2, accepted: 0, duplicates: 2, skipped: 0,
          skip_reasons: {}, confirmation_token: null, expires_at: null, sample: [],
        },
        expectHeadline: '这些记忆都已经导入过了',
        expectBody: ['无需重新上传', '单条整理', '批量整理'],
        notHeadline: ['跳过', '不满足导入条件'],
      },
      {
        // 验收反例原文：duplicates=2、skipped=3、{invalid_record:2, retention_expired:1}
        name: '混合：重复与跳过打平',
        body: {
          total: 5, accepted: 0, duplicates: 2, skipped: 3,
          skip_reasons: { invalid_record: 2, retention_expired: 1 }, confirmation_token: null, expires_at: null, sample: [],
        },
        expectHeadline: '一部分已经导入过，另一部分被跳过',
        expectBody: ['重复 2 条', '跳过的 3 条', '记录格式不完整', '已超过 Ling 的保留期'],
        notHeadline: ['都已经导入过了', '直接去记忆库看即可'],
      },
      {
        name: '混合：重复占多数',
        body: {
          total: 12_006, accepted: 0, duplicates: 12_000, skipped: 6,
          skip_reasons: { invalid_record: 6 }, confirmation_token: null, expires_at: null, sample: [],
        },
        expectHeadline: '一部分已经导入过，另一部分被跳过',
        expectBody: ['重复 12000 条', '跳过的 6 条'],
        notHeadline: ['都已经导入过了'],
      },
      {
        name: '纯跳过',
        body: {
          total: 12_000, accepted: 0, duplicates: 0, skipped: 12_000,
          skip_reasons: { outside_private_pair: 12_000 }, confirmation_token: null, expires_at: null, sample: [],
        },
        expectHeadline: '不属于你与这个旧 Bot 的私聊',
        expectBody: [],
        notHeadline: ['都已经导入过了', '一部分已经导入过'],
      },
    ];
    for (const item of cases) {
      const { page } = await open({ memories: [], previewBody: item.body });
      await previewFile(page);
      const zero = await page.getByTestId('import-zero').innerText();
      expect(zero, item.name).toContain(item.expectHeadline);
      for (const text of item.expectBody) expect(zero, item.name).toContain(text);
      for (const text of item.notHeadline) expect(zero, item.name).not.toContain(text);
      // 零可导入时没有确认按钮：这条对四组输入都成立，配对正向断言防止空集通过
      expect(await page.getByTestId('import-confirm').count(), item.name).toBe(0);
    }
  }, CASE_TIMEOUT);

  /*
   * 解析报错：服务端读文件失败时，失败原因要能看懂、要能换文件。
   *
   * 两个 detail 分开验：`invalid_encoding` 与 `unsupported_archive` 在 UI 上
   * 文案不同——只用其中一个断言，会漏掉"所有 422 都显示同一句"的实现。
   */
  it('解析报错给出可执行的下一步，且能换文件', async () => {
    for (const [detail, expectText] of [
      ['invalid_encoding', 'UTF-8'],
      ['unsupported_archive', 'JSONL、JSON、LivingMemory CSV 或 Ling 迁移文件'],
    ] as const) {
      const { page, imports } = await open({
        previewError: { code: 'invalid_request', status: 422, detail, message: '读不了这份文件' },
      });
      await previewFile(page);
      const error = page.getByTestId('import-error');
      await error.waitFor();
      expect(await error.getAttribute('data-error-detail')).toBe(detail);
      expect(await error.innerText()).toContain(expectText);
      // 失败不静默：已选文件仍在，且明确说这份用不了
      expect(await page.getByTestId('import-retained-name').innerText()).toBe(FILE.name);
      expect(await page.getByTestId('import-retained-meta').innerText()).toContain('这份文件用不了');
      const chooser = page.waitForEvent('filechooser');
      await page.getByRole('button', { name: '换个文件' }).click();
      expect(await chooser).toBeDefined();
      expect(imports).toHaveLength(1);
    }
  }, CASE_TIMEOUT);
  it('I2：手机 375 宽预览无横向溢出，且能走完导入', async () => {
    const { page } = await open({ mobile: true, memories: [] });
    await page.getByTestId('mem-import-entry').click();
    await page.getByTestId('import-panel').waitFor({ state: 'visible' });
    await page.getByTestId('import-file-input').setInputFiles(FILE);
    await page.getByTestId('import-accepted-value').waitFor();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow).toBeLessThanOrEqual(0);
    await page.getByTestId('import-confirm').click();
    await page.getByTestId('import-result-imported').waitFor();
    expect(await page.getByTestId('import-result-imported').innerText()).toContain('5');
  }, CASE_TIMEOUT);

  /*
   * 手机宽度 + 大档案：文件名条与计数块都不能撑出横向滚动。
   *
   * 用 33 MB 那组常量，是因为长文件名（数字 + 连字符）最容易溢出；
   * 判据是 `scrollWidth - clientWidth <= 0`，不是"看起来换行了"。
   */
  it('I3：手机 375 宽下大档案的文件名与计数不溢出', async () => {
    const { page } = await open({
      mobile: true, memories: [], previewBody: { total: 61_000, accepted: 5_100 },
    });
    await page.getByTestId('mem-import-entry').click();
    await page.getByTestId('import-file-input').setInputFiles(largeFile.path);
    await page.getByTestId('import-accepted-value').waitFor();
    expect(await page.getByTestId('import-file-name').innerText()).toBe(largeFile.name);
    expect(await page.getByTestId('import-file').innerText()).toContain(SIZE_TEXT);
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
  }, CASE_TIMEOUT);
});
