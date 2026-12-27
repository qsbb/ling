// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRecallDebugger } from './components/MemoryRecallDebugger';
import { memoryTabFromHref, memoryTabHref } from './components/MemoryPage';
import type { MemoryRecallDebugRequest, MemoryRecallDebugResponse } from './types';

afterEach(cleanup);

function sampleResponse(overrides: Partial<MemoryRecallDebugResponse> = {}): MemoryRecallDebugResponse {
  return {
    query: '我以前住在哪里？',
    scope: 'private',
    strategy: 'rrf+mmr (assertion+episode)',
    skipped_reason: null,
    history_mode: true,
    diagnostics: {
      assertion_paths: { recent: 10, hot: 3, keyword: 2, entity: 1, union_total: 12 },
      episode_fetched: 5,
      episode_deduped: 2,
      filtered_out: 4,
      absolute_gate_rejected: 3,
      relative_floor_rejected: 1,
      budget_truncated: 0,
    },
    hits: [
      {
        memory_id: 'mem_1',
        kind: 'assertion',
        usage: 'history',
        text: '用户住在 北京',
        origin: 'user_statement',
        visibility: 'subject_private',
        confidence: 0.9,
        score: 0.016129,
        raw_signals: { bm25: 2.41, cosine: 0.812, rerank: null, entity_hit: true },
        valid_until: '2026-06-01T00:00:00Z',
        source_event_ids: ['turn:t1'],
      },
    ],
    rendered_evidence: '以前的情况（不代表现在）：\n- 用户住在 北京',
    ...overrides,
  };
}

describe('MemoryRecallDebugger', () => {
  it('supports ?tab=debug deep link routing', () => {
    expect(memoryTabFromHref('/memory?tab=debug')).toBe('debug');
    expect(memoryTabHref('debug')).toBe('/memory?tab=debug');
  });

  it('submits query with scope/history options and renders diagnostics & grouped hits', async () => {
    const onRun = vi.fn(async (_request: MemoryRecallDebugRequest) => sampleResponse());
    render(<MemoryRecallDebugger onRun={onRun} />);

    fireEvent.change(screen.getByTestId('recall-debug-query'), {
      target: { value: '我以前住在哪里？' },
    });
    fireEvent.click(screen.getByTestId('recall-debug-scope-group'));
    fireEvent.click(screen.getByTestId('recall-debug-history'));
    fireEvent.click(screen.getByTestId('recall-debug-submit'));

    await waitFor(() => {
      expect(onRun).toHaveBeenCalledTimes(1);
    });
    expect(onRun.mock.calls[0]?.[0]).toEqual({
      query: '我以前住在哪里？',
      scope: 'group',
      include_history: true,
      limit: 8,
    });

    expect(await screen.findByTestId('recall-debug-diagnostics')).toBeTruthy();
    expect(screen.getByText('用户住在 北京')).toBeTruthy();
    expect(screen.getByText('BM25 2.41')).toBeTruthy();
    expect(screen.getByText('Cosine 0.812')).toBeTruthy();
    expect(screen.getByText('实体命中')).toBeTruthy();
    expect(screen.getByTestId('recall-debug-rendered').textContent).toContain('用户住在 北京');
  });

  it('shows zero-injection notice when hits are empty', async () => {
    const onRun = vi.fn(async (_request: MemoryRecallDebugRequest) =>
      sampleResponse({
        hits: [],
        rendered_evidence: '',
        skipped_reason: 'low_information_greeting',
      }),
    );
    render(<MemoryRecallDebugger onRun={onRun} />);

    fireEvent.change(screen.getByTestId('recall-debug-query'), { target: { value: '你好' } });
    fireEvent.click(screen.getByTestId('recall-debug-submit'));

    expect(await screen.findByTestId('recall-debug-zero')).toBeTruthy();
    expect(screen.getByTestId('recall-debug-skipped')).toBeTruthy();
  });

  it('分别显示大意候选、选中结果和有导入依据的经历，原话为零时不误报没有经历', async () => {
    const sample = sampleResponse();
    const base = { ...sample.hits[0]!, kind: 'gist', usage: 'gist' };
    render(<MemoryRecallDebugger onRun={async () => ({
      ...sample, diagnostics: { ...sample.diagnostics, episode_fetched: 0, episode_deduped: 0,
        gist_candidates: 4, recent_candidates: 0 },
      hits: [
        { ...base, memory_id: 'a', text: '旧事里提到了银杏。', has_archive: true },
        { ...base, memory_id: 'b', text: '也聊过旧书店的灯影。', has_archive: false },
      ],
    })} />);
    fireEvent.change(screen.getByTestId('recall-debug-query'), { target: { value: '记得旧书店吗？' } });
    fireEvent.click(screen.getByTestId('recall-debug-submit'));
    const summary = (await screen.findByTestId('recall-debug-diagnostics')).textContent;
    expect(summary).toContain('大意候选 4');
    expect(summary).toContain('选中大意 2');
    expect(summary).toContain('其中含导入 1');
    expect(screen.getByText('经历大意 · 2')).toBeTruthy();
    expect(screen.getByText('含导入摘要').closest('li')?.textContent).toContain('旧事里提到了银杏');
    expect(screen.queryByText('gist · 2')).toBeNull();
  });
});
