// @vitest-environment jsdom
import { StrictMode } from 'react';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api, ApiError } from './api';
import { MemoryGraphWorkspace } from './components/MemoryGraphWorkspace';
import { useGraphPage } from './components/memory/useGraphPage';
import { memoryQueryFromHref, memoryTabFromHref } from './memory/memoryHelpers';
import { MemoryPage } from './components/MemoryPage';
import { listConnections } from './components/MemoryStarMap';
import type { MemoryGraphEvents, MemoryGraphThemes, MemoryRecord } from './types';

const at = '2026-12-10T08:00:00Z';
const base = {
  summary_origin: 'source_compilation', source_visibility: 'subject_private',
  source_window_id: null, confidence: null,
};
const events: MemoryGraphEvents = {
  part: 'events', graph_version: '1', state: 'ready', generated_at: null,
  limit: 100, offset: 0, total_events: 3, has_more: false,
  events: ['e1','e2','e3'].map(id => ({
    ...base, id, summary: '合成事件' + id, occurred_start: at, occurred_end: at,
    source_event_ids: [], source_count: 1, source_ids: ['m' + id],
  })),
};
const themes: MemoryGraphThemes = {
  part: 'themes', state: 'ready', total_themes: 1,
  themes: [{
    ...base, id: 't1', period_start: at, period_end: at, summary: '散步',
    event_ids: ['e2', 'e3'], topic_terms: ['公园'],
  }],
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function start() {
  return renderHook(
    ({ active, offset }) => useGraphPage(active, { limit: 100, offset, from_at: at }, 0),
    { initialProps: { active: true, offset: 0 }, wrapper: StrictMode },
  );
}

it('先读事件，主题失败只重试一次主题，同时点击不会重复提交', async () => {
  const first = vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue(events);
  let fail!: (reason: Error) => void;
  const rest = vi.spyOn(api, 'memoryGraphThemes')
    .mockImplementationOnce(() => new Promise((_, reject) => { fail = reject; }))
    .mockResolvedValue(themes);
  const { result } = start();
  await waitFor(() => expect(result.current.phase).toBe('loading'));
  expect(result.current.graph.data?.events).toEqual(events.events);
  expect(result.current.graph.data?.unclustered_event_ids).toEqual([]);
  await act(async () => fail(new ApiError(503, 'internal', '模拟故障')));
  expect(result.current.phase).toBe('failed');
  expect(result.current.graph.data?.events).toHaveLength(3);
  await act(async () => { result.current.retryThemes(); result.current.retryThemes(); });
  expect(first).toHaveBeenCalledTimes(1);
  expect(rest).toHaveBeenCalledTimes(2);
  expect(result.current.graph.data?.unclustered_event_ids).toEqual(['e1']);
  expect(result.current.graph.data?.themes).toEqual(themes.themes);
});

it.each(['purge', 'forbidden'])('读取主题时发生 %s，清除事件与计数', async scenario => {
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue(events);
  const rest = vi.spyOn(api, 'memoryGraphThemes');
  if (scenario === 'purge') rest.mockResolvedValue({ ...themes, state: 'purging', total_themes: 0, themes: [] });
  else rest.mockRejectedValue(new ApiError(403, 'forbidden', '无权限'));
  const { result } = start();
  await waitFor(() => expect(rest).toHaveBeenCalledOnce());
  if (scenario === 'purge') expect(result.current.graph.data).toMatchObject({ state: 'purging', events: [], total_events: 0 });
  else expect(result.current.graph).toMatchObject({ status: 'error', data: null });
  expect(result.current.phase).toBe('ready');
});

it('退到另一分区时清空已取得的正文，迟到的主题不能在重新进入时覆盖新数据', async () => {
  const first = vi.spyOn(api, 'memoryGraphEvents').mockResolvedValueOnce(events)
    .mockResolvedValue({ ...events, events: [], total_events: 0 });
  let release!: (response: MemoryGraphThemes) => void;
  const rest = vi.spyOn(api, 'memoryGraphThemes')
    .mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
  const { result, rerender } = start();
  await waitFor(() => expect(result.current.graph.data?.events).toHaveLength(3));
  rerender({ active: false, offset: 0 });
  expect(result.current.graph.data).toBeNull();
  expect(rest.mock.calls[0]![1].aborted).toBe(true);
  rerender({ active: true, offset: 0 });
  await waitFor(() => expect(first).toHaveBeenCalledTimes(2));
  await act(async () => release(themes));
  expect(rest).toHaveBeenCalledOnce();
  expect(result.current.graph.data).toMatchObject({ total_events: 0, events: [], themes: [] });
});

it('旧接口已返回完整星图时不再请求主题', async () => {
  const { part: _events, ...page } = events;
  const { part: _themes, ...groups } = themes;
  const full = { ...page, ...groups, unclustered_event_ids: ['e1'] };
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue(full);
  const rest = vi.spyOn(api, 'memoryGraphThemes');
  const { result } = start();
  await waitFor(() => expect(result.current.graph.data).toEqual(full));
  expect(rest).not.toHaveBeenCalled();
});

it('请求的分段、日期、记录编号互不混用', async () => {
  const fetcher = vi.fn(async (_path: string, _init: RequestInit) => Response.json({}));
  vi.stubGlobal('fetch', fetcher);
  const { signal } = new AbortController();
  await api.memoryGraphEvents({ from_at: at, offset: 100 }, signal);
  await api.memoryGraphThemes({ from_at: at }, signal);
  await api.memoryGraphTheme('t1', signal, { from_at: at });
  await api.listMemories({ memoryId: 'm1', signal });
  const urls = fetcher.mock.calls.map(([path]) => new URL(path, 'http://testserver'));
  expect(urls.map(u => u.searchParams.get('part'))).toEqual(['events', 'themes', null, null]);
  expect(urls.map(u => u.searchParams.get('from_at'))).toEqual([at, at, at, null]);
  expect(urls.map(u => u.searchParams.get('offset'))).toEqual(['100', null, null, null]);
  expect(urls[3]!.searchParams.get('memory_id')).toBe('m1');
});

it('普通列表只展示选中记录的同源与纠正关系，同月相邻条目仅标为时间关系', () => {
  const make = (id: string, sources: string[], day: string): MemoryRecord => ({
    memory_id: id, source_event_ids: sources, text: id, kind: 'assertion', created_at: day,
    visibility: 'subject_private', origin: 'user_statement', confidence: 1,
    supersedes: null, superseded_by: null, valid_until: null, archived_at: null,
    retracted: false, retract_reason: null,
  });
  const row = make('m1', ['s1'], at);
  const next = { ...make('m2', ['s1'], '2026-12-12'), supersedes: 'm1' };
  const connections = listConnections([
    row, next, make('m3', ['s1'], '2026-09-03'), make('m4', ['s2'], '2026-12-09'),
    make('m5', ['s2'], '2026-09-04'),
  ], row);
  expect(connections.map(c => [c.row.memory_id, c.kind])).toEqual([
    ['m2', 'correction'], ['m3', 'source'], ['m4', 'same-year'], ['m2', 'same-year'],
  ]);
});

it.each([true, false])('从来源返回时重新核验事件，仍可见时才恢复焦点并读取新正文（可见 %s）', async visible => {
  const current = visible ? events : { ...events, events: [events.events[0]!], total_events: 1 };
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValueOnce(events).mockResolvedValue(current);
  vi.spyOn(api, 'memoryGraphThemes').mockResolvedValueOnce(themes)
    .mockResolvedValue(visible ? themes : { ...themes, themes: [], total_themes: 0 });
  const detail = (text: string) => ({
    ...events.events[1]!,
    sources: [{
      source_id: 'm2', source_kind: 'memory', text, occurred_at: at, origin: 'user_statement',
      visibility: 'subject_private', source_visibility: 'subject_private', source_window_id: null,
      source_message_id: null, source_event_ids: [], can_open_original: false,
    }],
  });
  const read = vi.spyOn(api, 'memoryGraphEvent')
    .mockResolvedValueOnce(detail('返回前的内容')).mockResolvedValue(detail('重新核验的内容'));
  const open = vi.fn();
  const view = (active: boolean) => <MemoryGraphWorkspace active={active} onFindRecord={open} />;
  const { rerender, container } = render(view(true));
  const node = () => container.querySelector<HTMLButtonElement>('button[data-event-id="e2"]');
  await waitFor(() => expect(node()).toBeTruthy());
  fireEvent.click(node()!);
  fireEvent.click(await screen.findByText(/在列表中查看记忆/));
  expect(open).toHaveBeenCalledWith('m2');
  rerender(view(false));
  expect(screen.queryByText('返回前的内容')).toBeNull();
  rerender(view(true));
  await waitFor(() => expect(container.querySelector('button[data-event-id="e1"]')).toBeTruthy());
  if (visible) {
    expect(document.activeElement).toBe(node());
    expect(node()?.getAttribute('aria-pressed')).toBe('true');
    expect(await screen.findByText('重新核验的内容')).toBeTruthy();
    expect(read).toHaveBeenCalledTimes(2);
  } else {
    expect(node()).toBeNull();
    expect(read).toHaveBeenCalledOnce();
  }
  expect(screen.queryByText('返回前的内容')).toBeNull();
});

it.each(['abc?def', 'abc%3Fdef', 'abc?x&memory_id=m2'])('来源编号带问号 %s 时不得读取缩短后的记录或整个记忆库', async id => {
  const list = vi.spyOn(api, 'listMemories');
  const graph = vi.spyOn(api, 'memoryGraphEvents');
  window.history.replaceState(null, '', '/memory?memory_id=' + id);
  try {
    render(<MemoryPage />);
    expect(await screen.findByText(/无效的记忆编号/)).toBeTruthy();
    expect(list).not.toHaveBeenCalled();
    expect(graph).not.toHaveBeenCalled();
  } finally {
    window.history.replaceState(null, '', '/');
  }
});

it('搜索里的问号属于内容，后面的参数仍然参与路由', () => {
  expect(memoryTabFromHref('/memory?q=x?y&tab=content')).toBe('content');
  expect(memoryQueryFromHref('/memory?q=x?y&tab=content')).toBe('x?y');
  expect(memoryQueryFromHref('/memory?q=x%3Fy&tab=content')).toBe('x?y');
});

it.each(['member', 'source', 'title', 'event', 'unchanged'])('展开详情时核对已显示的记忆及其来源 %s', async change => {
  const page = vi.spyOn(api, 'memoryGraphEvents').mockResolvedValueOnce(events)
    .mockResolvedValue({ ...events, total_events: 0, events: [] });
  vi.spyOn(api, 'memoryGraphThemes').mockResolvedValue(themes);
  const members = events.events.slice(1).map(item => ({ ...item, sources: [] }));
  if (change === 'member') members.shift();
  if (change === 'source') members[0]!.source_ids = ['replacement'];
  if (change === 'event') members[0]!.summary = '已经更改';
  const theme = themes.themes[0]!;
  vi.spyOn(api, 'memoryGraphTheme').mockResolvedValue({
    ...theme, summary: change === 'title' ? '更新的主题' : theme.summary,
    events: members, event_ids: members.map(item => item.id),
  });
  vi.spyOn(api, 'memoryGraphEvent').mockResolvedValue(members[0]!);
  const { container } = render(<MemoryGraphWorkspace />);
  const button = await screen.findByTestId('mg-theme-node');
  fireEvent.click(change === 'event' ? container.querySelector('button[data-event-id="e2"]')! : button);
  if (change === 'unchanged') {
    await screen.findByTestId('mg-theme-inspector');
    await waitFor(() => expect(screen.getByText('合成事件e2', { selector: '.mg-event-star__label' })).toBeTruthy());
    expect(page).toHaveBeenCalledOnce();
  } else {
    await waitFor(() => expect(page).toHaveBeenCalledTimes(2));
    expect(screen.queryByTestId('mg-theme-inspector')).toBeNull();
    expect(screen.queryAllByTestId('mg-event-node')).toHaveLength(0);
  }
});

it.each(['page', 'theme', 'cross-page', 'removed'])('切换视图后只恢复复核过的选中项和镜头 %s', async mode => {
  const outside = mode === 'cross-page' || mode === 'removed';
  const page = outside ? { ...events, events: events.events.slice(0, 2), has_more: true } : events;
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue(page);
  vi.spyOn(api, 'memoryGraphThemes').mockResolvedValueOnce(themes)
    .mockResolvedValue(mode === 'removed' ? { ...themes, themes: [], total_themes: 0 } : themes);
  const members = events.events.slice(1).map(item => ({ ...item, sources: [] }));
  const themeRead = vi.spyOn(api, 'memoryGraphTheme').mockResolvedValue({ ...themes.themes[0]!, events: members });
  const eventRead = vi.spyOn(api, 'memoryGraphEvent').mockResolvedValue(members[1]!);
  const view = (active: boolean) => <MemoryGraphWorkspace active={active} />;
  const { rerender, container } = render(view(true));
  const node = () => container.querySelector<HTMLButtonElement>('button[data-event-id="e3"][data-testid="mg-event-node"]');
  const theme = await screen.findByTestId('mg-theme-node');
  if (mode !== 'page') {
    fireEvent.click(theme);
    await screen.findByTestId('mg-theme-events');
  }
  if (mode !== 'theme') {
    await waitFor(() => expect(node()).toBeTruthy());
    fireEvent.click(node()!);
    await screen.findByTestId('mg-event-inspector');
  }
  const world = () => screen.getByTestId('mg-star-world').style.transform;
  const viewport = container.querySelector<HTMLElement>('.mg-viewport')!;
  const initial = world();
  fireEvent.keyDown(viewport, { key: 'ArrowLeft' });
  const moved = world();
  expect(moved).not.toBe(initial);
  rerender(view(false));
  expect(screen.queryByTestId('mg-star-stage')).toBeNull();
  expect(screen.queryByTestId('mg-event-inspector')).toBeNull();
  rerender(view(true));
  await screen.findByTestId('mg-star-stage');
  if (mode === 'removed') {
    expect(eventRead).toHaveBeenCalledOnce();
    expect(themeRead).toHaveBeenCalledOnce();
    expect(screen.queryByTestId('mg-event-inspector')).toBeNull();
    expect(node()).toBeNull();
    return;
  }
  await waitFor(() => expect(mode === 'theme' ? themeRead : eventRead).toHaveBeenCalledTimes(2));
  const picked = mode === 'theme' ? screen.getByTestId('mg-theme-node') : node();
  expect(picked?.getAttribute('aria-pressed')).toBe('true');
  expect(document.activeElement).toBe(picked);
  expect(world()).toBe(moved);
  if (outside) expect(themeRead).toHaveBeenCalledTimes(2);
});

it('详情摘要支持按钮与竖直手势，横滑和正文滚动不折叠', async () => {
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue(events);
  vi.spyOn(api, 'memoryGraphThemes').mockResolvedValue(themes);
  vi.spyOn(api, 'memoryGraphEvent').mockResolvedValue({ ...events.events[0]!, sources: [] });
  const { container } = render(<MemoryGraphWorkspace />);
  await screen.findByTestId('mg-theme-node');
  fireEvent.click(container.querySelector('button[data-event-id="e1"]')!);
  const panel = await screen.findByTestId('mg-event-inspector');
  const handle = screen.getByTestId('mg-sheet-toggle');
  const swipe = (target: Element, dx: number, dy: number) => {
    fireEvent.pointerDown(target, { pointerId: 5, pointerType: 'touch', clientX: 100, clientY: 300 });
    fireEvent.pointerUp(target, { pointerId: 5, pointerType: 'touch', clientX: 100 + dx, clientY: 300 + dy });
  };
  const expanded = () => handle.getAttribute('aria-expanded');
  const head = panel.querySelector('.mg-inspector__head')!;
  expect(expanded()).toBe('false');
  swipe(head, 0, -80);
  expect(expanded()).toBe('true');
  swipe(panel.querySelector('.mg-inspector__body')!, 0, 80);
  swipe(head, 100, 40);
  expect(expanded()).toBe('true');
  swipe(head, 0, 80);
  expect(expanded()).toBe('false');
  fireEvent.click(handle);
  expect(expanded()).toBe('true');
  fireEvent.click(handle);
  expect(expanded()).toBe('false');
  expect(container.querySelector('button[data-event-id="e1"]')?.getAttribute('aria-pressed')).toBe('true');
});

it('星图能重试中断的阶段整理，普通经历全部完成也不隐藏入口', async () => {
  const interrupted = { ...events, graph_version: 'gist-v1', pending: 0, retryable: 1 };
  const running = { ...interrupted, pending: 2, retryable: 0 };
  const load = vi.spyOn(api, 'memoryGraphEvents').mockResolvedValueOnce(interrupted).mockResolvedValue(running);
  vi.spyOn(api, 'memoryGraphThemes').mockResolvedValue(themes);
  const retry = vi.spyOn(api, 'refreshGists').mockResolvedValue({ queued: 1 });
  render(<MemoryGraphWorkspace active />);
  const button = await screen.findByRole('button', { name: '重试 1 项中断的整理' });
  expect(screen.queryByText('0 段待整理')).toBeNull();
  fireEvent.click(button);
  expect(retry).toHaveBeenCalledExactlyOnceWith('retry');
  await screen.findByText('2 段待整理');
  expect(load).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole('button', { name: /重试.*整理/ })).toBeNull();
});

it('后台停止时不让失败项诱导用户点击重试', async () => {
  const paused = { ...events, graph_version: 'gist-v1', pending: 1, retryable: 1, gist_processing: false };
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue(paused);
  vi.spyOn(api, 'memoryGraphThemes').mockResolvedValue(themes);
  render(<MemoryGraphWorkspace active />);
  await screen.findByText(/整理已暂停/);
  expect(screen.queryByRole('button', { name: /重试.*整理/ })).toBeNull();
});

it.each([
  [59, '2 段待整理'],
  [60, '2 段待整理 · 最久 1 分钟'],
  [7199, '2 段待整理 · 最久 1 小时'],
  [172800, '2 段待整理 · 最久 2 天'],
] as const)('在星图中显示当前可见批次已等的时间（%s 秒）', async (age, label) => {
  const progress = {
    ...events, graph_version: 'gist-v1', pending: 2, retryable: 0, oldest_pending_seconds: age,
  };
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue(progress);
  vi.spyOn(api, 'memoryGraphThemes').mockResolvedValue(themes);
  render(<MemoryGraphWorkspace active />);
  const status = await screen.findByText(/段待整理/);
  expect(status.textContent).toBe(label);
  expect(screen.queryByRole('button', { name: /重试.*整理/ })).toBeNull();
});

it('连续翻页和后加载的主题沿用同一快照，手动刷新及重新进入时重新开始', async () => {
  const data = { ...events, graph_version: 'gist-v1', snapshot: 'same-range' };
  const pages = vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue(data);
  const groups = vi.spyOn(api, 'memoryGraphThemes').mockResolvedValue(themes);
  const { result, rerender } = renderHook(
    ({ active, offset, revision }) => useGraphPage(active, { limit: 100, offset, from_at: at }, revision),
    { initialProps: { active: true, offset: 0, revision: 0 }, wrapper: StrictMode },
  );
  await waitFor(() => expect(groups).toHaveBeenCalledOnce());
  expect(groups.mock.calls[0]![0]).toMatchObject({ snapshot: 'same-range' });
  rerender({ active: true, offset: 100, revision: 0 });
  await waitFor(() => expect(groups).toHaveBeenCalledTimes(2));
  expect(pages.mock.calls[1]![0]).toMatchObject({ snapshot: 'same-range', offset: 100 });
  rerender({ active: true, offset: 100, revision: 1 });
  await waitFor(() => expect(groups).toHaveBeenCalledTimes(3));
  expect(pages.mock.calls[2]![0]).not.toHaveProperty('snapshot');
  rerender({ active: false, offset: 100, revision: 1 });
  expect(result.current.graph.data).toBeNull();
  rerender({ active: true, offset: 100, revision: 1 });
  await waitFor(() => expect(groups).toHaveBeenCalledTimes(4));
  expect(pages.mock.calls[3]![0]).not.toHaveProperty('snapshot');
});

it('主题接口拒绝旧快照时连同已展示的标题一起清除', async () => {
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue({ ...events, snapshot: 'old' });
  const groups = vi.spyOn(api, 'memoryGraphThemes').mockRejectedValue(
    new ApiError(422, 'invalid_request', '翻页位置已失效'),
  );
  const { result } = start();
  await waitFor(() => expect(groups).toHaveBeenCalledOnce());
  expect(result.current.graph).toMatchObject({ status: 'error', data: null });
});

it('星图请求在事件和主题两条实际地址上传递快照', async () => {
  const fetcher = vi.fn(async (_path: string, _init: RequestInit) => Response.json({}));
  vi.stubGlobal('fetch', fetcher);
  const { signal } = new AbortController();
  const range = { from_at: at, snapshot: 'opaque-1==' };
  await api.memoryGraphEvents({ ...range, offset: 100 }, signal);
  await api.memoryGraphThemes(range, signal);
  const urls = fetcher.mock.calls.map(([path]) => new URL(path, 'http://testserver'));
  expect(urls.map(u => u.searchParams.get('snapshot'))).toEqual([range.snapshot, range.snapshot]);
});

it('旧快照失效只请求回到首页一次，新请求丢弃原来的位置', async () => {
  const pages = vi.spyOn(api, 'memoryGraphEvents')
    .mockResolvedValueOnce({ ...events, snapshot: 'old' })
    .mockRejectedValueOnce(new ApiError(422, 'invalid_request', '重新浏览'))
    .mockResolvedValue({ ...events, snapshot: 'new' });
  vi.spyOn(api, 'memoryGraphThemes').mockResolvedValue(themes);
  const restart = vi.fn();
  const { result, rerender } = renderHook(
    ({ offset }) => useGraphPage(true, { limit: 100, offset }, 0, restart),
    { initialProps: { offset: 0 }, wrapper: StrictMode },
  );
  await waitFor(() => expect(result.current.graph.data?.snapshot).toBe('old'));
  rerender({ offset: 100 });
  await waitFor(() => expect(restart).toHaveBeenCalledOnce());
  expect(result.current.graph.data).toBeNull();
  expect(pages.mock.calls[1]![0]).toMatchObject({ snapshot: 'old' });
  rerender({ offset: 0 });
  await waitFor(() => expect(result.current.graph.data?.snapshot).toBe('new'));
  expect(pages.mock.calls[2]![0]).not.toHaveProperty('snapshot');
  expect(restart).toHaveBeenCalledOnce();
});

it('全图按新读取的范围撤下已不可见的标题和缺少成员的旧星云', async () => {
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue(events);
  vi.spyOn(api, 'memoryGraphThemes').mockResolvedValue({
    ...themes, points: [['e1', at, '合成事件e1'], ['e3', at, '更正后的标题'], ['off-page', at, '远处的书店']],
  });
  const { result, rerender } = start();
  await waitFor(() => expect(result.current.graph.data?.points).toHaveLength(3));
  expect(result.current.graph.data?.events.map(event => event.id)).toEqual(['e1']);
  expect(result.current.graph.data?.themes).toEqual([]);
  expect(JSON.stringify(result.current.graph.data)).not.toContain('合成事件e3');
  rerender({ active: false, offset: 0 });
  expect(result.current.graph.data).toBeNull();
});
