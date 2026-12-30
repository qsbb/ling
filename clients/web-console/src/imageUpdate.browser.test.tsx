import { fileURLToPath } from 'node:url';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { chromium, type Browser, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';
import type { GitUpdateRequest, GitUpdateView, ImageUpdateV2 } from './types';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
let browser: Browser | null = null;
let server: ViteDevServer;
let baseUrl: string;
let launchError: string | null = null;

beforeAll(async () => {
  server = await createServer({
    configFile: false,
    root: ROOT,
    plugins: [react()],
    logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0 },
  });
  await server.listen();
  const address = server.httpServer?.address();
  if (!address || typeof address === 'string') throw new Error('Vite 未提供监听地址');
  baseUrl = `http://127.0.0.1:${address.port}`;
  try {
    browser = await chromium.launch();
  } catch (error) {
    launchError = error instanceof Error ? error.message : String(error);
  }
}, 120_000);

afterAll(async () => {
  await browser?.close();
  await server?.close();
});

async function openUpdatePage(
  page: Page,
  state: string,
  stage: string,
  options: {
    member?: boolean;
    queued?: boolean;
    noTask?: boolean;
    downloadSource?: string;
    requestSource?: string;
    updateView?: () => Partial<ImageUpdateV2>;
    onSubmit?: (body: Record<string, unknown>) => void;
  } = {},
) {
  await page.route('**/*', async (route) => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown;
    if (path.startsWith('/v1/version/git-update')) return route.fallback();
    if (path === '/v1/auth/me') {
      body = {
        schema_version: 'v1',
        user: {
          id: 'user-demo', username: 'demo', role: options.member ? 'member' : 'owner', subject_id: 'subject-demo',
          display_name: '用户', must_change_password: false,
        },
        config_revision: 1,
        test_mode: false,
        csrf_token: 'csrf',
      };
    } else if (path === '/v1/version/image-update-requests' && options.onSubmit) {
      const submission = route.request().postDataJSON();
      options.onSubmit(submission);
      return route.fulfill({ status: 201, json: { request_id: submission.request_id } });
    } else if (path === '/v1/version/image-update') {
      body = {
        schema_version: 'v1', state: 'latest', message: '当前已是最新', checked_at: null,
        current: { version: '0.0.8', commit: null, digest: null }, newer: [], target: null,
        request: options.queued ? {
          request_id: '0123456789abcdef0123456789abcdef',
          download_source: options.requestSource,
        } : null,
        task: options.noTask ? null : {
          state, stage, version: '0.0.8', failed_code: null,
          download_source: options.downloadSource,
          started_at: '2026-11-14T00:00:00Z', finished_at: '2026-11-14T00:05:00Z',
        },
        details: { catalog: {}, updater: {}, backup_gate: null },
        ...options.updateView?.(),
      };
    } else if (path === '/v1/version') {
      body = { current: '0.0.8' };
    } else if (path === '/v1/persona') {
      body = { name: '灵', display_name: '灵' };
    } else if (path === '/v1/sessions') {
      body = { sessions: [] };
    } else if (path.startsWith('/v1/')) {
      return route.fulfill({ status: 404, contentType: 'application/json', body: '{}' });
    } else {
      return route.continue();
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
  });
  await page.goto(`${baseUrl}/settings/about`, { waitUntil: 'domcontentloaded' });
  if (!options.updateView?.().git_mode) await page.getByTestId('image-update-panel').waitFor();
}

it('没有历史备份时，确认一次即可更新；执行进度在刷新后仍可见', async () => {
  if (!browser) throw new Error(`浏览器不可用：${launchError}`);
  const page = await browser.newPage({ viewport: { width: 375, height: 900 } });
  const target = { version: '0.0.9', digest: `ghcr.io/qsbb/ling-api@sha256:${'b'.repeat(64)}`, commit: null };
  const current = { version: '0.0.8', digest: `ghcr.io/qsbb/ling-api@sha256:${'a'.repeat(64)}`, commit: 'c'.repeat(40) };
  const submissions: Record<string, unknown>[] = [];
  const postPaths: string[] = [];
  page.on('request', (request) => {
    if (request.method() === 'POST') postPaths.push(new URL(request.url()).pathname);
  });
  try {
    await openUpdatePage(page, 'succeeded', 'verify', {
      onSubmit: (body) => submissions.push(body),
      updateView: () => ({
        state: 'available', target, current,
        task: submissions.length ? {
          state: 'running', stage: 'backup', version: target.version, failed_code: null,
          request_id: String(submissions[0]?.request_id),
        } : null,
        details: {
          updater: { online: true }, catalog: {},
          backup_gate: { restore_point: false, reason: 'no_manifest' },
        },
      }),
    });
    const primary = page.getByTestId('image-update-primary');
    await expect.poll(() => page.getByTestId('image-update-current').textContent()).toBe('v0.0.8 → v0.0.9');
    expect(await page.getByTestId('image-update-panel').innerText()).not.toContain('ling backup');
    await page.getByText('更新说明', { exact: true }).click();
    expect(await page.getByTestId('image-update-notes-empty').isVisible()).toBe(true);
    await primary.click();
    const plan = page.getByRole('dialog', { name: '安装计划' });
    await plan.waitFor();
    await page.keyboard.press('Escape');
    await plan.waitFor({ state: 'hidden' });
    expect(submissions).toEqual([]);
    await primary.click();
    const confirm = page.getByTestId('image-update-confirm');
    await expect.poll(() => confirm.innerText()).toContain('如需迁移数据库，更新前会自动备份');
    expect(submissions).toHaveLength(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.getByTestId('image-update-submit').click();
    await expect.poll(() => submissions).toMatchObject([{
      target_digest: target.digest, expected_current_digest: current.digest,
      expected_current_commit: current.commit, operator_confirmed: true,
    }]);
    const stage = page.getByTestId('image-update-conclusion');
    await expect.poll(() => stage.innerText()).toContain('备份');
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect.poll(() => stage.innerText()).toContain('备份');
    expect(await page.getByTestId('image-update-details').count()).toBe(0);
    expect(postPaths).toEqual(['/v1/version/image-update-requests']);
  } finally {
    await page.close();
  }
}, 30_000);

it('确认打开后，如果轮询发现同版本的摘要已变，不能静默提交新目标', async () => {
  if (!browser) throw new Error(`浏览器不可用：${launchError}`);
  const page = await browser.newPage();
  const digest = (c: string) => `ghcr.io/qsbb/ling-api@sha256:${c.repeat(64)}`;
  const current = { version: '0.0.8', digest: digest('a'), commit: 'c'.repeat(40) };
  const submissions: Record<string, unknown>[] = [];
  let targetDigest = digest('b');
  let latestRead = '';
  try {
    await page.clock.install();
    await openUpdatePage(page, 'succeeded', 'verify', {
      noTask: true,
      onSubmit: (body) => submissions.push(body),
      updateView: () => {
        latestRead = targetDigest;
        return {
          state: 'available', current,
          target: { version: '0.0.9', digest: targetDigest, commit: null },
        };
      },
    });
    const primary = page.getByTestId('image-update-primary');
    await page.getByTestId('image-update-details-toggle').click();
    await primary.click();
    await page.getByTestId('image-update-confirm').waitFor();
    targetDigest = digest('d');
    await page.clock.fastForward(16_000);
    await expect.poll(() => latestRead).toBe(digest('d'));
    // 诊断读取的是轮询后的目标；确认仍绑定打开时的旧摘要。
    await page.locator(`[title="${digest('d')}"]`).waitFor();
    await page.getByTestId('image-update-submit').click();
    await expect.poll(() => page.getByTestId('image-update-submit-error').innerText())
      .toContain('请重新确认更新');
    expect(submissions).toEqual([]);
    await primary.click();
    await page.getByTestId('image-update-submit').click();
    await expect.poll(() => submissions).toMatchObject([{ target_digest: digest('d') }]);
  } finally {
    await page.close();
  }
}, 30_000);

describe('更新任务进度入口', () => {
  it('轮询展示实际下载字节，区分无进展、解压与状态过期', async () => {
    if (!browser) throw new Error(`浏览器不可用：${launchError}`);
    const page = await browser.newPage({ viewport: { width: 320, height: 850 } });
    const timestamp = Date.parse('2026-11-30T04:00:00Z');
    let currentBytes = 10;
    let totalBytes: number | null = 100;
    let lastProgress = timestamp - 121_000;
    let layerState = 'downloading';
    let online = true;
    let state = 'running';
    try {
      await page.clock.install({ time: timestamp });
      await openUpdatePage(page, 'running', 'prepare', {
        updateView: () => ({
          task: {
            state, stage: 'prepare', version: '0.1.1', failed_code: state === 'running' ? null : 'pull_timeout',
            progress: {
              step: 'pull_prefetch', started_at: new Date(timestamp - 150_000).toISOString(),
              last_progress_at: new Date(lastProgress).toISOString(),
              download: {
                observed_layers: 3, completed_layers: 1, cached_layers: 1,
                active_layer: { number: 3, state: layerState, current_bytes: currentBytes, total_bytes: totalBytes },
              },
            },
          },
          details: {
            catalog: {}, backup_gate: null,
            updater: { online, state: 'busy', updated_at: new Date(timestamp - 2_000).toISOString() },
          },
        }),
      });
      await page.getByTestId('image-update-primary').click();
      const detail = page.getByTestId('image-update-operation');
      await expect.poll(() => detail.innerText()).toContain('久无新进展');
      expect(await detail.getByRole('progressbar').getAttribute('value')).toBe('10');
      currentBytes = 25;
      lastProgress = timestamp + 1_000;
      await page.clock.fastForward(10_000);
      await expect.poll(() => detail.innerText()).toContain('25%');
      expect(await detail.innerText()).not.toContain('久无新进展');
      totalBytes = null;
      await page.clock.fastForward(10_000);
      await expect.poll(() => detail.getByRole('progressbar').count()).toBe(0);
      layerState = 'extracting';
      await page.clock.fastForward(10_000);
      await expect.poll(() => detail.innerText()).toContain('正在解压');
      expect(await detail.getByRole('progressbar').count()).toBe(0);
      online = false;
      await page.clock.fastForward(10_000);
      await expect.poll(() => detail.innerText()).toContain('状态已过期');
      expect(await detail.innerText()).not.toContain('久无新进展');
      state = 'failed_not_started';
      await page.clock.fastForward(10_000);
      await expect.poll(() => page.getByTestId('image-update-last-task').innerText()).toContain('超时');
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
    } finally {
      await page.close();
    }
  }, 30_000);

  for (const noTask of [true, false]) {
    it(`排队时显示等待状态，${noTask ? '没有旧任务' : '保留旧任务'}`, async (ctx) => {
      if (!browser) {
        console.warn(`[imageUpdate.browser] 浏览器不可用：${launchError}`);
        ctx.skip();
        return;
      }
      const page = await browser.newPage();
      try {
        await openUpdatePage(page, 'succeeded', 'verify', { queued: true, noTask });
        await page.getByTestId('image-update-primary').click();
        const detail = page.getByTestId('image-update-task-detail');
        await expect.poll(() => detail.innerText()).toContain('正在等待更新器开始');
        expect(await detail.innerText()).not.toContain('用时 5 分钟');
        expect(await detail.locator('[data-progress-state="done"]').count()).toBe(0);
      } finally {
        await page.close();
      }
    }, 30_000);
  }

  for (const [source, expected] of [
    ['direct', '直连 GHCR'],
    ['gh_proxy', 'GH-Proxy 主站'],
    ['gh_proxy_hk', 'GH-Proxy hk 线路'],
    ['gh_proxy_edgeone', 'GH-Proxy EdgeOne 线路'],
    ['mirror', '自定义加速仓库'],
    [undefined, '未记录'],
  ] as const) {
    it(`排队时显示当前请求的来源 ${source ?? '未知'}`, async () => {
      if (!browser) throw new Error(`浏览器不可用：${launchError}`);
      const page = await browser.newPage({ viewport: { width: 320, height: 720 } });
      try {
        await openUpdatePage(page, 'succeeded', 'verify', {
          queued: true, requestSource: source, downloadSource: 'gh_proxy_hk',
        });
        await page.getByTestId('image-update-primary').click();
        await expect.poll(() => page.getByTestId('image-update-task-source').textContent())
          .toContain(expected);
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
          .toBe(true);
      } finally {
        await page.close();
      }
    }, 30_000);
  }

  it('仅有排队任务时显示任务自己的来源', async () => {
    if (!browser) throw new Error(`浏览器不可用：${launchError}`);
    const page = await browser.newPage();
    try {
      await openUpdatePage(page, 'queued', 'prepare', { downloadSource: 'gh_proxy_edgeone' });
      await page.getByTestId('image-update-primary').click();
      await expect.poll(() => page.getByTestId('image-update-task-source').textContent())
        .toContain('GH-Proxy EdgeOne 线路');
    } finally {
      await page.close();
    }
  }, 30_000);

  for (const state of ['succeeded', 'failed_not_started', 'needs_manual']) {
    it(`${state} 的任务刷新后仍可查看阶段及固定耗时`, async (ctx) => {
      if (!browser) {
        console.warn(`[imageUpdate.browser] 浏览器不可用：${launchError}`);
        ctx.skip();
        return;
      }
      const page = await browser.newPage();
      try {
        await openUpdatePage(page, state, 'backup');
        for (let i = 0; i < 2; i += 1) {
          const toggle = page.getByTestId('image-update-last-progress');
          await toggle.click();
          await expect.poll(() => page.getByTestId('image-update-elapsed').textContent())
            .toContain('用时 5 分钟');
          if (state !== 'succeeded') {
            await expect.poll(() => page.locator('[data-progress-state="stopped"]').count()).toBe(1);
          }
          await page.reload({ waitUntil: 'domcontentloaded' });
          await page.getByTestId('image-update-panel').waitFor();
        }
      } finally {
        await page.close();
      }
    }, 30_000);
  }

  it('执行结束但缺少三项核验依据时显示待核验', async () => {
    if (!browser) throw new Error(`浏览器不可用：${launchError}`);
    const page = await browser.newPage({ viewport: { width: 375, height: 800 } });
    try {
      await openUpdatePage(page, 'succeeded', 'verify', {
        updateView: () => ({
          task: {
            state: 'succeeded', stage: 'verify', stage_message: '正在验证新版本',
            version: '0.0.8', failed_code: null,
          },
        }),
      });
      await page.getByTestId('image-update-last-progress').click();
      const detail = page.getByTestId('image-update-task-detail');
      await expect.poll(() => detail.innerText()).toContain('更新已执行，版本待核验');
      expect(await detail.innerText()).not.toContain('已验证新版本');
      expect(await detail.innerText()).not.toContain('正在验证新版本');
      expect(await detail.innerText()).not.toContain('镜像下载阶段');
    } finally {
      await page.close();
    }
  }, 30_000);

  it('运行中阶段未知时不伪造阶段进度', async (ctx) => {
    if (!browser) {
      console.warn(`[imageUpdate.browser] 浏览器不可用：${launchError}`);
      ctx.skip();
      return;
    }
    const page = await browser.newPage();
    try {
      await openUpdatePage(page, 'running', 'unknown_stage');
      await page.getByTestId('image-update-primary').click();
      await expect.poll(() => page.getByTestId('image-update-task-detail').innerText())
        .toContain('阶段信息未知');
      expect(await page.locator('[data-progress-state]').count()).toBe(0);
    } finally {
      await page.close();
    }
  }, 30_000);
});

describe('镜像下载方式', () => {
  function planView(updater: ImageUpdateV2['details']['updater']): Partial<ImageUpdateV2> {
    return {
      state: 'available',
      current: { version: '0.0.8', digest: `ghcr.io/qsbb/ling-api@sha256:${'a'.repeat(64)}`, commit: 'c'.repeat(40) },
      target: { version: '0.0.9', digest: `ghcr.io/qsbb/ling-api@sha256:${'b'.repeat(64)}`, commit: null },
      details: { catalog: {}, updater, backup_gate: null },
    };
  }

  it('键盘切换只影响本次计划，取消后恢复直连，上一条成功记录不代选', async () => {
    if (!browser) throw new Error(`浏览器不可用：${launchError}`);
    const page = await browser.newPage({ viewport: { width: 320, height: 568 } });
    const submissions: Record<string, unknown>[] = [];
    try {
      await openUpdatePage(page, 'succeeded', 'verify', {
        downloadSource: 'gh_proxy_hk',
        onSubmit: (body) => submissions.push(body),
        updateView: () => planView({ online: true, mirror_available: false, download_sources: ['direct', 'gh_proxy_hk'] }),
      });
      const primary = page.getByTestId('image-update-primary');
      const summary = page.locator('.update-download-options > summary');
      await primary.click();
      expect(await summary.innerText()).toContain('直连 GHCR');
      await summary.press('Enter');
      const hk = page.getByRole('radio', { name: 'GH-Proxy hk 线路' });
      expect(await hk.evaluate(el => el.closest('label')?.innerText)).toContain('上次使用');
      expect(await page.getByRole('radio', { name: 'GH-Proxy 主站' }).isDisabled()).toBe(true);
      await page.getByRole('radio', { name: '直连 GHCR' }).press('ArrowDown');
      expect(await hk.isChecked()).toBe(true);
      await summary.press('Space');
      expect(await summary.innerText()).toContain('GH-Proxy hk 线路');
      expect(await hk.isVisible()).toBe(false);
      await page.getByRole('button', { name: '关闭安装计划' }).click();
      expect(await primary.evaluate(el => document.activeElement === el)).toBe(true);
      expect(submissions).toEqual([]);
      await primary.click();
      expect(await summary.innerText()).toContain('直连 GHCR');
      await page.getByTestId('image-update-submit').click();
      await expect.poll(() => submissions.length).toBe(1);
      expect(submissions[0]).not.toHaveProperty('download_source');
    } finally {
      await page.close();
    }
  });

  it('收起后轮询发现线路失效，提示并等待用户改用直连', async () => {
    if (!browser) throw new Error(`浏览器不可用：${launchError}`);
    const page = await browser.newPage({ viewport: { width: 375, height: 812 } });
    const submissions: Record<string, unknown>[] = [];
    let mirror = true;
    try {
      await page.clock.install();
      await openUpdatePage(page, 'succeeded', 'verify', {
        noTask: true,
        onSubmit: (body) => submissions.push(body),
        updateView: () => planView({ online: true, mirror_available: mirror, download_sources: ['direct', 'mirror'] }),
      });
      await page.getByTestId('image-update-primary').click();
      const summary = page.locator('.update-download-options > summary');
      await summary.click();
      await page.getByText('由部署配置提供', { exact: true }).click();
      await summary.click();
      const submit = page.getByTestId('image-update-submit');
      expect(await submit.isEnabled()).toBe(true);
      mirror = false;
      await page.clock.fastForward(16_000);
      const restore = page.getByRole('button', { name: '改用直连' });
      await restore.waitFor({ timeout: 3000 });
      expect(await submit.isDisabled()).toBe(true);
      expect(await summary.innerText()).toContain('自定义加速仓库');
      await restore.click();
      expect(await summary.innerText()).toContain('直连 GHCR');
      expect(submissions).toEqual([]);
      await submit.click();
      await expect.poll(() => submissions.length).toBe(1);
      expect(submissions[0]).not.toHaveProperty('download_source');
    } finally {
      await page.close();
    }
  });

  for (const width of [375, 1440]) {
    for (const source of ['gh_proxy', 'gh_proxy_hk', 'gh_proxy_edgeone', 'mirror']) {
    it(`${width}px 下选择 ${source} 并提交`, async (ctx) => {
      if (!browser) {
        console.warn(`[imageUpdate.browser] 浏览器不可用：${launchError}`);
        ctx.skip();
        return;
      }
      const page = await browser.newPage({ viewport: { width, height: 900 } });
      const current = `ghcr.io/qsbb/ling-api@sha256:${'a'.repeat(64)}`;
      const target = `ghcr.io/qsbb/ling-api@sha256:${'b'.repeat(64)}`;
      let checked = false;
      let submitted: Record<string, unknown> | null = null;
      try {
        await page.route('**/*', async (route) => {
          const path = new URL(route.request().url()).pathname;
          let body: unknown;
          if (path === '/v1/auth/me') {
            body = {
              schema_version: 'v1',
              user: { id: 'demo', username: 'demo', role: 'owner', subject_id: 'subject-demo',
                display_name: '用户', must_change_password: false },
              config_revision: 1, test_mode: false, csrf_token: 'csrf',
            };
          } else if (path === '/v1/version/image-update-checks') {
            checked = true;
            body = { request_id: route.request().postDataJSON().request_id };
          } else if (path === '/v1/version/image-update-requests') {
            submitted = route.request().postDataJSON();
            body = { request_id: submitted?.request_id, state: 'requested' };
          } else if (path === '/v1/version/image-update') {
            body = {
              schema_version: 'v1', state: 'available', message: '发现新版，可以更新。',
              checked_at: checked ? '2026-11-14T00:00:01Z' : null,
              current: { version: '0.0.8', commit: 'c'.repeat(40), digest: current },
              newer: [], target: { version: '0.0.9', digest: target, commit: null }, task: null,
              details: {
                catalog: {},
                updater: {
                  online: true, mirror_available: true,
                  download_sources: ['direct', 'gh_proxy', 'gh_proxy_hk', 'gh_proxy_edgeone', 'mirror'],
                },
                backup_gate: null,
              },
            };
          } else if (path === '/v1/version') {
            body = { current: '0.0.8' };
          } else if (path === '/v1/persona') {
            body = { name: '灵', display_name: '灵' };
          } else if (path === '/v1/sessions') {
            body = { sessions: [] };
          } else if (path.startsWith('/v1/')) {
            return route.fulfill({ status: 404, contentType: 'application/json', body: '{}' });
          } else {
            return route.continue();
          }
          return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
        });
        await page.goto(`${baseUrl}/settings/about`, { waitUntil: 'domcontentloaded' });
        await page.getByTestId('image-update-primary').click();
        await page.getByTestId('image-update-confirm').waitFor();
        await page.locator('.update-download-options > summary').click();
        await page.locator(`input[name="image-download-source"][value="${source}"]`).check();
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        await page.getByTestId('image-update-submit').click();
        await expect.poll(() => submitted).toMatchObject({
          download_source: source, target_digest: target, expected_current_digest: current,
        });
      } finally {
        await page.close();
      }
    }, 30_000);
    }
  }

  for (const state of ['running', 'succeeded']) {
    it(`${state} 的进度与最近任务显示记录的线路`, async (ctx) => {
      if (!browser) {
        console.warn(`[imageUpdate.browser] 浏览器不可用：${launchError}`);
        ctx.skip();
        return;
      }
      const page = await browser.newPage({ viewport: { width: 375, height: 900 } });
      try {
        await openUpdatePage(page, state, 'prepare', { downloadSource: 'gh_proxy_hk' });
        const toggle = state === 'running'
          ? page.getByTestId('image-update-primary')
          : page.getByTestId('image-update-last-progress');
        await toggle.click();
        await expect.poll(() => page.getByTestId('image-update-task-source').textContent())
          .toContain('GH-Proxy hk 线路');
        await page.getByTestId('image-update-details-toggle').click();
        await expect.poll(() => page.getByTestId('image-update-detail-task').textContent())
          .toContain('下载方式 GH-Proxy hk 线路');
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      } finally {
        await page.close();
      }
    }, 30_000);
  }
});

describe('Git 源码更新', () => {
  const current = 'a'.repeat(40);
  const target = 'b'.repeat(40);
  const probe = () => ({
    git_mode: true, image_mode: false,
    current: { version: '0.5.2', commit: current, digest: null },
  });

  for (const width of [320, 1280]) {
    it('本机版本领先时仍能检查更新，不显示错误或降级操作 ' + width, async () => {
      if (!browser) throw new Error(launchError ?? '浏览器不可用');
      const page = await browser.newPage({ viewport: { width, height: 850 } });
      const message = '本机版本领先于所选分支，已包含该分支的全部提交。';
      const view: GitUpdateView = {
        state: 'current', current, deployed: current, target, previous: null, version: '0.5.2',
        generation: 'ahead', checked_at: null, branch: 'main', message, subjects: [], count: 0,
        web_changed: false, online: true, busy: false, queued: false, matches: true,
        can_check: true, can_apply: false, can_rollback: false,
      };
      try {
        await page.addInitScript(mode => localStorage.setItem('ling.theme', mode), width === 320 ? 'dark' : 'light');
        await page.route('**/v1/version/git-update*', route => route.fulfill({ json: view }));
        await openUpdatePage(page, '', '', { updateView: probe });
        const note = page.getByText(message);
        await note.waitFor();
        expect(await note.evaluate(el => el.classList.contains('up-error'))).toBe(false);
        expect(await page.getByRole('button', { name: '检查更新', exact: true }).isEnabled()).toBe(true);
        expect(await page.getByRole('button', { name: /更新至|备份并更新/ }).count()).toBe(0);
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      } finally { await page.close(); }
    });

    it('升级按真实分支步骤确认，后台检查不会丢弃相同计划 ' + width, async () => {
      if (!browser) throw new Error(launchError ?? '浏览器不可用');
      const page = await browser.newPage({ viewport: { width, height: 850 } });
      const requests: GitUpdateRequest[] = [];
      let view: GitUpdateView = {
        state: 'upgrade_ready', current, deployed: current, target, previous: null, version: '0.5.3',
        generation: 'old', checked_at: null, branch: 'main', schema: '0185_video_review',
        migration: '0186_merge_voice_video', migration_steps: ['0175_voice_calls', '0186_merge_voice_video'],
        migration_count: 2, message: null, subjects: ['技术详情'], count: 20, web_changed: true, online: true,
        busy: false, queued: false, matches: true, can_check: true, can_apply: false, can_rollback: false,
        can_upgrade: true, release_tag: 'v0.6.0', plan_id: 'pinned', instance: 'executor',
        release_summary: '新增通话和视频', effects: ['检查通话设置。'], checks: 'regression_failed',
      };
      try {
        await page.addInitScript(mode => localStorage.setItem('ling.theme', mode), width === 320 ? 'dark' : 'light');
        await page.route('**/v1/version/git-update*', async route => {
          if (route.request().method() === 'POST') {
            requests.push(route.request().postDataJSON());
            return route.fulfill({ status: 202, json: { queued: true } });
          }
          return route.fulfill({ json: view });
        });
        await openUpdatePage(page, '', '', { updateView: probe });
        const button = (name: string) => page.getByRole('button', { name, exact: true });
        await page.getByText('可升级至 v0.6.0').waitFor();
        await page.getByText('新增通话和视频').waitFor();
        await page.getByText(/常规测试未通过，相关功能可能异常/).waitFor();
        expect(await page.getByText('技术详情').isVisible()).toBe(false);
        await page.getByText(/更新详情 · 20 次提交/).click();
        await page.getByText(/0175_voice_calls → 0186_merge_voice_video/).waitFor();
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
        await button('备份并更新').click();
        const dialog = page.getByRole('dialog');
        expect(await dialog.innerText()).toContain('0185 → 0186，共 2 步');
        expect(await dialog.innerText()).toContain('检查通话设置。');
        expect(await dialog.innerText()).toContain('常规测试未通过');
        expect(await dialog.innerText()).not.toContain('此次操作不备份');
        expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
        view = { ...view, busy: true, state: 'checking', action: 'check', can_upgrade: false,
          plan_id: null, target: null, generation: 'checking' };
        await dialog.getByText('正在复核计划…').waitFor({ timeout: 9000 });
        expect(await button('确认备份并更新').isDisabled()).toBe(true);
        view = { ...view, busy: false, state: 'upgrade_ready', can_upgrade: true, target, checks: 'passed',
          plan_id: width === 320 ? 'renewed' : 'pinned', generation: 'fresh' };
        if (width === 320) {
          await dialog.waitFor({ state: 'hidden' });
          expect(requests).toHaveLength(0);
          await button('备份并更新').click();
        }
        await dialog.getByText(/常规测试未通过/).waitFor({ state: 'hidden' });
        await button('确认备份并更新').click();
        await expect.poll(() => requests).toEqual([{ action: 'upgrade', current, target, generation: 'fresh' }]);
      } finally { await page.close(); }
    }, 25000);
  }

  it('提交回执丢失后通过原任务显示实际结果，不再安装第二次', async () => {
    if (!browser) throw new Error(launchError ?? '浏览器不可用');
    const page = await browser.newPage({ viewport: { width: 390, height: 780 } });
    const requests: GitUpdateRequest[] = [];
    const view: GitUpdateView = {
      state: 'available', current, deployed: current, target, previous: null, version: '0.5.3',
      generation: 'accepted-task', checked_at: null, branch: 'main', message: null, subjects: ['修复'], count: 1,
      web_changed: false, online: true, busy: false, queued: false, matches: true, can_check: true, can_apply: true,
      can_rollback: false,
    };
    try {
      await page.route('**/v1/version/git-update*', async route => {
        if (route.request().method() === 'POST') {
          requests.push(route.request().postDataJSON());
          return route.abort();
        }
        return route.fulfill({ json: requests.length ? { ...view, current: target, deployed: target,
          previous: current, task_id: view.generation, generation: 'fresh', can_apply: false,
          action: 'apply', state: 'succeeded', newer_available: true } : view });
      });
      await openUpdatePage(page, '', '', { updateView: probe });
      const button = (name: string) => page.getByRole('button', { name, exact: true });
      await button('更新至 bbbbbbb').click();
      await button('确认更新并重启').click();
      await page.getByText('已安装所选提交，分支还有新版本。').waitFor();
      expect(await page.getByText(/未收到提交回执/).count()).toBe(0);
      expect(requests).toEqual([{ action: 'apply', current, generation: view.generation, target }]);
    } finally { await page.close(); }
  });

  it('完整展示阻碍，较新的发布只会生成更新计划，保存设置使用最新状态', async () => {
    if (!browser) throw new Error(launchError ?? '浏览器不可用');
    const page = await browser.newPage({ viewport: { width: 375, height: 825 } });
    const requests: GitUpdateRequest[] = [];
    let view: GitUpdateView = {
      state: 'blocked', current, deployed: current, target: 'c'.repeat(40), previous: null, version: '0.5.3',
      generation: 'old', checked_at: null, branch: 'main', message: '需要核对数据库', subjects: ['说明'], count: 5,
      web_changed: true, online: true, busy: false, queued: false, matches: true, can_check: true, can_apply: false,
      can_rollback: false, blockers: ['需要核对数据库', '尚缺验证'], can_configure: true, source_supported: true,
      source_url: 'https://github.com/qsbb/ling.git', can_stage: true, catalog_supported: true,
      releases: [{ tag: 'v0.6.0', commit: target, forward: true, eligible: true }],
    };
    try {
      await page.route('**/v1/version/git-update*', async route => {
        if (route.request().method() === 'POST') {
          const body = route.request().postDataJSON();
          requests.push(body);
          if (body.action === 'stage') view = { ...view, target, state: 'available', blockers: [],
            release_tag: 'v0.6.0', message: null, can_apply: true, generation: 'prepared' };
          return route.fulfill({ status: 202, json: { queued: true } });
        }
        return route.fulfill({ json: view });
      });
      await openUpdatePage(page, '', '', { updateView: probe });
      const button = (name: string) => page.getByRole('button', { name, exact: true });
      await page.getByText('尚缺验证').waitFor();
      expect(await page.getByText('需要核对数据库').count()).toBe(1);
      await button('选择 v0.6.0').click();
      await page.getByText('可升级至 v0.6.0').waitFor();
      expect(await button('回退至 v0.6.0').count()).toBe(0);
      expect(requests).toEqual([{ action: 'stage', current, generation: 'old', target }]);
      await button('更新设置').click();
      await button('自定义 URL').click();
      const field = page.getByRole('textbox', { name: 'Git 仓库 URL' });
      const custom = 'https://git.example.org/team/ling.git';
      await field.fill(custom);
      await page.getByRole('checkbox').check();
      view = { ...view, generation: 'fresh', checked_at: '2026-01-02T00:00:00Z' };
      await page.locator('.up-checked').waitFor({ state: 'attached', timeout: 9000 });
      expect(await field.inputValue()).toBe(custom);
      await button('确认切换').click();
      await expect.poll(() => requests[1]).toEqual({ action: 'source', url: custom, trusted: true,
        generation: 'fresh', current });
    } finally { await page.close(); }
  }, 20000);

  for (const width of [320, 1280]) {
    for (const action of ['upgrade', 'tools'] as const) {
      it('按已核对的计划确认' + action + '，宽度 ' + width, async () => {
        if (!browser) throw new Error(launchError ?? '浏览器不可用');
        const page = await browser.newPage({ viewport: { width, height: 850 } });
        page.setDefaultTimeout(6000);
        const requests: GitUpdateRequest[] = [];
        const generation = 'upd_' + '4'.repeat(32);
        const upgrade = action === 'upgrade';
        const state: GitUpdateView = {
          state: upgrade ? 'upgrade_ready' : 'blocked', current, deployed: current, target, previous: null,
          version: '0.5.3', generation, checked_at: null, branch: 'main', schema: '0172_daily_planning',
          migration: upgrade ? '0174_search' : null, migration_count: upgrade ? 2 : 0,
          message: null, subjects: ['变更说明'], count: 1, web_changed: true, online: true, busy: false,
          queued: false, matches: true, can_check: true, can_apply: false, can_rollback: false,
          runtime_changed: upgrade, builder_changed: upgrade, target_version: '0.5.4',
          can_upgrade: upgrade, can_tools: !upgrade, checks: 'passed',
        };
        try {
          await page.route('**/v1/version/git-update*', async route => {
            if (route.request().method() === 'POST') {
              requests.push(route.request().postDataJSON());
              return route.fulfill({ status: 202, json: { queued: true } });
            }
            return route.fulfill({ json: state });
          });
          await openUpdatePage(page, '', '', { updateView: probe });
          const button = page.getByRole('button', { name: upgrade ? '备份并更新' : '升级更新服务', exact: true });
          await button.waitFor();
          if (upgrade) {
            await page.getByText(/0172 → 0174，.*2 步/).waitFor();
            await page.getByText(/更换运行镜像.*更新网页构建环境/).waitFor();
          } else await page.getByText(/宿主已核准此工具包/).waitFor();
          expect(await page.getByText(/日程数据已就绪|单独刷新今天/).count()).toBe(0);
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
          expect(requests).toHaveLength(0);
          await button.click();
          await expect.poll(() => requests).toEqual([{ action, current, target, generation }]);
        } finally { await page.close(); }
      });
    }

    it('日程升级单独确认，维护期间只读进度，禁止有损回退，宽度 ' + width, async () => {
      if (!browser) throw new Error(launchError ?? '浏览器不可用');
      const page = await browser.newPage({ viewport: { width, height: 850 } });
      page.setDefaultTimeout(8500);
      const requests: GitUpdateRequest[] = [];
      const generation = 'upd_' + '1'.repeat(32);
      const state: GitUpdateView = {
        state: 'upgrade_ready', current, deployed: current, target, previous: null,
        version: '0.5.3', generation, checked_at: null, branch: 'main', migration: '0172_daily_planning',
        message: null, subjects: ['日程升级'], count: 1, web_changed: true, online: true, busy: false,
        queued: false, matches: true, can_check: true, can_apply: false, can_rollback: false,
        can_upgrade: true, bridge: true,
      };
      let reconnect = false;
      let progressStage = 'drilling';
      try {
        await page.route('**/v1/version/git-update*', async route => {
          if (route.request().method() === 'POST') {
            requests.push(route.request().postDataJSON());
            return route.fulfill({ status: 202, json: { queued: true } });
          }
          if (route.request().url().endsWith('-progress')) {
            expect(route.request().headers()['x-ling-task']).toBe(generation);
            return route.fulfill({ json: { stage: progressStage } });
          }
          if (requests.length && !reconnect) return route.abort();
          return route.fulfill({ json: !reconnect ? state : {
            ...state, state: 'succeeded', action: 'upgrade', can_upgrade: false,
            current: target, deployed: target, schema: state.migration, bridge: false, previous: current,
            history: [{ commit: current, rollback_blocked: true }], can_rollback: true,
          } });
        });
        await openUpdatePage(page, '', '', { updateView: probe });
        const button = (name: string) => page.getByRole('button', { name, exact: true });
        await page.getByText(/查看更新详情/).click();
        await page.getByText(/0171 → 0172/).waitFor();
        expect(requests).toHaveLength(0);
        expect(await button('更新至 bbbbbbb').count()).toBe(0);
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        await button('备份并更新').click();
        await page.getByText('正在验证备份能否恢复…').waitFor();
        expect(await button('检查更新').isDisabled()).toBe(true);
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        progressStage = 'maintenance';
        await page.getByText('升级结果待核对').waitFor();
        await page.getByText(/请管理员核对原任务/).waitFor();
        expect(await button('备份并更新').count()).toBe(0);
        expect(await button('检查更新').isDisabled()).toBe(true);
        reconnect = true;
        await button('刷新页面').waitFor();
        await page.getByText('不可回退').waitFor();
        expect(await button('回退至 aaaaaaa').count()).toBe(0);
        expect(requests).toEqual([{ action: 'upgrade', current, target, generation }]);
      } finally {
        await page.close();
      }
    }, 30_000);
  }

  for (const width of [375, 1280]) {
    it('检查、确认、服务中断后重连并回退，宽度 ' + width, async () => {
      if (!browser) throw new Error(launchError ?? '浏览器不可用');
      const page = await browser.newPage({ viewport: { width, height: 850 } });
      page.setDefaultTimeout(8500);
      const requests: GitUpdateRequest[] = [];
      const paths: string[] = [];
      let disconnect = false;
      let state: GitUpdateView = {
        state: 'idle', current, deployed: current, previous: null, target: null,
        version: '0.5.2', generation: 'first', checked_at: null, branch: 'main',
        message: null, subjects: [], count: 0, web_changed: false, online: true, busy: false,
        queued: false, matches: true, can_check: true, can_apply: false, can_rollback: false,
      };
      page.on('request', req => paths.push(new URL(req.url()).pathname));
      try {
        await page.route('**/v1/version/git-update*', async route => {
          if (route.request().method() === 'POST') {
            const body: GitUpdateRequest = route.request().postDataJSON();
            requests.push(body);
            expect(route.request().headers()['x-ling-update']).toBe('1');
            if (body.action === 'check') {
              state = { ...state, state: 'available', target, count: 1, subjects: ['更新页面'], checks: 'regression_pending',
                can_apply: true, generation: 'second', web_changed: true };
            } else if (body.action === 'apply') {
              disconnect = true;
              state = { ...state, state: 'succeeded', can_apply: false, generation: 'third',
                deployed: target, matches: false, can_check: false };
            } else {
              state = { ...state, state: 'rolled_back', current, deployed: current, target: current,
                previous: target, generation: 'fourth' };
            }
            return route.fulfill({ status: 202, json: { queued: true } });
          }
          if (disconnect) {
            disconnect = false;
            return route.abort();
          }
          return route.fulfill({ json: state });
        });
        await openUpdatePage(page, '', '', { updateView: probe });
        const button = (name: string) => page.getByRole('button', { name, exact: true });
        await button('检查更新').click();
        await page.getByText('更新页面', { exact: true }).waitFor();
        await page.getByText(/常规测试仍在运行/).waitFor();
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        await button('更新至 bbbbbbb').click();
        await page.getByRole('dialog').getByText(/常规测试仍在运行/).waitFor();
        await page.getByRole('dialog').getByText('取消').click();
        expect(requests).toHaveLength(1);
        await button('更新至 bbbbbbb').click();
        await button('确认更新并重启').click();
        await page.getByText(/正在重新连接/).waitFor();
        await page.getByText('运行版本尚未核实').waitFor();
        expect(await page.getByText('更新完成').count()).toBe(0);
        expect(requests).toHaveLength(2);
        state = { ...state, matches: true, current: target, previous: current,
          can_rollback: true, can_check: true };
        await page.getByText('更新完成').waitFor();
        await button('刷新页面').waitFor();
        await button('回退至 aaaaaaa').click();
        await button('确认回退并重启').click();
        await page.getByText('已回退到上一版').waitFor();
        expect(requests).toEqual([
          { action: 'check', current, target: null, generation: 'first' },
          { action: 'apply', current, target, generation: 'second' },
          { action: 'rollback', current: target, target: current, generation: 'third' },
        ]);
        expect(paths).not.toContain('/v1/version/check-release');
        expect(paths).not.toContain('/v1/version/image-update-requests');
      } finally {
        await page.close();
      }
    }, 35000);
  }

  it('成员只看当前版本，不请求分支或提交信息', async () => {
    if (!browser) throw new Error(launchError ?? '浏览器不可用');
    const page = await browser.newPage();
    try {
      const paths: string[] = [];
      page.on('request', req => paths.push(new URL(req.url()).pathname));
      await openUpdatePage(page, '', '', { updateView: probe, member: true });
      await page.getByText('源码部署').waitFor({ timeout: 5000 });
      expect(await page.getByText('检查更新').count()).toBe(0);
      expect(paths).not.toContain('/v1/version/git-update');
      expect(await page.getByRole('button', { name: '更新设置' }).count()).toBe(0);
    } finally {
      await page.close();
    }
  }, 12000);

  for (const width of [320, 390, 1280]) {
    it('所有者手动换源、核对仓库、跨版本回退与恢复默认，宽度 ' + width, async () => {
      if (!browser) throw new Error(launchError ?? '浏览器不可用');
      const page = await browser.newPage({ viewport: { width, height: 850 }, hasTouch: width < 500 });
      page.setDefaultTimeout(5000);
      const official = 'https://github.com/qsbb/ling.git';
      const custom = 'http://git.example.org:3000/team/ling.git';
      const previous = 'c'.repeat(40);
      const older = 'd'.repeat(40);
      const submissions: { path: string; body: Record<string, unknown> }[] = [];
      let state: GitUpdateView = {
        version: '0.5.2', current, deployed: current, target, previous, generation: '0',
        branch: 'main', checked_at: '2026-01-12T06:01:01Z', state: 'available', action: 'check',
        count: 2, subjects: ['修复网页资源加载', '改进消息处理'], web_changed: true, message: null,
        online: true, matches: true, busy: false, queued: false, can_apply: true, can_rollback: true,
        can_check: true, can_configure: true, source_supported: true, source_url: official,
        auto_prepare: true, prepared: true,
        history: [
          { commit: previous, version: '0.5.1', source_url: official, subject: '上次提交', activated_at: '2026-01-11T05:40:10Z' },
          { commit: older, source_url: official, subject: '更早提交', activated_at: null },
        ],
        jobs: [{ action: 'apply', at: '2026-01-12T06:02:00Z', current: previous, target: current,
          state: 'succeeded', source_url: official, duration_ms: 3280, timings_ms: { preparing: 2110, verifying: 1170 }, message: null }],
      };
      const button = (name: string) => page.getByRole('button', { name, exact: true });
      const click = (name: string) => button(name).click();
      const dialog = page.getByRole('dialog');
      const checkWidth = async () => {
        const wide = await page.evaluate(() => [...document.querySelectorAll(
          '.up-head,.up-hero,.up-page,.up-build,.up-log,.release-plan[open],.up-sheet-body,.up-field,.up-origin,.up-choice',
        )].filter(el => el.scrollWidth > el.clientWidth + 1).map(el => el.className));
        expect(wide).toEqual([]);
      };
      try {
        await page.route('**/v1/version/git-update*', async route => {
          const request = route.request();
          if (request.method() !== 'POST') return route.fulfill({ json: state });
          const body = request.postDataJSON();
          expect(request.headers()['x-ling-update']).toBe('1');
          submissions.push({ path: new URL(request.url()).pathname, body });
          state = { ...state, generation: String(submissions.length), action: body.action };
          if (body.action === 'source') {
            state = { ...state, source_url: body.url ?? official, auto_prepare: false, source_changed: true,
              can_apply: false, prepared: false, state: 'idle', target: null, subjects: [], count: 0 };
          } else if (body.action === 'preparation') {
            state = { ...state, auto_prepare: body.enabled };
          } else if (body.action === 'check') {
            state = { ...state, target, count: 1, can_apply: true, source_changed: false, state: 'available' };
          }
          return route.fulfill({ status: 202, json: { queued: true } });
        });
        await openUpdatePage(page, '', '', { updateView: probe });
        await page.getByText('2 个新提交已就绪').waitFor();
        await checkWidth();
        await click('更新设置');
        expect(await button('默认仓库 · GitHub').getAttribute('aria-pressed')).toBe('true');
        expect(await dialog.innerText()).toContain(official);
        await click('自定义 URL');
        const field = dialog.getByRole('textbox', { name: 'Git 仓库 URL' });
        expect(await field.inputValue()).toBe('');
        const trust = dialog.getByRole('checkbox');
        for (const url of ['file:///tmp/ling.git', 'https://demo:pass@git.example.org/ling', 'https://git.example.org/ling?key=demo']) {
          await field.fill(url);
          expect(await button('确认切换').isDisabled()).toBe(true);
          expect(await trust.isDisabled()).toBe(true);
        }
        await field.fill(custom);
        expect(await dialog.innerText()).toContain('HTTP 传输未加密');
        expect(await button('确认切换').isEnabled()).toBe(false);
        await trust.check();
        await field.fill(custom.replace('/team/', '/other/'));
        expect(await trust.isChecked()).toBe(false);
        await field.fill(custom);
        await trust.check();
        await checkWidth();
        await click('取消');
        expect(submissions).toHaveLength(0);
        await click('更新设置');
        await click('自定义 URL');
        await field.fill(custom);
        await trust.check();
        await click('确认切换');
        await page.getByText('更新来源已切换').waitFor();
        expect(submissions[0]).toEqual({ path: '/v1/version/git-update-settings',
          body: { action: 'source', current, generation: '0', trusted: true, url: custom } });
        expect(await button('更新至 bbbbbbb').count()).toBe(0);
        expect(await page.locator('.up-top .up-origin').innerText()).toContain(custom);
        await click('更新设置');
        expect(await dialog.getByRole('switch').getAttribute('aria-checked')).toBe('false');
        await dialog.getByRole('switch').click();
        await click('检查更新');
        await click('更新至 bbbbbbb');
        expect(await dialog.innerText()).toContain(custom);
        await checkWidth();
        await click('取消');
        await page.getByText('v0.5.1', { exact: true }).waitFor();
        await click('更新记录');
        await page.locator('.up-log summary').click();
        expect(await page.locator('.up-log').innerText()).toContain('3.28 秒');
        expect(await page.locator('.up-log').innerText()).toContain('准备 2.11 秒 · 核验 1.17 秒');
        await checkWidth();
        await click('历史版本');
        await click('回退至 ddddddd');
        expect(await dialog.innerText()).toContain(official);
        expect(await dialog.innerText()).not.toContain(custom);
        await click('确认回退并重启');
        await click('更新设置');
        await click('默认仓库 · GitHub');
        await click('恢复默认来源');
        await page.getByText('已恢复 GitHub 来源').waitFor();
        expect(submissions.slice(1).map(x => x.body)).toEqual([
          { action: 'preparation', enabled: true, current, generation: '1' },
          { action: 'check', current, generation: '2', target: null },
          { action: 'rollback', current, generation: '3', target: older },
          { action: 'source', current, generation: '4', url: null, trusted: false },
        ]);
        expect(submissions.map(x => x.path.split('-').pop())).toEqual(['settings', 'settings', 'requests', 'requests', 'settings']);
      } finally {
        await page.close();
      }
    }, 25000);
  }

  for (const width of [320, 1280]) {
    it('其他发布按需查询，准备后另行确认回退，宽度 ' + width, async () => {
      if (!browser) throw new Error(launchError ?? '浏览器不可用');
      const page = await browser.newPage({ viewport: { width, height: 850 } });
      page.setDefaultTimeout(5500);
      const requests: GitUpdateRequest[] = [];
      let view: GitUpdateView = {
        state: 'current', current, deployed: current, previous: null, target: null,
        version: '0.5.2', generation: '0', checked_at: null, branch: 'main',
        message: null, subjects: [], count: 0, web_changed: false, online: true, busy: false,
        queued: false, matches: true, can_check: true, can_apply: false, can_rollback: false,
        history: [], jobs: [], catalog_supported: true, can_catalog: true, releases: null,
        source_url: 'https://git.example.org/team/ling.git',
      };
      const button = (name: string) => page.getByRole('button', { name, exact: true });
      try {
        await page.route('**/v1/version/git-update*', async route => {
          if (route.request().method() !== 'POST') return route.fulfill({ json: view });
          const body = route.request().postDataJSON() as GitUpdateRequest;
          requests.push(body);
          view = { ...view, generation: String(requests.length), action: body.action };
          if (body.action === 'catalog') {
            view = { ...view, can_stage: true, releases: [
              { tag: 'v0.5.1', commit: target, eligible: true },
              { tag: 'v0.4.0', commit: 'd'.repeat(40), eligible: false },
            ] };
          } else if (body.action === 'stage') {
            view = { ...view, state: 'staged', target, can_restore: true };
          } else {
            view = { ...view, state: 'rolled_back', current: target, deployed: target,
              can_restore: false, releases: null };
          }
          return route.fulfill({ status: 202, json: { queued: true } });
        });
        await openUpdatePage(page, '', '', { updateView: probe });
        await button('其他发布').waitFor();
        expect(requests).toHaveLength(0);
        await button('其他发布').click();
        await page.getByText('需要完整部署', { exact: true }).waitFor();
        expect(await button('准备 v0.4.0').count()).toBe(0);
        expect(await page.locator('.up-build,.up-library-head').evaluateAll(
          rows => rows.every(el => el.scrollWidth <= el.clientWidth + 1))).toBe(true);
        await button('准备 v0.5.1').click();
        await button('回退至 v0.5.1').click();
        const text = await page.getByRole('dialog').innerText();
        expect(text).toContain('v0.5.1');
        expect(text).toContain(view.source_url);
        await button('取消').click();
        expect(requests).toHaveLength(2);
        await button('回退至 v0.5.1').click();
        await button('确认回退并重启').click();
        await page.getByText('已切换到所选版本').waitFor();
        expect(requests).toEqual([
          { action: 'catalog', current, generation: '0', target: null },
          { action: 'stage', current, generation: '1', target },
          { action: 'restore', current, generation: '2', target },
        ]);
      } finally {
        await page.close();
      }
    }, 20000);
  }
});
