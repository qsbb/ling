// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { BodyPanel, type BodyView } from './components/BodyPanel';
import { LifeDay } from './components/LifeDay';

afterEach(cleanup);
const view: BodyView = {
  generation: 3, mode: 'sleep', bedtime: true, since: '2026-01-09T22:00:00Z', until: '2026-01-10T04:00:00Z',
  water: 48, satiety: null, profile: { traits: '靠光充能', food: false, voice: true, water: true },
  events: [{ id: 'e1', at: '2026-01-09T19:00:00Z', kind: 'practice', region: '右腕', method: '粗柄', movement: '钩针编织',
    interrupted: false, outcome: 'partial', portion: 0, segment: 's1', interpretation: '可能与握法有关', sensation: '手腕紧' }],
};
it('distinguishes the planned interval, actual sleep and expiry', () => {
  const now = new Date('2026-01-09T23:00:00Z');
  const { rerender } = render(<LifeDay owner timeline={null} rest={{ ...view, mode: 'awake' }} now={now} />);
  expect(screen.queryByText('正在睡觉')).toBeNull();
  rerender(<LifeDay owner timeline={null} rest={view} now={now} />);
  expect(screen.getByText('正在睡觉')).toBeTruthy();
  rerender(<LifeDay owner timeline={null} rest={view} now={new Date(view.until!)} />);
  expect(screen.queryByText('正在睡觉')).toBeNull();
});
it('keeps observations distinct from interpretations and submits guarded actions', async () => {
  const update = vi.fn().mockResolvedValue(true);
  render(<BodyPanel error="" update={update} view={{...view, since: new Date().toISOString(), until: new Date(Date.now() + 60000).toISOString()}} />);
  fireEvent.click(screen.getByText('模拟身体与感受'));
  expect(screen.queryByText(/饱腹/)).toBeNull();
  fireEvent.click(screen.getByText(/钩针编织/));
  expect(screen.getByText('手腕紧')).toBeTruthy();
  fireEvent.click(screen.getByText('只清除理解'));
  await waitFor(() => expect((screen.getByText('唤醒') as HTMLButtonElement).disabled).toBe(false));
  expect(update).toHaveBeenCalledWith({ action: 'clear_interpretation', event: 'e1', generation: 3 });
  fireEvent.click(screen.getByText('唤醒'));
  expect(update).toHaveBeenLastCalledWith({ action: 'interrupt', generation: 3 });
});

it('hides the wake action and live state on an expired snapshot', () => {
  const until = new Date(Date.now() - 1000).toISOString();
  const events = [{...view.events[0]!, at:view.since!, kind:'sleep', movement:'闭眼', until}];
  render(<BodyPanel error="" update={vi.fn()} view={{...view, events, until}} />);
  fireEvent.click(screen.getByText('模拟身体与感受'));
  expect(screen.queryByText('睡眠中')).toBeNull();
  expect(screen.queryByText('唤醒')).toBeNull();
  expect(screen.getByText('休息时段')).toBeTruthy();
  expect(screen.getByText(/结束时间未记录/)).toBeTruthy();
});

it('轻声叫她带本次刺激标识，只有收到回执才说她有没有醒', async () => {
  const update = vi.fn().mockResolvedValue(true);
  const sleeping: BodyView = { ...view, since: new Date().toISOString(), until: new Date(Date.now() + 60000).toISOString() };
  const panel = (body: BodyView) => <BodyPanel error="" view={body} update={update} />;
  const { rerender } = render(panel(sleeping));
  fireEvent.click(screen.getByText('模拟身体与感受'));
  const gentle = screen.getByRole('button', { name: '轻声叫她' }) as HTMLButtonElement;
  fireEvent.click(gentle);
  expect(update).toHaveBeenCalledWith({ action: 'gentle_wake', generation: 3, stimulus_id: expect.any(String) });
  expect(gentle.disabled).toBe(true);
  expect(screen.queryByRole('status')).toBeNull();
  await waitFor(() => expect(gentle.disabled).toBe(false));
  rerender(panel({ ...sleeping, wake_result: 'stirred' }));
  expect(screen.getByRole('status').textContent).toContain('有些动静，还没醒');
  fireEvent.click(gentle);
  await waitFor(() => expect(gentle.disabled).toBe(false));
  expect(update.mock.calls[0]![0].stimulus_id).not.toEqual(update.mock.calls[1]![0].stimulus_id);
  rerender(panel({ ...sleeping, wake_result: 'unknown' }));
  expect(screen.getByRole('status').textContent).toContain('还不清楚');
  rerender(panel({ ...sleeping, wake_result: 'awake', mode: 'awake' }));
  expect(screen.getByRole('status').textContent).toContain('她醒了');
  expect(screen.queryByRole('button', { name: '轻声叫她' })).toBeNull();
  rerender(panel({ ...sleeping, mode: 'rest' }));
  expect(screen.queryByRole('button', { name: '轻声叫她' })).toBeNull();
  expect(screen.getByRole('button', { name: '结束小休' })).toBeTruthy();
});

it('身体设定可以关闭新睡眠分期，不影响其他身体条件', async () => {
  const update = vi.fn().mockResolvedValue(true);
  render(<BodyPanel error="" update={update} view={view} />);
  fireEvent.click(screen.getByText('模拟身体与感受'));
  fireEvent.click(screen.getByRole('button', { name: '身体设定' }));
  expect((screen.getByRole('radio', { name: '开启' }) as HTMLInputElement).checked).toBe(true);
  fireEvent.click(screen.getByRole('radio', { name: '关闭' }));
  expect(update).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '保存设定' }));
  await waitFor(() => expect(screen.queryByText('模拟类人睡眠分期')).toBeNull());
  expect(update).toHaveBeenCalledWith({
    action: 'profile', generation: 3, profile: { ...view.profile, sleep_stages: false },
  });
});

it('当天摘要优先主睡，自述只在同一天给主人看，过期的持续睡眠不当作现状', () => {
  const main = {
    id: 'main', kind: 'main' as const, day: '2026-01-10', started_at: '2026-01-09T23:00:00+08:00',
    ended_at: '2026-01-10T06:00:00+08:00', through: '2026-01-10T06:00:00+08:00', summary: '昨晚一觉睡到了早上。',
    awake_seconds: 0, sleep_seconds: 25200, awakenings: 0, longest_seconds: 25200, interrupted: false, stages: [],
    feeling: '还想再睡一会儿。',
  };
  const recent: BodyView = { ...view, timezone: 'Asia/Shanghai', mode: 'awake', sleep_sessions: [
    { ...main, id: 'nap', kind: 'nap', summary: '午后又小睡了一会儿。', feeling: null,
      started_at: '2026-01-10T13:00:00+08:00', ended_at: '2026-01-10T13:20:00+08:00',
      through: '2026-01-10T13:20:00+08:00', sleep_seconds: 1200, longest_seconds: 1200 },
    main,
  ] };
  const now = new Date('2026-01-10T14:00:00+08:00');
  const { rerender, container } = render(<LifeDay owner now={now} rest={recent} timeline={null} />);
  expect(container.textContent).toContain(main.summary);
  expect(container.textContent).toContain(main.feeling);
  expect(container.textContent).not.toMatch(/午后|分期|精力/);
  rerender(<LifeDay now={now} rest={recent} timeline={null} />);
  expect(container.textContent).not.toMatch(/昨晚|还想/);
  rerender(<LifeDay owner now={new Date('2026-01-11T00:01:00+08:00')} rest={recent} timeline={null} />);
  expect(container.textContent).not.toMatch(/昨晚|还想/);
  const early = { ...main, day: '2026-01-09', recap_day: '2026-01-10', summary: '昨晚睡到一半被叫醒了。',
    ended_at: '2026-01-09T23:45:00+08:00', through: '2026-01-09T23:45:00+08:00', interrupted: true };
  rerender(<LifeDay owner now={now} rest={{ ...recent, sleep_sessions: [early] }} timeline={null} />);
  expect(container.textContent).toContain(early.summary);
  rerender(<BodyPanel error="" update={vi.fn()} view={{ ...view, until: new Date(Date.now() - 1).toISOString(),
    sleep_sessions: [{ ...main, ended_at: null, summary: '现在还在睡。' }] }} />);
  fireEvent.click(screen.getByText('模拟身体与感受'));
  expect(container.textContent).not.toMatch(/现在还在睡|还想|轻声叫她/);
  expect(container.textContent).toContain('有入睡记录');
});
