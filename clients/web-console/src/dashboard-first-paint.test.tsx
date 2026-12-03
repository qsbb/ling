// @vitest-environment jsdom
import { act, cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from './api';
import { DashboardPage } from './components/DashboardPage';
import type { DashboardPayload } from './types';

const PAGE_PROPS = { onOpenNow: vi.fn(), onOpenChat: vi.fn(), onOpenSettings: vi.fn() };
const base = {
  schema_version: 'v1', generated_at: '2026-01-14T09:12:56Z', timezone: 'Asia/Shanghai',
};
const core = {
  ...base, scope: 'core',
  sections: { activity: {
    status: 'ok', as_of: base.generated_at, data: { state: 'running', kind: '合成当前活动' },
  } },
} satisfies DashboardPayload;
const details = {
  ...base, scope: 'details',
  sections: { timeline: {
    status: 'ok', as_of: base.generated_at,
    data: { items: [{
      experience_id: 'test-exp', summary: '合成近期生活', origin: 'user_stated', occurred_at: base.generated_at,
    }] },
  } },
} satisfies DashboardPayload;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('Dashboard primary data and details', () => {
  it('renders real core data while details are still pending, then appends fetched details', async () => {
    let finish!: (data: DashboardPayload) => void;
    const pending = new Promise<DashboardPayload>((resolve) => { finish = resolve; });
    const call = vi.spyOn(api, 'dashboard').mockImplementation(async (_, scope) =>
      scope === 'details' ? pending : core,
    );
    render(<DashboardPage {...PAGE_PROPS} />);
    expect(await screen.findByText('合成当前活动')).toBeTruthy();
    const recent = within(screen.getByTestId('dash-近期生活'));
    expect(recent.getByText('正在读取这块数据…')).toBeTruthy();
    expect(recent.queryByText(/暂时读不到/)).toBeNull();
    expect(call.mock.calls.map(([, scope]) => scope)).toEqual(['core', 'details']);
    await act(async () => finish(details));
    expect(await recent.findByText('合成近期生活')).toBeTruthy();
    expect(screen.getByText('合成当前活动')).toBeTruthy();
  });

  it('keeps a readable first screen when the detail request fails', async () => {
    vi.spyOn(api, 'dashboard').mockImplementation(async (_, scope) => {
      if (scope === 'details') throw new Error('simulated timeout');
      return core;
    });
    render(<DashboardPage {...PAGE_PROPS} />);
    expect(await screen.findByText(/部分详情未能更新/)).toBeTruthy();
    expect(screen.getByText('合成当前活动')).toBeTruthy();
    expect(screen.getByRole('button', { name: '去聊天' })).toBeTruthy();
  });

  it('accepts an old backend full response without doing a second request', async () => {
    const call = vi.spyOn(api, 'dashboard').mockResolvedValue({
      ...base, sections: { ...core.sections, ...details.sections },
    });
    render(<DashboardPage {...PAGE_PROPS} />);
    expect(await screen.findByText('合成近期生活')).toBeTruthy();
    expect(call).toHaveBeenCalledTimes(1);
  });
});
