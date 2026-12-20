// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { act, cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from './api';
import { DashboardPage } from './components/DashboardPage';

// The same examples pass through the FastAPI OpenAPI validator.
const { core, details, legacy } = JSON.parse(readFileSync('../../tests/fixtures/dashboard-panels.json', 'utf8'));
const props = { onOpenNow: vi.fn(), onOpenChat: vi.fn(), onOpenSettings: vi.fn() };
const card = (title: string) => within(screen.getByTestId('dash-' + title));
const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('shows current activity and recent changes before the schedule, then distinguishes denial, fault and no record', async () => {
  let finish!: (value: Response) => void;
  const waiting = new Promise<Response>(resolve => { finish = resolve; });
  const fetcher = vi.fn().mockResolvedValueOnce(response(core)).mockReturnValueOnce(waiting);
  vi.stubGlobal('fetch', fetcher);
  render(<DashboardPage {...props} />);
  expect(await screen.findByText('画水彩')).toBeTruthy();
  expect(screen.getByText('给薄荷浇了水')).toBeTruthy();
  expect(card('今天的安排').getByText(/正在读取/)).toBeTruthy();
  expect(card('手机').getByText(/正在读取/)).toBeTruthy();
  expect(screen.queryByText(/暂时读不到/)).toBeNull();
  expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
    '/v1/dashboard?scope=core&layout=overview', '/v1/dashboard?scope=details&layout=overview',
  ]);
  await act(async () => finish(response(details)));
  expect(await card('关系').findByText(/尚无关系记录/)).toBeTruthy();
  expect(card('关系').queryByText(/熟悉度/)).toBeNull();
  expect(card('最近记住的事').getByText(/无权查看/)).toBeTruthy();
  expect(card('最近记住的事').queryByText('重试')).toBeNull();
  expect(card('渠道与模型').getByText(/暂时读不到/)).toBeTruthy();
  expect(card('渠道与模型').getByText('重试')).toBeTruthy();
  expect(card('今天的安排').getByText('暂无日程')).toBeTruthy();
  expect(screen.getByText('画水彩')).toBeTruthy();
});

it('reads legacy full results once, keeps recorded zeroes and distinguishes an absent section', async () => {
  const fetcher = vi.fn().mockResolvedValue(response(legacy));
  vi.stubGlobal('fetch', fetcher);
  render(<DashboardPage {...props} />);
  expect(await screen.findByText('熟悉度 0.00')).toBeTruthy();
  expect(card('最近记住的事').getByText(/未返回/)).toBeTruthy();
  expect(card('最近记住的事').queryByText(/暂时读不到/)).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it('rejects bad panel values locally instead of displaying zero, no data or private media', async () => {
  const bad = structuredClone(legacy);
  bad.sections.relationship.data = { trust: 0 };
  bad.sections.timeline = { status: 'ok', data: { items: 'not a list' } };
  bad.sections.media = { ...core.sections.media, data: { ...core.sections.media.data, activity_id: 'secret' } };
  bad.sections.memories = { status: 'unavailable', data: { items: ['secret'] } };
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response(bad)));
  const result = await api.dashboard();
  expect(result.sections.relationship?.status).toBe('unavailable');
  expect(result.sections.timeline?.status).toBe('unavailable');
  expect(result.sections.connectivity?.status).toBe('ok');
  expect(result.sections.agenda).toBeUndefined();
  expect(JSON.stringify(result)).not.toContain('secret');
});

it('never merges mismatched phases or overwrites the current activity with a detail response', async () => {
  const stray = structuredClone(core);
  stray.sections.activity.data.kind = '旧的活动';
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response(core)).mockResolvedValueOnce(response(stray)));
  render(<DashboardPage {...props} />);
  expect(await screen.findByText(/部分详情未能更新/)).toBeTruthy();
  expect(screen.queryByText('旧的活动')).toBeNull();
  expect(screen.getByText('画水彩')).toBeTruthy();
});

it('negotiates an older split server and ignores extra current facts in a detail block', async () => {
  const oldCore = { ...core, layout: undefined, sections: {
    activity: core.sections.activity, today_outline: details.sections.today_outline,
  } };
  const oldDetails = { ...details, layout: undefined, sections: {
    activity: { ...core.sections.activity, data: { kind: '过期的活动', state: 'running' } },
    timeline: core.sections.timeline, relationship: legacy.sections.relationship,
    connectivity: { status: 'ok', data: {
      bound_model_roles: ['dialogue.fast'],
      channels: [{ channel: 'onebot', configured: false, degraded: true }],
    } },
  } };
  const fetcher = vi.fn().mockResolvedValueOnce(response(oldCore)).mockResolvedValueOnce(response(oldDetails));
  vi.stubGlobal('fetch', fetcher);
  render(<DashboardPage {...props} />);
  expect(await screen.findByText('给薄荷浇了水')).toBeTruthy();
  expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
    '/v1/dashboard?scope=core&layout=overview', '/v1/dashboard?scope=details',
  ]);
  expect(screen.getByText('画水彩')).toBeTruthy();
  expect(screen.queryByText('过期的活动')).toBeNull();
  expect(card('关系').getByText('熟悉度 0.00')).toBeTruthy();
  expect(card('渠道与模型').getByText(/暂时无法读取渠道状态/)).toBeTruthy();
  expect(card('渠道与模型').queryByText(/未配置/)).toBeNull();
});

it('discards cached values when the current request loses authorization', async () => {
  const cache = { current: { data: legacy, cachedAt: Date.now() } };
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{}', { status: 403 })));
  render(<DashboardPage {...props} cache={cache} />);
  expect(await screen.findByRole('alert')).toBeTruthy();
  expect(screen.queryByText(/熟悉度/)).toBeNull();
  expect(cache.current).toBeNull();
});

it('removes previous details on a new snapshot, even before the second request completes', async () => {
  const cache = { current: { data: legacy, cachedAt: Date.now() } };
  const waiting = new Promise<Response>(() => {});
  const fetcher = vi.fn().mockResolvedValueOnce(response(core)).mockReturnValueOnce(waiting);
  vi.stubGlobal('fetch', fetcher);
  const { unmount } = render(<DashboardPage {...props} cache={cache} />);
  expect(await screen.findByText('画水彩')).toBeTruthy();
  expect(card('关系').queryByText(/熟悉度/)).toBeNull();
  expect(card('关系').getByText(/正在读取/)).toBeTruthy();
  unmount();
  expect(fetcher.mock.calls[1]?.[1]?.signal?.aborted).toBe(true);
  expect(cache.current.data.sections.relationship).toBeUndefined();
});

it('keeps only public media facts and never reads stale detail from an empty phone', async () => {
  const full = structuredClone(legacy);
  full.sections.media = structuredClone(core.sections.media);
  full.sections.media.data.window_id = 'private-window';
  full.sections.phone = structuredClone(details.sections.phone);
  full.sections.phone.data.watching_app = 'private-app';
  full.sections.phone.data.last_looked_at = '2026-11-08T02:00:00Z';
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response(full)));
  const result = await api.dashboard();
  expect(result.sections.media?.data).toEqual(core.sections.media.data);
  expect(result.sections.phone?.data).toEqual(details.sections.phone.data);
  expect(JSON.stringify(result)).not.toContain('private-');
});

it('keeps cached data and labels it stale on a network failure without a permission denial', async () => {
  const cache = { current: { data: legacy, cachedAt: Date.now() } };
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
  render(<DashboardPage {...props} cache={cache} />);
  expect(await screen.findByTestId('dash-refresh-failed')).toBeTruthy();
  expect(card('关系').getByText('熟悉度 0.00')).toBeTruthy();
  expect(cache.current.data).toBe(legacy);
});

it('removes the already displayed core when access to the dashboard is revoked between phases', async () => {
  let finish!: (value: Response) => void;
  const waiting = new Promise<Response>(resolve => { finish = resolve; });
  const cache = { current: null };
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(response(core)).mockReturnValueOnce(waiting));
  render(<DashboardPage {...props} cache={cache} />);
  expect(await screen.findByText('画水彩')).toBeTruthy();
  await act(async () => finish(new Response('{}', { status: 403 })));
  expect(await screen.findByRole('alert')).toBeTruthy();
  expect(screen.queryByText('画水彩')).toBeNull();
  expect(cache.current).toBeNull();
});
