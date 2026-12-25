// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { SystemWorkspace, type SystemView } from './components/SystemWorkspace';
import { formatLogTime } from './logs/model';

const owner = { id: 'demo', username: 'demo', role: 'owner', subject_id: 'demo', display_name: '测试' };
const at = '2026-12-12T06:20:10.124Z';
const issue = {
  id: 'cursor_abc', title: '缺少查看计划', status: 'warning', detail: '1 个窗口', advice: '预检后补建',
  action: 'schedule', target: 'window-1', href: null,
};
const task = {
  id: 'task-1', title: '补建计划', operator: 'demo', action: issue.action, target: issue.target,
  status: 'pending', created_at: at, detail: '尚需核验',
};

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } });
}

function mount(view: SystemView, path: string, fetcher: (url: string, init: RequestInit) => Response, role = 'owner') {
  window.history.replaceState(null, '', path);
  const fetch = vi.fn(async (url: string, init: RequestInit) => fetcher(url, init));
  vi.stubGlobal('fetch', fetch);
  return { ...render(<SystemWorkspace user={{ ...owner, role }} view={view} />), fetch };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, '', '/');
});

it('选择问题后只预检目标，确认只发送原令牌，重复查看不执行', async () => {
  const { fetch } = mount('overview', '/logs', (url) => {
    if (url.endsWith('overview')) return json({ checks: [issue] });
    if (url.endsWith('preview')) return json({
      token: 'plan', title: '补建计划', impact: '仅修改一个窗口', expires_at: new Date(Date.now() + 60000).toISOString(),
    });
    return json(task);
  });
  fireEvent.click(await screen.findByText('预览影响'));
  expect(await screen.findByText('仅修改一个窗口')).toBeTruthy();
  const posts = () => fetch.mock.calls.filter(([, init]) => init.method === 'POST');
  expect(posts().map(([url]) => url)).toEqual(['/v1/maintenance/preview']);
  expect(JSON.parse(String(posts()[0]?.[1].body))).toEqual({ action: issue.action, target: issue.target });
  fireEvent.click(screen.getByText('取消'));
  expect(posts()).toHaveLength(1);
  fireEvent.click(screen.getByText('预览影响'));
  const button = await screen.findByText('确认执行');
  fireEvent.click(button);
  fireEvent.click(button);
  expect((await screen.findByText('查看任务与核验 →')).getAttribute('href')).toBe('/settings/maintenance?view=tasks&task=task-1');
  expect(posts().map(([url]) => url)).toEqual(['/v1/maintenance/preview', '/v1/maintenance/preview', '/v1/maintenance/tasks']);
  expect(JSON.parse(String(posts()[2]?.[1].body))).toEqual({ token: 'plan' });
  expect(screen.getByText('待核验')).toBeTruthy();
});

it('任务只读加载，明确核验后才显示已核验', async () => {
  let verified = false;
  const { fetch } = mount('tasks', '/settings/maintenance?view=tasks&task=task-1', (url) => {
    if (url.endsWith('/verify')) verified = true;
    const state = verified ? { ...task, status: 'verified', detail: '已读取计划' } : task;
    return json(url.endsWith('/verify') ? state : { items: [state] });
  });
  const button = await screen.findByText('核验结果');
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(['/v1/maintenance/tasks']);
  fireEvent.click(button);
  expect(await screen.findByText('已读取计划')).toBeTruthy();
  expect(fetch.mock.calls.filter(([, init]) => init.method === 'POST').map(([url]) => url))
    .toEqual(['/v1/maintenance/tasks/task-1/verify']);
  expect(screen.queryByText('核验结果')).toBeNull();
});

it('检查按分区显示，失联保留过期数据，权限撤销清空快照', async () => {
  let status = 200;
  mount('checks', '/settings/maintenance', () => json({ checks: [issue] }, status));
  expect(await screen.findByText('消息与对话')).toBeTruthy();
  status = 503;
  fireEvent.click(screen.getByText('刷新'));
  expect(await screen.findByText(/数据已过期/)).toBeTruthy();
  expect(screen.getByText('缺少查看计划')).toBeTruthy();
  status = 403;
  fireEvent.click(screen.getByText('刷新'));
  expect(await screen.findByText(/权限不足/)).toBeTruthy();
  expect(screen.queryByText('缺少查看计划')).toBeNull();
});

it('管理员与普通账号都不能发起仅所有者可见的请求', async () => {
  const { fetch, rerender } = mount('overview', '/logs', () => json({}), 'admin');
  expect(screen.getByText('全部消息 →')).toBeTruthy();
  rerender(<SystemWorkspace user={{ ...owner, role: 'admin' }} view="tasks" />);
  expect(screen.getByText(/只有所有者可以/)).toBeTruthy();
  rerender(<SystemWorkspace user={{ ...owner, role: 'member' }} view="events" />);
  expect(screen.getByText(/只有所有者或管理员/)).toBeTruthy();
  expect(fetch).not.toHaveBeenCalled();
});

it('第二条才回只查服务端已关联的邻居，投递未知单独筛选', async () => {
  const phase = { at, reason: '', reason_label: '等待证据', status: 'waiting' };
  const item = { channel: 'onebot', is_group: false, current: phase, history: [] };
  const items = [
    { ...item, id: 'unrelated' },
    { ...item, id: 'before', next_id: 'after' },
    { ...item, id: 'after', current: { ...phase, status: 'delivered' } },
    { ...item, id: 'uncertain', current: { ...phase, status: 'delivery_unknown', turn_id: 't' } },
  ];
  mount('messages', '/logs?view=messages', () => json({ items, history_limit: 8 }));
  await screen.findByText('before');
  fireEvent.click(screen.getByText('第二条才回'));
  expect(screen.getByTestId('inbound-trace-row').dataset.messageId).toBe('before');
  expect(screen.queryByText('unrelated')).toBeNull();
  expect(screen.getByText('同人下一条 →').getAttribute('href')).toBe('/logs?view=messages&entry=after');
  fireEvent.click(screen.getByText('发送不确定'));
  expect(screen.getByTestId('inbound-trace-row').dataset.messageId).toBe('uncertain');
  expect(screen.getByText('本轮实时日志 →').getAttribute('href')).toBe('/logs?view=events&turn_id=t');
  expect(screen.getAllByText(formatLogTime(at))).toHaveLength(1);
});

it('耗时空值不参加统计，0 毫秒保留，同轮两次尝试可以单独查看', async () => {
  const base = { turn_id: 't', created_at: at, channel: 'onebot', total_ms: null, first_delivery_ms: null };
  mount('performance', '/logs?view=performance', () => json({ items: [
    { ...base, attempt: 1, model_id: 'first' },
    { ...base, attempt: 2, model_id: 'second', total_ms: 0 },
  ] }));
  expect(await screen.findByText(/有效样本 1 \/ 2/)).toBeTruthy();
  expect(screen.getByText('first')).toBeTruthy();
  fireEvent.click(screen.getByText('t · #2'));
  expect(screen.getByText('second')).toBeTruthy();
  expect(screen.getAllByText('0 ms').length).toBeGreaterThan(1);
});

it('暂停冻结已读行，断线后按原游标补读并显示缺口', async () => {
  let count = 0;
  const { fetch } = mount('events', '/logs?view=events&trace_id=test-id', () => {
    count++;
    if (count === 2) return json({}, 503);
    return json({ cursor: count, gap: count === 3, has_more: false, items: [
      { cursor: count, timestamp: at, logger: 'ling.demo', process: 'worker', level: 'info', message: '消息' + count },
    ] });
  });
  expect(await screen.findByText('消息1')).toBeTruthy();
  fireEvent.click(screen.getByText('暂停显示'));
  fireEvent.click(screen.getByText('刷新'));
  expect(await screen.findByText(/数据已过期/)).toBeTruthy();
  expect(screen.getByText('消息1')).toBeTruthy();
  fireEvent.click(screen.getByText('刷新'));
  expect(await screen.findByText(/部分记录缺失/)).toBeTruthy();
  expect(screen.getByText('1 条新事件')).toBeTruthy();
  expect(screen.queryByText('消息3')).toBeNull();
  fireEvent.click(screen.getByText('继续显示'));
  expect(await screen.findByText('消息3')).toBeTruthy();
  expect(fetch.mock.calls.slice(0, 3).map(([url]) => url)).toEqual([
    '/v1/logs/events?trace_id=test-id&limit=100',
    '/v1/logs/events?trace_id=test-id&limit=100&after=1',
    '/v1/logs/events?trace_id=test-id&limit=100&after=1',
  ]);
  fireEvent.change(screen.getByLabelText('日志来源'), { target: { value: 'ling.demo' } });
  await waitFor(() => expect(fetch.mock.calls.at(-1)?.[0]).toContain('logger=ling.demo'));
  expect(fetch.mock.calls.at(-1)?.[0]).not.toContain('after=');
});

it.each([
  ['a', '已验证新版本'],
  ['b', '更新已执行，核验结果与目标不符'],
  [null, '更新已执行，版本待核验'],
  ['', '更新已执行，版本待核验'],
])('镜像任务区分三项齐全、冲突、证据不足（%s）', async (commit, title) => {
  mount('tasks', '/settings/maintenance?view=tasks&update=current', (url) =>
    url.endsWith('image-update') ? json({
      current: { digest: 'digest', commit },
      task: {
        request_id: 'current', state: 'succeeded', stage: 'verify',
        target: { digest: 'digest', commit: 'a' }, migration: { current_after: 'head', target_head: 'head' },
      },
    }) : json({ items: [] }));
  expect(await screen.findByText(title as string)).toBeTruthy();
});

it('源码任务与当前进程提交一致才显示已完成，读取任务不提交更新', async () => {
  const commit = 'a'.repeat(40);
  const { fetch } = mount('tasks', '/settings/maintenance?view=tasks&update=current', (url) => {
    if (url.endsWith('image-update')) return json({ image_mode: false });
    if (url.endsWith('/version/update')) return json({ current_job: {
      request_id: 'current', state: 'succeeded', stage: 'verify', target_commit: commit,
    } });
    if (url.endsWith('/version')) return json({ commit });
    return json({ items: [] });
  });
  expect(await screen.findByText('更新完成')).toBeTruthy();
  expect(fetch.mock.calls.some(([, init]) => init.method === 'POST')).toBe(false);
});

it('维护任务只读取对应更新号，不能拿另一任务冒充成功', async () => {
  const { fetch } = mount('tasks', '/settings/maintenance?view=tasks&update=old', (url) =>
    url.endsWith('image-update') ? json({ task: { request_id: 'other', state: 'succeeded' } }) : json({ items: [] }));
  expect(await screen.findByText(/没有返回这个编号的任务/)).toBeTruthy();
  expect(fetch.mock.calls.map(([url]) => url).sort()).toEqual(['/v1/maintenance/tasks', '/v1/version/image-update']);
  expect(fetch.mock.calls.some(([, init]) => init.method === 'POST')).toBe(false);
});

it('群接收暂停时只引导到渠道核对，不显示补建或执行按钮', async () => {
  mount('overview', '/logs', () => json({ checks: [{
    id: 'onebot_paused_default', title: 'OneBot 群消息接收已暂停', status: 'warning',
    detail: '实例 default 未启用群消息接收', advice: '检查部署配置',
    action: null, target: null, href: '/extensions',
  }] }));
  const link = await screen.findByRole('link', { name: /检查渠道/ });
  expect(link.getAttribute('href')).toBe('/extensions');
  expect(screen.queryByText('预览影响')).toBeNull();
  expect(screen.queryByText('确认执行')).toBeNull();
});

it('从会话精确定位消息，按调用顺序区分来源、空结果及发后撤回执', async () => {
  const message = 'msg_' + 'a'.repeat(24);
  const { fetch } = mount('messages', '/logs?view=messages&message_id=' + message, () => json({
    history_limit: 8, items: [{ id: 'focus', channel: 'onebot', is_group: false, history: [],
      current: { at, status: 'delivered', reason: '', reason_label: '本轮已回复' },
      tools: { offered: ['web.search'], rejected: false, truncated: false, executed: [
        { tool_id: 'web.search', source: 'brave', outcome: 'failed' },
        { tool_id: 'web.search', source: 'browser', outcome: 'succeeded', search_state: 'empty' },
        { tool_id: 'web.search', source: 'bilibili', outcome: 'succeeded' },
        { tool_id: 'qq_send_msg', send: 'succeeded', recall: 'unknown', outcome: 'unknown' },
      ] },
    }],
  }));
  const evidence = await screen.findByRole('region', { name: '本轮工具' });
  expect(fetch.mock.calls[0]?.[0]).toContain('message_id=' + message);
  expect(evidence.textContent).toContain('Brave 搜索 · 失败公开网页 · 没有结果B 站视频 · 成功');
  expect(evidence.textContent).toContain('发送成功，撤回结果未确认');
  expect(screen.getByText('返回近期消息')).toBeTruthy();
});

it('从账号排查前后消息、同轮记录和完整编号时始终保留账号', async () => {
  const current = { at, reason: '', reason_label: '等待证据', status: 'waiting', turn_id: 't' };
  const item = { channel: 'onebot', is_group: false, current, history: [] };
  const items = [
    { ...item, id: 'source', previous_id: 'previous', next_id: 'next' },
    { ...item, id: 'batch' },
  ];
  const path = '/logs?view=messages&onebot=alt';
  const { fetch } = mount('messages', path, () => json({ items, history_limit: 8, onebot: 'alt' }));
  await screen.findByText('同人下一条 →');
  expect(fetch.mock.calls[0]?.[0]).toContain('onebot=alt');
  const links = () => screen.getAllByRole('link').map(el => el.getAttribute('href'));
  for (const id of ['previous','next','batch']) expect(links()).toContain(path + '&entry=' + id);
  const id = 'in_' + 'a'.repeat(40);
  fireEvent.change(screen.getByLabelText('搜索消息记录'), { target: { value: id } });
  expect(screen.getByText('按完整编号查找 →').getAttribute('href')).toBe(path + '&entry=' + id);
});

it('排查指定连接时拒绝缺少账号标记的结果，即使编号一致也不显示详情', async () => {
  const current = { at, reason: '', reason_label: '其他账号的记录', status: 'waiting' };
  const item = { channel: 'onebot', id: 'source', is_group: false, current, history: [] };
  mount('messages', '/logs?view=messages&onebot=alt&entry=source', () => json({ items:[item], history_limit: 8 }));
  await screen.findByText(/服务未确认这条连接/);
  expect(screen.queryByTestId('inbound-trace-row')).toBeNull();
});

it('从消息查看当时的首选、备用原因和失败回执，未记录的结果保持未知', async () => {
  const first = { provider_id: 'demo', model_id: 'primary' };
  const fallback = { provider_id: 'other', model_id: 'backup' };
  const base = {
    id: 'sample', purpose: 'combined', reference: 'turn_example', endpoint: 'message:web', revision: 8,
    primary: first, profile: 'dialogue.fast', source: 'scene', result: 'returned', created_at: at,
    attempts: [
      { ...first, fallback: false, called: false, result: 'quota_exhausted' },
      { ...fallback, fallback: true, called: true, result: 'returned' },
    ], delivery: 'failed',
  };
  const { fetch } = mount('messages', '/logs?view=messages&models=1&entry=example', () => json({ items: [
    base, { ...base, id: 'older', purpose: 'live', delivery: null, attempts: [], result: 'unavailable' },
  ] }));
  expect(await screen.findByText('首选额度已用完，尝试备用模型。')).toBeTruthy();
  expect(fetch.mock.calls[0]?.[0]).toBe('/v1/logs/model-calls?entry_id=example');
  expect(screen.getByText('未请求 · 额度已用完')).toBeTruthy();
  expect(screen.getByText('backup · other')).toBeTruthy();
  expect(screen.getByText('执行失败')).toBeTruthy();
  fireEvent.click(screen.getByText('直播发言'));
  expect(screen.getByText('未知')).toBeTruthy();
  fireEvent.click(screen.getByText('尝试备用'));
  expect(screen.queryByText('直播发言')).toBeNull();
  expect(screen.getByText('执行失败')).toBeTruthy();
});

it('反思与合并提炼显示实际职责和用量，不套用发言回执', async () => {
  const model = { provider_id: 'demo', model_id: 'draft' };
  const base = {
    revision: 8, reference: 'turn_example', profile: 'memory.extract', primary: model, created_at: at,
    resolution: 'explicit', result: 'returned', delivery: 'failed',
  };
  const attempt = { ...model, fallback: false, called: true, result: 'returned' };
  mount('messages', '/logs?view=messages&models=1&reference=turn_example', () => json({ items: [
    { ...base, id: 'one', purpose: 'reflection', profile: 'reflection', follows: 'memory.extract',
      attempts: [{ ...attempt, tokens: 37, estimated: true }] },
    { ...base, id: 'two', purpose: 'memory.reflect', attempts: [{ ...attempt, tokens: 48, estimated: false }] },
    { ...base, id: 'three', purpose: 'memory.extract', attempts: [attempt] },
  ] }));
  expect(await screen.findByText('约 37 tokens')).toBeTruthy();
  expect(screen.getByText(/跟随 记忆提炼/)).toBeTruthy();
  expect(screen.queryByText('投递或播放')).toBeNull();
  fireEvent.click(screen.getByText('记忆提炼与自主反思'));
  expect(screen.getByText('48 tokens')).toBeTruthy();
  fireEvent.click(screen.getByText('记忆提炼'));
  expect(screen.getByText('用量未知')).toBeTruthy();
});

it('历史缺少调用证据时不读取当前设置补推断', async () => {
  const { fetch } = mount('messages', '/logs?view=messages&models=1&reference=old&attempt=2', () => json({ items: [] }));
  expect(await screen.findByText(/历史型号和结果未知/)).toBeTruthy();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(['/v1/logs/model-calls?reference=old&attempt=2']);
});

const database = {
  query: { count: 122, median_ms: 0.457, p95_ms: 4, trend_ms: [0.2, 0.6] },
  acquire: { count: 27, median_ms: 2, p95_ms: 7, trend_ms: [2, 3] },
};

it('系统概览按有效回执统计等待，切换渠道只影响回复样本', async () => {
  const qq = { channel: 'onebot', created_at: at, first_delivery_ms: 1200, total_ms: 1800 };
  mount('overview', '/logs', url => {
    if (url.endsWith('overview')) return json({ checks: [], database_timing: database });
    if (url === '/readyz') return json({ status: 'ready', database: 'ok', backend: 'postgresql' });
    return json({ items: [
      { ...qq, reply_wait_ms: 2900 }, { ...qq, reply_wait_ms: 8000 },
      { ...qq, first_delivery_ms: null, reply_wait_ms: null }, qq,
      { channel: 'web', ttft_ms: 0, total_ms: 2200, created_at: at },
    ] });
  });
  await screen.findByText('查询中位数 0.457 ms');
  expect(screen.getByText('等到回复').parentElement?.textContent).toContain('2.9 秒');
  expect(screen.queryByRole('table')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: '查看明细' }));
  const table = within(screen.getByRole('table', { name: '回复阶段耗时' }));
  const cells = (row: string) => within(screen.getByRole('row', { name: new RegExp(row) }))
    .getAllByRole('cell').map(cell => cell.textContent).slice(-3);
  expect(cells('等到回复')).toEqual(['2.9 秒', '8 秒', '2 / 5']);
  expect(cells('首次投递')).toEqual(['1.2 秒', '1.2 秒', '3 / 5']);
  fireEvent.click(screen.getByRole('button', { name: 'QQ' }));
  expect(cells('等到回复')).toEqual(['2.9 秒', '8 秒', '2 / 4']);
  expect(screen.getByText('查看轮次趋势 →').getAttribute('href')).toBe('/logs?view=performance&channel=qq&measure=reply_wait_ms');
  fireEvent.click(screen.getByRole('button', { name: 'Web 对话' }));
  expect(table.queryByText('等到回复')).toBeNull();
  expect(cells('模型首正文')).toEqual(['0 ms', '0 ms', '1 / 1']);
  expect(screen.getByText('查看轮次趋势 →').getAttribute('href')).toBe('/logs?view=performance&channel=web&measure=ttft_ms');
  expect(cells('查询耗时')).toEqual(['0.457 ms', '4 ms', '122']);
  expect(cells('获取连接')).toEqual(['2 ms', '7 ms', '27']);
  fireEvent.click(screen.getByRole('button', { name: '收起明细' }));
  expect(screen.getByText('模型首正文').parentElement?.textContent).toContain('0 ms');
});

it('没有明确就绪证据时状态未确认，刷新后单独显示数据库统计，撤权后清除', async () => {
  let step = 0;
  mount('overview', '/logs?metrics=full', url => {
    if (url.endsWith('overview')) return json({ checks: [], database_timing: database }, step === 2 ? 403 : 200);
    if (url === '/readyz') return json(step ? { status: 'ready', database: 'ok' } : { status: 'ready' });
    return json({}, 503);
  });
  await screen.findByText('未确认');
  expect(screen.queryByRole('table', { name: '数据库耗时' })).toBeNull();
  expect(screen.getByText('耗时读取失败')).toBeTruthy();
  step++;
  fireEvent.click(screen.getByText('刷新'));
  await screen.findByRole('table', { name: '数据库耗时' });
  step++;
  fireEvent.click(screen.getByText('刷新'));
  await screen.findByText(/权限不足/);
  expect(screen.queryByRole('table', { name: '数据库耗时' })).toBeNull();
});

it('选择群聊后才允许预览，切换目标丢弃原令牌', async () => {
  const { fetch } = mount('overview', '/logs', url => {
    if (url.endsWith('overview')) return json({ checks: ['a', 'b'].map(id => ({
      ...issue, id: 'cursor_' + id, target: 'window-' + id, action: 'ensure_cursor',
    })) });
    if (url.endsWith('/preview')) return json({
      token: 'first', title: '补建计划', impact: '只影响 a', expires_at: new Date(Date.now() + 60000).toISOString(),
    });
    return json({ items: [] });
  });
  fireEvent.click(await screen.findByText(/2 个群聊还没安排查看/));
  expect(screen.queryByText('预览影响')).toBeNull();
  fireEvent.click(screen.getByText('window-a'));
  fireEvent.click(screen.getByText('预览影响'));
  await screen.findByText('只影响 a');
  fireEvent.click(screen.getByText('window-b'));
  expect(screen.queryByText('确认执行')).toBeNull();
  expect(screen.queryByText('只影响 a')).toBeNull();
  const posts = fetch.mock.calls.filter(([, init]) => init.method === 'POST');
  expect(posts).toHaveLength(1);
  expect(JSON.parse(String(posts[0]?.[1].body))).toEqual({ action: 'ensure_cursor', target: 'window-a' });
});

it('管理员可以排查消息，空列表不引导到所有者的接入设置', async () => {
  mount('messages', '/logs?view=messages', () => json({ items: [] }), 'admin');
  await screen.findByText(/没有找到入站记录/);
  expect(screen.queryByText('查看渠道与设备 →')).toBeNull();
});
