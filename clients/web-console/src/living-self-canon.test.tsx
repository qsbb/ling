// @vitest-environment jsdom
/**
 * 运维面板「她说过的自己」：读 `GET /v1/living/self-canon` 并逐条显示。
 *
 * 必须失败于：面板没接这个接口（区块不出现）、或把私聊条目与公开条目混成
 * 一种显示（看不出哪条只在私聊里用）。接口为空时区块不出现（零内容不占位）。
 */
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { LivingSoulOpsPanel } from './components/LivingSoulOpsPanel';
import type { SelfCanonRecord } from './types';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

const ENTRIES: SelfCanonRecord[] = [
  {
    entry_id: 'public',
    category: 'meal',
    statement: '昨天吃了拉面',
    source: 'reply',
    visibility: 'actor_public',
    created_at: '2026-11-30T10:00:00Z',
    expires_at: null,
  },
  {
    entry_id: 'mine',
    category: 'plan',
    statement: '周末想去看展',
    source: 'reply',
    visibility: 'subject_private',
    created_at: '2026-11-30T10:05:00Z',
    expires_at: null,
  },
];

function install(entries: SelfCanonRecord[]): string[] {
  const calls: string[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url);
      if (url === '/v1/living/self-canon') return json({ entries });
      if (url === '/v1/living/open-loops') return json({ loops: [] });
      if (url === '/v1/living/strata') {
        return json({ stance: 'new', shared_symbols: [], milestones: [] });
      }
      if (url === '/v1/living/state') return json(null);
      if (url === '/v1/living/unsent-drafts') return json({ drafts: [] });
      return json({});
    }),
  );
  return calls;
}

describe('她说过的自己', () => {
  it('优先显示带有条件的原句，旧笔记明确标出来源不详', async () => {
    const original = '昨天吃了拉面，不过只吃了两口。';
    install([{ ...ENTRIES[0]!, basis: 'said', quote: original, persona_revision: 3 }, ENTRIES[1]!]);
    render(<LivingSoulOpsPanel />);
    const section = within(await screen.findByTestId('living-self-canon'));
    expect(section.getByText(original)).toBeTruthy();
    expect(section.queryByText('昨天吃了拉面')).toBeNull();
    expect(section.getByText(/已核对原话 · 人设版本 3/)).toBeTruthy();
    expect(section.getByText(/未核对原话/)).toBeTruthy();
  });

  it('逐条显示，并标出只在私聊里用的条目', async () => {
    const calls = install(ENTRIES);
    render(<LivingSoulOpsPanel />);

    const section = await screen.findByTestId('living-self-canon');
    expect(calls).toContain('/v1/living/self-canon');
    expect(within(section).getByText('昨天吃了拉面')).toBeTruthy();
    expect(within(section).getByText('周末想去看展')).toBeTruthy();
    const items = within(section).getAllByRole('listitem');
    expect(items).toHaveLength(2);
    expect(items[0]?.textContent).not.toContain('仅私聊');
    expect(items[1]?.textContent).toContain('仅私聊');
  });

  it('台账为空时不出现这个区块', async () => {
    const calls = install([]);
    render(<LivingSoulOpsPanel />);
    await waitFor(() => {
      expect(calls).toContain('/v1/living/self-canon');
    });
    expect(screen.queryByTestId('living-self-canon')).toBeNull();
  });
});
