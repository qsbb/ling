// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from './api';
import { MemoryContent } from './components/MemoryPage';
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
