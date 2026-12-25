// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { SystemWorkspace, type SystemView } from './components/SystemWorkspace';
import { historyPath, incidentsPath, jobsPath, requestsPath } from './components/system/common';
import { copyPlainText } from './clipboard';

vi.mock('./clipboard', () => ({ copyPlainText: vi.fn(async () => true) }));
const user = { id: 'demo', username: 'demo', role: 'owner', subject_id: 'demo', display_name: '示例' };
const at = '2026-12-12T06:20:10Z';
const event = {
  cursor: 40, timestamp: at, domain: 'model', process: 'api', action: 'request', level: 'error',
  message: '模型请求 · 对端返回 HTTP 500', advice: '请核对接入服务的响应。', outcome: 'failed',
  operation_id: 'op_first', trace_id: 'shared', call_id: 'call_one', code: 'provider_error', http_status: 500,
  output_chars: 0, called: true, retryable: false, model_id: 'private_model',
  attributes: { password: 'do-not-copy' }, request_body: 'private-content', raw: 'hidden-upstream',
};
const task = {
  cursor: 38, timestamp: at, domain: 'task', process: 'worker', action: 'outbox', level: 'warning',
  message: '后台队列 · 任务处理失败', advice: '核对下一次尝试。', outcome: 'retrying',
  operation_id: 'op_second', trace_id: 'shared', run_id: 'run_1', task: 'media_describe',
  executed: false, next_retry_at: at, retryable: true, duration_ms: 0,
};
const page = { items: [event, task], before: 38, gap: false, latest: at, oldest: at };
const incident = { ...event, first_at: at, occurrences: 8, affected: 3, group: 'group_one' };

function mount(view: SystemView, path: string, respond: (url: URL) => unknown = () => page, role = 'owner') {
  history.replaceState(null, '', path);
  const requests: URL[] = [];
  const fetch = vi.fn(async (input: string) => {
    const url = new URL(input, location.href);
    requests.push(url);
    const result = respond(url);
    return result instanceof Response ? result : new Response(JSON.stringify(result), {
      headers: { 'Content-Type': 'application/json' },
    });
  });
  vi.stubGlobal('fetch', fetch);
  const component = render(<SystemWorkspace user={{ ...user, role }} view={view} />);
  return { ...component, requests, last: () => Object.fromEntries(requests.at(-1)!.searchParams) };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  history.replaceState(null, '', '/');
});

it('区分已调用未生成、未执行与未知，切换同一追踪下的操作只传操作编号', async () => {
  const { last } = mount('events', historyPath + '&trace_id=shared', url =>
    url.searchParams.has('operation_id') ? { ...page, items: [task] } : page);
  await screen.findByText('0 字');
  expect(screen.getByText('500')).toBeTruthy();
  expect(screen.getByText('是')).toBeTruthy();
  expect(screen.getByText('否')).toBeTruthy();
  expect(screen.getByText('请核对接入服务的响应。')).toBeTruthy();
  expect(screen.getByText(/请求编号仅在本地有效/)).toBeTruthy();
  expect(document.body.textContent).not.toMatch(/429|hidden-upstream|do-not-copy|private-content/);
  fireEvent.click(screen.getByRole('button', { name: /后台队列/ }));
  expect(screen.getByText('已执行').nextElementSibling?.textContent).toBe('否');
  expect(screen.getByText('允许重试').nextElementSibling?.textContent).toBe('是');
  expect(screen.getByText('0 ms')).toBeTruthy();
  expect(screen.getByText('下次重试')).toBeTruthy();
  expect(screen.queryByText('0 字')).toBeNull();
  expect(screen.queryByText('已调用')).toBeNull();
  fireEvent.click(screen.getByText('本次操作记录 →'));
  await screen.findByText('下次重试');
  expect(last()).toEqual({ view: 'events', operation_id: 'op_second', limit: '100' });
  expect(screen.queryByText('500')).toBeNull();
});

it('自定义时间转 UTC，翻页保留服务、结果与精确条件，重新查询不沿用游标', async () => {
  const { last, requests } = mount('calls', requestsPath);
  await screen.findByText('500');
  fireEvent.click(screen.getByText(/更多筛选/));
  const changes: Record<string, string> = {
    从: '2026-05-02T09:00:01', 至: '2026-05-02T10:00:01', 服务: 'worker', 能力: 'media', 结果: 'failed',
    级别: 'warning', 错误码: 'read_timeout', 模型编号: 'model/a', 实例编号: 'demo', 操作名称: 'download',
    任务名称: 'media_describe', 关键词: '视频', 'HTTP 状态码': '500',
  };
  for (const [label, value] of Object.entries(changes)) {
    if (!screen.queryByLabelText(label)) {
      const option = screen.getByRole('option', { name: label }) as HTMLOptionElement;
      fireEvent.change(screen.getByLabelText('添加精确条件'), { target: { value: option.value } });
    }
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByText('查询'));
  await screen.findByText('500', { selector: 'dd' });
  expect(requests.at(-1)?.pathname).toBe('/v1/logs/diagnostics');
  const applied = {
    since: new Date(changes.从!).toISOString(), until: new Date(changes.至!).toISOString(), view: 'calls',
    service: 'worker', domain: 'media', outcome: 'failed', level: 'warning', code: 'read_timeout', model_id: 'model/a',
    instance_id: 'demo', action: 'download', task: 'media_describe', q: '视频', http_status: '500', limit: '100',
  };
  expect(last()).toEqual(applied);
  fireEvent.click(screen.getByText('更早记录 →'));
  await screen.findByText('返回最新');
  expect(last()).toEqual({ ...applied, before: '38' });
  fireEvent.click(screen.getByText('重置'));
  await screen.findByText('0 字');
  expect(last()).toEqual({ view: 'calls', limit: '100' });
});

it('同类异常按组和时间回查，单次结果未知与恢复记录不能相互覆盖', async () => {
  const { last } = mount('events', incidentsPath + '&since=' + at, url =>
    url.searchParams.get('view') === 'incidents' ? { ...page, items: [incident] } : {
      ...page, gap: true, items: [
        { ...task, outcome: 'unknown', message: '队列确认结果未知' },
        { ...task, cursor: 36, outcome: 'recovered', message: '队列已恢复' },
      ],
    });
  expect(await screen.findByText('共 8 次 · 涉及 3 个操作')).toBeTruthy();
  fireEvent.click(screen.getByText('逐次查看证据 →'));
  expect(await screen.findByText(/记录存在缺口/)).toBeTruthy();
  expect(last()).toEqual({ view: 'events', since: at, group: 'group_one', limit: '100' });
  const detail = within(document.querySelector('.sys-detail') as HTMLElement);
  expect(detail.getByText('结果未知')).toBeTruthy();
  expect(detail.queryByText('已恢复')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: /队列已恢复/ }));
  expect(detail.getByText('已恢复')).toBeTruthy();
});

it('待处理按接口能力读取近期异常，分组链接带时间且不执行任务', async () => {
  const { last, requests } = mount('overview', '/logs', url => url.pathname.endsWith('/overview')
    ? { checks: [], diagnostics: true } : { ...page, items: [incident] });
  const link = await screen.findByRole('link', { name: /对端返回/ });
  expect(requests.map(row => row.pathname)).toEqual(['/v1/maintenance/overview', '/v1/logs/performance', '/readyz', '/v1/logs/diagnostics']);
  expect(last().view).toBe('incidents');
  const params = new URL((link as HTMLAnchorElement).href).searchParams;
  expect(params.get('group')).toBe('group_one');
  expect(params.get('since')).toBe(last().since);
});

it('管理员只读后台任务，撤权清空，普通成员连直达请求都不发', async () => {
  let denied = false;
  const { rerender, last, requests } = mount('jobs', jobsPath, () => denied
    ? new Response('{}', { status: 403 }) : { ...page, items: [task] }, 'admin');
  await screen.findByText('下次重试');
  expect(last().view).toBe('tasks');
  expect(screen.queryByText('导出本页脱敏记录')).toBeNull();
  denied = true;
  fireEvent.click(screen.getByText('刷新'));
  await screen.findByText(/权限不足/);
  expect(screen.queryByText('下次重试')).toBeNull();
  rerender(<SystemWorkspace view="jobs" user={{ ...user, role: 'member' }} />);
  expect(screen.getByText(/只有所有者或管理员/)).toBeTruthy();
  expect(requests).toHaveLength(2);
});

it('复制不包含原始编号或正文，下载只保留导出接口返回的白名单和匿名别名', async () => {
  const { requests } = mount('calls', requestsPath + '&before=77', url => url.pathname.endsWith('/export')
    ? { ...page, items: [{ ...event, operation_id: 'alias', model_id: 'alias_model', provider_id: { key: 'unsafe' } }] }
    : page);
  const files: string[] = [];
  vi.stubGlobal('Blob', class { constructor(parts: string[]) { files.push(...parts); } });
  Object.defineProperty(URL, 'createObjectURL', { value: () => 'blob:demo', configurable: true });
  Object.defineProperty(URL, 'revokeObjectURL', { value: () => {}, configurable: true });
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  fireEvent.click(await screen.findByText('复制脱敏摘要'));
  await screen.findByText('已复制');
  const copied = vi.mocked(copyPlainText).mock.calls.at(-1)?.[0];
  expect(copied).toContain('HTTP 500');
  expect(copied).not.toMatch(/op_first|private_model|private-content|do-not-copy|hidden-upstream/);
  fireEvent.click(screen.getByText('导出本页脱敏记录'));
  await waitFor(() => expect(files.length).toBe(1));
  expect(requests.at(-1)?.pathname).toBe('/v1/logs/diagnostics/export');
  expect(requests.at(-1)?.search).toBe(requests[0]?.search);
  expect(JSON.parse(files[0]!).items[0]).toMatchObject({ operation_id: 'alias', output_chars: 0, model_id: 'alias_model' });
  expect(files[0]).not.toMatch(/op_first|private_model|private-content|do-not-copy|hidden-upstream|unsafe/);
});

it('时间快捷选项保留表单中刚改过的服务，反向时间窗口不向 API 发送请求', async () => {
  const { requests, last } = mount('events', historyPath);
  await screen.findByText('0 字');
  for (const [label, value] of [['从', '2026-01-02T12:00'], ['至', '2026-01-02T11:00'], ['服务', 'api']] as const) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByText('查询'));
  expect(screen.getByRole('alert').textContent).toContain('结束时间');
  expect(requests.length).toBe(1);
  fireEvent.click(screen.getByText('近 24 小时'));
  await screen.findByText('0 字');
  expect(last().service).toBe('api');
  expect(last().until).toBeUndefined();
  expect(Date.parse(last().since!)).toBeLessThanOrEqual(Date.now() - 86400000);
});

it('模型首选失败后备用返回，仍能筛出异常并按调用编号追查网络证据', async () => {
  mount('messages', '/logs?view=messages&models=1', () => ({ items: [{
    id: 'demo', created_at: at, purpose: 'reply', reference: 'turn', profile: 'speech', result: 'returned',
    call_id: 'call_1', attempts: [
      { model_id: 'demo', provider_id: 'one', called: true, fallback: false, result: 'provider_error', http_status: 500, output_chars: 0 },
      { model_id: 'other', provider_id: 'two', called: true, fallback: true, result: 'returned', output_chars: 4 },
    ],
  }] }));
  fireEvent.click(await screen.findByText('调用异常'));
  expect(await screen.findByText('HTTP 500 · 0 字')).toBeTruthy();
  expect(screen.getByText('4 字')).toBeTruthy();
  expect(screen.getByText('本次调用事件 →').getAttribute('href')).toBe(historyPath + '&call_id=call_1');
});

it('只观察的群消息和真的等待处理分别呈现，均可用消息记录编号查历史', async () => {
  const base = { history: [], channel: 'onebot', is_group: true };
  mount('messages', '/logs?view=messages', () => ({ history_limit: 8, items: [
    { ...base, id: 'observed', current: { at, reason: 'group_observe_only', reason_label: '限制观察', status: 'rule_skip' } },
    { ...base, id: 'queued', current: { at, reason: 'group_focus_wait', reason_label: '等待查看', status: 'waiting' } },
  ] }));
  expect(await screen.findByText('仅观察')).toBeTruthy();
  expect(screen.getByText('等待处理')).toBeTruthy();
  expect(screen.getByText('本条事件 →').getAttribute('href')).toBe(historyPath + '&entry_id=observed');
  fireEvent.click(screen.getByText('queued'));
  expect(screen.getByText('本条事件 →').getAttribute('href')).toBe(historyPath + '&entry_id=queued');
  expect(screen.queryByText(/不进入待回复队列/)).toBeNull();
});

const download = {
  ...incident, domain: 'media', process: 'worker', action: 'download', message: '媒体下载 · 下载失败',
  code: 'download_error', run_id: 'run_a', media_id: 'media_1', group: 'downloads', occurrences: 33,
};
const summary = {
  ...download, cursor: 41, action: 'media_describe', message: '媒体描述 · 失败', code: '',
  media_id: undefined, group: 'batch', occurrences: 3,
};

it('首页将最近一次同批下载和描述归在一行，按批次查证且不合计错误次数', async () => {
  mount('overview', '/logs', url => url.pathname.endsWith('/overview')
    ? { checks: [], diagnostics: true } : { ...page, gap: false, items: [
      summary, { ...download, download_recovered_at: at }, incident,
      { ...incident, group: 'another', message: '另一条异常' },
    ] });
  const source = await screen.findByRole('link', { name: /媒体下载/ });
  const batch = screen.getByRole('link', { name: /同批描述失败/ });
  expect(batch.closest('.sys-row')).toBe(source.closest('.sys-row'));
  expect(new URL((batch as HTMLAnchorElement).href).searchParams.get('run_id')).toBe('run_a');
  expect(new URL((source as HTMLAnchorElement).href).searchParams.get('group')).toBe('downloads');
  expect(screen.getByText('33 次')).toBeTruthy();
  expect(screen.getByText(/最近一项已重新下载/)).toBeTruthy();
  expect(screen.getByText(/另一条异常/)).toBeTruthy();
});

it.each(['run_b', undefined])('运行编号不同或缺失时分别保留两条记录 %s', async run => {
  mount('overview', '/logs', url => url.pathname.endsWith('/overview')
    ? { checks: [], diagnostics: true } : { ...page, items: [summary, { ...download, run_id: run }] });
  await screen.findByRole('link', { name: /媒体下载/ });
  expect(screen.getByRole('link', { name: /媒体描述/ })).toBeTruthy();
  expect(screen.queryByText(/同批描述失败|已重新下载/)).toBeNull();
});

it('媒体编号只关联同一份媒体的前后记录', async () => {
  mount('events', historyPath, () => ({ ...page, items: [download] }));
  const link = await screen.findByRole('link', { name: /同一媒体/ });
  expect(new URL((link as HTMLAnchorElement).href).searchParams.get('media_id')).toBe('media_1');
});

it('重新下载成功后，详情、摘要和导出一致显示恢复时间', async () => {
  const oldRetry = '2026-12-12T06:50:10Z';
  const row = { ...download, download_recovered_at: at, next_retry_at: oldRetry };
  mount('events', incidentsPath, () => ({ ...page, items: [row] }));
  const files: string[] = [];
  vi.stubGlobal('Blob', class { constructor(parts: string[]) { files.push(...parts); } });
  Object.defineProperty(URL, 'createObjectURL', { value: () => 'blob:demo', configurable: true });
  Object.defineProperty(URL, 'revokeObjectURL', { value: () => {}, configurable: true });
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  expect(await screen.findByText('重新下载成功')).toBeTruthy();
  expect(screen.queryByText('下次重试')).toBeNull();
  fireEvent.click(screen.getByText('复制脱敏摘要'));
  await screen.findByText('已复制');
  const text = vi.mocked(copyPlainText).mock.calls.at(-1)?.[0];
  expect(text).toContain('重新下载成功 ' + at);
  expect(text).not.toContain('下次重试');
  fireEvent.click(screen.getByText('导出本页脱敏记录'));
  await waitFor(() => expect(files.length).toBe(1));
  expect(JSON.parse(files[0]!).items[0].download_recovered_at).toBe(at);
  expect(files[0]).not.toContain(oldRetry);
});
