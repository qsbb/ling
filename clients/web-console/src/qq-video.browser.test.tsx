import { execFileSync } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';
import { createServer } from 'vite';
import react from '@vitejs/plugin-react';
import { expect, it } from 'vitest';

it('plays and releases on-demand video, reviews offline messages and confirms only eligible records', async () => {
  const clip = execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'color=c=teal:s=160x90:d=4',
    '-c:v', 'libvpx', '-f', 'webm', 'pipe:1']);
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined });
  const cacheDir = await mkdtemp(join(tmpdir(), 'ling-qq-video-vite-'));
  const server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)), configFile: false, plugins: [react()], cacheDir,
    logLevel: 'silent', server: { host: '127.0.0.1', port: 0 },
  });
  try {
    await server.listen();
    const address = server.httpServer?.address();
    if (!address || typeof address === 'string') throw new Error('No Vite address');
    const origin = `http://127.0.0.1:${address.port}`;
    const preview = '/v1/sessions/win_qq/messages/msg_file/attachments/att_video/preview';
    const stamp = '2026-01-01T00:00:00Z';
    for (const width of [1440, 375]) for (const theme of ['light', 'dark'] as const) {
      const context = await browser.newContext({ viewport: { width, height: 840 }, colorScheme: theme });
      try {
        const page = await context.newPage();
        let downloads = 0;
        let archives = 0;
        const gap = { group: 'grp_test', number: '1234', instance: 'default', receiver: '52325',
          period: [stamp, '2026-01-01T01:00:00Z', null], coverage: 'partial', eligible: 1, token: 'fixture' };
        await page.route('**/*', async (route) => {
          const url = new URL(route.request().url());
          if (url.origin !== origin) return route.abort();
          const p = url.pathname;
          if (p === '/v1/auth/me') return route.fulfill({ json: {
            user: { id: 'owner', username: 'fixture', role: 'owner', subject_id: 'self' },
            test_mode: false, csrf_token: 'fixture', config_revision: 1,
          } });
          if (p === '/v1/sessions') return route.fulfill({ json: {
            sessions: [{ schema_version: 'v1', session_id: 'win_qq', window_id: 'win_qq',
              actor_id: 'ling', subject_id: 'self', title: 'onebot-test:group:1234', display_name: '视频测试',
              channel: 'onebot', created_at: stamp, updated_at: stamp, message_count: 1, archived: false }],
          } });
          if (p === '/v1/sessions/win_qq/messages') return route.fulfill({ json: {
            active_turn: null, messages: [{
              schema_version: 'v1', message_id: 'msg_file', role: 'user', sequence: 1,
              text: '[文件：窗外.webm]', state: 'completed', created_at: stamp, sender_name: '测试',
              attachments: [{ kind: 'video', segment_type: 'file', preview_url: preview,
                attachment_id: 'att_video', label: '窗外.webm' }],
            }],
          } });
          if (p === '/v1/sessions/win_qq/qq-history') {
            const manual = !!route.request().postDataJSON().start;
            return route.fulfill({ json: { ...gap, messages: [
              { at: stamp, sender: '234', text: manual ? '手动时段' : '离线来信', archivable: true },
              { at: stamp, sender: '234', text: '边界消息', archivable: false },
            ] } });
          }
          if (p === '/v1/onebot/instances/default/handover/grp_test/history/archive') {
            const data = route.request().postDataJSON();
            if (data.token === gap.token && data.start === stamp && data.candidates === null) archives++;
            return route.fulfill({ json: { ...gap, added: 1 } });
          }
          if (p === preview) {
            downloads++;
            return route.fulfill({ contentType: 'video/webm', body: clip });
          }
          if (p.startsWith('/v1/')) return route.fulfill({ json: { unread_count: 0, voices: [], proposals: [] } });
          return route.continue();
        });
        const [messages] = await Promise.all([
          page.waitForResponse(r => new URL(r.url()).pathname === '/v1/sessions/win_qq/messages'),
          page.goto(origin + '/s/win_qq'),
        ]);
        expect(messages.status()).toBe(200);
        page.setDefaultTimeout(6000);
        const start = page.getByRole('button', { name: '播放视频 窗外.webm' });
        await start.waitFor();
        await page.evaluate(value => { document.documentElement.dataset.theme = value; }, theme);
        expect(downloads).toBe(0);
        await start.click();
        const video = page.locator('.message__clip video');
        await expect.poll(() => video.evaluate((v: HTMLVideoElement) => v.videoWidth)).toBe(160);
        const url = await video.evaluate((v: HTMLVideoElement) => {
          v.pause(); v.currentTime = 2;
          if (!v.controls || !v.playsInline) throw new Error('missing playback controls');
          return v.src;
        });
        await expect.poll(() => video.evaluate((v: HTMLVideoElement) => !v.seeking && v.currentTime === 2)).toBe(true);
        expect(await video.evaluate(v => v.getBoundingClientRect().right <= innerWidth)).toBe(true);
        expect(downloads).toBe(1);
        await page.getByRole('button', { name: '关闭视频' }).click();
        await start.waitFor();
        await expect.poll(() => page.evaluate(src => fetch(src).then(() => false, () => true), url)).toBe(true);
        if (width === 1440 && theme === 'light') {
          await page.clock.install();
          await start.click();
          await expect.poll(() => video.evaluate((v: HTMLVideoElement) => v.videoWidth)).toBe(160);
          const paused = await video.evaluate((v: HTMLVideoElement) => { v.pause(); return v.src; });
          await page.clock.fastForward(120_001);
          await start.waitFor();
          await expect.poll(() => page.evaluate(src => fetch(src).then(() => false, () => true), paused)).toBe(true);
        }
        await page.getByTestId('chat-overview-toggle').click();
        const section = page.getByText('补查离线消息');
        await section.click();
        await page.getByRole('button', { name: '查最近一次断线' }).click();
        await page.getByText('离线来信', { exact: true }).waitFor();
        await page.getByText(/仅预览/).first().waitFor();
        expect(archives).toBe(0);
        expect(await page.locator('.qq-history__panel').evaluate(e =>
          e.getBoundingClientRect().right <= innerWidth && e.scrollWidth <= e.clientWidth + 1)).toBe(true);
        await section.click();
        await page.getByText('离线来信', { exact: true }).waitFor({ state: 'detached' });
        await section.click();
        await page.getByLabel('开始时间', { exact: true }).fill('2025-01-01T01:00');
        await page.getByLabel('结束时间（不含）').fill('2025-01-01T02:00');
        await page.getByRole('button', { name: '按时段查询' }).click();
        await page.getByText('手动时段', { exact: true }).waitFor();
        await page.getByRole('button', { name: '确认补档 1 条' }).click();
        await page.getByText(/已补入 1 条/).waitFor();
        expect(archives).toBe(1);
      } finally { await context.close(); }
    }
  } finally {
    await server.close();
    await browser.close();
    await rm(cacheDir, { recursive: true, force: true });
  }
}, 60_000);
