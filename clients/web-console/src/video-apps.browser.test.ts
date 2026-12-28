import { expect, it } from 'vitest';
import type { Page } from 'playwright';
import { browser, fixture, origin, picture, videoHome } from './dorm.browser.test-helpers';
import type { Item, Overview } from './dorm/video/api';

const bili = '/v1/media/videos/bilibili';
const bv = 'BV1AAAAAAAAA';
const url = 'https://www.bilibili.com/video/' + bv;
const parts = [
  { page: 1, cid: 11, title: '起稿', duration_sec: 130 },
  { page: 2, cid: 22, title: '街灯亮了以后', duration_sec: 186 },
];
function work(id = 'work'): Item {
  return {
    id, title: '雨天的街角 · 水彩速写', author: '小岛画室', origin: 'owner', revision: 3, platform: 'bilibili',
    saved: false, favorite: false, hidden: false, updated_at: '2026-10-14T10:00:00Z', last_seen_at: null,
    details: { kind: 'bilibili', page: 2, parts: 2, cid: 22, bvid: bv, url: url + '?p=2', part_title: parts[1]!.title,
      duration_sec: 186, tags: ['水彩', '街景', '绘画过程'], intro: '用湿画法画出傍晚积水里的街灯倒影。' },
    suggestions: [{ id: 'pick', message: '想让你看看倒影是怎么画的。', state: 'pending', start_sec: 12 }], progress: {},
  };
}

async function layout(page: Page) {
  // 详情页从缩略图放大，展开期间 getBoundingClientRect 会计入外层缩放。
  await page.locator('.dorm-detail').evaluateAll(async panels => {
    await Promise.all(panels.flatMap(panel => panel.getAnimations().map(animation => animation.finished)));
  });
  const overflow = await page.locator('.dorm-content, .video-app, .vid-dialog, .vid-grid').evaluateAll(elements =>
    elements.filter(el => el.clientWidth && el.scrollWidth > el.clientWidth + 1).map(el => el.className));
  expect(overflow).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  if (page.viewportSize()!.width < 500) {
    const small = await page.locator('.video-app .button, .video-app .domain-tab, .vid-access').evaluateAll(elements =>
      elements.filter(el => el.clientWidth && el.getBoundingClientRect().height < 43.8).map(el => el.textContent));
    expect(small).toEqual([]);
  }
}

async function visiblePreview(page: Page) {
  const bounds = await page.locator('.vid-viewer').evaluate(el => {
    const area = el.closest('.dorm-content')!.getBoundingClientRect();
    const image = el.getBoundingClientRect();
    const controls = el.nextElementSibling?.getBoundingClientRect();
    return [image.top - area.top, area.bottom - (controls?.bottom ?? image.bottom)];
  });
  expect(Math.min(...bounds)).toBeGreaterThanOrEqual(-1);
}

async function catalog(page: Page) {
  const history: {path: string; payload: Record<string, unknown>}[] = [];
  const item = work(), another = { ...work('more'), title: '手作纸灯笼', author: '云间工作室',
    details: { ...work().details, page: 1, part_title: '折出纸灯笼的轮廓', duration_sec: 126 }, suggestions: [], saved: true };
  const home: Overview = videoHome('bilibili');
  const invalid: string[] = [];
  const receipts = () => Object.values(item.progress).map(evidence =>
    ({ id: 'observation', can_review: true, at: item.last_seen_at, activity_id: 'round', evidence }));
  let conflict = false;
  await page.route('**/v1/media/videos/bilibili**', async route => {
    const request = route.request(), link = new URL(request.url());
    const path = link.pathname.slice(bili.length);
    const payload = request.method() === 'POST' ? request.postDataJSON() : null;
    if (payload) history.push({ path, payload });
    const respond = (json: unknown) => route.fulfill({ json });
    if (!path) return respond(home);
    if (path === '/reviews/observation') return respond({
      ...receipts()[0], title: item.title, page: 2, windows: [{ id: 'id-web', title: '画室' }], can_create: true,
    });
    if (path === '/resolve') return respond({ results: payload.links.map((input: string, i: number) =>
      input === '错误' ? { line: i + 1, issue: '未识别链接', parts: [] } : {
        line: i + 1, title: item.title, author: item.author, details: { ...item.details, page: 1 }, start_sec: 0,
        parts, issue: '',
      }) });
    if (path === '/items' && payload) {
      home.pending = [item];
      return respond({ results: [{ line: 1, item_id: 'work', changed: true }] });
    }
    if (path === '/items') return respond({ items: [item, another], next: null });
    if (path === '/sessions') {
      item.last_seen_at = '2026-10-14T10:30:00Z';
      item.progress.frames = { kind: 'frames', note: '画面里，橘色的灯光映在青灰色的路面上。',
        seen_ms: [12000, 14000, 16000, 18000], more: true };
      item.latest = { id: 'observation', at: item.last_seen_at, activity_id: 'round',
        can_review: true, evidence: item.progress.frames };
      if (item.suggestions[0]) item.suggestions[0].state = 'opened';
      item.revision++;
      home.pending = [];
      home.recent = [item];
      home.session = { id: 'round', version: 0, state: 'running', stage: 'reading', reason: '', current: item.id,
        count: 1, manual: false, not_before: null, items: [item, another] };
      return respond(home.session);
    }
    if (path === '/sessions/round' && home.session) {
      home.session.version++;
      if (payload.action === 'end') {
        home.last_session = { ...home.session, stage: 'ended', reason: '你结束了本轮' };
        home.session = null;
        return respond(home.last_session);
      }
      const pause = payload.action === 'pause';
      Object.assign(home.session, { state: pause ? 'paused' : 'running', stage: pause ? 'paused' : 'queued',
        manual: pause, reason: pause ? '你暂停了本轮' : '' });
      return respond(home.session);
    }
    if (path === '/items/work') {
      if (!payload) return respond({ item, history: receipts(), next: null });
      if (payload.action === 'favorite' && !conflict) {
        conflict = true;
        item.revision++;
        return route.fulfill({status: 409, json: {error: {code: 'conflict', message: '另一台设备已更新'}}});
      }
      if (payload.action === 'favorite') item.favorite = true;
      if (payload.action === 'withdraw') { item.suggestions = []; home.pending = []; }
      item.revision++;
      return respond({ item });
    }
    if (path === '/materials') return respond({ title: item.title, intro: '作者说明',
      comments: ['路灯的颜色好温暖'], danmaku: '这里的颜色好看', subtitles: [{ start_sec: 14, text: '趁湿画出倒影。' }] });
    if (path === '/discover' && payload.query === '限流') {
      return route.fulfill({ status: 429, json: {error: {code: 'rate_limited', message: '请至少 60 秒后再试'}} });
    }
    if (path === '/discover') return respond({ items: [{
      url: payload.page === 1 ? url : url + 'x', title: '水彩课 · 第 ' + payload.page + ' 页',
      author: item.author, snippet: '水中的街灯', published_at: '1690000000',
    }], next: payload.page === 1 ? 2 : null });
    invalid.push(path);
    return route.abort();
  });
  return { history, home, item, invalid };
}

for (const width of [1440, 390, 320]) {
  for (const theme of ['light', 'dark']) {
    it(`建议按实际分集确认，活动、作品与设备逐层返回 · ${width} ${theme}`, async () => {
      const page = await browser.newPage({ viewport: { width, height: width > 500 ? 900 : 804 }, reducedMotion: 'reduce' });
      try {
        const errors = await fixture(page);
        const { history, invalid } = await catalog(page);
        page.setDefaultTimeout(4800);
        await page.addInitScript(mode => localStorage.setItem('ling.theme', mode), theme);
        await page.goto(origin + '/dashboard?view=room&app=bilibili&from=phone');
        await page.getByText('还没有观看记录').waitFor();
        await layout(page);
        expect(history).toEqual([]);
        await page.getByRole('button', { name: '推荐给她' }).click();
        const dialog = page.getByRole('dialog', { name: '推荐给她' });
        await dialog.getByLabel(/BV 号、av 号/).fill('错误\n' + bv);
        await dialog.getByText('核对作品').click();
        await dialog.getByText('1 · 未识别链接').waitFor();
        await dialog.getByLabel('选择分 P').selectOption('2');
        await dialog.getByLabel('起点（秒）').fill('186');
        expect(await dialog.getByText('递给她 · 1 条').count()).toBe(0);
        await dialog.getByLabel('起点（秒）').fill('12');
        await dialog.getByLabel(/给她的留言/).fill('想让你看看倒影是怎么画的。');
        await layout(page);
        await picture(page, 'video-recommend-' + width + '-' + theme);
        await dialog.getByText('递给她 · 1 条').click();
        await dialog.getByText(/第 2 条 · 已放入/).waitFor();
        expect(history[1]).toMatchObject({ path: '/items', payload: {
          expected_cids: [22], links: [url + '?p=2&t=12'], action: 'suggest', message: '想让你看看倒影是怎么画的。',
        } });
        await dialog.getByText('请她现在看').click();
        await page.getByText('正在读取', { exact: true }).waitFor();
        expect(history.map(h => h.path)).toEqual(['/resolve', '/items', '/sessions']);
        expect(history[2]!.payload).toMatchObject({ item_id: 'work', request_id: expect.any(String) });
        const app = page.locator('.video-app');
        await app.getByText(/采样画面 · 00:12、00:14、00:16、00:18/).waitFor();
        await layout(page);
        await picture(page, 'video-now-' + width + '-' + theme);
        await app.getByRole('button', { name: '暂停', exact: true }).click();
        await app.getByText('你暂停了本轮').waitFor();
        await app.getByText('查看详情').click();
        await app.getByText('她实际看过的部分').waitFor();
        expect(new URL(page.url()).search).toBe('?view=room&app=bilibili&from=phone&item=work');
        await layout(page);
        await picture(page, 'video-detail-' + width + '-' + theme);
        await page.getByText('返回现在').click();
        await app.getByRole('button', { name: '允许继续' }).click();
        await app.getByText('等待她选择').waitFor();
        await app.getByRole('button', { name: '结束这次' }).click();
        await app.getByText(/你结束了本轮/).waitFor();
        expect(history.slice(-3).map(h => h.payload)).toEqual([{ action: 'pause', version: 0 },
          { action: 'resume', version: 1 }, { action: 'end', version: 2 }]);
        await page.getByText('返回手机').click();
        await page.waitForURL('**?view=room&app=phone');
        expect([...errors, ...invalid]).toEqual([]);
      } finally { await page.close(); }
    }, 25_000);
  }
}

it('发现只按操作请求，翻页、限流、作品资料与并发修改都不伪造进度', async () => {
  const page = await browser.newPage({ viewport: { width: 1360, height: 900 }, reducedMotion: 'reduce' });
  try {
    const errors = await fixture(page);
    const { history, invalid, item, home } = await catalog(page);
    home.pending = [item];
    page.setDefaultTimeout(5500);
    await page.goto(origin + '/dashboard?view=apps&app=bilibili&tab=discover');
    const app = page.locator('.video-app');
    await app.getByText('看热门').waitFor();
    expect(history).toEqual([]);
    await app.getByText('看热门').click();
    await app.getByText('水彩课 · 第 1 页').waitFor();
    await app.getByText('下一页').click();
    await app.getByText('水彩课 · 第 2 页').waitFor();
    await app.getByLabel('搜索 B 站').fill('限流');
    await app.getByLabel('搜索 B 站').press('Enter');
    await app.getByText('请至少 60 秒后再试').waitFor();
    expect(page.url()).not.toContain(encodeURIComponent('限流'));
    await app.getByRole('tab', {name:'片库'}).click();
    await app.getByLabel('片库关键词').fill('街角');
    await app.getByText('查找').click();
    await app.getByText(item.title, { exact: true }).click();
    await app.getByText('查看字幕、评论和弹幕').click();
    await app.getByText('热门评论 · 1 条').click();
    await app.getByText('路灯的颜色好温暖').waitFor();
    await app.getByText('字幕节选 · 1 句').click();
    await app.getByText(/趁湿画出倒影/).waitFor();
    expect(history.find(h => h.path === '/materials')?.payload).toEqual({ links: [url + '?p=2'], expected_cid: 22 });
    await app.getByText('从 00:14 推荐').click();
    const editor = app.getByRole('dialog');
    expect(await editor.locator('textarea').inputValue()).toBe(url + '?p=2&t=14');
    await editor.getByText('关闭').click();
    await app.getByText('本地收藏', { exact: true }).filter({visible:true}).click();
    await app.getByText('另一台设备已更新').waitFor();
    await app.getByRole('button', {name:'本地收藏'}).click();
    await app.getByText('取消收藏').waitFor();
    await app.getByText('撤回建议').click();
    await app.getByText('撤回建议').waitFor({ state: 'hidden' });
    await page.goBack();
    await app.getByLabel('片库关键词').waitFor();
    expect(await app.getByLabel('片库关键词').inputValue()).toBe('街角');
    await app.getByText(item.title, { exact: true }).click();
    await app.getByText('找相关作品').click();
    await app.getByText('相关作品').waitFor();
    expect(history.filter(h => h.path === '/discover').map(h => h.payload)).toEqual([
      {source:'popular',page:1}, {source:'popular',page:2}, {source:'search',page:1,query:'限流'},
      {source:'related',page:1,bvid:bv},
    ]);
    expect(history.filter(h => h.path === '/items/work').map(h => h.payload)).toEqual([
      {action:'favorite',revision:3}, {action:'favorite',revision:4}, {action:'withdraw',revision:5,suggestion_id:'pick'},
    ]);
    expect(history.some(h => h.path === '/sessions')).toBe(false);
    expect([...errors, ...invalid]).toEqual([]);
    await layout(page);
  } finally { await page.close(); }
}, 25_000);

for (const width of [1440, 390, 320]) {
  it(`抖音链接不会递给模型，自有图集可以独立翻页和切换作品 · ${width}`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 844 }, reducedMotion: 'reduce', hasTouch: true });
    try {
      const errors = await fixture(page);
      page.setDefaultTimeout(4800);
      const posts: string[] = [];
      const link = 'https://www.douyin.com/note/123456';
      const album: Item = { ...work('gallery'), title: '手绘图集', author: '', platform: 'douyin',
        details: { kind: 'album', samples: 2 } };
      const clip: Item = { ...work('clip'), title: '窗边的光', author: '', platform: 'douyin',
        details: { kind: 'clip', samples: 3 } };
      const images = [album, clip];
      await page.route('**/v1/media/videos/douyin/**', route => {
        const req = route.request(), path = new URL(req.url()).pathname;
        if (req.method() === 'POST') posts.push(path.split('/').pop()!);
        if (path.endsWith('/resolve')) return route.fulfill({ json: {results: [
          {line: 1, title: '抖音图文', details: {kind:'link',url:link}, parts:[],issue:''},
        ]} });
        if (path.endsWith('/items')) {
          if (req.method() === 'GET') return route.fulfill({json:{ items: images, next:null }});
          expect(req.postDataJSON().action).toBe('save');
          return route.fulfill({ json: {results:[{line:1,item_id:'link',changed:true}]} });
        }
        if (path.endsWith('/local')) {
          const form = req.postDataBuffer()?.toString('utf8') ?? '';
          for (const key of ['authorized','title','files']) expect(form).toContain('name="' + key + '"');
          return route.fulfill({json:{item_id:'gallery',changed:true}});
        }
        if (path.includes('/local/')) return route.fulfill({
          contentType: 'image/png',
          body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIW2NkYGBgAAAACQAB0WkkVgAAAABJRU5ErkJggg==', 'base64'),
        });
        errors.push(path);
        return route.abort();
      });
      await page.goto(origin + '/dashboard?view=apps&app=douyin');
      const app = page.locator('.video-app');
      await app.getByText('添加到片库').click();
      const dialog = app.getByRole('dialog');
      await dialog.getByText('抖音链接', {exact:true}).click();
      await dialog.locator('textarea').fill(link);
      await dialog.getByText('核对作品').click();
      await dialog.getByRole('button', { name: '保存链接' }).click();
      await dialog.getByText(/已保存到本地片库/).waitFor();
      expect(await dialog.getByText('请她现在看').count()).toBe(0);
      await dialog.getByText('关闭').click();
      await app.getByText('添加到片库').click();
      await dialog.getByLabel('素材', {exact: true}).setInputFiles({ name: 'test.jpg', mimeType: 'image/jpeg', buffer: Buffer.from('fixture') });
      await dialog.getByLabel('标题').fill(album.title);
      await dialog.getByText('加入待选').click();
      expect(posts).toEqual(['resolve', 'items']);
      await dialog.getByRole('checkbox').check();
      await dialog.getByText('加入待选').click();
      await dialog.getByText(/已放入她的待选/).waitFor();
      await dialog.getByText('关闭').click();
      await app.getByRole('tab', {name:'发现'}).click();
      await app.getByText('手绘图集').waitFor();
      await app.getByText('下一张').click();
      await app.getByText(/图集 2 \/ 2/).waitFor();
      await visiblePreview(page);
      await app.locator('.vid-viewer').press('ArrowDown');
      await app.getByText('窗边的光').waitFor();
      await app.getByText(/采样画面 1 \/ 3/).waitFor();
      await app.getByText('上一条').click();
      await app.getByText(/图集 1 \/ 2/).waitFor();
      await visiblePreview(page);
      await layout(page);
      expect(posts).toEqual(['resolve', 'items', 'local']);
      expect(errors).toEqual([]);
    } finally { await page.close(); }
  }, 25_000);
}

for (const width of [1440, 390, 320]) {
  it(`从一批记录进入指定网页私聊，发送和取消都只影响本次 · ${width}`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 840 }, reducedMotion: 'reduce' });
    try {
      const errors = await fixture(page);
      const { item, invalid } = await catalog(page);
      item.last_seen_at = '2026-10-14T10:30:00Z';
      item.progress.frames = { kind: 'frames', note: '橘色的灯光倒映在街角。',
        seen_ms: [12000, 14000, 16000, 18000], more: true };
      const turns: Record<string, string>[] = [];
      await page.route('**/v1/sessions{,?**}', r => r.fulfill({ json: { sessions: [{
        session_id: 'id-web', window_id: 'id-web', channel: 'web', title: '画室', archived: false,
        subject_id: 'owner', created_at: item.updated_at, updated_at: item.updated_at, message_count: turns.length * 2,
      }] } }));
      await page.route('**/v1/sessions/id-web/recall-proposals**', r => r.fulfill({ json: [] }));
      await page.route('**/v1/sessions/id-web/messages**', r => r.fulfill({ json: { messages: [], active_turn: null } }));
      await page.route('**/v1/sessions/id-web/turns', r => {
        const body = r.request().postDataJSON();
        turns.push(body);
        const turn_id = 'turn-' + turns.length;
        const message = { message_id: 'user-' + turns.length, turn_id, role: 'user', state: 'completed',
          text: body.text, created_at: new Date().toISOString(), sequence: turns.length * 2, attempt: 1 };
        const frame = (event: string, fields: object) => 'event: ' + event + '\ndata: ' +
          JSON.stringify({ turn_id, attempt: 1, ...fields }) + '\n\n';
        return r.fulfill({ contentType: 'text/event-stream', body: frame('turn.started', { user_message: message }) +
          frame('turn.completed', { message: { ...message, role: 'actor', text: '嗯。', message_id: 'reply-' + turns.length,
            sequence: message.sequence + 1 } }) });
      });
      page.setDefaultTimeout(5500);
      await page.addInitScript(theme => localStorage.setItem('ling.theme', theme), width === 390 ? 'dark' : 'light');
      await page.goto(origin + '/dashboard?view=apps&app=bilibili&tab=library&item=work');
      await page.getByText('聊聊这段').click();
      const dialog = page.getByRole('dialog', { name: '聊聊这段' });
      await dialog.getByText('橘色的灯光倒映在街角。').waitFor();
      expect(await dialog.textContent()).not.toContain('想让你看看倒影是怎么画的');
      await layout(page);
      await picture(page, 'video-choose-' + width);
      await dialog.getByText('画室').click();
      await page.waitForURL(origin + '/chat/id-web');
      await page.getByText(/仅随下一条文字回顾/).waitFor();
      expect(await page.evaluate(() => history.state?.videoReviewId)).toBeUndefined();
      expect(turns).toEqual([]);
      const input = page.getByLabel('消息输入框');
      await input.fill('你当时看到了什么？');
      await picture(page, 'video-chat-' + width);
      await layout(page);
      if (width === 320) await page.getByText('取消引用').click();
      const send = page.getByRole('button', { name: '发送消息', exact: true });
      await send.click();
      await expect.poll(() => turns.length).toBe(1);
      expect(turns[0]!.video_observation_id).toBe(width === 320 ? undefined : 'observation');
      expect(JSON.stringify(turns)).not.toContain('橘色的灯光');
      await page.getByText('取消引用').waitFor({ state: 'detached' });
      await input.fill('今天怎么样？');
      await send.click();
      await expect.poll(() => turns.length).toBe(2);
      expect(turns[1]!.video_observation_id).toBeUndefined();
      expect([...invalid, ...errors]).toEqual([]);
    } finally { await page.close(); }
  }, 25_000);
}

for (const width of [1440, 320]) {
  it(`从世界只查看这次活动，返回原记录 · ${width}`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 820 }, reducedMotion: 'reduce' });
    try {
      await fixture(page);
      const { item, invalid } = await catalog(page);
      const activity = { kind: 'video_browse', state: 'completed', activity_id: 'evening', origin: 'tool_receipt',
        started_at: item.updated_at, video_items: [
          { item_id: 'work', title: item.title, page: 2, batches: 1, platform: 'bilibili' },
        ] };
      page.setDefaultTimeout(5500);
      const params: (string | null)[] = [];
      const errors: string[] = [];
      page.on('pageerror', err => errors.push(err.message));
      await page.route('**/v1/life/timeline**', r => r.fulfill({ json: {
        schema_version: 'v1', state: 'empty', plan_state: null, revision: 0, generated_at: null,
        display_date: '2026-10-14', display_timezone: 'UTC', actor_timezone: 'UTC', plan_day: '2026-10-14',
        display_window_start_at: '2026-10-14T00:00:00Z', display_window_end_at: '2026-10-15T00:00:00Z',
        plan_window_start_at: '2026-10-14T00:00:00Z', plan_window_end_at: '2026-10-15T00:00:00Z',
        unplanned: null, segments: [], facts: [], intents: [], dream: null,
      } }));
      await page.route('**/v1/activity', r => r.fulfill({ json: { current: null, history: [activity], can_manage: true } }));
      await page.route('**/v1/media/videos/bilibili/items/work**', r => {
        const id = new URL(r.request().url()).searchParams.get('activity_id');
        params.push(id);
        const history = ['evening', 'other'].filter(a => !id || id === a).map(a => ({
          id: a + '-seen', activity_id: a, at: item.updated_at, can_review: true,
          evidence: { kind: 'frames', note: a === 'evening' ? '画面里亮起了街灯。' : '又看了一段。', seen_ms: [8000] },
        }));
        return r.fulfill({ json: {item, history, next: null} });
      });
      await page.goto(origin + '/world');
      await page.getByText('更多生活记录', { exact: true }).click();
      const workLink = page.getByRole('button', { name: /雨天的街角.*查看 1 批/ });
      await workLink.click();
      await page.getByText('这次活动中看过的部分').waitFor();
      expect(new URL(page.url()).searchParams.get('activity')).toBe('evening');
      await page.getByText('画面里亮起了街灯。').waitFor();
      expect(await page.getByText('又看了一段。').count()).toBe(0);
      expect(await page.getByText('想让你看看倒影是怎么画的。').count()).toBe(0);
      await layout(page);
      await picture(page, 'video-activity-' + width);
      await page.getByText('查看全部记录').click();
      await page.getByText('又看了一段。').waitFor();
      expect(params).toEqual(['evening', null]);
      await page.getByText('返回世界').click();
      await workLink.waitFor();
      expect(new URL(page.url()).pathname).toBe('/world');
      expect(await workLink.evaluate(button => button.closest('details')?.open)).toBe(true);
      expect([...invalid, ...errors]).toEqual([]);
    } finally { await page.close(); }
  }, 25_000);
}

it('同一分集的多个稍后看起点只邀请选中的一个', async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 810 } });
  try {
    const errors = await fixture(page);
    const { item, history, invalid } = await catalog(page);
    item.saved = true;
    item.details.saved_starts = [4, 8];
    item.suggestions = [];
    page.setDefaultTimeout(5000);
    await page.goto(origin + '/dashboard?view=apps&app=bilibili&tab=library&item=work');
    await page.getByText('稍后看 · 00:04', { exact: true }).waitFor();
    const target = page.locator('.vid-between').filter({ has: page.getByText('稍后看 · 00:08', { exact: true }) });
    await layout(page);
    await target.getByText('从这里邀请').click();
    await expect.poll(() => history.length).toBe(1);
    expect(history[0]).toMatchObject({ path: '/sessions', payload: { item_id: 'work', start_sec: 8 } });
    expect([...invalid, ...errors]).toEqual([]);
  } finally { await page.close(); }
}, 25_000);

it('找不到分 P 时只提供重选，明确选中前不能提交', async () => {
  const page = await browser.newPage({ viewport: { width: 320, height: 812 } });
  try {
    const errors = await fixture(page);
    const { item, history, invalid } = await catalog(page);
    await page.route('**/v1/media/videos/bilibili/resolve', route => route.fulfill({
      json: { results: [{
        line: 1, title: item.title, author: item.author, issue: '找不到指定分 P，请重新选集',
        parts, details: { kind: 'bilibili', url },
      }] },
    }));
    page.setDefaultTimeout(5000);
    await page.goto(origin + '/dashboard?view=apps&app=bilibili');
    await page.getByRole('button', {name:'推荐给她'}).click();
    const dialog = page.getByRole('dialog');
    await dialog.locator('textarea').fill(bv + '?p=3');
    await dialog.getByText('核对作品').click();
    await dialog.getByText('找不到指定分 P，请重新选集').waitFor();
    expect(await dialog.getByLabel('选择分 P').inputValue()).toBe('0');
    expect(await dialog.getByText('递给她 · 1 条').count()).toBe(0);
    await dialog.getByLabel('选择分 P').selectOption('2');
    await dialog.getByLabel('起点（秒）').fill('14');
    await layout(page);
    await dialog.getByText('递给她 · 1 条').click();
    await dialog.getByText(/已放入她的待选/).waitFor();
    expect(history).toEqual([{ path: '/items', payload: {
      links: [url + '?p=2&t=14'], expected_cids: [22], action: 'suggest', message: '',
    } }]);
    expect([...invalid, ...errors]).toEqual([]);
  } finally { await page.close(); }
}, 25_000);

it('公开热门由她选择打开，邀请和翻页都不替她读作品', async () => {
  const page = await browser.newPage({ viewport: { width: 320, height: 804 }, reducedMotion: 'reduce' });
  try {
    const errors = await fixture(page);
    const home: Overview = videoHome('bilibili');
    const posts: unknown[] = [];
    page.setDefaultTimeout(4800);
    await page.route('**/v1/media/videos/bilibili**', route => {
      const req = route.request();
      if (req.method() === 'GET') return route.fulfill({json: home});
      const body = req.postDataJSON();
      posts.push(body);
      if (body.action === 'end' && home.session) {
        home.last_session = { ...home.session, stage: 'ended', reason: '你结束了本轮' };
        home.session = null;
        return route.fulfill({json: home.last_session});
      }
      home.session = { id: 'round', version: 0, state: 'running', stage: 'choosing', reason: '', current: null,
        count: 0, manual: false, not_before: null, items: [], popular: { page: body.popular_page, remaining: 12, more: true }};
      return route.fulfill({json: home.session});
    });
    await page.goto(origin + '/dashboard?view=apps&app=bilibili');
    const app = page.locator('.video-app');
    const browse = app.getByRole('button', {name:'请她逛热门'});
    await browse.waitFor();
    expect(posts).toEqual([]);
    await layout(page);
    await browse.press('Enter');
    await app.getByText('公开热门 · 第 1 页').waitFor();
    await app.getByText('还有 12 条可以选择。').waitFor();
    await app.getByText('本次已确认 0 批').waitFor();
    expect(posts).toEqual([{request_id: expect.any(String), replay: false, popular_page: 1}]);
    await layout(page);
    await picture(page, 'video-popular-320');
    await app.getByText('结束这次').click();
    await app.getByText('邀她逛热门第 2 页').click();
    await app.getByText('公开热门 · 第 2 页').waitFor();
    expect(posts.at(-1)).toEqual({request_id: expect.any(String), replay: false, popular_page: 2});
    home.capabilities.search = false;
    await app.getByText('结束这次').click();
    await app.getByText(/搜索已关/).waitFor();
    expect(await app.getByRole('button', { name: /逛热门/ }).count()).toBe(0);
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 25_000);

for (const width of [1440, 390, 320]) {
  it(`公开发现跨页勾选，不重复取页，失败保留已选作品 · ${width}`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 850 }, reducedMotion: 'reduce' });
    try {
      const errors = await fixture(page);
      await page.addInitScript(mode => localStorage.setItem('ling.theme', mode), width === 390 ? 'dark' : 'light');
      page.setDefaultTimeout(4800);
      const { history, invalid } = await catalog(page);
      await page.goto(origin + '/dashboard?view=apps&app=bilibili&tab=discover');
      const app = page.locator('.video-app');
      await app.getByText('看热门').click();
      await app.getByRole('checkbox', { name: '选择 水彩课 · 第 1 页' }).check();
      await app.getByText('下一页').click();
      await app.getByRole('checkbox', { name: '选择 水彩课 · 第 2 页' }).check();
      await app.getByText('上一页').click();
      expect(await app.getByRole('checkbox', { name: '选择 水彩课 · 第 1 页' }).isChecked()).toBe(true);
      await app.getByText('下一页').click();
      expect(history.map(row => row.payload.page)).toEqual([1, 2]);
      await app.getByText('已选 2 / 8').click();
      await layout(page);
      await picture(page, 'video-selection-' + width);
      await app.getByLabel('搜索 B 站').fill('限流');
      await app.getByLabel('搜索 B 站').press('Enter');
      await app.getByText('请至少 60 秒后再试').waitFor();
      await app.getByText(/保留上次的结果/).waitFor();
      await app.getByText('核对所选 · 2 条').click();
      const dialog = app.getByRole('dialog');
      expect(await dialog.getByLabel(/BV 号/).inputValue()).toBe(url + '\n' + url + 'x');
      await dialog.getByText('核对作品').click();
      await dialog.getByText('递给她 · 2 条').waitFor();
      expect(history.at(-1)!.payload.links).toEqual([url, url + 'x']);
      await dialog.getByText('关闭').click();
      await app.getByRole('button', { name: '移出 水彩课 · 第 1 页' }).click();
      await app.getByText('核对所选 · 1 条').waitFor();
      await app.getByText('清空已选').click();
      expect(await app.getByRole('checkbox', { name: /选择 水彩课/ }).isChecked()).toBe(false);
      expect(history.some(row => row.path === '/items' || row.path === '/sessions')).toBe(false);
      expect([...invalid, ...errors]).toEqual([]);
    } finally { await page.close(); }
  }, 25_000);
}

it('发现按核对上限多选，全重复的下一页停止，关闭读取权限后不保留选择', async () => {
  const page = await browser.newPage({ viewport: { width: 1270, height: 900 }, reducedMotion: 'reduce' });
  try {
    const errors = await fixture(page);
    const { home, history } = await catalog(page);
    const hits = Array.from({length: 9}, (_, i) => ({ url: url + i, title: '水彩 ' + (i + 1), author: '', snippet: '' }));
    const calls: number[] = [];
    await page.route('**/v1/media/videos/bilibili/discover', route => {
      const p = route.request().postDataJSON().page;
      calls.push(p);
      return route.fulfill({ json: {items: p === 1 ? hits : hits.slice().reverse(), next: p + 1} });
    });
    page.setDefaultTimeout(4800);
    await page.goto(origin + '/dashboard?view=apps&app=bilibili&tab=discover');
    const app = page.locator('.video-app');
    await app.getByText('看热门').click();
    const boxes = app.getByRole('checkbox');
    for (let i = 0; i < 8; i++) await boxes.nth(i).check();
    expect(await boxes.nth(8).isDisabled()).toBe(true);
    await app.getByText('下一页').click();
    await app.getByText('没有更多不同的作品了').waitFor();
    expect(calls).toEqual([1,2]);
    await boxes.first().uncheck();
    await boxes.nth(8).check();
    await app.getByText('核对所选 · 8 条').waitFor();
    home.capabilities.read = false;
    await app.getByLabel('刷新片库').click();
    await app.getByText(/读取已关/).waitFor();
    expect(await boxes.count()).toBe(0);
    expect(await app.getByText(/核对所选/).count()).toBe(0);
    home.capabilities.read = true;
    await app.getByLabel('刷新片库').click();
    await boxes.first().waitFor();
    expect(await app.locator('input:checked').count()).toBe(0);
    expect(history).toEqual([]);
    expect(errors).toEqual([]);
  } finally { await page.close(); }
}, 25_000);

for (const width of [1440, 390, 320]) {
  it(`抖音官方播放器逐次加载，切换、失败和关闭都不写观看记录 · ${width}`, async () => {
    const page = await browser.newPage({viewport:{width,height:850}, reducedMotion:'reduce'});
    try {
      const errors = await fixture(page);
      page.setDefaultTimeout(4900);
      await page.addInitScript(mode => localStorage.setItem('ling.theme', mode), width === 390 ? 'dark' : 'light');
      const items: Item[] = ['video', 'video', 'note'].map((type, i) => ({
        ...work(String(i + 1)), platform:'douyin', saved:true, title: '抖音分享 ' + (i + 1), author: '',
        suggestions: [], details: { kind:'link', id:'731234567890123456' + i, type: type as 'video'|'note',
          url:'https://www.douyin.com/' + type + '/731234567890123456' + i },
      }));
      const frames: string[] = [];
      const posts: string[] = [];
      const filters: string[] = [];
      await page.route('https://open.douyin.com/**', route => {
        expect(route.request().headers().referer).toBeUndefined();
        frames.push(route.request().url());
        return route.fulfill({contentType: 'text/html; charset=utf-8', body:
          '<body style="background:#1f2433;color:#d8dded;display:grid;place-items:center;font:14px system-ui">播放器测试页</body>'});
      });
      let fail = false;
      await page.route('**/v1/media/videos/douyin/**', route => {
        const req = route.request();
        const link = new URL(req.url()), path = link.pathname;
        if (req.method() === 'POST') posts.push(path);
        if (path.endsWith('/items')) {
          filters.push(link.searchParams.get('view')!);
          return route.fulfill({json:{items:filters.at(-1)==='local'?[]:items, next:null}});
        }
        const row = items.find(i => path.includes('/items/' + i.id))!;
        if (path.endsWith('/preview')) return fail ?
          route.fulfill({status:503,json:{error:{message:'无法核对视频编号',code:'provider_unavailable'}}}) :
          route.fulfill({json:{video_id: row.details.id,title:'试片 ' + row.id,width:720,height:1280}});
        return route.fulfill({json:{item:row,history:[],next:null}});
      });
      await page.goto(origin + '/dashboard?view=apps&app=douyin&tab=discover');
      const app = page.locator('.video-app');
      const launch = app.getByRole('button', {name:'加载官方预览'});
      await launch.waitFor();
      await app.getByLabel('预览来源').selectOption('local');
      await app.getByText('这里还没有可预览的作品').waitFor();
      await app.getByLabel('预览来源').selectOption('links');
      await launch.waitFor();
      expect(filters).toEqual(['feed','local','links']);
      expect([...posts,...frames]).toEqual([]);
      await picture(page, 'video-links-' + width);
      await launch.click();
      const modal = app.getByRole('dialog');
      await modal.getByText('试片 1').waitFor();
      await modal.frameLocator('iframe').getByText('播放器测试页').waitFor();
      expect(await modal.locator('iframe').getAttribute('sandbox')).not.toContain('allow-top-navigation');
      await layout(page);
      await picture(page, 'video-player-' + width);
      await modal.getByText('预览下一条').click();
      await modal.getByText('试片 2').waitFor();
      await modal.frameLocator('iframe').getByText('播放器测试页').waitFor();
      expect(await app.locator('iframe').count()).toBe(1);
      expect(frames).toEqual(items.slice(0, 2).map(i =>
        'https://open.douyin.com/player/video?vid=' + i.details.id + '&autoplay=0'));
      await modal.getByText('关闭').click();
      expect(await app.locator('iframe').count()).toBe(0);
      await app.getByRole('button',{name:'下一条'}).click();
      await app.getByText('图文在抖音原站展示。').waitFor();
      expect(await launch.count()).toBe(0);
      await app.getByText('上一条').click();
      await app.getByText('查看详情').click();
      await app.getByText('作品详情').waitFor();
      expect(await app.getByRole('button',{ name: /请她现在看|邀她/ }).count()).toBe(0);
      fail = true;
      await launch.click();
      await modal.getByText('无法核对视频编号').waitFor();
      expect(await app.locator('iframe').count()).toBe(0);
      expect(frames).toHaveLength(2);
      await modal.getByText('关闭').click();
      expect(posts).toEqual(['1','2','2'].map(i => '/v1/media/videos/douyin/items/' + i + '/preview'));
      expect(errors).toEqual([]);
    } finally { await page.close(); }
  }, 25_000);
}

for (const width of [1440, 390, 320]) {
  it(`按本地日合并分集记录并精确返回已选的片段 · ${width}`, async () => {
    const page = await browser.newPage({viewport:{width,height:860}, timezoneId:'Asia/Shanghai', reducedMotion:'reduce'});
    try {
      const errors = await fixture(page);
      const { item, invalid } = await catalog(page);
      page.setDefaultTimeout(4500);
      await page.addInitScript(mode => localStorage.setItem('ling.theme', mode), width === 390 ? 'dark' : 'light');
      const history = ['2026-12-19T16:05:00Z', '2026-12-19T16:00:00Z', '2026-12-19T15:59:00Z'].map((at,i) => ({
        id: 'receipt-' + i, item_id:item.id, activity_id:'visit-' + i, can_review:true,
        source:'popular', hidden:false, title:item.title, author:item.author, page:2, part_title:item.details.part_title,
        at, evidence: {kind:'frames',more:true,seen_ms:[(2-i)*8000,(2-i)*8000+2000],
          note:['画面里亮起了橘色的街灯。','蓝色的颜料沿水痕晕开。','还只有铅笔线稿。'][i]},
      }));
      const calls: URLSearchParams[] = [];
      await page.route('**/v1/media/videos/bilibili/history**', route => {
        const q = new URL(route.request().url()).searchParams;
        calls.push(q);
        const filtered = history.filter(r => (!q.has('kind') || q.get('kind') === r.evidence.kind) &&
          (!q.has('start') || r.at >= '2026-12-19T16:00:00Z'));
        const rows = q.has('before') ? filtered.slice(1) : filtered.slice(0, 1);
        return route.fulfill({json:{items:rows, next: !q.has('before') && filtered.length > 1 ? 'receipt-0' : null}});
      });
      await page.route('**/v1/media/videos/bilibili/items/work**', route => {
        const id = new URL(route.request().url()).searchParams.get('activity_id');
        return route.fulfill({json:{item,history:history.filter(r => r.activity_id === id),next:null}});
      });
      await page.goto(origin + '/dashboard?view=apps&app=bilibili&tab=library');
      const app = page.locator('.video-app');
      await app.getByLabel('筛选片库').selectOption('history');
      await app.getByText('更早的记录').click();
      await app.getByText('2026年12月19日').waitFor();
      expect(calls.at(-1)?.get('before')).toBe('receipt-0');
      expect(await app.locator('.vid-history').count()).toBe(2);
      await app.getByLabel('记录类型').selectOption('subtitles');
      await app.getByText('没有匹配的记录').waitFor();
      await app.getByLabel('记录类型').selectOption('frames');
      await app.getByLabel('作品来源').selectOption('popular');
      await app.getByLabel('观看日期').fill('2026-12-20');
      await app.getByLabel('片库关键词').fill('街角');
      await app.getByText('查找').click();
      await app.getByText('更早的记录').click();
      await app.getByText(/00:05 · 2 批/).waitFor();
      expect(Object.fromEntries(calls.at(-1)!)).toEqual({q:'街角', kind:'frames',source:'popular',
        start:'2026-12-19T16:00:00.000Z',end:'2026-12-20T16:00:00.000Z',before:'receipt-0'});
      expect(await app.locator('.vid-history').count()).toBe(1);
      await app.locator('.vid-history summary').click();
      await app.getByText('蓝色的颜料沿水痕晕开。').waitFor();
      await page.waitForFunction(() => {
        const row = document.querySelector('.vid-history[open] article');
        if (!row) return false;
        const rect = row.getBoundingClientRect(), bounds = row.closest('.dorm-content')!.getBoundingClientRect();
        return rect.top >= bounds.top - 1 && rect.bottom <= bounds.bottom + 1;
      });
      await picture(page,'video-history-' + width);
      await layout(page);
      await app.getByText('查看这次活动').last().click();
      await app.getByText('这次活动中看过的部分').waitFor();
      await app.locator('.vid-work').getByText('蓝色的颜料沿水痕晕开。').waitFor();
      expect(await app.locator('.vid-work').getByText('画面里亮起了橘色的街灯。').count()).toBe(0);
      expect(new URL(page.url()).searchParams.get('activity')).toBe('visit-1');
      await page.getByText('返回片库').click();
      await app.getByText('蓝色的颜料沿水痕晕开。').waitFor();
      expect(await app.getByLabel('观看日期').inputValue()).toBe('2026-12-20');
      expect(await app.getByLabel('片库关键词').inputValue()).toBe('街角');
      expect(await app.locator('.vid-history[open]').count()).toBe(1);
      expect([...errors, ...invalid]).toEqual([]);
    } finally { await page.close(); }
  }, 30_000);
}

it('接着看与补看分开，点选已确认画面只定位当前分 P', async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 864 }, reducedMotion: 'reduce' });
  try {
    const errors = await fixture(page);
    const { home, item, history, invalid } = await catalog(page);
    item.suggestions = [];
    item.last_seen_at = '2026-10-14T10:30:00Z';
    item.progress.frames = {kind:'frames',seen_ms:[12000,16500,34000], more:true,
      earlier_sec:0, next_sec:36.25, note:'桥下的水面映着灯光。'};
    home.recent = [item];
    page.setDefaultTimeout(4800);
    await page.goto(origin + '/dashboard?view=apps&app=bilibili');
    const app = page.locator('.video-app');
    await app.getByText('下次可从 00:36.25 接着看，前面另有空缺').waitFor();
    await app.getByRole('button',{name:'邀她继续'}).waitFor();
    delete item.progress.frames.next_sec;
    await app.getByLabel('刷新片库').click();
    await app.getByText('余下的内容在前面，可从 00:00 补看').waitFor();
    await app.getByRole('button',{name:'邀她补看'}).waitFor();
    await app.getByText('查看详情').click();
    await app.getByText('核对画面位置 · 3 个采样点').click();
    await app.getByRole('button',{ name:'00:16.5' }).click();
    const trail = app.locator('.vid-trail');
    await trail.getByText('桥下的水面映着灯光。').waitFor();
    expect(await trail.getByRole('link').getAttribute('href')).toBe(url + '?p=2&t=16');
    expect(await app.getByRole('link', {name:/去原站/}).count()).toBe(1);
    expect(await trail.locator('.vid-axis i[data-on=true]').count()).toBe(1);
    await trail.getByText('从 00:16 推荐').scrollIntoViewIfNeeded();
    await layout(page);
    await picture(page,'video-trail-390');
    await trail.getByText('从 00:16 推荐').click();
    const dialog = app.getByRole('dialog');
    expect(await dialog.getByLabel(/BV 号/).inputValue()).toBe(url + '?p=2&t=16');
    expect(history).toEqual([]);
    expect([...errors,...invalid]).toEqual([]);
  } finally { await page.close(); }
}, 22_000);

for (const album of [true, false]) {
  it(`按这次确认的${album ? '图集页' : '采样时刻'}核对自有画面，不能混入其他批次`, async () => {
    const page = await browser.newPage({ viewport:{width:320,height:800}, reducedMotion:'reduce' });
    try {
      const errors = await fixture(page);
      page.setDefaultTimeout(4700);
      const item: Item = { ...work('demo'), details:{ kind:album?'album':'clip',samples:4 }, author:'',
        platform:'douyin', title:'日暮', can_continue:false, last_seen_at:'2026-12-19T15:00:00Z', suggestions:[],
        local_points_ms:album?undefined:[0,1010,2390,3100] };
      const images: number[] = [];
      await page.route('**/v1/media/videos/douyin/**', route => {
        const req = route.request();
        const path = new URL(req.url()).pathname;
        if (path.endsWith('/items/demo') && req.method() === 'GET') return route.fulfill({json:{
          item,history:[{id:'seen', activity_id:'today', at:item.last_seen_at,can_review:true,
            evidence:{kind:album?'album':'frames',note:'天边有余晖。',more:false,...(album?
              {page:3,total:4}:{seen_ms:[1010,3100]})}}],next:null,
        }});
        if (path.includes('/local/')) {
          images.push(Number(path.split('/').at(-1)));
          return route.fulfill({contentType:'image/png',
            body:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIW2NkYGBgAAAACQAB0WkkVgAAAABJRU5ErkJggg==','base64')});
        }
        errors.push(path);
        return route.abort();
      });
      await page.goto(origin + '/dashboard?view=apps&app=douyin&tab=library&item=demo&activity=today');
      const app = page.locator('.video-app');
      await app.getByText('这次活动中看过的部分').waitFor();
      expect(await app.getByText('邀她继续').count()).toBe(0);
      expect(await app.getByText('邀她重看').count()).toBe(1);
      expect(images).toEqual([]);
      await app.getByText('核对画面').click();
      const dialog = app.getByRole('dialog');
      await dialog.getByText(album ? '对应画面 · 图集 3 / 4' : '对应画面 · 采样画面 2 / 4 · 00:01.01').waitFor();
      await dialog.locator('img').evaluate(el => (el as HTMLImageElement).decode());
      if (!album) {
        await dialog.getByText('下一张').click();
        await dialog.getByText('对应画面 · 采样画面 4 / 4 · 00:03.1').waitFor();
        await dialog.locator('img').evaluate(el => (el as HTMLImageElement).decode());
      }
      await layout(page);
      await dialog.getByText('关闭').click();
      expect(images).toEqual(album?[3]:[2,4]);
      expect(errors).toEqual([]);
    } finally { await page.close(); }
  }, 25_000);
}

for (const [label, invalid] of [
  ['空响应', {}],
  ['平台不符', videoHome('douyin')],
  ['缺少作品信息', { ...videoHome('bilibili'), recent: [{}] }],
] as const) {
  it(`视频摘要损坏时保留直播和桌面，局部重试可恢复 · ${label}`, async () => {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
    try {
      const errors = await fixture(page);
      page.setDefaultTimeout(4200);
      let broken = true;
      await page.route('**/v1/media/videos/bilibili', route =>
        route.fulfill({ json: broken ? invalid : videoHome('bilibili') }));
      await page.goto(origin + '/dashboard?view=apps');
      const alert = page.locator('.video-app [role=alert]');
      await alert.filter({ hasText: '片库数据不完整，请重新载入' }).waitFor();
      await page.locator('.dorm-drawer [data-app=live]').waitFor();
      await page.locator('.dorm-drawer [data-app=desktop]').waitFor();
      broken = false;
      await alert.getByRole('button', { name: '重新载入' }).click();
      await page.getByText('还没有观看记录').waitFor();
      expect(await alert.count()).toBe(0);
      expect(errors).toEqual([]);
    } finally { await page.close(); }
  }, 20000);
}

for (const width of [1440, 390, 320]) {
  it(`B 站官方预览只按点击载入指定分集和时点，不改变她的记录 · ${width}`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 868 }, reducedMotion: 'reduce' });
    try {
      const errors = await fixture(page);
      const { item, home, history, invalid } = await catalog(page);
      const id = 'BV123456789A', link = 'https://www.bilibili.com/video/' + id + '?p=2';
      item.details = { ...item.details, bvid: id, url: link };
      item.last_seen_at = '2026-10-14T10:30:00Z';
      item.progress.frames = {kind:'frames',seen_ms:[12000,16500], more:true, note:'桥下映着灯光。'};
      home.recent = [item];
      const requests: string[] = [];
      await page.route('https://player.bilibili.com/**', route => {
        requests.push(route.request().url());
        expect(route.request().headers()['referer']).toBeUndefined();
        return route.fulfill({ contentType: 'text/html; charset=utf-8',
          body: '<body style="background:#212335;color:#e2edfa;display:grid;place-items:center;font:14px system-ui">播放器测试页</body>' });
      });
      page.setDefaultTimeout(4800);
      await page.goto(origin + '/dashboard?view=apps&app=bilibili&tab=library&item=work');
      const app = page.locator('.video-app');
      await app.getByText('查看字幕、评论和弹幕').waitFor();
      expect(requests).toEqual([]);
      const dialog = app.getByRole('dialog', { name: '哔哩哔哩 · 我的预览' });
      const check = async (time: number) => {
        const iframe = dialog.locator('iframe');
        await dialog.frameLocator('iframe').getByText('播放器测试页').waitFor();
        expect(await iframe.getAttribute('referrerpolicy')).toBe('no-referrer');
        expect(await iframe.getAttribute('sandbox')).not.toContain('allow-top-navigation');
        const src = new URL(requests.at(-1)!);
        expect(src.origin + src.pathname).toBe('https://player.bilibili.com/player.html');
        expect(Object.fromEntries(src.searchParams)).toEqual({
          bvid: id, cid: '22', t: String(time), autoplay: '0', refer: '0',
        });
        expect(await dialog.getByRole('link').getAttribute('href')).toBe(link + (time ? '&t=' + Math.floor(time) : ''));
        await layout(page);
        if (time === 16.5) await picture(page,'video-bili-player-' + width);
        if (time === 0) await page.keyboard.press('Escape');
        else await dialog.getByRole('button', { name: '关闭' }).click();
        await dialog.waitFor({ state: 'detached' });
        expect(await app.locator('iframe').count()).toBe(0);
        expect(await app.locator('.vid-bili-preview:focus').count()).toBe(1);
      };
      await app.getByRole('button', { name: 'B 站预览' }).click();
      await check(0);
      await app.getByText('核对画面位置 · 2 个采样点').click();
      await app.getByRole('button', { name: '00:16.5', exact: true }).click();
      expect(requests).toHaveLength(1);
      expect(await app.getByRole('button', { name: 'B 站预览' }).count()).toBe(0);
      await app.getByRole('button', { name: '预览 00:16.5' }).click();
      await check(16.5);
      await app.getByText('查看字幕、评论和弹幕').click();
      await app.getByText('字幕节选 · 1 句').click();
      await app.getByRole('button', { name: '预览 00:14' }).click();
      await check(14);
      expect(requests).toHaveLength(3);
      expect(history.map(r => r.path)).toEqual(['/materials']);
      expect([...errors, ...invalid]).toEqual([]);
    } finally { await page.close(); }
  }, 25_000);
}

it('B 站搜索受限时只给同一关键词的原站入口，编辑、权限关闭或恢复后收起', async () => {
  const page = await browser.newPage({ viewport: { width: 320, height: 790 }, reducedMotion: 'reduce' });
  try {
    const errors = await fixture(page);
    const calls: string[] = [], external: string[] = [];
    const input = '水彩 & 夜景#街灯';
    let status = 429;
    page.setDefaultTimeout(4000);
    page.on('request', r => { if (new URL(r.url()).hostname === 'search.bilibili.com') external.push(r.url()); });
    await page.route('**/v1/media/videos/bilibili/discover', route => {
      calls.push(route.request().postDataJSON().query);
      return route.fulfill({ status, json: status === 200 ? { items: [], next: null } :
        { error: { code: status === 429 ? 'rate_limited' : 'forbidden', message: status === 429 ? '请稍后再试' : '已停用' } } });
    });
    await page.goto(origin + '/dashboard?view=apps&app=bilibili&tab=discover');
    const app = page.locator('.video-app'), query = app.getByLabel('搜索 B 站');
    const link = app.getByRole('link', { name: '去 B 站搜索 ↗' });
    await query.fill(input);
    expect(await link.count()).toBe(0);
    await query.press('Enter');
    await link.waitFor();
    const href = new URL((await link.getAttribute('href'))!);
    expect(href.origin + href.pathname).toBe('https://search.bilibili.com/all');
    expect([...href.searchParams]).toEqual([['keyword', input]]);
    expect(await link.getAttribute('rel')).toContain('noreferrer');
    expect(await link.getAttribute('target')).toBe('_blank');
    await layout(page);
    await query.fill('别的词');
    expect(await link.count()).toBe(0);
    status = 403;
    await query.press('Enter');
    await app.getByText('已停用').waitFor();
    expect(await link.count()).toBe(0);
    status = 200;
    await query.press('Enter');
    await app.getByText(/没有找到作品/).waitFor();
    expect(await link.count()).toBe(0);
    expect(calls).toEqual([input, '别的词', '别的词']);
    expect([...external, ...errors]).toEqual([]);
  } finally { await page.close(); }
}, 20000);

it('缺失分集编号、作品编号无效或已隐藏时不加载 B 站播放器', async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 850 } });
  try {
    const errors = await fixture(page);
    const { item, invalid } = await catalog(page);
    const details = item.details;
    page.setDefaultTimeout(4500);
    const urls: string[] = [];
    page.on('request', r => { if (new URL(r.url()).hostname === 'player.bilibili.com') urls.push(r.url()); });
    for (const state of [{ cid: 0 }, { page: 0 }, { bvid: bv + '&t=8' }, {}]) {
      item.details = { ...details, ...state };
      item.hidden = !Object.keys(state).length;
      await page.goto(origin + '/dashboard?view=apps&app=bilibili&tab=library&item=work');
      const app = page.locator('.video-app');
      await app.getByText('查看字幕、评论和弹幕').waitFor();
      expect(await app.locator('.vid-bili-preview').count()).toBe(0);
      expect(await app.getByText(/预览会加载 B 站播放器/).count()).toBe(0);
      expect(await app.getByRole('link', { name: /去原站/ }).count()).toBe(1);
    }
    expect([...urls, ...errors, ...invalid]).toEqual([]);
  } finally { await page.close(); }
}, 20000);
