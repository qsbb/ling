// @vitest-environment jsdom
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

function mount(read: (path: string) => Response | Promise<Response>, role = 'owner') {
  window.history.replaceState(null, '', '/settings/maintenance');
  const fetch = vi.fn(async (path: string, _init: RequestInit) => path === overview ? json({ checks: [] }) : read(path));
  vi.stubGlobal('fetch', fetch);
  const result = render(<SystemWorkspace user={{ ...owner, role }} view="checks" />);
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
  expect(screen.queryByText('装配清单')).toBeNull();
  expect(requests()).toEqual([]);
});

it('只在打开时读取一次，区分近期轮询、队列停滞、未观测与本次响应', async () => {
  const { requests, fetch } = mount(() => json(catalog));
  await screen.findByText(/没有提供检查结果/);
  expect(requests()).toEqual([['GET', overview]]);
  vi.useFakeTimers();
  await act(async () => open('装配清单'));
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
  open('装配清单');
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
  open('装配清单');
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
  open('装配清单');
  await screen.findByText('近期有轮询');
  first = false;
  open('刷新清单');
  const error = await screen.findByRole('alert');
  expect(error.textContent).toMatch(status === 403 ? /权限不足/ : status === 404 ? /没有提供/ : /未能|无法/);
  expect(document.body.textContent).not.toMatch(/近期有轮询|查看时间|private-/);
});
