/** Exercise the real conversation route without sending messages to any real platform. */
import { fileURLToPath } from 'node:url';
import { chromium, type Browser } from 'playwright';
import react from '@vitejs/plugin-react';
import { createServer, type ViteDevServer } from 'vite';
import { afterAll, beforeAll, expect, it } from 'vitest';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const DATE = '2026-01-01T00:00:00Z';
let browser: Browser;
let server: ViteDevServer;
let origin: string;

beforeAll(async () => {
  server = await createServer({ root: ROOT, configFile: false, plugins: [react()], logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0 } });
  await server.listen();
  const socket = server.httpServer?.address();
  if (!socket || typeof socket === 'string') throw new Error('No test server');
  origin = `http://127.0.0.1:${socket.port}`;
  browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined });
});
afterAll(async () => { await browser?.close(); await server?.close(); });

const msg = (n: number, role: 'actor' | 'user', text: string) => ({
  message_id: `m${n}`, sequence: n, role, text, state: 'completed', created_at: DATE,
});
const running = { turn_id: 'remote-turn', state: 'streaming', attempt: 1, retriable: false, model_label: null, error_code: null };

it.each(['private', 'group'])('updates an open %s chat and keeps Ling’s status on her side', async (kind) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  let active: typeof running | null = null;
  const messages = Array.from({ length: 45 }, (_, i) => msg(i + 1, i % 2 ? 'user' : 'actor', `历史 ${i + 1}`));
  const other = [msg(1, 'user', '另一个会话')];
  let reads = 0;
  try {
    await page.route('**/*', async (route) => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      if (url.pathname === '/v1/auth/me') return route.fulfill({ json: { user: {
        id: 'owner', username: 'fixture', role: 'owner', subject_id: 'self',
      }, config_revision: 1, csrf_token: 'fixture', test_mode: false } });
      if (url.pathname === '/v1/sessions') return route.fulfill({ json: { sessions: ['here', 'other'].map((id, i) => ({
        session_id: id, window_id: id, channel: 'onebot', title: `qq:${kind}:${10001 + i}`,
        display_name: id, archived: false, created_at: DATE, updated_at: DATE,
        message_count: i ? other.length : messages.length, latest_sequence: i ? other.length : messages.length,
      })) } });
      if (/^\/v1\/sessions\/(here|other)\/messages$/.test(url.pathname)) {
        const here = url.pathname.includes('/here/');
        const after = url.searchParams.get('after_sequence');
        const limit = Number(url.searchParams.get('limit'));
        const source = here ? messages : other;
        const batch = after === null ? source.slice(-limit)
          : source.filter((m) => m.sequence > Number(after)).slice(0, limit);
        if (here) reads++;
        return route.fulfill({ json: { messages: batch,
          active_turn: here ? active : null } });
      }
      if (url.pathname.startsWith('/v1/')) return route.fulfill({ json: { unread_count: 0, voices: [], proposals: [] } });
      return route.continue();
    });
    await page.goto(origin + '/s/here');
    const scroll = page.getByTestId('message-scroll');
    const rows = scroll.locator('li[data-role]');
    await rows.last().waitFor();
    await scroll.evaluate((el) => { el.scrollTop = 100; el.dispatchEvent(new Event('scroll')); });
    const anchor = await scroll.evaluate((el) => el.scrollTop);
    messages.push(msg(46, 'user', '刚刚收到的消息'));
    await scroll.getByText('刚刚收到的消息', { exact: true }).waitFor({ timeout: 8000 });
    expect(await scroll.getByText('刚刚收到的消息', { exact: true }).count()).toBe(1);
    expect(await scroll.evaluate((el) => el.scrollTop)).toBe(anchor);
    // A remote turn may only start later, without inserting another message.
    active = running;
    const generating = scroll.locator('.message--generating');
    await generating.waitFor({ timeout: 8000 });
    const avatarX = (row: ReturnType<typeof page.locator>) => row.locator('.message__avatar')
      .evaluate((el) => el.getBoundingClientRect().right);
    expect(await avatarX(generating)).toBeCloseTo(await avatarX(rows.filter({ hasText: '历史 45' })), 0);
    expect(await avatarX(generating)).toBeGreaterThan((await avatarX(rows.filter({ hasText: '刚刚收到的消息' }))) + 100);
    if (kind === 'private') messages.push(msg(47, 'actor', 'Ling 已回复'));
    else for (let i = 47; i <= 149; i++) messages.push(msg(i, 'user', `群消息 ${i}`));
    active = null; // The group turn ended silently: do not invent a reply.
    await generating.waitFor({ state: 'detached', timeout: 8000 });
    if (kind === 'private') expect(await scroll.getByText('Ling 已回复', { exact: true }).count()).toBe(1);
    await expect.poll(() => rows.count(), { timeout: 8000 }).toBe(messages.length);
    if (kind === 'group') expect(await scroll.getByText('群消息 47', { exact: true }).count()).toBe(1);
    expect(await scroll.getByText('另一个会话').count()).toBe(0);
    expect(new URL(page.url()).pathname).toBe('/s/here');
    expect(reads).toBeGreaterThan(1);
  } finally { await context.close(); }
}, 30000);
