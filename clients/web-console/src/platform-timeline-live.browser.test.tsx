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
  let withdrawn = false;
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
        const watch = url.searchParams.get('recall_from_sequence');
        return route.fulfill({ json: { messages: batch,
          recalls: withdrawn && here && watch === '1' ? [{ message_id: 'm2', retracted_at: DATE }] : [],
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
    withdrawn = true;
    if (kind === 'group') messages.push(msg(150, 'user', '后续消息'));
    await scroll.getByText('对方撤回了一条消息').waitFor({ timeout: 8000 });
    expect(await scroll.getByText('历史 2', { exact: true }).count()).toBe(1);
    expect(await rows.count()).toBe(messages.length);
    expect(await scroll.getByText('另一个会话').count()).toBe(0);
    expect(new URL(page.url()).pathname).toBe('/s/here');
    expect(reads).toBeGreaterThan(1);
  } finally { await context.close(); }
}, 30000);

it.each([1440, 375])('平台会话在 %ipx 只跟随 Ling 的阅读进度', async (width) => {
  const context = await browser.newContext({ viewport: { width, height: 860 } });
  const page = await context.newPage();
  const reads: string[] = [];
  const group = {
    session_id: 'group', window_id: 'group', channel: 'onebot', title: 'qq:group:100200300',
    display_name: '测试群', archived: false, created_at: DATE, updated_at: DATE,
    message_count: 7, latest_sequence: 7, unread_count: 3,
  };
  const direct = { ...group, session_id: 'dm', window_id: 'dm', title: 'qq:private:100200301',
    display_name: '测试好友', unread_count: 1 };
  try {
    await page.clock.install();
    await page.route('**/*', async (route) => {
      const { origin: host, pathname } = new URL(route.request().url());
      if (host !== origin) return route.abort();
      if (pathname === '/v1/auth/me') return route.fulfill({ json: { user: {
        id: 'owner', username: 'fixture', role: 'owner', subject_id: 'self',
      }, config_revision: 1, csrf_token: 'fixture', test_mode: false } });
      if (pathname === '/v1/sessions') return route.fulfill({ json: { sessions: [group, direct] } });
      if (pathname === '/v1/sessions/group/send') {
        group.message_count++;
        group.latest_sequence++;
        return route.fulfill({ json: { state: 'sent', message_id: 'sent', detail: null } });
      }
      if (pathname.endsWith('/read')) reads.push(pathname);
      if (pathname.startsWith('/v1/')) return route.fulfill({ json: {
        messages: [], active_turn: null, voices: [], proposals: [],
      } });
      return route.continue();
    });
    const openList = async () => {
      if (width === 375) await page.getByRole('button', { name: '打开会话列表' }).click();
    };
    const badges = () => page.getByTestId('session-unread-badge').allTextContents();
    const row = page.locator('[data-session-id="group"]');
    await page.goto(origin + '/s/dm');
    await page.getByPlaceholder('以 Ling 发送到测试好友').waitFor();
    await openList();
    expect(await badges()).toEqual(['3', '1']);
    await row.locator('.session__main').click();
    const input = page.getByPlaceholder('以 Ling 发送到测试群');
    await input.fill('后台代发');
    await input.press('Enter');
    await input.waitFor();
    await openList();
    await row.getByText('8 条').waitFor();
    expect(await badges()).toEqual(['3', '1']);
    expect(await row.getByTestId('session-unread-badge').isVisible()).toBe(true);
    await row.getByRole('button', { name: '更多操作：测试群' }).click();
    const menu = row.getByRole('menu');
    expect(await menu.getByRole('menuitem', { name: /会话信息/ }).count()).toBe(1);
    expect(await menu.getByRole('menuitem', { name: /标为已读/ }).count()).toBe(0);

    await page.reload();
    await input.waitFor();
    await openList();
    expect(await badges()).toEqual(['3', '1']);
    // 当前打开的会话收到消息后也要累计未读。
    group.message_count++;
    group.latest_sequence++;
    group.unread_count++;
    await page.clock.fastForward(5_000);
    await expect.poll(badges).toEqual(['4', '1']);

    // Ling 打开后没有回复，消息总数不变，整个会话的角标消失。
    group.unread_count = 0;
    await page.clock.fastForward(5_000);
    await expect.poll(badges).toEqual(['1']);
    expect(await row.getByTestId('session-unread-badge').count()).toBe(0);
    group.message_count++;
    group.latest_sequence++;
    group.unread_count = 1;
    await page.clock.fastForward(5_000);
    await expect.poll(badges).toEqual(['1', '1']);
    expect(await row.getByTestId('session-unread-badge').textContent()).toBe('1');
    expect(reads).toEqual([]);
  } finally { await context.close(); }
}, 30_000);

it('网页私聊自动选中首条会话时保留刚打开的导航，空平台会话不显示发送入口', async () => {
  const page = await browser.newPage({viewport:{width:375, height:720}});
  const chat = {session_id:'here', window_id:'here', channel:'web', title:'网页私聊',
    archived:false, created_at:DATE, updated_at:DATE, message_count:0};
  let release!: () => void;
  const ready = new Promise<void>(resolve => { release = resolve; });
  try {
    await page.route('**/*', async route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      const path = url.pathname;
      if (path === '/v1/auth/me') return route.fulfill({json:{user:{
        id:'owner', username:'fixture', role:'owner', subject_id:'self',
      }, config_revision:1, csrf_token:'fixture', test_mode:false}});
      if (path === '/v1/sessions') {
        await ready;
        return route.fulfill({json:{sessions:[chat]}});
      }
      if (path.startsWith('/v1/')) return route.fulfill({json:{messages:[], voices:[], proposals:[]}});
      return route.continue();
    });
    await page.goto(origin + '/chat');
    await page.getByText('正在读取会话…').waitFor();
    await page.getByTestId('nav-open').click();
    const drawer = page.getByTestId('nav-drawer');
    await drawer.waitFor();
    release();
    await page.waitForURL(origin + '/chat/here');
    await page.locator('.composer__input:enabled').waitFor();
    expect(await drawer.isVisible()).toBe(true);
    await drawer.getByTestId('nav-chat').click();
    await drawer.waitFor({state:'hidden'});
    await page.getByText('暂无平台会话', {exact:true}).waitFor();
    expect(await page.getByRole('textbox', {name:'消息输入框'}).count()).toBe(0);
    await page.getByTestId('agent-chat-entry').click();
    await page.locator('.composer__input:enabled').waitFor();
    expect(new URL(page.url()).pathname).toBe('/chat/here');
  } finally {
    release();
    await page.close();
  }
});

it.each([1440, 375])('网页私聊在 %ipx 收到邀请后才标记新消息，保留输入并按需取阅', async width => {
  const context = await browser.newContext({viewport:{width, height:860}});
  const page = await context.newPage();
  const chat = {
    session_id:'here', window_id:'here', channel:'web', title:'同一个私聊',
    archived:false, created_at:DATE, updated_at:DATE, message_count:2, latest_sequence:4, unread_count:0,
  };
  const first = msg(4, 'user', '上一条消息');
  const history = msg(3, 'actor', '一封很长的旧信。\n'.repeat(100));
  const invitation = {...msg(5, 'actor', '我刚写完一篇东西，想听听你对结尾的看法。要不要在取阅作品里读一读？'), origin:'simulated'};
  const calls: (string|null)[] = [];
  const reads: number[] = [];
  const retrievals: string[] = [];
  let edition: {body: string; last_quote?: [number,number]; last_quote_message_id?: string; bookmark?: [number,number]} =
    {body:'这句只在读稿窗口出现。'};
  const quoted = msg(6, 'user', '「缺口转向窗外」\n这个动词我喜欢。');
  let resume!: () => void;
  const waiting = new Promise<void>(resolve => { resume = resolve; });
  try {
    await page.clock.install();
    await page.route('**/*', async route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      const path = url.pathname;
      if (path === '/v1/auth/me') return route.fulfill({json:{user:{
        id:'owner', username:'fixture', role:'owner', subject_id:'self',
      }, config_revision:1, csrf_token:'fixture', test_mode:false}});
      if (path === '/v1/sessions') return route.fulfill({json:{sessions:[chat]}});
      if (path === '/v1/sessions/here/messages') {
        const after = url.searchParams.get('after_sequence');
        calls.push(after);
        if (after) await waiting;
        const messages = after === '5' ? [quoted] : after ? [invitation] : [history, first];
        return route.fulfill({json:{messages, active_turn:null}});
      }
      if (path === '/v1/sessions/here/read') {
        reads.push(route.request().postDataJSON().sequence);
        return route.fulfill({json:{unread_count:0}});
      }
      if (path.startsWith('/v1/sessions/here/saved-results')) {
        retrievals.push(url.pathname+url.search);
        return route.fulfill({json:path.endsWith('saved-results') ? [{
          id:'w',revision:1,ref:3,invitation:9,message_id:'m5',title:invitation.text,at:DATE,
          expires_at:new Date(Date.now() + 86400000).toISOString(),
        }] : edition});
      }
      if (path.startsWith('/v1/')) return route.fulfill({json:{voices:[],proposals:[]}});
      return route.continue();
    });
    await page.goto(origin + '/chat/here');
    const scroll = page.getByTestId('message-scroll');
    await scroll.getByText(first.text).waitFor();
    const input = page.getByRole('textbox',{name:'消息输入框'});
    // 两侧栏同时展开，工具条放不下时，完整保留消息菜单。
    const more = scroll.getByRole('button', {name:'更多消息操作'}).last();
    const narrow = Math.min(width, 901);
    await page.setViewportSize({width:narrow, height:860});
    await more.click();
    const menu = page.getByRole('menu');
    await menu.waitFor();
    for (const name of ['复制正文', '引用回复', '多选']) {
      expect(await menu.getByRole('menuitem', {name, exact:true}).isVisible()).toBe(true);
    }
    const bounds = (await menu.boundingBox())!;
    expect(bounds.x + bounds.width).toBeLessThanOrEqual(narrow);
    expect(bounds.y + bounds.height).toBeLessThanOrEqual(860);
    await menu.getByRole('menuitem', {name:'多选'}).click();
    await page.getByTestId('batch-cancel-btn').click();
    if (width === 1440) {
      await page.setViewportSize({width, height:860});
      await expect.poll(() => more.isVisible()).toBe(false);
      await scroll.getByText(first.text).hover();
      const toolbar = scroll.getByTestId('message-quickbar').last();
      await toolbar.waitFor();
      const bar = (await toolbar.boundingBox())!;
      expect(bar.x + bar.width).toBeLessThanOrEqual(width);
    }
    await input.fill('写到一半');
    const unchanged = page.waitForResponse(r => new URL(r.url()).pathname === '/v1/sessions');
    await page.clock.fastForward(5000);
    await (await unchanged).finished();
    expect(calls).toEqual([null]);
    await scroll.evaluate(el => { el.scrollTop = 100; el.dispatchEvent(new Event('scroll')); });
    const scrollBack = page.getByRole('button',{name:'回到底部'});
    await scrollBack.waitFor();
    // 输入框随内容长高时，跳转按钮仍属于消息区。
    await input.fill('写到一半\n'.repeat(5));
    await expect.poll(() => input.evaluate(el => el.clientHeight)).toBeGreaterThan(100);
    const scrollBackBox = (await scrollBack.boundingBox())!;
    const composeBox = (await input.boundingBox())!;
    expect(scrollBackBox.y + scrollBackBox.height).toBeLessThanOrEqual(composeBox.y);
    expect(composeBox.width).toBeGreaterThanOrEqual(200);
    if (width === 1440) {
      const draft = '这是一个快要写完的测试草稿，把窗口变窄一点再回来。';
      await input.fill(draft);
      await page.setViewportSize({width:901, height:860});
      await expect.poll(() => input.evaluate(el =>
        el.clientWidth >= 200 && el.scrollHeight <= el.clientHeight + 1
      )).toBe(true);
      expect(await input.inputValue()).toBe(draft);
      await page.setViewportSize({width, height:860});
    }
    await input.fill('写到一半');
    chat.latest_sequence = 5;
    chat.message_count++;
    chat.unread_count = 1;
    await page.clock.fastForward(5000);
    await expect.poll(() => calls).toEqual([null,'4']);
    expect(reads).not.toContain(5);
    expect(retrievals).toEqual([]);
    resume();
    const shortcut = scroll.getByRole('button',{name:'读这一稿'});
    await shortcut.waitFor();
    expect(retrievals).toEqual(['/v1/sessions/here/saved-results?invitations_only=true']);
    const jump = page.getByRole('button',{name:'查看 1 条新消息'});
    await jump.waitFor();
    expect(reads).not.toContain(5);
    await jump.click();
    await expect.poll(() => reads).toContain(5);
    expect(await scroll.getByText(invitation.text, {exact:true}).count()).toBe(1);
    expect(await scroll.getByText(first.text).count()).toBe(1);
    await shortcut.click();
    const dialog = page.getByRole('dialog',{name:'本会话的定稿'});
    await dialog.getByText('这句只在读稿窗口出现。').waitFor();
    await dialog.getByRole('button',{name:'回复这次邀请'}).click();
    expect(retrievals[1]).toBe('/v1/sessions/here/saved-results/w/1/3?grant=9');
    expect(await input.inputValue()).toBe('写到一半');
    expect(await page.getByTestId('composer-quote-wrap').innerText()).toContain(invitation.text);
    expect(await page.getByText('这句只在读稿窗口出现。').count()).toBe(0);
    const withPassage = async () => {
      await shortcut.click();
      const pre = dialog.locator('pre');
      const line = await pre.evaluate(node => {
        const range = document.createRange();
        range.setStart(node.firstChild!, 4);
        range.setEnd(node.firstChild!, 8);
        const {left, right, top, height} = range.getBoundingClientRect();
        return {left, right, y:top+height/2, top:node.getBoundingClientRect().top};
      });
      await page.mouse.move(line.left + 1, line.y);
      await page.mouse.down();
      await page.mouse.move(line.right - 1, line.y, {steps:12});
      await page.mouse.up();
      const reply = dialog.getByRole('button',{name:'带上选段回复'});
      await reply.waitFor();
      expect(await pre.evaluate(el => el.getBoundingClientRect().top)).toBeCloseTo(line.top);
      expect(await dialog.locator('q').textContent()).toBe('读稿窗口');
      expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
      await reply.click();
    };
    const full = '🌙'.repeat(7994);
    await input.fill(full);
    await withPassage();
    await dialog.getByRole('alert').filter({hasText:/超过 8000 字/}).waitFor();
    expect(await input.inputValue()).toBe(full);
    await dialog.getByRole('button',{name:'关闭',exact:true}).click();
    await input.fill('写到一半');
    await withPassage();
    await dialog.waitFor({state:'detached'});
    expect(await input.inputValue()).toBe('「读稿窗口」\n写到一半');
    expect(await page.getByTestId('composer-quote-wrap').innerText()).toContain(invitation.text);
    expect(retrievals.filter(path => path.endsWith('?grant=9'))).toHaveLength(3);
    expect(retrievals.at(-1)).toBe('/v1/sessions/here/saved-results?invitations_only=true');
    // A later reading can locate an actual quote deep in a long manuscript.
    const line = '一朵云飘过。☁️\n';
    const opening = line.repeat(80);
    const prior = '缺口转向窗外';
    const start = Array.from(opening).length;
    chat.latest_sequence = 6;
    chat.message_count++;
    await page.clock.fastForward(5000);
    await scroll.locator('[data-message-id="m6"]').waitFor();
    const bookmarkStart = Array.from(line.repeat(20)).length;
    edition = {body:opening + prior + '\n窗外又开始落雨。'.repeat(40), bookmark:[bookmarkStart, bookmarkStart + 3],
      last_quote:[start,start + prior.length], last_quote_message_id:quoted.message_id};
    await shortcut.click();
    const locate = dialog.getByRole('button',{name:'定位上次引用'});
    await locate.waitFor();
    const marked = dialog.locator('mark');
    expect(await marked.innerText()).toEqual('一朵云');
    const onScreen = () => marked.evaluate(el => {
      const {x,y,width,height} = el.getBoundingClientRect();
      return el === document.elementFromPoint(x + width / 2, y + height / 2);
    });
    expect(await onScreen()).toBe(false);
    await locate.click();
    await expect.poll(onScreen).toBe(true);
    expect(await marked.innerText()).toEqual(prior);
    await dialog.getByRole('button',{name:'回到书签'}).click();
    await expect.poll(onScreen).toBe(true);
    expect(await marked.innerText()).toEqual('一朵云');
    const reading = dialog.getByRole('region',{name:'阅读区'});
    await reading.press('Home');
    await expect.poll(onScreen).toBe(false);
    const sizes: [number, number][] = width === 375 ? [[320,568],[568,320],[375,860]] : [[width,860]];
    for (const [w,h] of sizes) {
      await page.setViewportSize({width:w,height:h});
      await locate.click();
      await expect.poll(onScreen).toBe(true);
      expect(await marked.innerText()).toEqual(prior);
      // The marked line and the two lines on either side should be in view.
      expect(await marked.evaluate(el => {
        const {x,y,width,height} = el.getBoundingClientRect();
        const step = parseFloat(getComputedStyle(el).lineHeight);
        const text = el.closest('pre')!;
        return [-2, 2].every(n => text.contains(document.elementFromPoint(x + width / 2, y + height / 2 + step * n)));
      }), `${w}×${h}`).toBe(true);
      expect(await dialog.evaluate(el => el.scrollHeight <= el.clientHeight && el.scrollWidth <= el.clientWidth)).toBe(true);
    }
    expect(await dialog.locator('pre').textContent()).toBe(edition.body);
    expect(await dialog.getByRole('button',{name:'带上选段回复'}).count()).toBe(0);
    expect(await input.inputValue()).toBe('「读稿窗口」\n写到一半');
    await dialog.getByRole('button',{name:'回看那条消息'}).click();
    await dialog.waitFor({state:'detached'});
    await scroll.locator('[data-message-id="m6"].message--highlighted').waitFor();
    expect(await input.inputValue()).toBe('「读稿窗口」\n写到一半');
    expect(await page.getByTestId('composer-quote-wrap').innerText()).toContain(invitation.text);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  } finally {
    resume();
    await context.close();
  }
}, 30_000);


it.each([[375, true], [375, false], [1280, true], [1280, false]] as const)(
  '群汇总在真实聊天页检索、切换和回到原接收号（宽 %i 深色 %s）', async (width, dark) => {
    const context = await browser.newContext({ viewport: { width, height: width === 375 ? 812 : 850 } });
    const page = await context.newPage();
    const errors: string[] = [];
    page.on('pageerror', e => errors.push(e.message));
    page.setDefaultTimeout(5000);
    if (dark) await page.addInitScript(() => localStorage.setItem('ling.theme', 'dark'));
    const sources = ['here', 'other'].map((window_id, i) => ({
      window_id, receiver: String(100001 + i), instance: i ? 'garden' : 'default', id: 's' + i,
      generation: 2, evidence: 'native', start: 0, end: null, can_participate: true, enabled: true,
      send_unavailable_reason: null, imports: i ? 0 : 24, excluded: false,
    }));
    const group = { id: 'orchard', external_id: '95556', namespace: 'qq', primary: 'here',
      revision: 1, preferred: '', paused: false, sources };
    const record = (id: string) => ({
      session_id: id, window_id: id, channel: 'onebot', title: 'qq:group:95556',
      display_name: '周末种植小组', archived: false, created_at: DATE, updated_at: DATE,
      message_count: 3, group_id: group.id, group_revision: group.revision,
      sending_account: sources.find(s => s.window_id === id)?.receiver, latest_sequence: 2,
    });
    const events = [
      { ...msg(1, 'user', '明早去花市吗？'), sender_name: '橘子' },
      { ...msg(2, 'actor', '我想挑两盆薄荷。'), sender_name: 'Ling' },
      { ...msg(3, 'user', '桥边碰头！'), sender_name: '橘子' },
    ].map((m, i) => ({ ...m, ...sources[i === 2 ? 1 : 0], received_at: DATE, occurred_at: DATE,
      source_id: i === 2 ? 's1' : 's0', record_only: i === 2 }));
    const actions: string[] = [];
    const paths = '/v1/groups/orchard';
    try {
      await page.route('**/*', async route => {
        const url = new URL(route.request().url());
        if (url.origin !== origin) return route.abort();
        const key = url.pathname;
        const respond = (json: unknown) => route.fulfill({ json });
        if (key === '/v1/auth/me') return respond({ user: {
          id: 'owner', username: 'fixture', role: 'owner', subject_id: 'self',
        }, config_revision: 1, csrf_token: 'fixture', test_mode: false });
        if (key === '/v1/sessions') return respond({ sessions: [{ ...record(group.primary), group_source_count: 2 }] });
        if (key === '/v1/sessions/other/qq-history') return respond({
          group: 'orchard', number: group.external_id, instance: 'garden', receiver: '100002',
          coverage: 'partial', period: [DATE, DATE, null], eligible: 0,
          messages: [{ at: DATE, sender: '5555', text: '仅在第二个原窗口查询', archivable: false }],
        });
        if (key === paths) return respond(group);
        if (key === paths + '/messages') {
          const term = url.searchParams.get('search');
          const source = url.searchParams.get('source');
          const before = url.searchParams.get('before');
          if (url.searchParams.get('speaker') === 'acc_0000_0') {
            return respond({ revision: group.revision, next_before: null, messages: events.slice(0, 1) });
          }
          const rows = events.filter(row => (!term || row.text.includes(term)) && (!source || row.window_id === source));
          return respond({ revision: group.revision, next_before: before || source || term ? null : 'page2',
            messages: before ? rows.slice(0, 1) : source || term ? rows : rows.slice(1) });
        }
        if (key === paths + '/participation') {
          const body = route.request().postDataJSON();
          actions.push(key);
          if (body.revision !== group.revision) return route.fulfill({ status: 409, json: {} });
          group.revision++; group.paused = body.paused; group.primary = body.primary || 'here'; group.preferred = body.primary;
          return respond(group);
        }
        if (key === paths + '/forget') {
          if (route.request().method() === 'GET') return respond({
            group_id: group.id, revision: group.revision, token: 'preview-only', receivers: ['100001', '100002'],
            partial: true, messages: 3, memories: 24, episodes: 2,
          });
          const body = route.request().postDataJSON();
          actions.push([body.confirm_group, body.revision, body.token].join('-'));
          events.splice(0); group.revision++;
          return respond({ revision: group.revision, forgotten_at: DATE });
        }
        if (key === paths + '/sources/s0') {
          const body = route.request().postDataJSON();
          actions.push(body.start + '-' + body.end);
          group.revision++;
          return respond(group);
        }
        if (key === '/v1/sessions/here' || key === '/v1/sessions/other') return respond(record(key.split('/').pop()!));
        if (key.endsWith('/messages')) return respond({ active_turn: null, messages: events.filter(row => key.includes('/' + row.window_id + '/')) });
        if (key.endsWith('/send')) actions.push('unexpected-send');
        if (key.startsWith('/v1/')) return respond({ unread_count: 0, voices: [], proposals: [] });
        return route.continue();
      });
      if (width === 375 && dark) {
        const requests: string[] = [];
        page.on('request', req => requests.push(new URL(req.url()).pathname));
        await page.goto(origin + '/s/here?group=old-group&speaker=acc_0000_0');
        await page.getByText('这条群发言链接已失效').waitFor();
        expect(requests).not.toContain('/v1/sessions/here/messages');
        expect(requests).not.toContain(paths + '/messages');
      }
      await page.goto(origin + '/s/here?group=orchard&speaker=acc_0000_0');
      const line = page.getByLabel('群汇总记录');
      await line.getByText('明早去花市吗？').waitFor();
      expect(await line.locator('li[data-role]').count()).toBe(1);
      await page.reload();
      await line.getByText('明早去花市吗？').waitFor();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await page.getByRole('button', { name: '查看全群发言' }).click();
      expect(new URL(page.url()).searchParams.has('speaker')).toBe(false);
      await line.getByText('桥边碰头！').waitFor();
      const screenshot = async (name: string) => {
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
        if (process.env.LING_WEB_SCREENSHOTS) await page.screenshot({
          path: process.env.LING_WEB_SCREENSHOTS + '/' + name + '-' + width + '-' + dark + '.png', animations: 'disabled',
        });
      };
      await screenshot('group');
      await line.getByText('读取更早的消息').click();
      await line.getByText('明早去花市吗？').waitFor();
      await page.getByLabel('筛选接收账号').selectOption('other');
      await expect.poll(() => line.locator('li[data-role]').count()).toBe(1);
      await page.getByLabel('筛选接收账号').selectOption('');
      await page.getByLabel('搜索本群').fill('薄荷');
      await page.getByLabel('搜索本群').press('Enter');
      await line.getByText('我想挑两盆薄荷。').waitFor();
      await expect.poll(() => line.getByText('桥边碰头！').count()).toBe(0);
      await page.getByLabel('搜索本群').fill('');
      await line.getByText('桥边碰头！').waitFor();
      const go = page.getByRole('button', { name: '前往发言' });
      expect(await go.isDisabled()).toBe(true);
      await page.getByRole('button', { name: '群来源与参与' }).click();
      const modal = page.getByRole('dialog', {name: '群来源与参与'});
      const second = modal.locator('.group-source').filter({ hasText: '100002 · garden' });
      await second.getByText('补查离线消息').click();
      await second.getByText('查最近一次断线').click();
      await second.getByText('仅在第二个原窗口查询').waitFor();
      expect(await second.getByText(/接收号 100002/).count()).toBe(1);
      expect(await second.getByText(/确认补档/).count()).toBe(0);
      expect(await second.evaluate(e => e.scrollWidth <= e.clientWidth + 1)).toBe(true);
      await second.getByText('补查离线消息').click();
      await modal.getByLabel('普通消息入口').selectOption('other');
      await modal.getByText('保存入口').click();
      await modal.getByText(/普通入口已保存/).waitFor();
      await screenshot('group-settings');
      await modal.getByText('纠正范围').first().click();
      await modal.getByRole('radio', { name: '部分消息' }).check();
      await modal.getByLabel('起始序号').fill('1');
      await modal.getByLabel('结束序号').fill('2');
      await modal.getByText('预览排除').click();
      expect(actions).toEqual([paths + '/participation']);
      await modal.getByText('确认排除').click();
      await modal.getByText(/来源已更新/).waitFor();
      await modal.getByText('完成', { exact: true }).click();
      await page.getByLabel('本次手动发言账号').selectOption('here');
      await go.click();
      await page.getByTestId('message-scroll').getByText('我想挑两盆薄荷。').waitFor();
      expect(new URL(page.url()).pathname).toBe('/s/here');
      await page.getByText('查看全群记录与来源').click();
      await line.getByRole('button', { name: /100002.*仅留档/ }).click();
      await page.getByTestId('message-scroll').getByText('桥边碰头！').waitFor();
      expect(new URL(page.url()).searchParams.get('message')).toBe('m3');
      expect(actions).toEqual([paths + '/participation', '1-2']);
      await page.getByText('查看全群记录与来源').click();
      await page.getByRole('button', { name: '群来源与参与' }).click();
      await modal.getByText('预览遗忘范围').click();
      const confirm = modal.getByRole('button', { name: '确认遗忘本群' });
      await modal.getByText(/已排除的原件将保留/).waitFor();
      await modal.getByLabel('再次输入群号').fill('95555');
      expect(await confirm.isDisabled()).toBe(true);
      await screenshot('group-forget');
      await modal.getByRole('button', { name: '取消' }).click();
      await modal.getByText('预览遗忘范围').click();
      expect(await modal.getByLabel('再次输入群号').inputValue()).toBe('');
      await modal.getByLabel('再次输入群号').fill('95556');
      await confirm.click();
      await line.getByText(/已处理本群遗忘/).waitFor();
      await line.getByText(/暂无可查看/).waitFor();
      expect(await line.getByText('桥边碰头！').count()).toBe(0);
      expect(actions).toEqual([paths + '/participation', '1-2', '95556-3-preview-only']);
      expect(errors).toEqual([]);
    } finally { await context.close(); }
  }, 30000);


it.each([[375, true], [1280, false]] as const)('原图按附件重试、重排和撤销预览 %i %s', async (width, dark) => {
  const page = await browser.newPage({ viewport: { width, height: 820 } });
  page.setDefaultTimeout(5500);
  const calls: string[] = [];
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const source = { window_id: 'here', receiver: '100001', instance: 'default', id: 's0',
    generation: 2, evidence: 'native', start: 0, end: null, can_participate: true, enabled: true,
    send_unavailable_reason: null, imports: 0, excluded: false };
  const record = { session_id: 'here', window_id: 'here', channel: 'onebot', title: 'qq:group:95556',
    display_name: '周末种植小组', archived: false, created_at: DATE, updated_at: DATE,
    message_count: 1, group_id: 'orchard', group_revision: 1, latest_sequence: 1, group_source_count: 2 };
  const attachment = (id: string, label: string) => ({ attachment_id: id, label, preview_version: 'v1',
    kind: 'image', segment_type: 'image', preview_url: '/v1/sessions/here/messages/m1/attachments/' + id + '/preview' });
  const photos = [attachment('balcony', '阳台'), attachment('garden', '花圃'), attachment('path', '小径')];
  let received = 0;
  try {
    await page.clock.install();
    if (dark) await page.addInitScript(() => localStorage.setItem('ling.theme', 'dark'));
    const expires = new Date(await page.evaluate(() => Date.now()) + 60000).toISOString();
    await page.route('**/*', async route => {
      const url = new URL(route.request().url());
      if (url.origin !== origin) return route.abort();
      const key = url.pathname;
      const respond = (json: unknown) => route.fulfill({ json });
      if (key === '/v1/auth/me') return respond({ user: {
        id: 'owner', username: 'fixture', role: 'owner', subject_id: 'self',
      }, config_revision: 1, csrf_token: 'fixture', test_mode: false });
      if (key === '/v1/sessions') return respond({ sessions: [record] });
      if (key === '/v1/groups/orchard') return respond({ id: 'orchard', external_id: '95556', namespace: 'qq',
        primary: 'here', revision: 1, preferred: '', paused: false,
        sources: [source, { ...source, id: 's1', window_id: 'other', receiver: '100002' }] });
      if (key === '/v1/groups/orchard/messages') {
        received++;
        return respond({ revision: 1, next_before: null, messages: [{
          ...msg(1, 'user', '春天[图片]夏天[图片]秋天[图片]'), ...source, source_id: 's0',
          attachments: photos.map(p => p.attachment_id === 'balcony' ? { ...p, preview_expires_at: expires } : p),
          sender_name: '橘子', received_at: DATE, occurred_at: DATE, record_only: false,
        }] });
      }
      if (key.includes('/attachments/')) {
        const id = key.split('/').at(-2)!;
        calls.push(id);
        if (id === 'path' && photos.find(p => p.attachment_id === id)!.preview_version === 'v1')
          return route.fulfill({ status: 404, headers: { 'X-Ling-Preview': 'expired' } });
        if (id === 'balcony' && calls.filter(value => value === id).length === 1)
          return route.fulfill({ status: 404, headers: { 'X-Ling-Preview': 'network' } });
        return route.fulfill({ contentType: 'image/gif',
          body: Buffer.from('R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==', 'base64') });
      }
      if (key === '/v1/sessions/here') return respond(record);
      if (key.startsWith('/v1/')) return respond({ messages: [], unread_count: 0, voices: [], proposals: [] });
      return route.continue();
    });
    await page.goto(origin + '/');
    const retry = page.getByRole('button', { name: '重试加载阳台' });
    await retry.waitFor();
    await page.getByText('原图已过期').waitFor();
    await page.getByRole('button', { name: '预览图片：花圃' }).waitFor();
    expect(await page.getByRole('button', { name: /^重试加载/ }).count()).toBe(1);
    const refresh = async () => {
      const before = received;
      await page.evaluate(() => window.dispatchEvent(new Event('focus')));
      await expect.poll(() => received).toBeGreaterThan(before);
    };
    photos.reverse();
    await refresh();
    await expect.poll(() => page.getByTestId('message-attachment-fallback').first().textContent()).toContain('小径');
    expect([...calls].sort()).toEqual(['balcony', 'garden', 'path']);
    if (process.env.LING_WEB_SCREENSHOTS) await page.screenshot({
      path: process.env.LING_WEB_SCREENSHOTS + '/preview-' + width + '-' + dark + '.png', animations: 'disabled',
    });
    await retry.focus();
    await page.keyboard.press('Enter');
    await page.getByRole('button', { name: '预览图片：阳台' }).click();
    const modal = page.getByRole('dialog', { name: '预览图片：阳台' });
    await modal.waitFor();
    expect(calls.slice(3)).toEqual(['balcony']);
    await page.clock.fastForward(61000);
    await modal.waitFor({ state: 'hidden' });
    await expect.poll(() => page.getByText('原图已过期').count()).toBe(2);
    photos[0]!.preview_version = 'v2';
    await refresh();
    await page.getByRole('button', { name: '预览图片：小径' }).waitFor();
    expect(calls.slice(3)).toEqual(['balcony', 'path']);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 30000);
