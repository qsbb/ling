import react from '@vitejs/plugin-react';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';
import { createServer } from 'vite';
import { expect, it } from 'vitest';

function gate() {
  let release!: () => void;
  const wait = new Promise<void>(resolve => { release = resolve; });
  return { wait, release };
}

function frame(event: string, attempt: number, data: object = {}) {
  return `event: ${event}\ndata: ${JSON.stringify({ turn_id: 't', attempt, ...data })}\n\n`;
}

it('真实聊天页从核对中停止并重试，下一次明确禁止重试时不再提示或显示入口', async () => {
  const server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)), plugins: [react()],
    configFile: false, logLevel: 'silent', server: { host: '127.0.0.1', port: 0 },
  });
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || undefined });
  const finish = gate();
  try {
    await server.listen();
    const address = server.httpServer?.address();
    if (!address || typeof address === 'string') throw new Error('未取得本地端口');
    const origin = `http://127.0.0.1:${address.port}`;
    const page = await browser.newPage({ viewport: { width: 1366, height: 900 } });
    page.setDefaultTimeout(15000);
    const requests: string[] = [];
    const date = '2026-01-01T00:00:00Z';
    const user = { message_id: 'u1', turn_id: 't', role: 'user', state: 'completed',
      text: '在吗', sequence: 1, created_at: date, attempt: 1 };
    const actor = { ...user, message_id: 'a1', role: 'actor', text: '半句', state: 'stopped', sequence: 2, attempt: 3 };
    const failed = { ...actor, text: '新稿', message_id: 'a2', state: 'failed', attempt: 5, sequence: 3, error_code: 'internal' };
    const messages: object[] = [];
    const contentType = 'text/event-stream';
    await page.route('**/*', async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.origin !== origin) return route.abort();
      const path = url.pathname;
      if (path === '/v1/auth/me') return route.fulfill({ json: { user: {
        id: 'u', username: 'demo', role: 'owner', subject_id: 'subject',
      }, test_mode: false } });
      if (path === '/v1/sessions') return route.fulfill({ json: { sessions: [{
        session_id: 's', window_id: 's', channel: 'web', title: '聊天', archived: false,
        created_at: date, updated_at: date, message_count: messages.length,
      }] } });
      if (path === '/v1/sessions/s/recall-proposals') return route.fulfill({ json: [] });
      if (path === '/v1/sessions/s/messages') return route.fulfill({ json: { messages, active_turn: null } });
      if (path.startsWith('/v1/turns/') || path === '/v1/sessions/s/turns') {
        requests.push(`${request.method()} ${path}${url.search}`);
      }
      if (path === '/v1/sessions/s/turns') {
        messages.push(user);
        return route.fulfill({ contentType, body: frame('turn.started', 3, { user_message: user })
          + frame('delta', 3, { text: '半句' }) + frame('turn.checking', 3, { retriable: false }) });
      }
      if (path === '/v1/turns/t/resume') {
        await finish.wait;
        messages.push(actor);
        return route.fulfill({ contentType, body: frame('turn.resumed', 3, { state: 'stopped' })
          + frame('turn.finished', 3, { state: 'stopped', retriable: true }) });
      }
      if (path === '/v1/turns/t/stop') {
        return route.fulfill({ json: { turn_id: 't', state: 'stopping', attempt: 3, was_running: true } });
      }
      if (path === '/v1/turns/t/retry') {
        messages.push(failed);
        return route.fulfill({ contentType, body: frame('turn.started', 5)
          + frame('turn.completed', 3, { message: actor })
          + frame('turn.failed', 5, { state: 'failed', message: failed,
            error: { code: 'internal', message: '请核对执行结果', retriable: false } }) });
      }
      if (path.startsWith('/v1/')) return route.fulfill({ json: { unread_count: 0, voices: [], proposals: [] } });
      return route.continue();
    });

    await page.goto(`${origin}/chat/s`, { waitUntil: 'domcontentloaded', timeout: 30000 });
    const input = page.getByLabel('消息输入框');
    await input.fill('在吗');
    await page.getByRole('button', { name: '发送消息', exact: true }).click();
    const rows = page.getByTestId('message-scroll');
    await rows.getByText('半句', { exact: true }).waitFor();
    await rows.getByText('正在核对…').waitFor();
    expect(await page.getByTestId('generating-badge').innerText()).toContain('核对');
    expect(await input.getAttribute('placeholder')).toContain('核对');
    await page.getByTitle('停止当前生成').click();
    await rows.getByText('正在停止…').waitFor();
    expect(await rows.getByText('已停止').count()).toBe(0);
    expect(await page.getByTestId('generating-badge').innerText()).toContain('停止');
    finish.release();
    await rows.getByRole('button', { name: '继续这一轮' }).click();
    await rows.getByText('新稿', { exact: true }).waitFor();
    await page.getByTestId('generating-badge').waitFor({ state: 'detached' });
    expect(await rows.getByText('在吗', { exact: true }).count()).toBe(1);
    const replies = rows.locator('li[data-role="actor"]');
    expect(await replies.getByRole('button', { name: /重试|继续这一轮/ }).count()).toBe(0);
    expect(await rows.innerText()).toContain('本轮不能重试');
    expect(await rows.innerText()).not.toContain('可以重试');
    expect(requests).toEqual(['POST /v1/sessions/s/turns', 'GET /v1/turns/t/resume?since=0&attempt=3',
      'POST /v1/turns/t/stop?attempt=3', 'POST /v1/turns/t/retry?attempt=3']);
  } finally {
    finish.release();
    await browser.close();
    await server.close();
  }
}, 90000);
