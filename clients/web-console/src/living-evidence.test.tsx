// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { LivingSoulOpsPanel } from './components/LivingSoulOpsPanel';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function install(drafts: unknown[], state: unknown = null) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const records: Record<string, unknown> = {
      '/v1/living/state': state,
      '/v1/living/open-loops': { loops: [] },
      '/v1/living/strata': { stance: 'new', shared_symbols: [], milestones: [] },
      '/v1/living/unsent-drafts': { drafts },
      '/v1/living/self-canon': { entries: [] },
    };
    return Response.json(records[String(input)]);
  }));
}

it.each([
  [{ mentioned: true }, '已选入提示'],
  [{ mentioned: false, selected_for_prompt: false }, '未选入提示'],
  [{ mentioned: false, selected_for_prompt: true }, '已选入提示'],
  [{ mentioned: true, selected_for_prompt: true }, '回复包含草稿原文'],
])('按草稿证据显示状态 %j', async (evidence, label) => {
  install([{ ...evidence, draft_id: 'sample', text: '周末一起看展吗？', reason_unsent: '暂存' }]);
  render(<LivingSoulOpsPanel />);
  const item = (await screen.findByText('周末一起看展吗？')).closest('li');
  expect(item?.textContent).toContain(label);
  expect(item?.textContent).not.toContain('已自然提起');
});
