import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';
import { createServer } from 'vite';
import react from '@vitejs/plugin-react';
import { expect, it } from 'vitest';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
// Synthetic red and red/green fixtures; no Tencent artwork in the repository.
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAGUlEQVR4nGP4z8DwnxLMMGrAqAGjBgwXAwAwxP4QHCfkAAAAAABJRU5ErkJggg==', 'base64');
const APNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAACGFjVEwAAAACAAAAAPONk3AAAAAaZmNUTAAAAAAAAAAQAAAAEAAAAAAAAAAAAAEAAwAAbJf0qgAAABlJREFUeJxj+M/A8J8SzDBqwKgBowYMFwMAMMT+EBwn5AAAAAAaZmNUTAAAAAEAAAAQAAAAEAAAAAAAAAAAAAEAAwAA9+QefgAAABpmZEFUAAAAAnicY2D4TyEcNWDUgFEDhosBADG1/hCR8RIbAAAAAElFTkSuQmCC', 'base64');

it('renders QQ faces inline, preserves APNG motion, and labels missing faces on desktop and mobile', async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined });
  const server = await createServer({
    root: ROOT, configFile: false, plugins: [react()], logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0 },
  });
  try {
    await server.listen();
    const address = server.httpServer?.address();
    if (!address || typeof address === 'string') throw new Error('No Vite address');
    const origin = `http://127.0.0.1:${address.port}`;
    for (const viewport of [{ width: 1440, height: 900 }, { width: 375, height: 812 }]) {
      const context = await browser.newContext({ viewport });
      try {
        const page = await context.newPage();
        const localFaces: string[] = [];
        const external: string[] = [];
        await page.route('**/*', async (route) => {
          const url = new URL(route.request().url());
          if (url.origin !== origin) {
            external.push(url.origin);
            return route.abort();
          }
          const p = url.pathname;
          if (p === '/v1/auth/me') return route.fulfill({ json: {
            user: { id: 'owner', username: 'fixture', role: 'owner', subject_id: 'self' },
            test_mode: false, csrf_token: 'fixture', config_revision: 1,
          } });
          if (p === '/v1/sessions') return route.fulfill({ json: {
            sessions: [{ schema_version: 'v1', session_id: 'win_qq', window_id: 'win_qq',
              actor_id: 'ling', subject_id: 'self', title: 'onebot-test:group:1234', display_name: '小表情测试',
              channel: 'onebot', created_at: '2026-01-01T00:00:00Z',
              updated_at: '2026-01-01T00:00:00Z', message_count: 1, archived: false }],
          } });
          if (p === '/v1/sessions/win_qq/messages') return route.fulfill({ json: {
            active_turn: null, messages: [{
              schema_version: 'v1', message_id: 'msg_face', role: 'user', sequence: 1,
              text: '前[表情]中[表情]后[表情][表情][表情][图片][表情包]',
              state: 'completed', created_at: '2026-01-01T00:00:00Z', sender_name: '测试',
              attachments: [
                ...['43', '317', '469', '999999', '14'].map((face_id) => ({
                  kind: 'face', segment_type: 'face', face_id,
                })),
                { kind: 'image', segment_type: 'image', preview_url: '/fixture-picture.png', label: '图片' },
                { kind: 'sticker', segment_type: 'mface', preview_url: '/fixture-sticker.png', label: '表情包' },
              ],
              reactions: [{ emoji: '👍', count: 2 }],
            }],
          } });
          if (p.startsWith('/v1/media/qq-faces/')) {
            expect(url.search).toBe('');
            const id = p.split('/').at(-1)!;
            localFaces.push(id);
            if (id === '14') return route.abort('internetdisconnected');
            if (id === '999999') return route.fulfill({ status: 404 });
            return route.fulfill({ contentType: 'image/png', body: id === '43' ? PNG : APNG });
          }
          if (p.startsWith('/fixture-')) return route.fulfill({ contentType: 'image/png', body: PNG });
          if (p.startsWith('/v1/')) return route.fulfill({ json: { unread_count: 0, voices: [], proposals: [] } });
          return route.continue();
        });
        await page.goto(`${origin}/s/win_qq`);
        const original = page.getByRole('img', { name: 'QQ 表情 #43', exact: true });
        const animated = page.getByRole('img', { name: 'QQ 表情 #317', exact: true });
        const newest = page.getByRole('img', { name: 'QQ 表情 #469', exact: true });
        for (const item of [original, animated, newest]) {
          await expect.poll(() => item.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBe(16);
        }
        const first = (await animated.screenshot()).toString('base64');
        await expect.poll(async () => (await animated.screenshot()).toString('base64') !== first,
          { interval: 150, timeout: 3000 }).toBe(true);
        await page.getByText('QQ 表情 #999999', { exact: true }).waitFor();
        await page.getByText('QQ 表情 #14', { exact: true }).waitFor();
        await page.getByTestId('message-attachment-image').waitFor();
        await page.getByTestId('message-attachment-sticker').waitFor();
        const order = await page.locator('.message__bubble').evaluate((node) =>
          Array.from(node.querySelectorAll('.message__text, [data-kind="face"]'))
            .map((element) => element.getAttribute('title') || element.textContent));
        expect(order.slice(0, 6)).toEqual(['前', 'QQ 表情 #43', '中', 'QQ 表情 #317', '后', 'QQ 表情 #469']);
        expect(await page.getByText('👍', { exact: true }).count()).toBeGreaterThan(0);
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        expect([...new Set(localFaces)].sort()).toEqual(['14', '317', '43', '469', '999999']);
        expect(external).toEqual([]);
      } finally {
        await context.close();
      }
    }
  } finally {
    await server.close();
    await browser.close();
  }
}, 30_000);
