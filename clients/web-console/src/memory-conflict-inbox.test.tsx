// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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

  it.each([
    ['mark_historical', 'conflict-history-mem_b', '另外 1 条将标为历史', 'mem_b'],
    ['keep_one', 'conflict-keep-mem_b', '另外 1 条将被撤回', 'mem_b'],
    ['retract_all', 'conflict-retract-all-single_value:lives_in:subject_private', '这组 2 条记忆将全部撤回', null],
  ] as const)('先核对作用范围，取消无写入，确认后只提交所选操作 %s', async (action, button, effect, keep) => {
    const onResolve = vi.fn(async (_request: import('./types').MemoryConflictResolveRequest) => ({
      action, updated_count: keep ? 1 : 2, kept_memory_id: keep,
    }));
    render(<MemoryConflictInbox onLoad={async () => sampleConflicts()} onResolve={onResolve} />);
    const open = await screen.findByTestId(button);
    fireEvent.click(open);
    expect(onResolve).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog');
    expect(dialog.textContent).toContain(effect);
    if (keep) expect(dialog.textContent).toContain('用户住在 上海');
    fireEvent.click(within(dialog).getByText('取消'));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(onResolve).not.toHaveBeenCalled();

    fireEvent.click(open);
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: /^确认/ }));
    await waitFor(() => expect(onResolve).toHaveBeenCalledOnce());
    expect(onResolve.mock.calls[0]?.[0]).toMatchObject({
      action, keep_memory_id: keep, target_memory_ids: ['mem_a', 'mem_b'],
    });
    expect(await screen.findByTestId('conflicts-notice')).toBeTruthy();
  });

  it('shows clean empty state when no conflicts exist', async () => {
    const onLoad = vi.fn(async () => ({ conflicts: [] }));
    render(<MemoryConflictInbox onLoad={onLoad} />);
    expect(await screen.findByTestId('conflicts-empty')).toBeTruthy();
  });
});
