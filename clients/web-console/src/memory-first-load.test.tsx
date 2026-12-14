// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from './api';
import { MemoryContent, MemoryPage } from './components/MemoryPage';
import { PURGE_POLL_INTERVAL_MS, PURGE_POLL_MAX_ATTEMPTS } from './memory/forgetMachine';
import type { MemoryListResponse } from './types';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.history.replaceState(null, '', '/');
});

const response: MemoryListResponse = {
  memories: [{
    memory_id: 'm1',
    kind: 'assertion',
    text: '朋友推荐桂花茶',
    origin: 'user_statement',
    visibility: 'subject_private',
    confidence: 0.82,
    retracted: false,
    retract_reason: null,
    supersedes: null,
    superseded_by: null,
    source_event_ids: ['evt_m1'],
    valid_until: null,
    created_at: '2026-11-03T00:00:00Z',
    archived_at: null,
  }],
  limit: 50,
  total: 1,
  has_more: false,
  include: null,
};

it('loads the object directory only on demand and does not reload it after searching', async () => {
  window.history.replaceState(null, '', '/memory?tab=list');
  vi.stubGlobal('matchMedia', vi.fn(() => ({
    matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn(),
  })));
  const list = vi.spyOn(api, 'listMemories').mockResolvedValue(response);
  const objects = vi.spyOn(api, 'listMemoryObjects').mockResolvedValue({
    objects: [{ entity_id: 'self', kind: 'self', name: '她自己', aliases: [], count: 1 }],
  });
  await act(async () => { render(<MemoryContent />); });
  expect(list).toHaveBeenCalledTimes(1);
  expect(objects).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole('button', { name: /^筛选$/ }));
  await waitFor(() => expect(screen.getByRole('option', { name: '她自己' })).toBeTruthy());
  expect(objects).toHaveBeenCalledTimes(1);
  expect(objects).toHaveBeenCalledWith(expect.any(AbortSignal));

  fireEvent.change(screen.getByRole('searchbox'), { target: { value: '桂花茶' } });
  await waitFor(() => expect(list).toHaveBeenLastCalledWith(expect.objectContaining({ q: '桂花茶' })));
  expect(objects).toHaveBeenCalledTimes(1);
});

it('普通切换保留筛选，星图搜全部重置来源、会话和本地时间条件', async () => {
  window.history.replaceState(null, '', '/memory?tab=content');
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  vi.spyOn(api, 'listMemoryObjects').mockResolvedValue({ objects: [] });
  vi.spyOn(api, 'memoryGraphEvents').mockResolvedValue({
    part: 'events', graph_version: '1', state: 'ready', generated_at: null,
    limit: 100, offset: 0, total_events: 0, has_more: false, events: [],
  });
  const list = vi.spyOn(api, 'listMemories').mockImplementation(async params =>
    params?.source || params?.conversationScope ? { ...response, memories: [], total: 0 } : response,
  );
  render(<MemoryPage />);
  await waitFor(() => expect(list).toHaveBeenCalledOnce());
  fireEvent.click(screen.getByRole('button', { name: /^筛选$/ }));
  fireEvent.change(screen.getByTestId('mem-source'), { target: { value: 'astrbot_memory_companion' } });
  fireEvent.change(screen.getByLabelText(/^会话/), { target: { value: 'group' } });
  fireEvent.change(screen.getByLabelText(/^记下时间/), { target: { value: '7d' } });
  const limited = expect.objectContaining({ source: 'astrbot_memory_companion', conversationScope: 'group' });
  await waitFor(() => expect(list).toHaveBeenLastCalledWith(limited));
  fireEvent.click(screen.getByTestId('mem-subtab-graph'));
  list.mockClear();
  fireEvent.click(screen.getByTestId('mem-subtab-content'));
  await waitFor(() => expect(list).toHaveBeenLastCalledWith(limited));
  fireEvent.click(screen.getByTestId('mem-subtab-graph'));
  list.mockClear();
  fireEvent.change(screen.getByTestId('mg-theme-search'), { target: { value: '桂花茶' } });
  fireEvent.click(screen.getByRole('button', { name: '搜全部记忆' }));
  await waitFor(() => expect(list).toHaveBeenCalledWith(expect.objectContaining({
    q: '桂花茶', source: null, conversationScope: null, kind: null, objectId: null,
  })));
  expect(list).toHaveBeenCalledOnce();
  expect((await screen.findAllByText('朋友推荐桂花茶')).length).toBeGreaterThan(0);
  expect((screen.getByLabelText(/^记下时间/) as HTMLSelectElement).value).toBe('all');
});

it('组件卸载后停止已启动的删除进度轮询', async () => {
  vi.useFakeTimers();
  try {
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
    vi.spyOn(api, 'listMemories').mockResolvedValue(response);
    vi.spyOn(api, 'forgetAllMemories').mockResolvedValue({
      tombstone_id: 'purge_1', generation: 2, events_cancelled: 3, state: 'pending',
    });
    const poll = vi.spyOn(api, 'purgeStatus').mockResolvedValue({ items: [{
      tombstone_id: 'purge_1', state: 'running', requested_at: '2026-11-09T05:00:00+00:00',
      completed_at: null, memories_deleted: 0, episodes_deleted: 0, core_deleted: 0,
      awareness_deleted: 0, embeddings_deleted: 0, entities_deleted: 0, retrieval_logs_deleted: 0,
      events_cancelled: 3, events_scrubbed: 0, error_code: null,
    }] });
    const { unmount } = render(<MemoryContent tab="privacy" />);
    fireEvent.click(screen.getByRole('button', { name: '遗忘全部记忆…' }));
    fireEvent.click(screen.getByRole('checkbox', { name: /我明白/ }));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '确认遗忘全部' })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(PURGE_POLL_INTERVAL_MS * 3); });
    const before = poll.mock.calls.length;
    expect(before).toBeGreaterThan(0);
    unmount();
    await vi.advanceTimersByTimeAsync(PURGE_POLL_INTERVAL_MS * PURGE_POLL_MAX_ATTEMPTS * 2);
    expect(poll).toHaveBeenCalledTimes(before);
    expect(vi.getTimerCount()).toBe(0);
  } finally {
    vi.useRealTimers();
  }
});
