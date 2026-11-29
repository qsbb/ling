// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryConflictInbox } from './components/MemoryConflictInbox';
import { memoryTabFromHref, memoryTabHref } from './components/MemoryPage';
import type { MemoryConflictsResponse } from './types';

afterEach(cleanup);

function sampleConflicts(): MemoryConflictsResponse {
  return {
    conflicts: [
      {
        conflict_id: 'single_value:lives_in:subject_private',
        kind: 'single_value_slot',
        slot: 'lives_in',
        visibility: 'subject_private',
        reason: '同一单值槽位存在多条现行不同陈述',
        items: [
          {
            memory_id: 'mem_a',
            text: '用户住在 北京',
            value: '北京',
            origin: 'user_statement',
            confidence: 0.9,
            created_at: '2026-11-01T10:00:00Z',
            source_event_ids: ['turn:t1'],
          },
          {
            memory_id: 'mem_b',
            text: '用户住在 上海',
            value: '上海',
            origin: 'user_statement',
            confidence: 0.9,
            created_at: '2026-11-10T10:00:00Z',
            source_event_ids: ['turn:t2'],
          },
        ],
      },
    ],
  };
}

describe('MemoryConflictInbox', () => {
  it('supports ?tab=conflicts deep link routing', () => {
    expect(memoryTabFromHref('/memory?tab=conflicts')).toBe('conflicts');
    expect(memoryTabHref('conflicts')).toBe('/memory?tab=conflicts');
  });

  it('renders conflict clusters and resolves via mark_historical', async () => {
    const onLoad = vi.fn(async () => sampleConflicts());
    const onResolve = vi.fn(async (_request: import('./types').MemoryConflictResolveRequest) => ({
      action: 'mark_historical' as const,
      updated_count: 1,
      kept_memory_id: 'mem_b',
    }));

    render(<MemoryConflictInbox onLoad={onLoad} onResolve={onResolve} />);

    expect(await screen.findByText('用户住在 北京')).toBeTruthy();
    expect(screen.getByText('用户住在 上海')).toBeTruthy();

    fireEvent.click(screen.getByTestId('conflict-history-mem_b'));

    await waitFor(() => {
      expect(onResolve).toHaveBeenCalledTimes(1);
    });
    expect(onResolve.mock.calls[0]?.[0]).toMatchObject({
      action: 'mark_historical',
      keep_memory_id: 'mem_b',
      target_memory_ids: ['mem_a', 'mem_b'],
    });
    expect(await screen.findByTestId('conflicts-notice')).toBeTruthy();
  });

  it('shows clean empty state when no conflicts exist', async () => {
    const onLoad = vi.fn(async () => ({ conflicts: [] }));
    render(<MemoryConflictInbox onLoad={onLoad} />);
    expect(await screen.findByTestId('conflicts-empty')).toBeTruthy();
  });
});
