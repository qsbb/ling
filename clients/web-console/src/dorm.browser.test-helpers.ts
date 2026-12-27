// Real Vite bundle, pointer hit testing and navigation. Network stays inside the fixture.
import { fileURLToPath } from 'node:url';
import { afterAll, beforeAll } from 'vitest';
import { chromium, type Browser, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';

export let browser: Browser;
let server: ViteDevServer;
export let origin: string;
beforeAll(async () => {
  server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)), configFile: false, plugins: [react()],
    logLevel: 'silent', server: { host: '127.0.0.1', port: 0 },
  });
  await server.listen();
  const address = server.httpServer!.address();
  if (!address || typeof address === 'string') throw new Error('Vite 未监听');
  origin = 'http://127.0.0.1:' + address.port;
  browser = await chromium.launch();
}, 90_000);

afterAll(async () => { await browser?.close(); await server?.close(); });

export function videoHome(platform: 'bilibili' | 'douyin') {
  return {
    platform, pending: [], recent: [], session: null, last_session: null, other_platform: null,
    capabilities: { search: platform === 'bilibili', read: platform === 'bilibili',
      local_clips: platform === 'douyin', can_analyze_uploads: true, account: false },
  };
}

export async function fixture(page: Page, role = 'owner', disconnected = false, clock = () => '2026-12-16T08:00:00Z') {
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) return route.abort();
    if (!url.pathname.startsWith('/v1/')) return route.continue();
    const path = url.pathname;
    if (route.request().method() !== 'GET') errors.push(path);
    if (path === '/v1/sessions' && page.url().includes('/dashboard?') &&
        url.searchParams.get('ensure_default') !== 'false') errors.push(url.href);
    const user = { id: 'user', username: 'demo', role, subject_id: 'owner', display_name: '主人', must_change_password: false };
    const data: Record<string, unknown> = {
      '/v1/auth/me': { user, schema_version: 'v1', config_revision: 1, test_mode: false, csrf_token: 'csrf' },
      '/v1/desktop/computer/attention': false,
      '/v1/media/videos/bilibili': videoHome('bilibili'),
      '/v1/media/videos/douyin': videoHome('douyin'),
      '/v1/version': { current: '0.0.1' },
      '/v1/dashboard': {
        schema_version: 'v1', generated_at: clock(), timezone: 'Asia/Shanghai',
        sections: {
          activity: { status: 'ok', data: { activity_id: 'a', state: 'running', kind: '画画', origin: 'simulated' } },
          today_outline: { status: 'ok', data: {
            state: 'ready', display_date: '2026-12-16', items: [
              { relation: 'now', segment_id: 'one', title: '水彩练习' },
              { relation: 'anchor', segment_id: 'two', title: '约好看电影' },
            ],
          } },
          timeline: { status: 'ok', data: { items: [
            { experience_id: 'x', summary: '给薄荷浇了水', origin: 'simulated', occurred_at: '2026-12-16T07:00:00Z' },
          ] } },
          connectivity: disconnected ? { status: 'unavailable' }
            : { status: 'ok', data: { bound_model_roles: ['dialogue.fast'] } },
        },
      },
      '/v1/world/wardrobe': { items: [{ outfit_id: 'one', name: '蓝外套', description_zh: '亚麻' }], today: { name: '蓝外套' } },
      '/v1/world/creative': { drafts: [
        { draft_id: 'a', kind: 'creative_sketch', caption: '紫藤线稿', image_prompt: 'paint', state: 'draft', origin: { activity_id: 'a', segment_id: 'one' } },
        { draft_id: 'b', kind: 'photo_share', caption: '街景', image_prompt: 'street', origin: { segment_id: 'other' } },
      ] },
      '/v1/life/timeline': { display_date: '2026-12-16', display_timezone: 'Asia/Shanghai', segments: [
        { segment_id: 'one', title: '水彩练习', is_leaf: true, status: 'current', commitment_level: 'tentative' },
      ] },
      '/v1/knowledge': { items: [{ item_id: 'i1', topic: '水彩资料', claim: '湿画法' }] },
      '/v1/sessions': { sessions: ['onebot', 'qqbot', 'wechat', 'web'].map(channel =>
        ({ channel, session_id: 'id-' + channel, title: '测试' + channel, archived: false, window_id: channel, subject_id: channel })) },
    };
    return Object.hasOwn(data, path) ? route.fulfill({ json: data[path] })
      : route.fulfill({ status: 404, json: { error: { code: 'not_found', message: path } } });
  });
  return errors;
}

export async function picture(page: Page, name: string) {
  if (process.env.LING_ROOM_SCREENSHOTS) {
    await page.screenshot({ path: process.env.LING_ROOM_SCREENSHOTS + '/' + name + '.png' });
  }
}
