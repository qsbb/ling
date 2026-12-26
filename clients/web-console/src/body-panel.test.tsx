// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { BodyPanel, type BodyView } from './components/BodyPanel';
import { LifeDay } from './components/LifeDay';

afterEach(cleanup);
const view: BodyView = {
  generation: 3, mode: 'sleep', bedtime: true, since: '2026-01-09T22:00:00Z', until: '2026-01-10T04:00:00Z',
  energy: 32, water: 48, satiety: null, profile: { traits: '靠光充能', food: false, voice: true, water: true },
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
