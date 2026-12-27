// Real Vite bundle, pointer hit testing and navigation. Network is local and read-only.
import { fileURLToPath } from 'node:url';
import { afterAll, beforeAll, expect, it } from 'vitest';
import { chromium, type Browser, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import react from '@vitejs/plugin-react';

let browser: Browser;
let server: ViteDevServer;
let origin: string;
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

async function fixture(page: Page, role = 'owner', disconnected = false, clock = () => '2026-12-16T08:00:00Z') {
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

async function picture(page: Page, name: string) {
  if (process.env.LING_ROOM_SCREENSHOTS) {
    await page.screenshot({ path: process.env.LING_ROOM_SCREENSHOTS + '/' + name + '.png' });
  }
}

const draft = { id: 'local', kind: 'draft', version: 3, sealed: false, at: '2026-12-15T08:21:00+08:00' };
const saved = { id: 'own', kind: 'work', version: 19, sealed: true, at: '2026-12-15T09:16:00+08:00' };
const story = '# 缺了一角的月亮\n杯子把缺口转向窗外，接了一小片月亮。\n\n' +
  '月光在杯沿歇了一阵，挨着最后一滴茶。\n'.repeat(36);

async function manuscripts(page: Page) {
  const state = { pages: [saved, draft], clock: '2026-12-16T17:33:00+08:00',
    status: 200, body: 200, reads: [] as string[] };
  page.setDefaultTimeout(4500);
  await page.route('**/v1/life/manuscripts', route => route.fulfill({ status: state.status,
    json: state.status === 200 ? { clock: state.clock, pages: state.pages } : { error: { code: 'unavailable' } } }));
  await page.route(/\/v1\/(life\/drafts|work\/own)\//, route => {
    const url = new URL(route.request().url());
    state.reads.push(url.pathname + url.search);
    return route.fulfill({ status: state.body, json: state.body !== 200 ? { error: { code: 'not_found' } }
      : url.pathname.includes('drafts') ? { text: '试写一行字。<img src="/never-load">' } : { body: story } });
  });
  return state;
}

async function notifySource(page: Page, accessOnly = false) {
  await page.evaluate(access => {
    const channel = new BroadcastChannel('ling:private-works-changed');
    channel.postMessage(access ? 'access' : null);
    channel.close();
  }, accessOnly);
}

it('手稿匣按纸页和成稿回执变化，在同一画布点开、翻阅、放大和收起', async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 998 } });
  try {
    let clock = '2026-12-16T17:33:00+08:00';
    const errors = await fixture(page, 'owner', false, () => clock);
    const state = await manuscripts(page);
    state.pages = [];
    await page.goto(origin + '/dashboard');
    const room = page.locator('.dw-scene');
    await room.getByText(/她的时间.*12 月 16 日 17:33/).waitFor();
    await page.waitForFunction(() => (document.querySelector('.room canvas') as HTMLCanvasElement)?.width > 1);
    const canvas = room.locator('canvas');
    const node = await canvas.elementHandle();
    const snapshot = () => canvas.evaluate(el => (el as HTMLCanvasElement).toDataURL());
    const empty = await snapshot();
    await picture(page, 'desk-empty');
    state.pages = [{ ...saved, sealed: false }, draft];
    await notifySource(page);
    const desk = page.locator('[data-to=desk]');
    await page.locator('[data-to=desk][aria-description="有已保存的手稿"]').waitFor({ state: 'attached' });
    const first = await snapshot();
    expect(first === empty).toBe(false);
    await picture(page, 'desk-stored');
    state.pages = [saved, draft];
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await page.locator('[data-to=desk][aria-description="有已核对的成稿"]').waitFor({ state: 'attached' });
    expect(await snapshot() === first).toBe(false);
    await picture(page, 'desk-sealed');
    const sealed = await snapshot();
    state.clock = clock = '2026-12-16T22:09:00+08:00';
    await page.getByRole('button', { name: '刷新', exact: true }).click();
    await room.getByText(/她的时间.*12 月 16 日 22:09/).waitFor();
    await expect.poll(async () => (await snapshot()) !== sealed).toBe(true);
    await picture(page, 'desk-evening');
    expect(state.reads).toEqual([]);
    await page.mouse.click(...await roomPoint(page, 'desk'));
    await page.locator('[data-mode="compact"]').waitFor();
    const paper = page.getByRole('article', { name: '手稿正文' });
    await paper.getByText('缺了一角的月亮').waitFor();
    expect(state.reads).toEqual(['/v1/work/own/artifacts/19?current_creation=true']);
    await paper.getByText('已核对的成稿').waitFor();
    await picture(page, 'desk-open');
    await paper.evaluate(el => { el.scrollTop = 135; });
    const zoom = page.getByRole('button', { name: '放大阅读' });
    await zoom.focus();
    await page.keyboard.press('Enter');
    await page.getByRole('dialog', { name: '放大阅读手稿' }).waitFor();
    expect(page.url()).toBe(origin + '/dashboard');
    expect(await paper.evaluate(el => el.scrollTop)).toBeGreaterThan(0);
    await picture(page, 'desk-full');
    await page.keyboard.press('Escape');
    await zoom.waitFor();
    expect(await zoom.evaluate(el => el === document.activeElement)).toBe(true);
    expect(await paper.evaluate(el => el.scrollTop)).toBeGreaterThan(120);
    await page.getByRole('button', { name: '下一份手稿' }).click();
    await paper.getByText(/试写一行字/).waitFor();
    expect(state.reads.at(-1)).toBe('/v1/life/drafts/local?version=3');
    expect(await paper.locator('img').count()).toBe(0);
    expect(await desk.getAttribute('aria-pressed')).toBe('true');
    expect(await node!.evaluate(el => el === document.querySelector('.room canvas'))).toBe(true);
    await page.keyboard.press('Escape');
    await page.getByRole('button', { name: '放大小屋' }).click();
    await page.locator('[data-mode="large"]').waitFor();
    await desk.focus();
    await page.keyboard.press('Enter');
    await paper.getByText('已核对的成稿').waitFor();
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 40_000);

it.each([320, 390])('手稿匣在 %spx 触屏原位翻页，退出阅读保留物件与视角', async width => {
  const page = await browser.newPage({
    viewport: { width, height: 844 }, hasTouch: true, isMobile: true, reducedMotion: 'reduce',
  });
  try {
    if (width === 390) await page.addInitScript(() => localStorage.setItem('ling.theme', 'dark'));
    const midnight = '2026-12-16T00:08:00+08:00';
    const errors = await fixture(page, 'owner', false, () => midnight);
    const state = await manuscripts(page);
    state.clock = midnight;
    await page.goto(origin + '/dashboard');
    expect(await page.locator('html').getAttribute('data-theme')).toBe(width === 390 ? 'dark' : 'light');
    await page.locator('.dw-head time').getByText(/16 日 00:08/).waitFor();
    await page.locator('[data-to=desk][aria-description]').waitFor({ state: 'attached' });
    await picture(page, 'desk-night-' + width);
    await page.touchscreen.tap(...await roomPoint(page, 'desk'));
    const preview = page.getByRole('dialog', { name: '物件详情' });
    await preview.getByText('缺了一角的月亮').waitFor();
    expect(await page.locator('dialog[open]').count()).toBe(1);
    await picture(page, 'desk-preview-' + width);
    await preview.getByRole('button', { name: '放大阅读' }).tap();
    const full = page.getByRole('dialog', { name: '放大阅读手稿' });
    await full.getByRole('button', { name: '下一份手稿' }).tap();
    await full.getByText(/试写一行字/).waitFor();
    await picture(page, 'desk-full-' + width);
    expect(await full.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.keyboard.press('Escape');
    await preview.getByText(/试写一行字/).waitFor();
    await preview.getByRole('button', { name: '关闭物件详情' }).tap();
    expect(await page.locator('dialog[open]').count()).toBe(0);
    await page.getByRole('button', { name: '查看今天' }).tap();
    await page.locator('[data-mode="compact"]').waitFor();
    expect(await page.locator('.dw-head time').evaluate(el => el.getBoundingClientRect().right <
      document.querySelector('.dw-expand')!.getBoundingClientRect().left)).toBe(true);
    await picture(page, 'desk-compact-' + width);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 30_000);

it('手稿匣只认当前获准的一稿，撤回邀请、改稿、过期和取阅失败彼此独立', async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 980 } });
  try {
    const errors = await fixture(page);
    const state = await manuscripts(page);
    state.status = 503;
    await page.goto(origin + '/dashboard?view=room&app=desk');
    await page.getByText('暂时无法读取手稿匣。').waitFor();
    expect(await page.getByText(/没有可读/).count()).toBe(0);
    state.status = 200;
    state.body = 503;
    await page.getByRole('button', { name: '重新读取' }).click();
    await page.getByText('这份手稿暂时无法打开。').waitFor();
    state.body = 200;
    await page.getByRole('button', { name: '重试', exact: true }).click();
    const title = page.getByText('缺了一角的月亮');
    await title.waitFor();
    await page.getByRole('button', { name: '放大阅读' }).click();
    await notifySource(page, true);
    await page.waitForTimeout(100);
    await page.getByRole('dialog').getByText('缺了一角的月亮').waitFor();
    expect(state.reads).toHaveLength(2);
    state.pages = [{ ...saved, version: 23, sealed: false }];
    await notifySource(page);
    await page.getByText(/刚才那一稿已经变化/).waitFor();
    expect(await title.count()).toBe(0);
    expect(await page.locator('dialog[open]').count()).toBe(0);
    state.body = 404;
    await page.getByRole('button', { name: '看看现在的手稿' }).click();
    await page.getByText(/刚才那一稿已经变化/).waitFor();
    expect(state.reads.at(-1)).toBe('/v1/work/own/artifacts/23?current_creation=true');
    state.pages = [];
    await notifySource(page);
    await page.getByText('暂时没有可读的手稿。').waitFor();
    expect(await title.count()).toBe(0);
    state.status = 403;
    await notifySource(page);
    await page.getByText('当前账号无法查看手稿。').waitFor();
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 30_000);

it('手稿匣在重新核对时失去权限，晚到的旧索引不能重新打开原稿', async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  let release!: () => void;
  const hold = new Promise<void>(resolve => { release = resolve; });
  try {
    const errors = await fixture(page);
    const state = await manuscripts(page);
    await page.goto(origin + '/dashboard?view=room&app=desk');
    const title = page.getByText('缺了一角的月亮');
    await title.waitFor();
    await page.getByRole('button', { name: '放大阅读' }).click();
    await page.getByRole('dialog').getByText('缺了一角的月亮').waitFor();

    const path = '**/v1/life/manuscripts';
    const pending = page.waitForRequest(path);
    await page.route(path, async route => {
      await hold;
      await route.fulfill({ json: { clock: state.clock, pages: [saved] } });
    }, { times: 1 });
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    const old = await pending;
    const aborted = page.waitForEvent('requestfailed', request => request === old);
    state.status = 403;
    await notifySource(page);
    const denied = page.getByText('当前账号无法查看手稿。');
    await denied.waitFor();
    await aborted;
    release();
    expect(await title.count()).toBe(0);
    expect(await page.locator('dialog[open], [data-to=desk][aria-description]').count()).toBe(0);
    expect(state.reads).toHaveLength(1);
    expect(errors).toEqual([]);
  } finally { release(); await page.close(); }
}, 20_000);

it('手稿匣不会给访客拉取索引或正文，已知物件地址也一样', async () => {
  const page = await browser.newPage();
  try {
    const errors = await fixture(page, 'member');
    const forbidden: string[] = [];
    page.on('request', req => { if (/\/v1\/(life\/(manuscripts|drafts)|work)/.test(req.url())) forbidden.push(req.url()); });
    for (const route of ['/dashboard', '/dashboard?view=room&app=desk']) {
      await page.goto(origin + route);
      await page.waitForFunction(() => (document.querySelector('.room canvas') as HTMLCanvasElement)?.width > 1);
      expect(await page.locator('[data-to=desk], [data-pin=desk], .desk-reading').count()).toBe(0);
      expect(await page.getByText('手稿匣').count()).toBe(0);
    }
    expect(forbidden).toEqual([]);
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 20_000);

it('手稿匣切换后丢弃迟到的正文，离开完整阅读时仍在相同视角', async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
  let resume!: () => void;
  const hold = new Promise<void>(resolve => { resume = resolve; });
  try {
    const errors = await fixture(page);
    const state = await manuscripts(page);
    await page.route('**/v1/work/own/artifacts/19?current_creation=true', async route => {
      await hold;
      await route.fulfill({ json: { body: '过期的一稿' } });
    });
    await page.goto(origin + '/dashboard?view=room');
    const pin = page.locator('[data-to=desk][aria-description]');
    await pin.waitFor({ state: 'attached' });
    await page.locator('[data-action=right]').click();
    await page.locator('[data-action=in]').click();
    const request = page.waitForRequest(r => r.url().includes('/v1/work/own/artifacts/19'));
    await pin.focus();
    await page.keyboard.press('Enter');
    await request;
    await page.getByRole('button', { name: '下一份手稿' }).click();
    await page.getByText(/试写一行字/).waitFor();
    resume();
    await page.getByRole('button', { name: '放大阅读' }).click();
    await page.getByRole('dialog').getByText(/试写一行字/).waitFor();
    expect(await page.getByText('过期的一稿').count()).toBe(0);
    await page.keyboard.press('Escape');
    await page.getByRole('button', { name: '返回宿舍' }).waitFor();
    expect(page.url()).toContain('&app=desk');
    await page.keyboard.press('Escape');
    await page.waitForURL('**?view=room');
    expect(await page.locator('.rotation').innerText()).toBe('133°');
    expect(await page.locator('.measure').innerText()).toBe('104%');
    state.status = 503;
    await notifySource(page);
    await page.getByText('暂时无法读取手稿匣。').waitFor();
    expect(await page.getByRole('article', { name: '手稿正文' }).count()).toBe(0);
    expect(errors).toEqual([]);
  } finally { resume(); await page.close(); }
}, 30_000);

it('宿舍物件从实际投影位置响应双击，单击、拖动、缩放与返回保持独立', async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 950 } });
  try {
    const errors = await fixture(page);
    await page.goto(origin + '/dashboard?view=room');
    const canvas = page.locator('.room>canvas');
    await page.waitForFunction(() => (document.querySelector('.room canvas') as HTMLCanvasElement)?.width > 1);
    await picture(page, 'room');
    const detail = page.locator('.dorm-detail');
    const box = (await canvas.boundingBox())!;
    const x = box.x + box.width / 2, y = box.y + box.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 95, y, { steps: 5 });
    await page.mouse.up();
    expect(await page.locator('.rotation').innerText()).not.toBe('88°');
    await page.mouse.wheel(0, -160);
    await page.waitForFunction(() => document.querySelector('.measure')?.textContent !== '94%');
    expect(page.url()).not.toContain('app=');
    await page.locator('[data-action=reset]').click();
    await page.locator('.label-control').click();
    await picture(page, 'markers');
    for (const [key, title] of Object.entries({
      art: '画画', cam: '相机', calendar: '日历', computer: '电脑', books: '知识库', wardrobe: '衣柜', phone: '手机',
    })) {
      const tag = page.locator('.spot[data-to=' + key + '] .tag');
      await tag.click();
      expect(await detail.locator('h1').innerText()).toBe(title);
      expect(page.url()).not.toContain('app=');
      await tag.click();
      await page.waitForURL('**&app=' + key, { timeout: 3000 });
      expect(await detail.evaluate(el => el.getAnimations().length)).toBeGreaterThan(0);
      if (key === 'calendar') {
        await detail.getByRole('button', { name: /紫藤线稿/ }).waitFor();
        expect(await detail.textContent()).not.toContain('街景');
      }
      if (key === 'wardrobe') await detail.getByText('今日穿搭 · 蓝外套').waitFor();
      await page.keyboard.press('Escape');
      await page.waitForURL('**?view=room');
    }
    // Click the model itself using the pin's object-space endpoint, not a label.
    const pin = await page.locator('[data-pin=art] circle').boundingBox();
    await page.locator('.label-control').click();
    await page.mouse.dblclick(pin!.x + pin!.width / 2, pin!.y + pin!.height / 2);
    await page.waitForURL('**&app=art', { timeout: 3000 });
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 60_000);

for (const width of [1440, 390]) {
  for (const theme of ['light', 'dark']) {
    it(`应用分类共用视频筛选，打开、搜索、返回保持选择 · ${width} ${theme}`, async () => {
      const narrow = width === 390;
      const page = await browser.newPage({ viewport: { width, height: 876 }, reducedMotion: 'reduce' });
      try {
        page.setDefaultTimeout(5500);
        const errors = await fixture(page);
        await page.addInitScript(mode => localStorage.setItem('ling.theme', mode), theme);
        const calls: unknown[] = [];
        await page.route('**/v1/media/feed/select', async route => {
          const data = route.request().postDataJSON();
          calls.push(data);
          await route.fulfill({ json: {
            state: data.preview ? 'preview' : 'read', revision: 3,
            candidates: [{ candidate: { title: '水彩练习', video_id: 'BV1234567890' }, blocked: false, score: 1 }],
            receipt: data.preview ? null : { video_id: 'BV1234567890', excerpt: '先打湿画纸。' },
          } });
        });
        await page.goto(origin + '/dashboard?view=apps');
        const drawer = page.locator('.dorm-drawer');
        const detail = page.locator('.dorm-detail');
        await drawer.locator('[data-app=bilibili]').waitFor();
        expect(await drawer.locator('h2').allTextContents()).toEqual(['通讯', '娱乐', '创作', '工具与资料']);
        expect(await drawer.locator('button:disabled').evaluateAll(items => items.map(el => el.getAttribute('data-app'))))
          .toEqual(['douyin', 'music', 'novel', 'game']);
        expect(await drawer.getByRole('region', { name: '创作' }).getByText('直播').isVisible()).toBe(true);
        expect(await drawer.getByRole('region', { name: '工具与资料' }).getByText('桌面').isVisible()).toBe(true);
        expect(await page.locator('html').getAttribute('data-theme')).toBe(theme);
        expect(await page.locator('.dorm').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
        await picture(page, `apps-${width}-${theme}`);
        if (narrow) {
          expect(await detail.count()).toBe(0);
          await drawer.getByText('哔哩哔哩').click();
        } else {
          await drawer.getByText('QQ').click();
          await detail.getByText('测试onebot').waitFor();
          await drawer.getByText('哔哩哔哩').click();
          await detail.getByText('手机 · 电脑').waitFor();
          await detail.locator('textarea').fill('BV1234567890');
          await detail.getByRole('button', { name: /打开/ }).click();
        }
        await page.waitForURL('**?view=apps&app=bilibili');
        const input = detail.locator('textarea');
        if (narrow) await input.fill('BV1234567890');
        await page.keyboard.press('Control+k');
        await page.getByRole('combobox', { name: '搜索内容' }).waitFor();
        await page.keyboard.press('Escape');
        await page.getByRole('dialog', { name: '功能搜索' }).waitFor({ state: 'hidden' });
        expect(page.url()).toContain('&app=bilibili');
        expect(await input.inputValue()).toBe('BV1234567890');
        expect(calls).toEqual([]);
        await detail.getByLabel('本次禁选主题').fill('剧透');
        await detail.getByText('查看排序').click();
        await detail.getByText(/已按当前人设排序/).waitFor();
        await detail.getByText('选一条并读取字幕').click();
        await detail.getByText('先打湿画纸。').waitFor();
        expect(calls).toEqual([true, false].map(preview => ({
          videos: ['BV1234567890'], blocked_topics: ['剧透'], preview,
        })));
        await picture(page, `apps-feed-${width}-${theme}`);
        await detail.getByText('返回应用').click();
        await page.waitForURL('**?view=apps');
        await drawer.getByText('哔哩哔哩').waitFor();
        expect(errors).toEqual([]);
      } finally { await page.close(); }
    }, 30_000);
  }
}

it('手机和电脑进入同一个视频工具，可依次返回设备和宿舍，设备保留原入口', async () => {
  const page = await browser.newPage({ viewport: { width: 1360, height: 900 }, reducedMotion: 'reduce' });
  try {
    page.setDefaultTimeout(5500);
    const errors = await fixture(page);
    await page.goto(origin + '/dashboard?view=room');
    await page.locator('.label-control').click();
    const detail = page.locator('.dorm-detail');
    for (const [device, title] of Object.entries({ phone: '手机', computer: '电脑' })) {
      await page.locator('.spot[data-to=' + device + ']').focus();
      await page.keyboard.press('Enter');
      await page.waitForURL('**?view=room&app=' + device);
      expect(await detail.getByText('抖音').locator('..').isDisabled()).toBe(true);
      expect(await detail.getByText('QQ').isVisible()).toBe(true);
      expect(await detail.getByText('微信').isVisible()).toBe(true);
      if (device === 'phone') await detail.getByText('全部会话').waitFor();
      else {
        await detail.getByText('直播').waitFor();
        await detail.getByText('桌面').waitFor();
      }
      await picture(page, 'device-' + device);
      await detail.getByText('哔哩哔哩').click();
      await detail.getByText('按当前人设选视频').waitFor();
      await detail.getByText('返回' + title).click();
      await page.waitForURL('**?view=room&app=' + device);
      await page.goBack();
      await page.waitForURL('**?view=room');
    }
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 30_000);

it('成员与管理员在应用、设备和深链均看不到所有者工作台，不获取待确认内容', async () => {
  for (const role of ['member', 'admin']) {
    const page = await browser.newPage({ viewport: { width: 1180, height: 840 } });
    try {
      page.setDefaultTimeout(5500);
      const errors = await fixture(page, role);
      const privateReads: string[] = [];
      page.on('request', req => {
        if (/\/v1\/(desktop|live|media\/feed)/.test(req.url())) privateReads.push(req.url());
      });
      for (const key of ['live', 'desktop', 'bilibili']) {
        await page.goto(origin + '/dashboard?view=apps&app=' + key);
        await page.locator('.dorm-detail').getByText('测试onebot').waitFor();
        expect(await page.locator('.dorm').innerText()).not.toMatch(/直播|桌面|衣柜|哔哩哔哩|按当前人设选视频/);
      }
      await page.goto(origin + '/dashboard?view=room&app=computer');
      await page.locator('.dorm-detail').getByText('浏览器').waitFor();
      expect(await page.locator('.dorm-detail').innerText()).not.toMatch(/直播|桌面|哔哩哔哩/);
      expect(privateReads).toEqual([]);
      expect(errors).toEqual([]);
    } finally { await page.close(); }
  }
}, 30_000);

it('抽屉分渠道且不暴露所有者操作，窄屏不横向溢出，减弱动效立即打开', async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion: 'reduce' });
  try {
    const errors = await fixture(page, 'user');
    await page.goto(origin + '/dashboard?view=apps');
    const apps = page.locator('.dorm-drawer'), detail = page.locator('.dorm-detail');
    await apps.getByText('QQ').waitFor();
    expect(await apps.innerText()).not.toMatch(/直播|桌面|衣柜/);
    await picture(page, 'mobile-apps');
    await apps.getByText('QQ').click();
    await detail.getByText('测试onebot').waitFor();
    expect(await detail.textContent()).toContain('测试qqbot');
    expect(await detail.textContent()).not.toMatch(/测试wechat|测试web/);
    await detail.getByText('返回应用').click();
    await apps.getByText('微信').click();
    await detail.getByText('测试wechat').waitFor();
    await page.waitForURL('**&app=wx');
    expect(await detail.evaluate(el => el.getAnimations().length)).toBe(0);
    expect(await detail.textContent()).not.toMatch(/测试onebot|测试qqbot/);
    await detail.getByText('测试wechat').click();
    await page.waitForURL('**/s/id-wechat');
    await page.goto(origin + '/dashboard?view=room&app=wardrobe');
    await page.waitForFunction(() => (document.querySelector('.room canvas') as HTMLCanvasElement)?.width > 1);
    expect(await page.locator('.spot[data-to=wardrobe]').count()).toBe(0);
    expect(await page.locator('.dorm').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await picture(page, 'mobile-room');
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 60_000);

it('衣柜直达人设，外观和当天穿搭按所选人设保存，换人后不沿用', async () => {
  const page = await browser.newPage({ viewport: { width: 1280, height: 960 } });
  const errors = await fixture(page);
  const portrait: Record<string, Record<string, unknown>> = {};
  const worn = new Set<string>();
  const changes: string[] = [];
  await page.route('**/v1/personas**', route => route.fulfill({ json: {
    items: ['p1', 'p2'].map((persona_id, i) => ({ persona_id, display_name: i ? '夏' : '青', revision: 1 })),
    active_persona_id: 'p1', total: 2,
  } }));
  await page.route('**/v1/world/wardrobe**', route => {
    const id = new URL(route.request().url()).searchParams.get('persona_id') || 'p1';
    const item = { outfit_id: 'one', name: '蓝外套', description_zh: '亚麻与白色内搭',
      formality: 'casual', weather_suitability: ['any'], prompt_tags_en: 'blue coat' };
    return route.fulfill({ json: {
      date: '2026-12-16', items: id === 'p1' ? [item] : [], today: worn.has(id) ? item : null,
    } });
  });
  await page.route('**/v1/personas/*/*', route => {
    const path = new URL(route.request().url()).pathname;
    const id = path.split('/')[3]!;
    if (route.request().method() === 'PUT') {
      changes.push(path);
      const input = route.request().postDataJSON();
      if (path.endsWith('/today-outfit')) {
        if (input.outfit_id === 'one' && input.date === '2026-12-16') worn.add(id);
        return route.fulfill({ json: { today: { name: '蓝外套', outfit_id: 'one' } } });
      }
      portrait[id] = { ...input, revision: 1 };
    }
    return route.fulfill({ json: portrait[id] ?? { revision: 0, character_prompt: '', reference_image: null } });
  });
  try {
    await page.goto(origin + '/dashboard?view=room');
    await page.locator('.label-control').click();
    await page.locator('[data-action=right]').click();
    await page.locator('[data-action=in]').click();
    await page.locator('[data-to=wardrobe] .tag').dblclick();
    await page.waitForURL('**&app=wardrobe');
    await page.getByText('管理人设与穿搭', { exact: false }).click();
    await page.waitForURL('**/persona?tab=appearance');
    await page.goBack();
    await page.locator('.dorm-detail').getByText('返回宿舍').click();
    expect(await page.locator('.rotation').innerText()).toBe('133°');
    expect(await page.locator('.measure').innerText()).toBe('104%');
    expect(await page.locator('.label-control').getAttribute('aria-pressed')).toBe('true');
    expect(await page.locator('.dorm-detail h1').innerText()).toBe('衣柜');
    await page.getByText('管理人设与穿搭', { exact: false }).click();
    page.setDefaultTimeout(5000);
    const prompt = page.getByRole('textbox', { name: '角色提示词' });
    await prompt.fill('短发，浅棕色眼睛，发梢略微向外翘起');
    const png = await page.evaluate(() => {
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = 24;
      const ctx = canvas.getContext('2d')!;
      ctx.fillStyle = '#799887';
      ctx.fillRect(0, 0, 24, 24);
      return canvas.toDataURL();
    });
    await page.getByLabel('选择角色参考图').setInputFiles({
      name: 'fixture.png', mimeType: 'image/png', buffer: Buffer.from(png.split(',')[1]!, 'base64'),
    });
    await page.locator('.look-image img').waitFor();
    await page.getByText('保存外观').click();
    await page.getByText('外观已保存').waitFor();
    await page.getByText('今天穿这套').click();
    await page.getByText('今日穿搭已更新').waitFor();
    expect(changes).toEqual(['/v1/personas/p1/appearance', '/v1/personas/p1/today-outfit']);
    await page.reload();
    await page.locator('.look-today').getByText('蓝外套').waitFor();
    expect(await prompt.inputValue()).toContain('短发');
    expect(await page.locator('.look-image img').getAttribute('src')).toBe(png);
    await picture(page, 'persona');
    await page.setViewportSize({ width: 390, height: 844 });
    await picture(page, 'persona-mobile');
    expect(await page.locator('.persona-looks').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.locator('.look-choice select').selectOption('p2');
    await page.getByText('尚未选定').waitFor();
    expect(await prompt.inputValue()).toBe('');
    expect(await page.locator('.look-image img').count()).toBe(0);
    expect(changes).toHaveLength(2);
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 60_000);

it('分享检查只选一条记录，预览、授权、试聊和撤回各自独立', async () => {
  const page = await browser.newPage({ viewport: { width: 1100, height: 860 } });
  page.setDefaultTimeout(5000);
  const errors = await fixture(page);
  const writes: { path: string; body: Record<string, unknown> }[] = [];
  const model = { config_revision: 8, provider_id: 'studio', model_id: 'dialogue', destination: 'example.test', model_ref: 'pin' };
  let level = 'none', revision = 0;
  await page.route('**/v1/disclosure/**', route => {
    const req = route.request();
    const url = new URL(req.url());
    if (req.method() !== 'GET') writes.push({ path: url.pathname, body: req.postDataJSON() });
    if (url.pathname.endsWith('/model')) return route.fulfill({ json: model });
    if (url.pathname.endsWith('/grant')) {
      level = req.postDataJSON().level;
      return route.fulfill({ json: { revision: ++revision } });
    }
    if (url.pathname.endsWith('/trial')) return route.fulfill({ json: { reply: '（沉默）', isolated: true } });
    if (url.searchParams.get('source_ref') !== 'creative_draft:a') errors.push(url.href);
    return route.fulfill({ json: {
      summary: '保存过画作草稿', detail: '草稿配文为紫藤线稿', source_revision: 5,
      grant_revision: revision, level, expires_at: '2099-12-16T10:20:00Z',
    } });
  });
  try {
    await page.goto(origin + '/dashboard?view=room&app=calendar');
    await page.getByText('检查分享范围').click();
    expect(await page.getByLabel('试聊来源').locator('option').evaluateAll(nodes =>
      nodes.map(node => (node as HTMLOptionElement).value))).toEqual(['', 'schedule_segment:one', 'creative_draft:a']);
    await page.getByLabel('试聊来源').selectOption('creative_draft:a');
    await page.getByLabel('试聊会话').selectOption('web');
    await page.getByText('保存过画作草稿').waitFor();
    expect(writes).toEqual([]);
    await page.getByLabel('试聊可见内容').selectOption('detail');
    await page.getByText('授权试聊 15 分钟').click();
    await page.getByLabel('试聊问题').fill('画了什么？');
    expect(writes).toHaveLength(1);
    expect(writes[0]?.body).toMatchObject({ source_ref: 'creative_draft:a', expected_revision: 0, source_revision: 5, level: 'detail' });
    await page.getByText('调用模型试聊一次').click();
    await page.getByText('（沉默）').waitFor();
    expect(writes[1]).toEqual({ path: '/v1/disclosure/web/trial', body: {
      approved_target: model, message: '画了什么？', selected_grant: { source_ref: 'creative_draft:a', revision: 1 },
    } });
    await picture(page, 'trial');
    await page.getByText('撤回授权').click();
    await page.getByText('授权试聊 15 分钟').waitFor();
    expect(writes[2]?.body).toMatchObject({ level: 'none', expected_revision: 1 });
    expect(await page.getByLabel('试聊问题').count()).toBe(0);
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 60_000);

it('轮廓跟随投影，悬停、键盘和选中高光都画在物件边缘', async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 950 } });
  try {
    const errors = await fixture(page);
    await page.goto(origin + '/dashboard?view=room');
    const canvas = page.locator('.room>canvas');
    await page.waitForFunction(() => (document.querySelector('.room canvas') as HTMLCanvasElement)?.width > 1);
    const pixelData = () => canvas.evaluateHandle(el => {
      const c = el as HTMLCanvasElement;
      return c.getContext('2d')!.getImageData(0, 0, c.width, c.height);
    });
    for (const item of ['art', 'cam', 'books']) {
      const spot = page.locator(`.spot[data-to="${item}"]`);
      const at = (await page.locator(`[data-pin="${item}"] circle`).boundingBox())!;
      const before = await pixelData();
      const changed = async () => canvas.evaluate((el, initial) => {
        const c = el as HTMLCanvasElement;
        const data = c.getContext('2d')!.getImageData(0, 0, c.width, c.height);
        const old = new Uint32Array(initial.data.buffer);
        return new Uint32Array(data.data.buffer).reduce((n, v, i) => n + Number(v !== old[i]), 0);
      }, before);
      const x = at.x + at.width / 2, y = at.y + at.height / 2;
      await page.mouse.move(x, y);
      expect(await changed()).toBeGreaterThan(0);
      await page.mouse.move(0, 0);
      expect(await changed()).toBe(0);
      await spot.focus();
      expect(await changed()).toBeGreaterThan(0);
      await spot.blur();
      expect(await changed()).toBe(0);
      await page.mouse.click(x, y);
      await page.mouse.move(0, 0);
      expect(await spot.getAttribute('aria-pressed')).toBe('true');
      expect(await changed()).toBeGreaterThan(0);
      await before.dispose();
      await page.locator('[data-action=right]').click();
    }
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 60_000);

async function roomPoint(page: Page, key: string): Promise<[number, number]> {
  const pin = await page.locator(`[data-pin="${key}"] circle`).boundingBox();
  return [pin!.x + pin!.width / 2, pin!.y + pin!.height / 2];
}

it('总览滚轮保留镜头，箭头、键盘、作品和物件均能到达详情并返回', async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 998 } });
  try {
    const errors = await fixture(page);
    const drafts: string[] = [];
    page.on('request', r => { if (r.url().includes('/world/creative')) drafts.push(r.url()); });
    await page.goto(origin + '/dashboard');
    const room = page.locator('.dw-scene');
    const today = page.getByRole('button', { name: '查看今天' });
    const status = page.getByTestId('dash-此刻');
    await page.waitForFunction(() => (document.querySelector('.room canvas') as HTMLCanvasElement)?.width > 1);
    const full = (await room.boundingBox())!;
    const arrow = (await today.boundingBox())!;
    expect(arrow.y + arrow.height).toBeLessThanOrEqual(page.viewportSize()!.height);
    expect(arrow.y).toBeGreaterThan(full.y + full.height / 2);
    expect(await status.isVisible()).toBe(false);
    expect(drafts).toEqual([]);
    const original = await room.locator('canvas').elementHandle();
    await room.locator('[data-action=right]').click();
    await room.locator('[data-action=in]').click();
    await page.mouse.move(full.x + full.width / 2, full.y + full.height / 2);
    await page.mouse.wheel(0, 100);
    await page.locator('[data-mode="compact"]').waitFor();
    const side = (await status.boundingBox())!;
    const small = (await room.boundingBox())!;
    expect(small.width).toBeLessThan(full.width);
    expect(small.x + small.width).toBeLessThanOrEqual(side.x);
    expect(await original!.evaluate(c => c === document.querySelector('.dw-scene canvas'))).toBe(true);
    expect(await room.locator('.rotation').textContent()).toBe('133°');
    expect(await room.locator('.measure').textContent()).toBe('104%');
    await page.getByRole('button', { name: '查看草稿 紫藤线稿' }).click();
    await page.getByText('关联日程 · 水彩练习').click();
    await page.locator('.dw-detail').getByText('紫藤线稿').waitFor();
    await page.keyboard.press('Escape');
    await page.getByText('约好看电影').click();
    await page.locator('.dw-detail h2').getByText('日历').waitFor();
    await page.getByRole('button', { name: '关闭物件详情' }).click();
    await page.getByText('给薄荷浇了水').click();
    await page.getByRole('dialog', { name: '生活记录' }).waitFor();
    await page.keyboard.press('Escape');
    await page.getByRole('button', { name: '放大小屋' }).click();
    await page.locator('[data-mode="large"]').waitFor();
    await today.focus();
    await page.keyboard.press('Enter');
    await page.locator('[data-mode="compact"]').waitFor();
    await page.keyboard.press('Home');
    await page.locator('[data-mode="large"]').waitFor();
    await room.locator('[data-action=reset]').click();
    await page.mouse.click(...await roomPoint(page, 'art'));
    await page.locator('.dw-detail h2').getByText('画画').waitFor();
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 45_000);

it('访客滑过小屋可继续看生活记录，不触发物件和主人草稿请求', async () => {
  const page = await browser.newPage({
    viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, reducedMotion: 'reduce',
  });
  try {
    const errors = await fixture(page, 'user');
    page.on('request', r => { if (r.url().includes('/world/creative')) errors.push(r.url()); });
    await page.goto(origin + '/dashboard');
    await page.waitForFunction(() => (document.querySelector('.room canvas') as HTMLCanvasElement)?.width > 1);
    expect(await page.locator('[data-to=wardrobe]').count()).toBe(0);
    const full = (await page.locator('.room canvas').boundingBox())!;
    const touch = await page.context().newCDPSession(page);
    const [x, y] = await roomPoint(page, 'art');
    for (let i = 0; i <= 6; i++) {
      await touch.send('Input.dispatchTouchEvent', {
        type: i === 0 ? 'touchStart' : 'touchMove', touchPoints: [{ x, y: y - i * 22 }],
      });
      await page.waitForTimeout(45);
    }
    await page.waitForTimeout(90);
    await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await page.locator('[data-mode=compact]').waitFor();
    expect(await page.locator('dialog[open]').count()).toBe(0);
    const small = (await page.locator('.room canvas').boundingBox())!;
    expect(small.width).toBeLessThan(full.width);
    expect((await page.locator('.day-now').boundingBox())!.y).toBeGreaterThan(small.y + small.height);
    expect(await page.locator('.measure').textContent()).toBe('94%');
    await page.getByText('给薄荷浇了水').scrollIntoViewIfNeeded();
    await page.keyboard.press('Home');
    await page.locator('[data-mode=large]').waitFor();
    await page.touchscreen.tap(...await roomPoint(page, 'phone'));
    await page.getByRole('dialog', { name: '物件详情' }).getByText('QQ').waitFor();
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 45_000);

it('手机双点画架打开宿舍详情，不触发新面板下的创作管理链接', async () => {
  const page = await browser.newPage({
    viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, reducedMotion: 'reduce',
  });
  try {
    const errors = await fixture(page);
    await page.goto(origin + '/dashboard?view=room');
    await page.waitForFunction(() => (document.querySelector('.room canvas') as HTMLCanvasElement)?.width > 1);
    const hit = await roomPoint(page, 'art');
    await page.touchscreen.tap(...hit);
    await page.touchscreen.tap(...hit);
    await page.waitForURL('**/dashboard?view=room&app=art', { timeout: 3000 });
    const manage = page.getByRole('button', { name: /管理创作/ });
    await manage.waitFor({ timeout: 3000 });
    expect(page.url()).toContain('app=art');
    await manage.tap();
    await page.waitForURL('**/world?tab=diary');
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 40_000);

it.each([false, true])('连接异常跳转后才收到草稿，保留阅读位置（手动离开 %s）', async moved => {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  try {
    const errors = await fixture(page, 'owner', true);
    await page.route('**/v1/world/creative*', async route => {
      await pending;
      return route.fallback();
    });
    await page.goto(origin + '/dashboard');
    await page.getByTestId('dash-connectivity-alert').tap();
    await page.locator('[data-mode=compact]').waitFor();
    const card = page.locator('#dash-connectivity');
    const viewport = page.locator('.room-overview');
    const bottom = () => card.evaluate(el => el.getBoundingClientRect().bottom);
    expect(await bottom()).toBeLessThanOrEqual(page.viewportSize()!.height);
    if (moved) await viewport.evaluate(el => { el.scrollTop -= 160; });
    const before = await viewport.evaluate(el => el.scrollTop);
    release();
    await page.locator('.day-cover').waitFor();
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    if (moved) {
      expect(await viewport.evaluate(el => el.scrollTop)).toBe(before);
    } else {
      expect(await bottom()).toBeLessThanOrEqual(page.viewportSize()!.height);
      await card.getByRole('button', { name: '重试' }).waitFor();
    }
    expect(errors).toEqual([]);
  } finally { release(); await page.close(); }
}, 30_000);
