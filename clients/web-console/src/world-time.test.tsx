// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { LifeNowPage } from './components/LifeNowPage';

const day = '2030-04-08';
const previous = '2030-04-07';
const tomorrow = '2030-04-09';
const iso = (date: string, time: string) => date + 'T' + time + ':00+08:00';
const asleep = iso(previous, '23:27');
const plannedEnd = iso(day, '08:00');
const woke = iso(day, '06:20');
const episode = {
  id:'n', kind:'sleep', at:asleep, movement:'闭眼', segment:'night', outcome:'done', interrupted:false, until:plannedEnd,
};
const voice = {
  id:'v', kind:'voice', at:iso(day,'05:00'), movement:'哼唱', segment:'song', activity:'vocal',
  outcome:'done', interrupted:false,
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  window.history.replaceState(null, '', '/');
});

function setup(time = woke) {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(time));
  window.history.replaceState(null, '', '/world');
  const reads: string[] = [];
  const state = {
    today:day, rest:'sleeping', activity:'', hasVoice:false, generation:1, fail:false, calls:0,
    defer:null as ((value: Response) => Promise<Response>) | null,
    blockWrite:null as Promise<void> | null,
    beforeBody:null as Promise<void> | null, beforeTimeline:null as Promise<void> | null,
    bodyReads:0, versions:true, noScene:false,
    controls:false, loseWriteReply:false, unavailable:false, forbidden:false, fallback:'', writes:0,
  };
  function timeline(date: string) {
    const prev = date === previous;
    const start = iso(date, '00:00');
    const end = iso(prev ? day : date === day ? tomorrow : '2030-04-10', '00:00');
    const sleep = state.rest === 'sleeping';
    const until = sleep ? null : woke;
    const song = !prev && !!state.activity;
    const first = song ? iso(day, '05:00') : prev ? iso(previous,'23:00') : start;
    const last = song ? iso(day, '06:21') : prev ? end : plannedEnd;
    const working = state.activity === 'simulating';
    const segments = [{
      segment_id:song ? 'song' : 'night', anchor_kind:song ? '' : 'sleep', source:song ? 'model' : 'routine',
      title:song ? '练声' : '预计休息', start_at:first, end_at:last, display_start_at:first, display_end_at:last,
      is_leaf:true, layer:'block', plan_day:date, status:'current',
      rest_periods:state.rest ? [{kind:'sleep', started_at:asleep, ended_at:until,
        valid_until:sleep ? plannedEnd : null, interrupted:!sleep}] : [],
    }];
    const facts = song ? [{
      activity_id:'vocal', kind:'music', schedule_segment_id:'song', origin:'simulated',
      state:working ? 'running' : 'completed', schedule_outcome:state.activity,
      started_at:first, ended_at:working ? null : last, scene_valid_until:working && !state.noScene ? iso(day, '06:21') : null,
      evidence_kind:state.activity === 'simulated' ? 'simulated_outcome' : 'clock_only',
    }] : [];
    return {display_date:date, display_timezone:'Asia/Shanghai', actor_timezone:'Asia/Shanghai',
      display_window_start_at:start, display_window_end_at:end, plan_day:date, revision:1,
      body_generation:state.versions ? state.generation : undefined,
      state:'ready', plan_state:'ready', segments, facts, intents:[], hidden_segment_count:0,
      hidden_fact_count:0, hidden_intent_count:0, superseded_segment_count:0, has_private_content:false};
  }
  vi.stubGlobal('fetch', vi.fn(async (input: string, init: RequestInit = {}) => {
    const {pathname, searchParams} = new URL(input, window.location.href);
    const reply = (value: unknown) => new Response(JSON.stringify(value),{headers:{'Content-Type':'application/json'}});
    if (pathname === '/v1/life/body') {
      if (init.method === 'POST') {
        state.writes++;
        if (state.blockWrite) await state.blockWrite;
        const action = JSON.parse(String(init.body));
        if (action.action === 'interrupt') state.rest = 'interrupted';
        if (action.action === 'withdraw' && action.event === 'n') state.rest = '';
        if (action.action === 'withdraw' && action.event === 'v') {
          state.activity = 'unverified';
          state.hasVoice = false;
        }
        state.generation++;
        if (state.loseWriteReply) throw new TypeError('Connection closed');
      } else {
        state.bodyReads++;
        if (state.beforeBody) await state.beforeBody;
      }
      const sleep = state.rest === 'sleeping';
      return reply({profile:{}, generation:state.generation, mode:sleep ? 'sleep':'awake', energy:30,
        since:sleep ? asleep : null, until:sleep ? plannedEnd : null, water:null, satiety:null,
        events:state.rest ? [{...episode, interrupted:!sleep, until:sleep ? plannedEnd : woke}]
          : state.hasVoice ? [voice] : []});
    }
    if (pathname === '/v1/life/timeline') {
      const date = searchParams.get('date') || state.today;
      reads.push(date);
      if (state.beforeTimeline) await state.beforeTimeline;
      if (state.forbidden) return new Response('{}',{status:403});
      if (state.fail) return new Response('{}',{status:503});
      if (state.unavailable) return reply({...timeline(date), state:'unavailable', revision:0, segments:[], facts:[]});
      const result = reply(timeline(date));
      return state.defer ? state.defer(result) : result;
    }
    if (pathname === '/v1/life/calendar' && init.method === 'POST') return reply({id:'new'});
    if (pathname === '/v1/life/calendar') return reply({
      month:'2030-04-01', display_today:state.today, actor_today:state.today,
      display_timezone:'Asia/Shanghai', actor_timezone:'Asia/Shanghai', rules:[], entries:[], plan_states:{}, skipped:{},
    });
    if (pathname === '/v1/activity') return reply({current:state.fallback ? {
      activity_id:state.fallback, kind:'reading', state:'running', origin:'simulated', schedule_outcome:'simulating',
      started_at:iso(day,'05:00'), ended_at:null,
    } : null, history:[]});
    if (pathname === '/v1/life/agenda-controls' && state.controls) return reply({
      opportunities:[], editable_segments:[{
        id:'evening', title:'晚餐', revision:1, source:'model', start:iso(day,'18:00'), end:iso(day,'18:30'),
      }],
    });
    if (pathname === '/v1/proactive') {
      state.calls++;
      return reply({pending:[], gate:true, gate_reasons:[], share_pause:{paused:false}, recent:[]});
    }
    if (pathname === '/v1/relationship/preferences') return reply({preferences:[], share_pause:{paused:false}});
    return new Response('{}',{status:403});
  }));
  return {state, reads};
}

const advance = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
async function open() {
  render(<LifeNowPage onBack={() => {}} practiceOwner />);
  await advance();
}
async function click(text: string | RegExp) {
  fireEvent.click(screen.getByText(text));
  await advance();
}
const headline = () => screen.getByTestId('life-now-headline').textContent;
const todayText = () => document.querySelector('.life-today')?.textContent;
const track = () => document.querySelector('[data-testid="life-full-schedule"]')?.textContent;
const other = () => document.querySelector('.life-calendar [data-testid="life-timeline"]')?.textContent;
async function calendar() {
  await click(/月历与固定日程/);
  const panel = screen.getByText(/月历与固定日程/).closest('details')!;
  fireEvent(panel, new Event('toggle'));
  await advance();
}

it('唤醒后重读失败时立即收起失效记录，下次身体复查能恢复中断时刻', async () => {
  const {state} = setup();
  await open();
  await click('模拟身体与感受');
  expect(headline()).toBe('正在睡觉');
  state.fail = true;
  await click('唤醒');
  expect(headline()).not.toBe('正在睡觉');
  expect(document.body.textContent).not.toContain('正在睡觉');
  state.fail = false;
  await advance(60_001);
  expect(todayText()).toContain('睡眠已中断');
  expect(track()).toContain('06:20');
  expect(state.calls).toBe(1);
});

it('昨天的时间轴和今天同时反映跨夜唤醒及撤回，保留已选日期', async () => {
  setup();
  await open();
  await calendar();
  fireEvent.click(screen.getByRole('button',{name:previous}));
  await click('查看当天时间轴');
  expect(other()).toContain('正在睡觉');
  await click('模拟身体与感受');
  await click('唤醒');
  expect(todayText()).toContain('睡眠已中断');
  expect(other()).toContain('睡眠已中断');
  await click(/闭眼/);
  await click('撤回记录');
  await click('确认撤回这次记录');
  expect(other()).toContain('暂无休息记录');
  expect(todayText()).not.toContain('睡眠已中断');
});

it('撤回非睡眠动作后不沿用模拟完成凭据', async () => {
  const {state} = setup(iso(day,'06:35'));
  state.rest = '';
  state.hasVoice = true;
  state.activity = 'simulated';
  await open();
  expect(todayText()).toContain('模拟活动已结束');
  await click('模拟身体与感受');
  await click(/哼唱/);
  await click('撤回记录');
  await click('确认撤回这次记录');
  expect(todayText()).toContain('进度待核实');
  expect(track()).not.toContain('模拟活动已结束');
});

it('普通活动跨过结束和情景边界时读取真实结果，同一时刻读一次', async () => {
  const {state, reads} = setup();
  state.rest = '';
  state.activity = 'simulating';
  await open();
  expect(todayText()).toContain('进行中');
  state.activity = 'simulated';
  await advance(60_010);
  expect(todayText()).toContain('模拟活动已结束');
  expect(reads).toEqual([day,day]);
  expect(state.calls).toBe(1);
});

it('跨日后同月同版本的月历也跟随新的今天', async () => {
  const {state} = setup(iso(day,'23:59'));
  state.rest = '';
  await open();
  await calendar();
  const marked = () => document.querySelector('.life-calendar__grid [aria-current="date"]')?.getAttribute('aria-label');
  expect(marked()).toBe(day);
  state.today = tomorrow;
  await advance(60_010);
  expect(marked()).toBe(tomorrow);
});

it('重新可见时复核日程，迟到的旧响应无法盖过后来的唤醒', async () => {
  const {state, reads} = setup();
  await open();
  let release: (() => void) | undefined;
  state.defer = result => new Promise(done => { release = () => done(result); });
  fireEvent(document,new Event('visibilitychange'));
  await advance();
  expect(reads).toHaveLength(2);
  state.defer = null;
  await click('模拟身体与感受');
  await click('唤醒');
  expect(todayText()).toContain('睡眠已中断');
  release!();
  await advance();
  expect(todayText()).toContain('睡眠已中断');
  expect(headline()).not.toBe('正在睡觉');
});

it('唤醒请求尚未完成时，定时读取不能丢掉成功回执', async () => {
  const {state} = setup();
  await open();
  await click('模拟身体与感受');
  let finish!: () => void;
  state.blockWrite = new Promise<void>(resolve => { finish = resolve; });
  await click('唤醒');
  await advance(60_001);
  finish();
  await advance();
  expect(todayText()).toContain('睡眠已中断');
  expect(headline()).not.toBe('正在睡觉');
});

it('身体记录更新时保留完整安排的展开位置和未保存标题', async () => {
  const {state} = setup();
  state.controls = true;
  await open();
  await click('看看完整安排');
  await click('纠正标题');
  const title = () => screen.getByLabelText('正确标题') as HTMLInputElement;
  fireEvent.change(title(), {target:{value:'新鲜番茄炖汤'}});
  await click('模拟身体与感受');
  await click('唤醒');
  expect(todayText()).toContain('睡眠已中断');
  expect((screen.getByTestId('life-full-schedule') as HTMLDetailsElement).open).toBe(true);
  expect(title().value).toBe('新鲜番茄炖汤');
});

it('唤醒请求丢失响应时按时间轴核对，不重复发起唤醒', async () => {
  const {state} = setup();
  await open();
  await click('模拟身体与感受');
  state.loseWriteReply = true;
  await click('唤醒');
  expect(todayText()).toContain('睡眠已中断');
  expect(headline()).not.toBe('正在睡觉');
  expect(state.generation).toBe(2);
});

it('另一页撤回后回到前台，未保存标题保留，昨天不复用已撤回记录', async () => {
  const {state} = setup();
  state.controls = true;
  await open();
  await calendar();
  fireEvent.click(screen.getByRole('button',{name:previous}));
  await click('查看当天时间轴');
  expect(other()).toContain('正在睡觉');
  fireEvent.click(document.querySelector('.life-calendar [data-edit-id] button')!);
  const title = () => screen.getByLabelText('正确标题') as HTMLInputElement;
  fireEvent.change(title(),{target:{value:'准备旧相册'}});
  state.rest = '';
  state.generation++;
  fireEvent(document, new Event('visibilitychange'));
  await advance();
  expect(other()).toContain('暂无休息记录');
  expect(title().value).toBe('准备旧相册');
});

it('返回世界时读不到当前安排，不再展示上次的睡眠和完整日程入口', async () => {
  const {state} = setup();
  await open();
  expect(headline()).toBe('正在睡觉');
  fireEvent.click(screen.getByRole('tab',{name:'生活节奏'}));
  await advance();
  state.rest = '';
  state.fail = true;
  fireEvent.click(screen.getByRole('tab',{name:'此刻与日程'}));
  await advance();
  expect(headline()).toBe('暂时无法确认当前活动');
  expect(screen.queryByTestId('life-full-schedule')).toBeNull();
});

it.each([false,true])('提交唤醒时切走并返回，写入结算后主动核对且只提交一次（回执丢失 %s）', async lost => {
  const {state} = setup();
  await open();
  await click('模拟身体与感受');
  let finish!: () => void;
  state.loseWriteReply = lost;
  state.blockWrite = new Promise<void>(resolve => { finish = resolve; });
  await click('唤醒');
  for (const name of ['生活节奏','此刻与日程']) {
    fireEvent.click(screen.getByRole('tab',{name}));
    await advance();
  }
  finish();
  await advance();
  expect(state.writes).toBe(1);
  expect(todayText()).toContain('睡眠已中断');
  expect(track()).toContain('06:20');
  expect(headline()).not.toBe('正在睡觉');
});

it('首次读取跨午夜后主动核对新的一天，不把昨天当作今天', async () => {
  const {state,reads} = setup(iso(day,'23:59'));
  state.rest = '';
  let release!: () => void;
  state.defer = result => new Promise(resolve => { release = () => resolve(result); });
  await open();
  state.today = tomorrow;
  let fresh!: () => void;
  state.defer = result => new Promise(resolve => { fresh = () => resolve(result); });
  await advance(60_010);
  release();
  await advance();
  expect(reads).toEqual([day,tomorrow]);
  expect(todayText() ?? '').not.toContain('4月8日');
  state.defer = null;
  fresh();
  await advance();
  expect(todayText()).toContain('4月9日');
  await calendar();
  expect(document.querySelector('.life-calendar__grid [aria-current="date"]')?.getAttribute('aria-label')).toBe(tomorrow);
});

it('首次读取跨活动结束边界，按后来记录更新一次', async () => {
  const {state,reads} = setup();
  state.rest = '';
  state.activity = 'simulating';
  let release!: () => void;
  state.defer = result => new Promise(resolve => { release = () => resolve(result); });
  await open();
  state.activity = 'simulated';
  state.defer = null;
  await advance(60_010);
  release();
  await advance();
  expect(reads).toEqual([day,day]);
  expect(todayText()).toContain('模拟活动已结束');
});

it('月历保存后的响应晚到，不覆盖较新的活动进展', async () => {
  const {state,reads} = setup();
  state.rest = '';
  state.activity = 'simulating';
  await open();
  await calendar();
  await click('＋ 日历安排');
  const field = screen.getByLabelText('安排名称');
  fireEvent.change(field,{target:{value:'收拾窗台'}});
  let release!: () => void;
  state.defer = result => new Promise(resolve => { release = () => resolve(result); });
  fireEvent.submit(field.closest('form')!);
  await advance();
  expect(reads).toHaveLength(2);
  state.defer = null;
  state.activity = 'simulated';
  await advance(60_010);
  expect(todayText()).toContain('模拟活动已结束');
  release();
  await advance();
  expect(todayText()).toContain('模拟活动已结束');
  expect(reads).toHaveLength(3);
});

it('服务暂不可用的成功响应保留草稿，在下一轮核对后恢复记录', async () => {
  const {state} = setup();
  state.controls = true;
  await open();
  await click('看看完整安排');
  await click('纠正标题');
  const title = () => screen.queryByLabelText('正确标题') as HTMLInputElement | null;
  fireEvent.change(title()!,{target:{value:'准备旧相册'}});
  state.unavailable = true;
  await click('模拟身体与感受');
  await click('唤醒');
  expect(headline()).toBe('暂时无法确认当前活动');
  expect(track()).not.toContain('正在睡觉');
  expect(title()?.value).toBe('准备旧相册');
  state.unavailable = false;
  await advance(60_001);
  expect(todayText()).toContain('睡眠已中断');
  expect(title()?.value).toBe('准备旧相册');
});

it.each(['vocal','another'])('时间轴到期且重读失败，核对备用活动 %s 是否就是过期记录', async id => {
  const {state} = setup();
  state.rest = '';
  state.activity = 'simulating';
  state.fallback = id;
  await open();
  expect(todayText()).toContain('进行中');
  state.fail = true;
  await advance(60_010);
  expect(headline()).toBe(id === 'vocal' ? '暂时无法确认当前活动' : '正在读书');
});

it.each(['vocal','another'])('已经读到失效情景，下一次读取失败时核对活动 %s', async id => {
  const {state} = setup();
  state.rest = '';
  state.activity = 'simulating';
  state.fallback = id;
  await open();
  expect(todayText()).toContain('进行中');
  state.noScene = true;
  await advance(60_010);
  expect(todayText()).not.toContain('进行中');
  state.fail = true;
  fireEvent(document, new Event('visibilitychange'));
  await advance();
  expect(headline()).toBe(id === 'vocal' ? '暂时无法确认当前活动' : '正在读书');
});

it.each(['interrupted',''])('另一个页面在首次读取身体前唤醒或撤回（%s），重读较早的日程', async rest => {
  const {state, reads} = setup();
  let release!: () => void;
  state.beforeBody = new Promise(resolve => { release = resolve; });
  await open();
  expect(todayText()).toContain('正在睡觉');
  state.rest = rest;
  state.generation++;
  release();
  await advance();
  expect(headline()).not.toContain('正在睡觉');
  expect(todayText()).toContain(rest ? '睡眠已中断' : '暂无休息记录');
  expect(track()).not.toContain('正在睡觉');
  expect(reads).toHaveLength(2);
  await advance(60_001);
  expect(reads).toHaveLength(2);
  expect(state.writes).toBe(0);
});

it('另一个页面在首次读取时间轴前唤醒，重新核对先到的身体记录', async () => {
  const {state, reads} = setup();
  let release!: () => void;
  state.beforeTimeline = new Promise(resolve => { release = resolve; });
  await open();
  state.rest = 'interrupted';
  state.generation++;
  release();
  await advance();
  expect(todayText()).toContain('睡眠已中断');
  expect(headline()).not.toContain('正在睡觉');
  await click('模拟身体与感受');
  expect(screen.queryByText('唤醒')).toBeNull();
  expect(state.bodyReads).toBe(2);
  expect(reads).toHaveLength(1);
  expect(state.writes).toBe(0);
});

it('缺少新版本号的页面仍能通过身体回执核实中断', async () => {
  const {state, reads} = setup();
  state.versions = false;
  await open();
  await click('模拟身体与感受');
  await click('唤醒');
  expect(todayText()).toContain('睡眠已中断');
  expect(reads).toHaveLength(2);
  expect(state.writes).toBe(1);
});

it.each(['fail','unavailable'] as const)('跨夜记录复核遇到 %s 时收起旧结论，保留选定日期和输入', async cause => {
  const {state} = setup();
  state.controls = true;
  await open();
  await calendar();
  fireEvent.click(screen.getByRole('button',{name:previous}));
  await click('查看当天时间轴');
  fireEvent.click(document.querySelector('.life-calendar [data-edit-id] button')!);
  const title = () => screen.queryByLabelText('正确标题') as HTMLInputElement | null;
  fireEvent.change(title()!,{target:{value:'新鲜番茄炖汤'}});
  state[cause] = true;
  await click('模拟身体与感受');
  await click('唤醒');
  expect(other()).toBeUndefined();
  expect(title()?.value).toBe('新鲜番茄炖汤');
  state[cause] = false;
  await click('重新读取这一天');
  expect(other()).toContain('睡眠已中断');
  expect(title()?.value).toBe('新鲜番茄炖汤');
  expect(screen.getByRole('button',{name:previous}).getAttribute('aria-pressed')).toBe('true');
});

it('唤醒回执在离开后到达，不在别的分区发起读取，返回后再核实', async () => {
  const {state,reads} = setup();
  await open();
  await click('模拟身体与感受');
  let finish!: () => void;
  state.blockWrite = new Promise<void>(resolve => { finish = resolve; });
  await click('唤醒');
  fireEvent.click(screen.getByRole('tab',{name:'生活节奏'}));
  await advance();
  finish();
  await advance();
  expect(reads).toEqual([day]);
  fireEvent.click(screen.getByRole('tab',{name:'此刻与日程'}));
  await advance();
  expect(todayText()).toContain('睡眠已中断');
  expect(state.writes).toBe(1);
});

it('月历查昨天时跨过今早的睡眠截止，同步读回已结束记录', async () => {
  const {state,reads} = setup(iso(day,'07:59'));
  await open();
  await calendar();
  fireEvent.click(screen.getByRole('button',{name:previous}));
  let release!: () => void;
  state.defer = result => new Promise(resolve => { release = () => resolve(result); });
  await click('查看当天时间轴');
  state.defer = null;
  state.rest = 'interrupted';
  state.generation++;
  await advance(60_010);
  release();
  await advance();
  expect(other()).toContain('睡眠已中断');
  expect(reads.filter(d => d === previous)).toHaveLength(2);
  expect(todayText()).toContain('睡眠已中断');
});

it('失去时间轴权限时丢弃原页面的私人内容与编辑框', async () => {
  const {state} = setup();
  state.controls = true;
  await open();
  await calendar();
  fireEvent.click(screen.getByRole('button',{name:previous}));
  await click('查看当天时间轴');
  fireEvent.click(document.querySelector('.life-calendar [data-edit-id] button')!);
  expect(screen.queryByLabelText('正确标题')).not.toBeNull();
  state.forbidden = true;
  fireEvent(document,new Event('visibilitychange'));
  await advance();
  expect(screen.queryByLabelText('正确标题')).toBeNull();
  expect(other()).toBeUndefined();
  expect(track()).toBeUndefined();
});
