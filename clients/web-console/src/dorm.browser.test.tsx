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

async function fixture(page: Page, role = 'owner', disconnected = false) {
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
      '/v1/version': { current: '0.0.1' },
      '/v1/dashboard': {
        schema_version: 'v1', generated_at: '2026-12-16T08:00:00Z', timezone: 'Asia/Shanghai',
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

it('抽屉分渠道且不暴露所有者操作，窄屏不横向溢出，减弱动效立即打开', async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion: 'reduce' });
  try {
    const errors = await fixture(page, 'user');
    await page.goto(origin + '/dashboard?view=apps');
    const apps = page.locator('.dorm-drawer'), detail = page.locator('.dorm-detail');
    await detail.getByText('测试onebot').waitFor();
    expect(await detail.textContent()).toContain('测试qqbot');
    expect(await detail.textContent()).not.toMatch(/测试wechat|测试web/);
    expect(await apps.innerText()).not.toMatch(/直播|桌面|衣柜/);
    await picture(page, 'mobile-apps');
    await apps.getByText('微信').dblclick();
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
