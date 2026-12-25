// @vitest-environment jsdom
import { Profiler } from 'react';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { SystemWorkspace } from './components/SystemWorkspace';

const owner = { id: 'demo', username: 'demo', role: 'owner', subject_id: 'demo', display_name: '测试' };
const at = '2026-12-12T06:20:10Z';
const base = '/v1/health/assembly';
const overview = '/v1/maintenance/overview';
const catalog = {
  checked_at: at, observation_minutes: 7, issues: [],
  processes: [
    { id: 'api', evidence: 'serving', observed_at: at, queue_state: null },
    { id: 'worker.main', evidence: 'recent_poll', observed_at: '2026-12-12T06:18:40Z', queue_state: 'stalled' },
    { id: 'worker.media', evidence: 'unobserved', observed_at: null, queue_state: 'idle' },
  ],
  topics: [
    { id: 'schedule.observation-replan', sources: ['periodic', 'outbox'], consumer: 'worker.main', state: 'registered' },
    { id: 'life.plan', sources: ['manual'], consumer: null, state: 'manual_only' },
  ],
  tools: [
    { id: 'clock.now', source: 'default', binding: 'bound', state: 'disabled', expected_processes: ['api', 'worker.main'] },
    { id: 'web.search', source: 'turn', binding: 'conditional', state: 'enabled', expected_processes: ['api', 'worker.main'] },
  ],
  platforms: [
    { id: 'qqbot', sources: ['matrix', 'connector'], binding: 'factory', state: 'unobserved', local_instances: 0, expected_processes: ['api'] },
    { id: 'access', sources: ['connector'], binding: 'settings', state: 'settings_only', local_instances: null, expected_processes: ['api'] },
  ],
  models: [
    { id: 'dialogue.fast', source: 'explicit', state: 'configured', expected_processes: ['api', 'worker'],
      capability: 'chat', fell_back: false, model_id: 'private-model', settings: 'private-setting' },
  ],
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function mount(read: (path: string) => Response | Promise<Response>, role = 'owner', onRender?: () => void) {
  window.history.replaceState(null, '', '/settings/maintenance');
  const fetch = vi.fn(async (path: string, _init: RequestInit) => path === overview ? json({ checks: [] }) : read(path));
  vi.stubGlobal('fetch', fetch);
  const page = <SystemWorkspace user={{ ...owner, role }} view="checks" />;
  const result = render(onRender ? <Profiler id="checks" onRender={onRender}>{page}</Profiler> : page);
  return { ...result, fetch, requests: () => fetch.mock.calls.map(([path, init]) => [init.method ?? 'GET', path]) };
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  window.history.replaceState(null, '', '/');
});

function open(name: string) {
  fireEvent.click(screen.getByRole('button', { name }));
}

it.each(['admin', 'member'])('系统检查对 %s 无入口，也不发起读取', role => {
  const { requests } = mount(() => json(catalog), role);
  expect(screen.getByRole('alert').textContent).toContain('只有所有者');
  expect(screen.queryByText('组件与服务')).toBeNull();
  expect(screen.queryByText('窗口诊断')).toBeNull();
  expect(requests()).toEqual([]);
});

it('只在打开时读取一次，区分近期轮询、队列停滞、未观测与本次响应', async () => {
  const { requests, fetch } = mount(() => json(catalog));
  await screen.findByText(/没有提供检查结果/);
  expect(requests()).toEqual([['GET', overview]]);
  vi.useFakeTimers();
  await act(async () => open('组件与服务'));
  const evidence = screen.getByRole('region', { name: '运行证据' });
  expect(evidence.textContent).toContain('近 7 分钟');
  expect(evidence.textContent).toContain('本次请求已响应');
  expect(evidence.textContent).not.toMatch(/在线|运行中|存活|已完成/);
  const main = within(evidence).getByText('主队列').parentElement!;
  expect(main.textContent).toContain('近期有轮询');
  expect(main.textContent).toContain('队列停滞');
  expect(main.textContent).toContain(new Date('2026-12-12T06:18:40Z').toLocaleString('zh-CN', { hour12: false }));
  expect(within(evidence).getByText('媒体队列').parentElement!.textContent).toContain('未观测到轮询');
  expect(fetch.mock.calls.at(-1)?.[1].cache).toBe('no-store');
  await act(() => vi.advanceTimersByTimeAsync(10 * 60 * 1000));
  expect(requests()).toEqual([['GET', overview], ['GET', base]]);
});

it('展开登记，分清双来源、预期进程、按需装配、停用与仅提供设置', async () => {
  mount(() => json(catalog));
  open('组件与服务');
  for (const title of ['任务主题', '工具', '平台', '模型职责']) {
    const section = (await screen.findByText(title)).closest('details')!;
    expect(section.open).toBe(false);
    fireEvent.click(section.querySelector('summary')!);
    expect(section.open).toBe(true);
  }
  function row(name: string) { return screen.getByText(name).closest('li')!.textContent; }
  expect(row('按观察调整日程')).toContain('周期任务、事务发件箱');
  expect(row('按观察调整日程')).toContain('主队列');
  expect(row('生活规划')).toContain('仅手动');
  expect(row('查看时间')).toContain('已装配');
  expect(row('查看时间')).toContain('已停用');
  expect(row('查找公开资料')).toContain('按需装配');
  expect(row('查找公开资料')).toContain('预期 API、主队列');
  expect(row('QQ 官方机器人')).toContain('本地挂载 0');
  expect(row('接入控制')).toContain('仅提供设置');
  expect(row('接入控制')).not.toContain('本地挂载');
  expect(row('说话模型')).toContain('已配置');
  expect(document.body.textContent).not.toMatch(/private-|在线|已执行/);
});

it('装配失败不能当成空清单，未知状态和原因不回显原始字段', async () => {
  mount(() => json({ ...catalog, topics: [], models: [], issues: [
    { component: 'worker', id: null, code: 'invalid_dispatch' },
    { component: 'tool', id: 'clock.now', code: 'tool_conflict' },
    { component: 'private-component', id: 'private-id', code: 'private-error' },
  ], tools: [
    { ...catalog.tools[0], binding: 'conflict', state: 'unavailable' },
    { ...catalog.tools[1], binding: 'private-binding', state: 'private-state' },
  ] }));
  open('组件与服务');
  expect((await screen.findByText('任务主题')).closest('details')!.textContent).toContain('装配失败');
  expect(screen.getByText('模型职责').closest('details')!.textContent).toContain('暂无登记');
  expect(screen.getByText(/任务派发校验失败/)).toBeTruthy();
  expect(screen.getByText(/工具登记冲突/)).toBeTruthy();
  expect(screen.getByText('查看时间').closest('li')!.textContent).toContain('不可用');
  const unknown = screen.getByText('查找公开资料').closest('li')!;
  expect(unknown.querySelector('small')!.textContent).toContain('未知');
  expect(unknown.querySelector('.sys-tag')!.textContent).toBe('未知');
  expect(document.body.textContent).not.toMatch(/private-|全部正常/);
});

it.each([403, 404, 503, 200])('刷新后拒绝、服务故障或响应缺项均清除上次装配结果 %s', async status => {
  let first = true;
  mount(() => first ? json(catalog) : json({ error: { message: 'private-error' } }, status));
  open('组件与服务');
  await screen.findByText('近期有轮询');
  first = false;
  open('刷新清单');
  const error = await screen.findByRole('alert');
  expect(error.textContent).toMatch(status === 403 ? /权限不足/ : status === 404 ? /没有提供/ : /未能|无法/);
  expect(document.body.textContent).not.toMatch(/近期有轮询|查看时间|private-/);
});

const listPath = '/v1/work-windows';
const choices = [
  { title: '阅读手记', channel: 'web', window_id: 'win_hidden_a', last_message_preview: 'private-preview' },
  { title: '阅读手记', channel: 'web', window_id: 'win_hidden_b' },
  { title: 'instance:private:100200300', channel: 'onebot', window_id: 'win_hidden_c' },
];
const firstPath = base + '/windows/win_hidden_a';
const secondPath = base + '/windows/win_hidden_b';
const windowData = {
  checked_at: at,
  capabilities: [
    { id: 'clock.now', state: 'candidate', reasons: [] },
    { id: 'web.search', state: 'conditional', reasons: ['first_request'] },
    { id: 'knowledge.search', state: 'blocked', reasons: ['tools_disabled', 'private-cause'] },
    { id: 'memory.experience', state: 'unknown', reasons: [] },
    { id: 'platform.reply', state: 'candidate', reasons: [] },
    { id: 'platform.actions', state: 'blocked', reasons: [] },
    { id: 'private-ability', state: 'private-new', reasons: ['private-raw'] },
  ],
  pending: { delivery_uncertain: 3, delivery_expired: 4, turn_checking: 0, action_receipts: 1, action_confirmation: 2 },
  message: 'private-message', settings: 'private-setting', other_window: 'private-window',
};
const refused = { error: { code: 'not_found', message: 'private-error', detail: 'private-material' } };

async function openChoices() {
  open('窗口诊断');
  return await screen.findByRole<HTMLSelectElement>('combobox', { name: '本人私聊' });
}

function choose(select: HTMLSelectElement, index: number) {
  fireEvent.change(select, { target: { value: select.options[index]!.value } });
}

function count(label: string) {
  return screen.getByText(label).nextElementSibling?.textContent;
}

it('本人私聊只从受信列表选择，同名可区分，选择前不查窗口，不显示内部编号或消息', async () => {
  const { requests, container } = mount(path => path === listPath ? json(choices) : json(windowData));
  const select = await openChoices();
  expect(requests()).toEqual([['GET', overview], ['GET', listPath]]);
  expect(select.value).toBe('');
  expect(select.options).toHaveLength(4);
  const titles = [...select.options].map(o => o.text);
  expect(titles[1]).toMatch(/阅读手记/);
  expect(titles[2]).toMatch(/阅读手记/);
  expect(titles[1]?.slice(0, 3)).not.toEqual(titles[2]?.slice(0, 3));
  expect(titles[3]).toContain('OneBot');
  expect(screen.queryByRole('textbox')).toBeNull();
  choose(select, 1);
  await screen.findByText('待核对');
  expect(count('仍在核对期')).toBe('3 段');
  expect(count('已停止自动核对')).toBe('4 段');
  expect(count('轮次核对')).toBe('0 项');
  expect(count('派发中或待回执')).toBe('1 项');
  expect(count('待确认或人工处理')).toBe('2 项');
  const row = (name: string) => screen.getByText(name).closest('li')!.textContent;
  expect(row('查看时间')).toContain('候选');
  expect(row('查找公开资料')).toContain('有条件');
  expect(row('查找公开资料')).toContain('首个请求');
  expect(row('查阅本地资料')).toContain('不可用');
  expect(row('查阅本地资料')).toContain('对话工具已停用');
  expect(row('核对原话')).toContain('未知');
  expect(row('回复通道')).toContain('候选');
  expect(row('渠道操作')).toContain('不可用');
  expect(row('未识别的工具')).toContain('未知');
  expect(container.innerHTML).not.toMatch(/private-|win_hidden_|instance:private:|100200300/);
  expect(location.href).not.toMatch(/win_hidden_/);
  expect(requests()).toEqual([['GET', overview], ['GET', listPath], ['GET', firstPath]]);
});

it('切窗立即移除上一个结果，迟到的旧响应不能覆盖新窗口', async () => {
  let finish!: (response: Response) => void;
  const late = new Promise<Response>(resolve => { finish = resolve; });
  const switching: string[] = [];
  const { fetch } = mount(path => path === listPath ? json(choices) : path === secondPath ? late : json(windowData),
    'owner', () => {
      // Include the first commit after a change, before effects can hide a stale response.
      if (document.querySelector('select')?.selectedIndex === 2) switching.push(document.body.textContent ?? '');
    });
  const select = await openChoices();
  choose(select, 1);
  await screen.findByText('查看时间');
  choose(select, 2);
  expect(switching.length).toBeGreaterThan(0);
  expect(switching.join('')).not.toMatch(/查看时间|投递结果未知/);
  expect(screen.queryByText('查看时间')).toBeNull();
  expect(screen.queryByText('投递结果未知')).toBeNull();
  const previous = fetch.mock.calls.at(-1)!;
  expect(previous[0]).toBe(secondPath);
  choose(select, 1);
  await screen.findByText('查看时间');
  expect(previous[1].signal?.aborted).toBe(true);
  await act(async () => finish(json({ ...windowData, capabilities: [], pending: { turn_checking: 47 } })));
  expect(count('轮次核对')).toBe('0 项');
  expect(screen.getByText('查看时间')).toBeTruthy();
});

it.each([404, 403, 401, 503])('切换后拒绝或读取失败 %s，不沿用旧窗口证据或展示服务端报错', async status => {
  const { container } = mount(path => path === listPath ? json(choices)
    : path === firstPath ? json(windowData) : json(refused, status));
  const select = await openChoices();
  choose(select, 1);
  await screen.findByText('查看时间');
  choose(select, 2);
  const error = await screen.findByRole('alert');
  expect(error.textContent).toMatch(status === 404 ? /不可访问/ : status === 503 ? /未能/ : /权限不足/);
  expect(container.textContent).not.toMatch(/查看时间|待核对|private-/);
  if (status === 401 || status === 403) expect(container.textContent).not.toContain('阅读手记');
});

it('读取失败不能当作空列表，列表为空不自动选择或创建默认会话', async () => {
  let failed = true;
  const { requests } = mount(() => failed ? json(refused, 503) : json([]));
  open('窗口诊断');
  expect((await screen.findByRole('alert')).textContent).toContain('未能');
  failed = false;
  open('刷新列表');
  await screen.findByText(/暂无可选择的本人私聊/);
  expect(screen.queryByRole('combobox')).toBeNull();
  expect(requests()).toEqual([['GET', overview], ['GET', listPath], ['GET', listPath]]);
});

it('空能力清单与待核对中的零、缺项和无效值分别可辨，刷新失败清除旧数据', async () => {
  let failed = false;
  mount(path => path === listPath ? json(choices) : failed ? json(refused, 404)
    : json({ ...windowData, capabilities: [], pending: { delivery_uncertain: 0, turn_checking: null, action_confirmation: -1 } }));
  choose(await openChoices(), 1);
  await screen.findByText(/暂无能力记录/);
  expect(count('仍在核对期')).toBe('0 段');
  for (const title of ['已停止自动核对', '轮次核对', '派发中或待回执', '待确认或人工处理']) expect(count(title)).toBe('未知');
  failed = true;
  open('刷新诊断');
  await screen.findByRole('alert');
  expect(screen.queryByText('待核对')).toBeNull();
  expect(screen.queryByText(/暂无能力记录/)).toBeNull();
});

it('退出再进入、切换身份或权限变化后均需重新选择', async () => {
  const { rerender, requests } = mount(path => path === listPath ? json(choices) : json(windowData));
  choose(await openChoices(), 1);
  await screen.findByText('待核对');
  open('常规检查');
  const select = await openChoices();
  expect(select.value).toBe('');
  expect(screen.queryByText('待核对')).toBeNull();
  choose(select, 2);
  await screen.findByText('待核对');
  rerender(<SystemWorkspace user={{ ...owner, subject_id: 'new' }} view="checks" />);
  expect(screen.queryByText('待核对')).toBeNull();
  expect(screen.queryByRole('combobox')).toBeNull();
  const before = requests();
  rerender(<SystemWorkspace user={{ ...owner, role: 'admin' }} view="checks" />);
  expect(screen.queryByText('窗口诊断')).toBeNull();
  expect(requests()).toEqual(before);
});

it('全零保留分段和事项的单位，列表和单窗均不轮询', async () => {
  const pending = { delivery_uncertain: 0, delivery_expired: 0, turn_checking: 0, action_receipts: 0, action_confirmation: 0 };
  const { requests } = mount(path => path === listPath ? json(choices) : json({ ...windowData, pending }));
  await screen.findByText(/没有提供检查结果/);
  vi.useFakeTimers();
  await act(async () => open('窗口诊断'));
  const select = screen.getByRole<HTMLSelectElement>('combobox');
  await act(async () => choose(select, 1));
  expect(screen.getAllByText('0 段')).toHaveLength(2);
  expect(screen.getAllByText('0 项')).toHaveLength(3);
  expect(screen.getByText('查看时间')).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(10 * 60 * 1000));
  expect(requests()).toEqual([['GET', overview], ['GET', listPath], ['GET', firstPath]]);
});

it('刷新列表后原选项位置被替换，不自动请求另一个窗口', async () => {
  let current = choices;
  const { requests } = mount(path => path === listPath ? json(current) : json(windowData));
  choose(await openChoices(), 1);
  await screen.findByText('待核对');
  current = choices.slice(1);
  open('刷新列表');
  const select = await screen.findByRole<HTMLSelectElement>('combobox');
  expect(select.value).toBe('');
  expect(screen.queryByText('待核对')).toBeNull();
  expect(requests().at(-1)).toEqual(['GET', listPath]);
  choose(select, 1);
  await screen.findByText('待核对');
  expect(requests().at(-1)).toEqual(['GET', secondPath]);
});

it('单窗成功响应缺少能力清单时与空数组分开处理', async () => {
  mount(path => path === listPath ? json(choices) : json({ ...windowData, capabilities: null }));
  choose(await openChoices(), 1);
  expect((await screen.findByRole('alert')).textContent).toContain('未能');
  expect(screen.queryByText(/暂无能力记录/)).toBeNull();
});

it('窗口返回权限拒绝后，重新拉取列表的首帧也不恢复旧标题', async () => {
  let revoked = false;
  const frames: string[] = [];
  mount(path => path === listPath ? json(revoked ? [] : choices) : json(refused, 403),
    'owner', () => { if (revoked) frames.push(document.body.textContent ?? ''); });
  choose(await openChoices(), 1);
  await screen.findByRole('alert');
  revoked = true;
  open('刷新列表');
  await screen.findByText(/暂无可选择的本人私聊/);
  expect(frames.length).toBeGreaterThan(0);
  expect(frames.join('')).not.toContain('阅读手记');
});

it('同一能力的多项限制、材料条件和平台证据缺失均能区分', async () => {
  mount(path => path === listPath ? json(choices) : json({ ...windowData, capabilities: [
    { id: 'clock.now', state: 'blocked', reasons: ['window_stop', 'tool_protocol_unavailable'] },
    { id: 'media.watch_video', state: 'conditional', reasons: ['video_reference'] },
    { id: 'platform.reply', state: 'unknown', reasons: ['connector_unobserved'] },
    { id: 'platform.actions', state: 'blocked', reasons: ['no_grant'] },
  ] }));
  choose(await openChoices(), 1);
  await screen.findByText('待核对');
  const row = (name: string) => screen.getByText(name).closest('li')!.textContent;
  expect(row('查看时间')).toContain('本窗口已急停');
  expect(row('查看时间')).toContain('协议不支持原生工具');
  expect(row('观看视频')).toContain('需要视频引用');
  expect(row('回复通道')).toContain('未观测到接入器');
  expect(row('渠道操作')).toContain('尚未授权渠道操作');
});
