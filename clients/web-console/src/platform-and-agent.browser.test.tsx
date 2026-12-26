/** In-browser UI wiring: actual platform send and model turn use separate destinations. */
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';
import { createServer } from 'vite';
import react from '@vitejs/plugin-react';
import { expect, it } from 'vitest';
import type { SessionRecord } from './types';

const root = fileURLToPath(new URL('..', import.meta.url));
const example = (id: string, channel: string, title: string): SessionRecord => ({
  schema_version: 'v1', session_id: id, window_id: id, actor_id: 'actor_ling',
  subject_id: 'subj_test', channel, title, archived: false, message_count: 0,
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
});

it('keeps account and agent sending separate on desktop and phone', async () => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || undefined,
  });
  const server = await createServer({
    root, configFile: false, plugins: [react()], logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0 },
  });
  try {
    await server.listen();
    const address = server.httpServer?.address();
    if (!address || typeof address === 'string') throw new Error('No local Vite address');
    for (const viewport of [{ width: 1440, height: 900 }, { width: 375, height: 812 }]) {
      const context = await browser.newContext({ viewport });
      try {
        const page = await context.newPage();
        const requests: { path: string; text: string }[] = [];
        const created: string[] = [];
        let agentListStarted!: () => void;
        let releaseAgentList!: () => void;
        const waitingForAgentList = new Promise<void>((resolve) => { agentListStarted = resolve; });
        const heldAgentList = new Promise<void>((resolve) => { releaseAgentList = resolve; });
        const sessions = [
          { ...example('win_qq', 'onebot', 'onebot-loop:group:97888'), display_name: '测试群',
            sending_account: '10001' },
          example('win_web', 'web', 'Web 历史'),
        ];
        await page.route('**/v1/**', async (route) => {
          const { pathname: path } = new URL(route.request().url());
          const method = route.request().method();
          if (path === '/v1/auth/me') {
            return route.fulfill({ json: { schema_version: 'v1', config_revision: 1,
              test_mode: false, csrf_token: 'fixture', user: {
                id: 'user_test', role: 'owner', subject_id: 'subj_test', display_name: '测试', username: 'test',
              } } });
          }
          if (path === '/v1/dashboard') {
            return route.fulfill({json: {schema_version:'v1', generated_at:'2026-01-12T09:00:00Z',
              timezone:'Asia/Shanghai', sections:{}}});
          }
          if (new URL(page.url()).pathname === '/world' && method === 'GET') {
            return route.fulfill({status:503, json:{error:{code:'unavailable', message:'生活记录暂不可用'}}});
          }
          if (path === '/v1/sessions' && method === 'GET') {
            if (new URL(page.url()).pathname === '/chat') {
              agentListStarted();
              await heldAgentList;
            }
            return route.fulfill({ json: { sessions } });
          }
          if (path === '/v1/sessions' && method === 'POST') {
            created.push(path);
            return route.fulfill({ status: 500, json: { error: { code: 'internal', message: 'unexpected create' } } });
          }
          if (path.endsWith('/messages')) return route.fulfill({ json: { messages: [], active_turn: null } });
          if (method === 'POST' && (path.endsWith('/send') || path.endsWith('/turns'))) {
            requests.push({ path, text: route.request().postDataJSON().text });
            return path.endsWith('/send')
              ? route.fulfill({ json: { state: 'sent', message_id: 'msg_1', detail: null } })
              : route.fulfill({ status: 200, contentType: 'text/event-stream', body: '' });
          }
          if (method === 'POST') return route.fulfill({ json: { unread_count: 0 } });
          if (path.endsWith('/win_web')) return route.fulfill({ json: sessions[1]! });
          return route.fulfill({ json: { voices: [], messages: [], proposals: [] } });
        });
        await page.goto(`http://127.0.0.1:${address.port}/s/win_qq`);
        const entry = page.getByRole('button', { name: '聊天', exact: true });
        await entry.waitFor();
        const brand = await page.getByTestId('brand-home').boundingBox();
        const chat = await entry.boundingBox();
        expect(brand && chat && brand.x < chat.x).toBe(true);
        const platformInput = page.getByPlaceholder('以 Ling 发送到测试群');
        await platformInput.fill('在吗');
        await platformInput.press('Enter');
        await expect.poll(() => requests.length).toBe(1);
        await platformInput.fill('不能串草稿');
        await entry.click();
        await waitingForAgentList;
        const input = page.getByRole('textbox', { name: '消息输入框' });
        expect(await input.isDisabled()).toBe(true);
        expect(await input.inputValue()).toBe('');
        // Type in the very first writable DOM update, before any later passive
        // effect can accidentally clear input entered for the new session.
        await page.evaluate(() => {
          const ready = window as Window & { firstAgentInput?: Promise<void> };
          ready.firstAgentInput = new Promise((resolve) => {
            const observer = new MutationObserver(() => {
              const box = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息输入框"]');
              if (!box || box.disabled || box.placeholder !== '给 Ling 发消息') return;
              observer.disconnect();
              Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set?.call(box, '在吗');
              box.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: '在吗' }));
              resolve();
            });
            observer.observe(document.body, { subtree: true, childList: true, attributes: true });
          });
        });
        releaseAgentList();
        await page.evaluate(() => {
          const done = (window as Window & { firstAgentInput?: Promise<void> }).firstAgentInput;
          if (!done) throw new Error('First-input observation was not installed');
          return done;
        });
        await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
        const agentInput = page.getByPlaceholder('给 Ling 发消息');
        expect(await agentInput.inputValue()).toBe('在吗');
        expect(await page.getByTestId('new-session').count()).toBe(1);
        expect(created).toEqual([]);
        await agentInput.press('Enter');
        await expect.poll(() => requests.length).toBe(2);
        expect(requests).toEqual([
          { path: '/v1/sessions/win_qq/send', text: '在吗' },
          { path: '/v1/sessions/win_web/turns', text: '在吗' },
        ]);
        await page.goto(`http://127.0.0.1:${address.port}/s/win_web?message=msg_old`);
        await page.waitForURL('**/chat/win_web?message=msg_old');
        // A platform group is the first (most recent) entry in the mixed session list.
        for (const [path, label] of [['/dashboard', '去聊天'], ['/world', '返回对话'], ['/unknown', '回到聊天']] as const) {
          await page.goto(`http://127.0.0.1:${address.port}${path}`);
          if (path === '/dashboard') {
            await page.getByRole('button', {name:'查看今天'}).click();
            await page.locator('.room-overview[data-mode=compact]').waitFor();
          }
          await page.getByRole('button', {name:label, exact:true}).click();
          await expect.poll(() => new URL(page.url()).pathname).toBe('/chat/win_web');
          await agentInput.waitFor();
          expect(await platformInput.count()).toBe(0);
          if (path === '/dashboard') {
            await agentInput.fill('刚从小屋过来');
            await agentInput.press('Enter');
            await expect.poll(() => requests.at(-1)).toEqual({
              path:'/v1/sessions/win_web/turns', text:'刚从小屋过来',
            });
          }
        }
        expect(created).toEqual([]);
        expect(requests).toHaveLength(3);
      } finally {
        await context.close();
      }
    }
  } finally {
    await server.close();
    await browser.close();
  }
}, 60_000);
