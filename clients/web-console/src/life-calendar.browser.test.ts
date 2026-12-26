import { fileURLToPath } from 'node:url';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import react from '@vitejs/plugin-react';
import { chromium, type Browser, type Page } from 'playwright';
import { createServer, type ViteDevServer } from 'vite';
import { afterAll, afterEach, beforeAll, expect, it } from 'vitest';
import type { CalendarEntry, CalendarSchedule, LifeCalendar, ScheduleCommand } from './life-calendar-types';

const TIMEOUT = 60_000;
const DAY = '2027-03-02';
const NEXT = '2027-03-03';
const ZONE = 'Asia/Shanghai';
let server: ViteDevServer;
let browser: Browser;
let baseUrl: string;
let cacheDir: string;
let page: Page;

beforeAll(async () => {
  cacheDir = await mkdtemp(join(tmpdir(), 'calendar-vite-'));
  server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)), configFile: false, plugins: [react()],
    logLevel: 'silent', cacheDir, server: {host: '127.0.0.1', port: 0},
  });
  await server.listen();
  const address = server.httpServer?.address();
  if (!address || typeof address === 'string') throw new Error('日历浏览器测试服务未启动');
  baseUrl = `http://127.0.0.1:${address.port}`;
  browser = await chromium.launch();
}, TIMEOUT);

afterEach(async () => { await page?.close(); });
afterAll(async () => {
  await browser?.close();
  await server?.close();
  if (cacheDir) await rm(cacheDir, {recursive: true, force: true});
});

const school: CalendarSchedule = {
  id: 'school', title: '春季课表', category: 'school', revision: 2, timezone: ZONE,
  date_start: '2027-03-01', date_end: '2027-07-09', source: '春季校历', week_start: '2027-03-01',
  slots: [{ id: 'lab', title: '摄影实验', start_minute: 540, end_minute: 630, weekdays: [1, 3],
    cycle_days: [], parity: 'odd', week_from: 1, week_to: 15, location: '东楼', preparation_minutes: 20 }],
};
const lesson: CalendarEntry = {
  id: 'lab:day', title: '摄影实验', kind: 'weekly', timezone: ZONE, revision: 2, state: 'active',
  start_at: DAY + 'T09:00:00+08:00', end_at: DAY + 'T10:30:00+08:00',
  date_start: DAY, date_end: DAY, display_dates: [DAY], schedule_id: 'school', slot_id: 'lab',
  origin_day: DAY, occurrence_day: DAY, start_minute: null, end_minute: null, duration_minutes: null,
  weekday: null, overridden: false, conflict: false, selected_day: null, teaching_week: 1,
  location: '东楼', preparation_minutes: 20,
};
const call: CalendarEntry = {
  ...lesson, id: 'call', kind: 'appointment', title: '和朋友通话', schedule_id: null, slot_id: null,
  start_at: NEXT + 'T10:00:00+08:00', end_at: NEXT + 'T11:00:00+08:00', start_minute: 600, end_minute: 660,
  date_start: NEXT, date_end: NEXT, display_dates: [NEXT], origin_day: null, occurrence_day: null,
  teaching_week: null, location: null, preparation_minutes: 0,
};
const moved: CalendarEntry = {
  ...lesson, date_start: NEXT, date_end: NEXT, display_dates: [NEXT], occurrence_day: NEXT,
  adjustment_ids:['transfer'], explanation:`从 ${DAY} 调至 ${NEXT}`,
  start_at: NEXT + 'T09:00:00+08:00', end_at: NEXT + 'T10:30:00+08:00', conflict: true, overridden: true,
};
const calendar: LifeCalendar = {
  month: '2027-03-01', display_today: DAY, actor_today: DAY, display_timezone: ZONE, actor_timezone: ZONE,
  skipped: {}, rules: [], schedules: [school], day_notes: {[DAY]: ['本周按春季课表上课']}, adjustments: [],
  plan_states: {[DAY]: 'ready'}, entries: [lesson, call],
};
const transferred: LifeCalendar = {
  ...calendar, entries: [moved, call],
  day_notes: {...calendar.day_notes, [NEXT]: [`春季课表 · 由 ${DAY} 调至 ${NEXT}，调动通知`]},
  adjustments: [{id:'transfer', schedule_id:school.id, action:'move', scope:'organization', date_start:DAY,
    date_end:DAY, slot_id:'lab', target_day:NEXT, source:'调动通知'}],
};
const focus = '今天先冲洗照片，晚一点再看选片。';
const timeline = {
  day_focus: focus,
  state: 'ready', plan_state: 'ready', revision: 7, display_date: DAY, plan_day: DAY,
  display_timezone: ZONE, actor_timezone: ZONE, display_window_start_at: DAY + 'T00:00:00+08:00',
  display_window_end_at: NEXT + 'T00:00:00+08:00', hidden_segment_count: 0, facts: [], intents: [],
  segments: [{segment_id: 'fixed', status: 'current', title: '摄影实验', anchor_kind: 'commitment', managed_by: 'calendar',
    start_at: lesson.start_at, end_at: lesson.end_at, display_start_at: lesson.start_at, display_end_at: lesson.end_at,
    plan_day: DAY, source: 'calendar', layer: 'block', is_leaf: true}],
};

async function open(width: number, member = false, data: LifeCalendar = calendar) {
  const commands: ScheduleCommand[] = [];
  const writes: unknown[] = [];
  const reads: string[] = [];
  const failures: number[] = [];
  page = await browser.newPage({ viewport: {width, height: 920}, locale: 'zh-CN', reducedMotion: 'reduce' });
  page.setDefaultTimeout(12_000);
  await page.route('**/v1/**', route => {
    const req = route.request();
    const {pathname: path, searchParams} = new URL(req.url());
    const ok = (json: unknown) => route.fulfill({json});
    if (path === '/v1/auth/me') return ok({user: {id: 'u', username: 'demo', display_name: '示例',
      role: member ? 'member' : 'owner', subject_id: 'viewer', must_change_password: false}, csrf_token: 'test'});
    if (path === '/v1/persona') return ok({name: '灵', display_name:'灵'});
    if (path === '/v1/sessions') return ok({sessions:[]});
    if (path === '/v1/activity') return ok({current: null, history: []});
    if (path === '/v1/proactive') return ok({pending: [], gate: false, gate_reasons: []});
    if (path === '/v1/life/timeline') return ok(member ?
      {...timeline, segments: [], hidden_segment_count: 9, hidden_fact_count: 7, has_private_content: true} : timeline);
    if (path === '/v1/life/agenda-controls') reads.push(path);
    if (path === '/v1/life/calendar' && req.method() === 'GET') {
      const month = searchParams.get('month') ?? DAY.slice(0,7);
      reads.push(month);
      return ok({...data, month: month + '-01'});
    }
    if (path.startsWith('/v1/life/calendar/schedules/')) {
      commands.push(req.postDataJSON());
      if (path.endsWith('/preview')) return ok({preview_token: 'preview-' + commands.length, timezone: ZONE,
        days: [{day: DAY, before: [lesson], after: []},
          {day: NEXT, before: [call], after: [moved, {...call, conflict: true}]}], truncated: false});
      const failure = failures.shift();
      if (failure) return route.fulfill({status: failure, json: {error: {
        code: failure === 409 ? 'conflict' : 'internal', message: failure === 409 ? '课表已更新' : '未收到回执',
      }}});
      return ok({id:'school', revision:3, adjustment_id:null});
    }
    if (path.startsWith('/v1/life/calendar')) {
      writes.push(req.postDataJSON());
      return ok({id:'item'});
    }
    return route.fulfill({status: 404, json: {error: {code:'not_found'}}});
  });
  await page.clock.setFixedTime(new Date(DAY + 'T08:30:00+08:00'));
  await page.goto(baseUrl + '/world');
  await page.getByTestId('life-now-headline').waitFor();
  if (width <= 375) await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
  if (!member) {
    await page.getByRole('button', {name: /查看月历/}).click();
    await page.getByRole('button', {name: DAY}).waitFor();
  }
  return {commands, writes, reads, failures};
}

function button(name: string) {
  return page.getByRole('button', {name, exact: true});
}
async function capture(name: string) {
  const pane = page.locator('.life-calendar');
  await pane.scrollIntoViewIfNeeded();
  const excess = await pane.evaluate(element => [element, document.body, document.documentElement,
    ...element.querySelectorAll('.cal-editor,.cal-overview,.cal-fields,.cal-review-pair')].map(el =>
      Math.max(0, el.scrollWidth - el.clientWidth)));
  expect(Math.max(...excess)).toBe(0);
  if (!process.env.SHOTS_DIR) return;
  const path = join(process.env.SHOTS_DIR, name);
  if (await pane.evaluate(el => el.clientHeight > innerHeight - 80)) {
    await pane.evaluate(el => el.scrollIntoView({block:'start'}));
    await page.screenshot({path:path + '.png'});
    await pane.evaluate(el => el.scrollIntoView({block:'end'}));
    await page.screenshot({path:path + '-bottom.png'});
  } else {
    await pane.screenshot({path:path + '.png'});
  }
}

for (const width of [375, 1440]) {
  it(`${width}px 从今天选课、调到另一天，预览同时保留冲突约定，回执未知时重用原请求`, async () => {
    const {commands, failures} = await open(width);
    expect(await page.getByText(focus, {exact:true}).count()).toBe(1);
    const today = page.locator('.life-today');
    await today.scrollIntoViewIfNeeded();
    if (process.env.SHOTS_DIR) {
      await today.screenshot({path:join(process.env.SHOTS_DIR, 'today-' + width + '.png')});
    }
    await capture('month-' + width);
    expect(await page.locator('.cal-selected').innerText()).toContain('提前 20 分钟准备');
    await button('调整这一次').click();
    await page.getByLabel('调整方式').selectOption('move');
    await page.getByLabel('目标日期').fill(NEXT);
    await page.getByLabel('调整依据').fill('调课通知');
    expect(commands).toHaveLength(0);
    await button('预览变动').click();
    await page.locator('.cal-review-days').getByText(/目标日/).waitFor();
    expect(commands[0]).toMatchObject({action:'adjust', schedule_id:'school', revision:2,
      adjustment:{action:'move', scope:'organization', source:'调课通知', date_start:DAY, date_end:DAY,
        target_day:NEXT, slot_id:'lab', replace_target:false}});
    const preview = page.getByRole('region', {name:'常规安排预览'});
    expect(await preview.innerText()).toMatch(/原日[\s\S]+撤下[\s\S]+目标日[\s\S]+时段冲突[\s\S]+和朋友通话[\s\S]+保留/);
    await capture('transfer-' + width);
    await button('返回修改').click();
    await page.getByLabel('替换目标日').check();
    await button('预览变动').click();
    await button('确认保存').waitFor();
    expect(commands[1]?.adjustment?.replace_target).toBe(true);
    failures.push(503);
    await button('确认保存').click();
    await page.getByText('未收到回执').waitFor();
    await button('确认保存').click();
    await page.getByText('已保存调整').waitFor();
    expect(commands).toHaveLength(4);
    expect(commands[2]).toEqual({...commands[1], preview_token:'preview-2'});
    expect(commands[3]).toEqual(commands[2]);
    expect(await button(NEXT).getAttribute('aria-pressed')).toBe('true');
  }, TIMEOUT);
}

it('从月历回到今天复用原时间轴，查看其他日期只管理那一天的安排', async () => {
  await open(375);
  const calendar = page.locator('.life-calendar');
  const full = page.getByTestId('life-full-schedule');
  await button('查看今天的完整安排').click();
  await full.getByTestId('life-timeline').waitFor();
  expect(await full.locator('summary').first().evaluate(el => el === document.activeElement)).toBe(true);
  expect(await page.getByTestId('life-timeline').count()).toBe(1);
  const reads: string[] = [];
  await page.route('**/v1/life/observations', route => {
    reads.push('observations');
    return route.fulfill({json:{contact_paused:false}});
  });
  await page.route('**/v1/life/timeline?**', route => route.fulfill({json:{
    ...timeline, display_date:NEXT, plan_day:NEXT, day_focus:null, segments:[],
  }}));
  await page.route('**/v1/life/agenda-controls?**', route => {
    reads.push(new URL(route.request().url()).searchParams.get('date') || '');
    return route.fulfill({json:{opportunities:[], editable_segments:[{
      id:'edit', title:'去取照片', source:'角色计划', revision:2, start:call.start_at, end:call.end_at,
    }]}});
  });
  await button(NEXT).click();
  await button('查看当天时间轴').click();
  await calendar.getByText('管理未来安排').click();
  await calendar.getByRole('button', {name:'纠正标题'}).click();
  expect(await calendar.getByLabel('正确标题').inputValue()).toBe('去取照片');
  expect(new Set(reads)).toEqual(new Set([NEXT]));
  expect(await calendar.getByText('暂停日程主动联系').count()).toBe(0);
  await button('收起当天时间轴').click();
  expect(await page.getByTestId('life-timeline').count()).toBe(1);
}, TIMEOUT);

it('今天首次读取失败时，月历可以单独打开今天并提供日程操作', async () => {
  await open(375);
  await page.route(/\/v1\/life\/timeline$/, route => route.fulfill({status:503,
    json:{error:{code:'internal', message:'首次读取中断'}}}));
  await page.route('**/v1/life/timeline?**', route => route.fulfill({json:{
    ...timeline, action:{position:'today', plan_day:DAY, intent:'review', revision:7},
  }}));
  await page.reload();
  await page.getByText('首次读取中断').first().waitFor();
  await page.getByText('月历与固定日程', {exact:true}).click();
  await button('查看当天时间轴').click();
  await page.getByTestId('life-timeline').waitFor();
  expect(await button('回到今天').count()).toBe(0);
  expect(await page.getByTestId('tl-generate-button').innerText()).toContain('刷新日程');
}, TIMEOUT);

it('手机上世界的分区名称各自保持一行，保留完整触控区域', async () => {
  await open(375, true);
  const tabs = page.getByRole('tablist', {name:'世界分区'}).getByRole('tab');
  for (const width of [375, 320, 414]) {
    await page.setViewportSize({width, height:920});
    const labels = await tabs.evaluateAll(items => items.map(el => {
      const range = document.createRange();
      range.selectNodeContents(el);
      const rect = el.getBoundingClientRect();
      return {lines:range.getClientRects().length, top:rect.top, height:rect.height, width:rect.width};
    }));
    expect(labels.map(r => r.lines)).toEqual([1, 1, 1, 1]);
    expect(new Set(labels.map(r => r.top)).size).toBe(1);
    expect(labels.every(r => r.height >= 44 && r.width >= 44)).toBe(true);
  }
}, TIMEOUT);

it('普通成员不请求月历或私人日程管理、不展示私密数量或依据', async () => {
  const {reads} = await open(375, true);
  await page.getByText('看看完整安排').click();
  await page.getByTestId('life-timeline').waitFor();
  expect(await page.getByText('月历与固定日程').count()).toBe(0);
  expect(await page.getByText(focus).count()).toBe(0);
  expect(await page.locator('body').innerText()).not.toMatch(/摄影实验|春季课表|计划段 9|活动 7/);
  expect(reads).toEqual([]);
}, TIMEOUT);

for (const width of [375, 1440]) {
  it(`${width}px 一份工作班表多选星期和多个时段，跨夜班带单独地点与准备时间`, async () => {
    const {commands} = await open(width);
    await button('＋ 常规安排').click();
    await page.getByLabel('常规安排名称').fill('书店兼职');
    await page.getByLabel('类别', {exact:false}).last().selectOption('work');
    await page.getByLabel('最后一天').fill('2027-04-30');
    await button('周一至周五').click();
    const first = page.locator('.cal-slot').first();
    await first.getByLabel('时段名称').fill('上午');
    await first.getByLabel('结束时刻').fill('12:00');
    await button('＋ 添加时段').click();
    const late = page.locator('.cal-slot').nth(1);
    await late.getByLabel('周三').check();
    await late.getByLabel('时段名称').fill('夜班');
    await late.getByLabel('开始时刻').fill('22:00');
    await late.getByLabel('结束时刻').fill('06:00');
    await late.getByText('地点与准备时间').click();
    await late.getByLabel('地点', {exact:true}).fill('南门');
    await late.getByLabel('提前准备').fill('30');
    expect(await late.innerText()).toContain('结束时刻（次日）');
    await capture('regular-' + width);
    await button('预览变动').click();
    await button('确认保存').waitFor();
    expect(commands[0]).toMatchObject({action:'save', schedule:{
      title:'书店兼职', category:'work', timezone:ZONE, date_start:DAY, date_end:'2027-04-30',
      slots:[
        {title:'上午', weekdays:[0,1,2,3,4], start_minute:540, end_minute:720, cycle_days:[], parity:'all'},
        {title:'夜班', weekdays:[1,2], start_minute:1320, end_minute:360, location:'南门', preparation_minutes:30},
      ],
    }});
    const ids = new Set(commands[0]?.schedule?.slots.map(item => item.id));
    expect(ids.size).toBe(2);
    await button('确认保存').click();
    await page.getByText('已保存常规安排').waitFor();
    expect(commands[1]).toEqual({...commands[0], preview_token:'preview-1'});
  }, TIMEOUT);
}

it('教学周保留原时段编号，轮班校验周期并跟随生效日，折叠后保留编辑', async () => {
  const {commands} = await open(375);
  await button('编辑规律').click();
  expect(await page.getByLabel('当地时区').getAttribute('readonly')).not.toBeNull();
  expect(await page.getByLabel('开课规律').inputValue()).toBe('odd');
  await page.getByLabel('开课规律').selectOption('even');
  await page.getByLabel('结束教学周').fill('16');
  await page.getByLabel('第一教学周的周一').fill(DAY);
  await button('预览变动').click();
  await page.getByText('请用第一教学周的周一作为起点。').waitFor();
  expect(commands).toHaveLength(0);
  await page.getByLabel('第一教学周的周一').fill('2027-03-01');
  await capture('term-375');
  await button('预览变动').click();
  await button('确认保存').waitFor();
  expect(commands[0]).toMatchObject({action:'save', revision:2, schedule_id:'school', schedule:{
    week_start:'2027-03-01', source:'春季校历', slots:[{id:'lab', parity:'even', week_from:1, week_to:16,
      location:'东楼', preparation_minutes:20, weekdays:[1,3]}],
  }});
  await button('取消').click();
  await button('＋ 常规安排').click();
  await page.getByLabel('常规安排名称').fill('轮班');
  await page.getByLabel('重复方式').selectOption('cycle');
  await page.getByLabel('生效日期').fill('2027-03-06');
  await page.getByLabel('最后一天').fill('2027-05-31');
  await page.getByLabel('每轮天数').fill('4');
  await page.getByLabel('周期内的第几天').fill('1，5');
  await button('预览变动').click();
  await page.getByText(/请填写周期内第 1 到第 4 天/).waitFor();
  expect(commands).toHaveLength(1);
  await page.getByLabel('周期内的第几天').fill('2，1，2');
  await page.getByText('月历与固定日程', {exact:true}).click();
  await page.getByText('月历与固定日程', {exact:true}).click();
  await capture('cycle-375');
  await button('预览变动').click();
  await button('确认保存').waitFor();
  expect(commands[1]?.schedule).toMatchObject({date_start:'2027-03-06', cycle_start:'2027-03-06',
    cycle_length:4, week_start:null, slots:[{weekdays:[], cycle_days:[1,2], title:'轮班'}]});
}, TIMEOUT);

it('统一放假可以暂停教学周，个人半天假按选定时段扣除，借课和临时增加分开', async () => {
  const {commands} = await open(375);
  await button('调班、调课或休假').click();
  const adjust = page.getByLabel('调整方式');
  const slot = page.getByLabel('影响时段');
  const reason = page.getByLabel('调整依据');
  const preview = async () => {
    await button('预览变动').click();
    await button('确认保存').waitFor();
    await button('返回修改').click();
    return commands.at(-1)?.adjustment;
  };
  await page.getByLabel('结束日期').fill('2027-03-08');
  await page.getByLabel('假期内暂停教学周计数').check();
  await reason.fill('春假');
  await page.getByLabel('通知编号').fill('春季第 1 号通知');
  expect(await preview()).toEqual({action:'holiday', date_start:DAY, date_end:'2027-03-08',
    scope:'organization', source:'春假', pause_cycle:true, notice_id:'春季第 1 号通知'});
  await slot.selectOption('lab');
  expect(await page.getByLabel('假期内暂停教学周计数').count()).toBe(0);

  await adjust.selectOption('leave');
  await reason.fill('上午已获批');
  await page.getByLabel('通知编号').fill('');
  await page.getByLabel('只请部分时段').check();
  await page.getByLabel('开始时刻').fill('08:00');
  await page.getByLabel('结束时刻').fill('12:00');
  await slot.selectOption('lab');
  await capture('leave-375');
  expect(await preview()).toEqual({action:'leave', date_start:DAY, date_end:DAY, slot_id:'lab',
    scope:'personal', source:'上午已获批', start_minute:480, end_minute:720});

  await adjust.selectOption('borrow');
  await reason.fill('周六补周二的课');
  await page.getByLabel('原课表或班表日期').fill(DAY);
  await page.getByLabel('目标日期').fill('2027-03-06');
  await page.getByLabel('替换目标日').check();
  expect(await preview()).toEqual({action:'borrow', date_start:DAY, date_end:DAY, target_day:'2027-03-06',
    scope:'organization', source:'周六补周二的课', replace_target:true});

  await adjust.selectOption('add');
  await page.getByLabel('临时安排名称').fill('校外实践');
  await reason.fill('实践周通知');
  await page.getByLabel('开始时刻').fill('18:30');
  await page.getByLabel('结束时刻').fill('00:00');
  expect(await preview()).toEqual({action:'add', date_start:DAY, date_end:DAY, title:'校外实践',
    scope:'organization', source:'实践周通知', start_minute:1110, end_minute:1440, preparation_minutes:0});
}, TIMEOUT);

it('修改已调动的课程按实际日期和实例，撤销同时恢复两天，过期预览须重读', async () => {
  const {commands, failures} = await open(1440, false, transferred);
  await button(NEXT).click();
  const selected = await page.locator('.cal-selected').innerText();
  expect(selected).toContain('调动通知');
  expect(selected.match(new RegExp(DAY, 'g'))).toHaveLength(1);
  expect(selected.match(/春季课表/g)).toHaveLength(1);
  await button('调整这一次').click();
  expect(await page.locator('.cal-editor').innerText()).toContain(moved.explanation);
  expect(await page.getByLabel('调整方式').locator('option').allTextContents()).toEqual(['修改本次安排', '跳过本次']);
  await page.getByLabel('改地点').check();
  await page.getByLabel('地点', {exact:true}).fill('');
  await page.getByLabel('改准备时长').check();
  await page.getByLabel('提前准备').fill('0');
  await page.getByLabel('调整依据').fill('改成线上课');
  await button('预览变动').click();
  await button('确认保存').waitFor();
  expect(commands[0]?.adjustment).toEqual({action:'override', date_start:NEXT, date_end:NEXT,
    occurrence_id:moved.id, scope:'organization', source:'改成线上课', location:'', preparation_minutes:0});
  await button('返回修改').click();
  await page.getByLabel('调整方式').selectOption('skip');
  await page.getByLabel('调整依据').fill('取消课程');
  await button('预览变动').click();
  await button('确认保存').waitFor();
  expect(commands[1]?.adjustment).toEqual({action:'skip', date_start:NEXT, date_end:NEXT,
    occurrence_id:moved.id, scope:'organization', source:'取消课程'});
  await button('取消').click();
  await button('撤销这次调整').click();
  await button('预览变动').click();
  await button('确认撤销').waitFor();
  expect(commands[2]).toMatchObject({action:'restore', schedule_id:school.id, revision:2, adjustment_id:'transfer'});
  expect(await page.locator('.cal-review-days').innerText()).toMatch(/原日[\s\S]+目标日/);
  failures.push(409);
  await button('确认撤销').click();
  await page.getByText('课表已更新').waitFor();
  expect(await button('确认撤销').isDisabled()).toBe(true);
  await button('重新读取月历').click();
  await button('撤销这次调整').waitFor();
  expect(commands).toHaveLength(4);
}, TIMEOUT);

it('同一课表当天还有其他课时，单独标明调入的那一节来自哪天', async () => {
  const regular: CalendarEntry = {...call, title:'常规课', kind:'weekly', schedule_id:school.id, slot_id:'art'};
  await open(375, false, {...transferred, entries:[moved, regular]});
  await button(NEXT).click();
  const rows = page.locator('.cal-selected li');
  expect(await rows.filter({hasText:moved.title}).innerText()).toContain(moved.explanation);
  expect(await rows.filter({hasText:regular.title}).innerText()).not.toContain(DAY);
}, TIMEOUT);

it('通知重复时预览提供已处理回执，停用另需一次确认', async () => {
  const {commands} = await open(1440);
  await page.route('**/v1/life/calendar/schedules/preview', route => route.fulfill({
    json:{preview_token:'old', replayed:true, days:[], truncated:false, timezone:ZONE},
  }), {times:1});
  await button('调班、调课或休假').click();
  await page.getByLabel('调整依据').fill('春假');
  await page.getByLabel('通知编号').fill('第 1 号通知');
  await button('预览变动').click();
  await page.getByText('这份通知已处理，不会重复调整。').waitFor();
  expect(await button('确认保存').count()).toBe(0);
  await button('返回月历').click();
  expect(commands).toEqual([]);
  await page.getByText(/查看 1 个时段/).click();
  await button('停用这份安排').click();
  await button('预览变动').click();
  await button('确认停用').waitFor();
  expect(commands[0]).toMatchObject({action:'cancel', schedule_id:school.id, revision:2});
  await button('确认停用').click();
  await page.getByText('已停用常规安排').waitFor();
  expect(commands[1]).toEqual({...commands[0], preview_token:'preview-1'});
}, TIMEOUT);

it('准备建议来自当日日历，跨月浏览不覆盖今天，时点到达不冒充实际行动', async () => {
  const {reads} = await open(1440);
  const next = page.getByTestId('life-next');
  expect(await next.innerText()).toContain('建议 08:40 开始准备');
  expect(await page.getByTestId('life-now-headline').innerText()).not.toMatch(/摄影实验|准备/);
  await button('下月').click();
  await button('2027-04-01').waitFor();
  expect(await next.innerText()).toContain('摄影实验');
  await page.getByRole('button', {name:/查看月历/}).click();
  await button(DAY).waitFor();
  expect(await button(DAY).getAttribute('aria-pressed')).toBe('true');
  expect(reads).toContain('2027-04');
}, TIMEOUT);

it('保留老版每周改时和恢复，弹性计划不收起止时刻，约定与提醒分开', async () => {
  const legacy = {...lesson, schedule_id:null, slot_id:null, start_minute:540, end_minute:630, weekday:1};
  const {writes, commands} = await open(1440, false, {...calendar, schedules:undefined,
    entries:[legacy], rules:[legacy], skipped:{[legacy.id]:[NEXT]}});
  expect(await button('＋ 常规安排').count()).toBe(0);
  await button('仅本次改时').click();
  await page.getByLabel('开始时刻').fill('09:15');
  await button('保存').click();
  await page.getByText('已修改本次时段').waitFor();
  expect(writes[0]).toEqual({action:'override', revision:2, start_minute:555, end_minute:630});
  await button('恢复 ' + NEXT).click();
  await page.getByText('已恢复原时段').waitFor();
  expect(writes[1]).toEqual({action:'restore', revision:2});
  await button('＋ 日历安排').click();
  await page.getByLabel('一句话预览').fill('后天买书');
  await button('解析日期').click();
  expect(await page.getByLabel('起始日期').inputValue()).toBe('2027-03-04');
  expect(await page.getByLabel('开始时刻').count()).toBe(0);
  await page.getByLabel('计划时长').fill('30');
  await button('保存').click();
  await page.getByText('已保存安排').waitFor();
  expect(writes[2]).toMatchObject({kind:'intent', title:'买书', date_start:'2027-03-04', date_end:'2027-03-04', duration_minutes:30});
  await button('＋ 日历安排').click();
  await page.locator('.cal-editor select').first().selectOption('appointment');
  await page.getByText(/需要到点发消息/).waitFor();
  await page.getByLabel('安排名称').fill('练习拍照');
  await page.getByLabel('开始时刻').fill('16:00');
  await button('保存').click();
  await page.getByText('已保存安排').waitFor();
  expect(writes[3]).toMatchObject({kind:'appointment', title:'练习拍照', start_minute:960, end_minute:1020});
  expect(commands).toEqual([]);
}, TIMEOUT);

it('整日交换和替换互斥，指定一节后可边调班边改时', async () => {
  const {commands} = await open(375);
  await button('调班、调课或休假').click();
  await page.getByLabel('调整方式').selectOption('move');
  await page.getByLabel('目标日期').fill('2027-03-04');
  await page.getByLabel('调整依据').fill('调班通知');
  const exchange = page.getByLabel('交换两天的常规安排');
  await page.getByLabel('替换目标日').check();
  await exchange.check();
  expect(await page.getByLabel('替换目标日').isChecked()).toBe(false);
  await button('预览变动').click();
  await page.getByText(/两日互换/).waitFor();
  expect(commands[0]?.adjustment).toEqual({action:'move', scope:'organization', source:'调班通知',
    date_start:DAY, date_end:DAY, target_day:'2027-03-04', exchange:true, replace_target:false});
  await button('返回修改').click();
  await page.getByLabel('影响时段').selectOption('lab');
  expect(await exchange.count()).toBe(0);
  await page.getByLabel('改时间').check();
  await page.getByLabel('开始时刻').fill('08:00');
  await page.getByLabel('改名称').check();
  await page.getByLabel('本次名称').fill('冲洗照片');
  await button('预览变动').click();
  await button('确认保存').waitFor();
  expect(commands[1]?.adjustment).toEqual({action:'move', scope:'organization', source:'调班通知',
    date_start:DAY, date_end:DAY, target_day:'2027-03-04', slot_id:'lab',
    title:'冲洗照片', start_minute:480, end_minute:630, replace_target:false});
}, TIMEOUT);

it('同一学期中每周课程和周期值班并存，改名称时完整保留两种规律', async () => {
  const mixed: CalendarSchedule = {...school, cycle_start:'2027-03-01', cycle_length:4,
    slots:[...school.slots, {id:'shift', title:'值班', start_minute:420, end_minute:480,
      weekdays:[], cycle_days:[1,2], parity:'even', week_from:3, week_to:12,
      preparation_minutes:10, location:null}]};
  const {commands} = await open(1440, false, {...calendar, schedules:[mixed]});
  await button('编辑规律').click();
  await page.getByLabel('常规安排名称').fill('校内安排');
  await button('预览变动').click();
  await button('确认保存').waitFor();
  expect(commands[0]?.schedule).toMatchObject({
    title:'校内安排', week_start:school.week_start, cycle_start:mixed.cycle_start,
    cycle_length:mixed.cycle_length, slots:mixed.slots,
  });
}, TIMEOUT);

it('查看过去日期时，单日和日期范围意向只显示填写过的计划时长', async () => {
  const prior = '2027-03-01';
  const single: CalendarEntry = {
    ...call, kind:'intent', id:'single', title:'整理相册', date_start:prior, date_end:prior,
    start_at:null, end_at:null, start_minute:null, end_minute:null, duration_minutes:35, display_dates:[prior],
  };
  await open(375, false, {...calendar, entries:[
    lesson, single,
    {...single, id:'untimed', title:'选照片', duration_minutes:null},
    {...single, id:'range', title:'挑画框', date_start:'2027-02-28', duration_minutes:25},
  ]});
  await button(prior).click();
  const entries = page.locator('.cal-selected .cal-entry');
  expect(await entries.filter({hasText:'整理相册'}).innerText()).toContain('计划 35 分钟');
  const untimed = entries.filter({hasText:'选照片'});
  expect(await untimed.count()).toBe(1);
  expect(await untimed.locator('time').count()).toBe(0);
  const range = page.locator('.cal-row').filter({hasText:'挑画框'});
  expect(await range.innerText()).toContain('计划 25 分钟');
  expect((await page.locator('.cal-selected').innerText()) + await range.innerText())
    .not.toMatch(/预计|已完成|\d\d:\d\d/);
  await capture('past-intent-375');
}, TIMEOUT);
