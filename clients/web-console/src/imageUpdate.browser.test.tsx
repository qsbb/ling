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
    await expect.poll(() => confirm.innerText()).toContain('更新前会自动备份');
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
              state = { ...state, state: 'available', target, count: 1, subjects: ['更新页面'],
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
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        await button('更新至 bbbbbbb').click();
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
    } finally {
      await page.close();
    }
  }, 12000);
});
