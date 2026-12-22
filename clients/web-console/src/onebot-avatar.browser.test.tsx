import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';
import { createServer } from 'vite';
import react from '@vitejs/plugin-react';
import { expect, it } from 'vitest';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
// Synthetic image; requests never reach Tencent.
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAGUlEQVR4nGP4z8DwnxLMMGrAqAGjBgwXAwAwxP4QHCfkAAAAAABJRU5ErkJggg==', 'base64');
const DATE = '2026-01-01T00:00:00Z';
const GROUP_AVATAR = 'https://p.qlogo.cn/gh/88888/88888/0/';
const personal = (id: string) => `https://q1.qlogo.cn/g?b=qq&nk=${id}&s=100`;

const fixtureSessions = [
  { session_id: 'win_demo_group', title: 'onebot-demo:group:88888', display_name: '改过名的群',
    peer_id: '88888', avatar_url: GROUP_AVATAR, actor_avatar_url: personal('10001') },
  { session_id: 'win_demo_private', title: 'onebot-demo:private:20002', display_name: '私聊收件人',
    peer_id: '20002', avatar_url: personal('20002'), actor_avatar_url: personal('10009') },
  { session_id: 'win_demo_unknown', title: 'onebot-demo:private:00000', display_name: '旧会话',
    peer_id: null, avatar_url: null },
].map((session) => ({
  ...session, window_id: session.session_id, schema_version: 'v1', actor_id: 'ling', subject_id: 'self',
  channel: 'onebot', created_at: DATE, updated_at: DATE, message_count: 5, archived: false,
}));

function message(sequence: number, text: string, options: Record<string, unknown> = {}) {
  return { schema_version: 'v1', message_id: `msg_${sequence}`, role: 'user', sequence, text,
    state: 'completed', created_at: DATE, ...options };
}

const groupMessages = [
  message(1, '第一个同名的人', { sender_name: '同名', sender_id: '20002', sender_avatar_url: personal('20002') }),
  message(2, '第二个同名的人', { sender_name: '同名', sender_id: '20003', sender_avatar_url: personal('20003') }),
  message(3, '找不到头像的消息也在', { sender_name: '无头像', sender_id: '20004', sender_avatar_url: personal('20004') }),
  message(4, '匿名消息也在', { sender_name: '匿名群友' }),
  message(5, '这是 Ling 发的', { role: 'actor', sender_id: '10001' }),
  message(6, '同一人的新发言', { sender_name: '同名', sender_id: '20002', sender_avatar_url: personal('20002') }),
  message(7, '已撤回', { sender_name: '已撤回', sender_id: '20005', retracted_at: DATE }),
];
const privateMessages = [
  message(6, '私聊收到的消息', { sender_name: '私聊收件人', sender_id: '20002', sender_avatar_url: personal('20002') }),
  message(7, 'Ling 私聊发出的消息', { role: 'actor' }),
];

it('shows group, private and per-message avatars with initials on 404 or unknown identity', async () => {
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
        const avatarsRequested = new Set<string>();
        const referers = new Set<string>();
        await page.route('**/*', async (route) => {
          const url = new URL(route.request().url());
          if (url.origin !== origin) {
            avatarsRequested.add(url.href);
            const referer = await route.request().headerValue('referer');
            if (referer) referers.add(referer);
            if (![GROUP_AVATAR, personal('20002'), personal('20003'), personal('20004'), personal('10001'), personal('10009')].includes(url.href)) {
              return route.abort();
            }
            return [personal('10009'), personal('20004')].includes(url.href)
              ? route.fulfill({ status: 404 })
              : route.fulfill({ contentType: 'image/png', body: PNG });
          }
          const p = url.pathname;
          if (p === '/v1/auth/me') return route.fulfill({ json: {
            user: { id: 'owner', username: 'fixture', role: 'owner', subject_id: 'self' },
            test_mode: false, csrf_token: 'fixture', config_revision: 1,
          } });
          if (p === '/v1/persona') return route.fulfill({ json: { display_name: '心夏' } });
          if (p === '/v1/sessions') return route.fulfill({ json: { sessions: fixtureSessions } });
          if (p === '/v1/sessions/win_demo_group/messages') {
            return route.fulfill({ json: { active_turn: { turn_id: 'remote', state: 'streaming', attempt: 1 }, messages: groupMessages } });
          }
          if (p === '/v1/sessions/win_demo_private/messages') {
            return route.fulfill({ json: { active_turn: null, messages: privateMessages } });
          }
          if (p === '/v1/sessions/win_demo_unknown/messages') return route.fulfill({ json: {
            active_turn: null, messages: [message(1, '没有本方账号的消息', { role: 'actor' })],
          } });
          if (p.startsWith('/v1/')) return route.fulfill({ json: { unread_count: 0, voices: [], proposals: [] } });
          return route.continue();
        });

        const top = page.locator('.chat-titlebar__avatar');
        async function expectPicture(avatar: ReturnType<typeof page.locator>, url: string) {
          const image = avatar.locator('img');
          await image.waitFor();
          await expect.poll(() => image.getAttribute('src')).toBe(url);
          await expect.poll(() => image.evaluate((node: HTMLImageElement) => node.naturalWidth)).toBe(16);
        }
        function bubble(text: string) {
          return page.locator('.message').filter({ hasText: text }).locator('.message__avatar');
        }
        // Open the real route, not a mocked standalone avatar component.
        await page.goto(`${origin}/s/win_demo_group`);
        await expectPicture(top, GROUP_AVATAR);
        await expectPicture(bubble('第一个同名的人'), personal('20002'));
        await expectPicture(bubble('第二个同名的人'), personal('20003'));
        await expect.poll(() => bubble('找不到头像的消息也在').textContent()).toBe('无');
        await expect.poll(() => bubble('匿名消息也在').textContent()).toBe('匿');
        await expectPicture(bubble('这是 Ling 发的'), personal('10001'));
        await expectPicture(page.locator('.message--generating .message__avatar'), personal('10001'));

        await page.getByTestId('chat-overview-toggle').click();
        const panel = page.getByTestId('chat-inspector-panel');
        await panel.getByTestId('session-details').waitFor();
        const speakers = panel.getByRole('region', { name: '最近发言' }).getByRole('button');
        expect(await speakers.count()).toBe(3);
        await expectPicture(speakers.nth(0), personal('20002'));
        await expectPicture(speakers.nth(2), personal('20003'));
        await speakers.first().click();
        await page.locator('[data-message-id="msg_6"][data-highlighted="true"]').waitFor();
        if (viewport.width === 375) await panel.waitFor({ state: 'detached' });
        else await page.getByTestId('chat-inspector-close').click();

        // At mobile widths the same sidebar is brought forward by the back button.
        if (viewport.width === 375) await page.getByRole('button', { name: '打开会话列表' }).click();
        const session = (name: string) => page.getByRole('button', { name: new RegExp(name) })
          .filter({ has: page.locator('.session__avatar') }).locator('.session__avatar');
        await expectPicture(session('改过名的群'), GROUP_AVATAR);
        await expectPicture(session('私聊收件人'), personal('20002'));
        await expect.poll(() => session('旧会话').textContent()).toBe('旧');
        await session('私聊收件人').click();
        await page.waitForURL('**/s/win_demo_private');
        await expectPicture(top, personal('20002'));
        await expectPicture(bubble('私聊收到的消息'), personal('20002'));
        await page.getByTestId('chat-overview-toggle').click();
        await panel.getByTestId('session-details').waitFor();
        expect(await panel.getByText('最近发言').count()).toBe(0);
        await page.getByTestId('chat-inspector-close').click();
        // This window has a different local account and its avatar fails to load.
        await expect.poll(() => bubble('Ling 私聊发出的消息').textContent()).toBe('心');
        await page.goto(`${origin}/s/win_demo_unknown`);
        await expect.poll(() => bubble('没有本方账号的消息').textContent()).toBe('心');
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        expect(avatarsRequested).toEqual(new Set([GROUP_AVATAR, personal('20002'), personal('20003'), personal('20004'), personal('10001'), personal('10009')]));
        expect(referers.size).toBe(0);
      } finally {
        await context.close();
      }
    }
  } finally {
    await server.close();
    await browser.close();
  }
}, 35_000);
