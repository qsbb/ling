// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { LifeNowPage } from './components/LifeNowPage';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, '', '/');
});

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

describe('LifeNowPage unified tabs and single h1', () => {
  it.each([
    { owner: false, status: 403, scenario: '普通成员不探测私人日程' },
    { owner: true, status: 403, scenario: '主人收到权限拒绝' },
    { owner: true, status: 200, scenario: '主人收到不含管理数据的响应' },
  ])('$scenario 时保留世界页和公共记录，主动联系只读取一次', async ({ owner, status }) => {
    window.history.replaceState(null, '', '/world');
    let proactiveCalls = 0;
    let goalCalls = 0;
    let gatedCalls = 0;
    let ownerProbeCalls = 0;
    let calendarCalls = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input);
        if (path.startsWith('/v1/life/agenda-controls?')) {
          ownerProbeCalls += 1;
          return json({}, status);
        }
        if (path.startsWith('/v1/life/calendar')) {
          calendarCalls += 1;
          return json({}, 403);
        }
        if (path === '/v1/life/observations' || path === '/v1/life/reflection' || path === '/v1/life/motives') {
          gatedCalls += 1;
          return json(null, 403);
        }
        if (path === '/v1/activity') return json({ current: null, history: [
          { activity_id: 'a', kind: 'reading', origin: 'simulated', state: 'running', schedule_outcome: 'unverified' },
          { activity_id: 'b', kind: 'meal', origin: 'simulated', state: 'completed', schedule_outcome: 'simulated',
            simulation_name: '日常活动' },
        ], note: '' });
        if (path === '/v1/life/timeline') {
          return json({
            display_date: '2026-12-06',
            display_timezone: 'Asia/Shanghai',
            display_timezone_source: 'preference',
            plan_day: '2026-12-06',
            actor_timezone: 'Asia/Shanghai',
            actor_timezone_source: 'default',
            display_window_start_at: '2026-12-05T16:00:00Z',
            display_window_end_at: '2026-12-06T16:00:00Z',
            state: 'empty',
            plan_state: 'empty',
            revision: 1,
            outline_due_at: '2026-12-06T00:00:00Z',
            generated_at: null,
            last_model_outline_at: null,
            last_error_code: null,
            reason_explanation: null,
            note: '',
            superseded_segment_count: 0,
            has_private_content: false,
            hidden_segment_count: 0,
            hidden_fact_count: 0,
            hidden_intent_count: 0,
            horizon_unplanned: true,
            segments: [],
            facts: [],
            intents: [],
            dream: null,
            unplanned: null,
          });
        }
        if (path === '/v1/proactive') {
          proactiveCalls += 1;
          return json({
            gate: true,
            gate_reasons: [],
            pending: [],
            recent: [],
            delivery_enabled: true,
            share_pause: { paused: false, until: null },
          });
        }
        if (path === '/v1/relationship/preferences') {
          return json({
            preferences: [],
            share_pause: { paused: false, until: null },
          });
        }
        if (path === '/v1/goals') {
          goalCalls += 1;
          return json({ goals: [] });
        }
        if (path === '/v1/settings/config') {
          return json({
            life: {
              scene_ttl_minutes: 30,
              social_load_per_turn: 3,
              social_load_decay_per_hour: 2,
              max_live_plans: 3,
            },
            dialogue: {},
            memory: {},
            providers: [],
          });
        }
        return json({});
      }),
    );

    const { container } = render(<LifeNowPage onBack={() => {}} practiceOwner={owner} />);
    await screen.findByTestId('life-now-headline');
    expect(container.querySelectorAll('h1')).toHaveLength(1);
    expect(proactiveCalls).toBe(1);
    await screen.findByTestId('life-full-schedule');
    if (owner) await waitFor(() => expect(ownerProbeCalls).toBeGreaterThan(0));
    expect(screen.queryByTestId('agenda-controls')).toBeNull();

    fireEvent.click(screen.getByText('更多生活记录'));
    await screen.findByRole('heading', { name: '活动记录' });
    expect(screen.getByText('进度待核实')).toBeTruthy();
    expect(screen.getByText('模拟活动已结束')).toBeTruthy();
    const record = screen.getByText('模拟活动已结束').closest('li');
    expect(record?.textContent).toContain('日常活动');
    expect(record?.textContent).not.toContain('吃饭');
    if (owner) {
      await screen.findByRole('region', { name: '方向' });
      await waitFor(() => expect(goalCalls).toBe(1));
    } else {
      expect(screen.queryByRole('region', { name: '方向' })).toBeNull();
      expect(goalCalls).toBe(0);
    }
    expect(proactiveCalls).toBe(1);

    fireEvent.click(screen.getByRole('tab', { name: '生活节奏' }));
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: '生活节奏' }).getAttribute('aria-selected')).toBe('true'),
    );
    await screen.findByText('场景有效期（分钟）');
    expect(screen.queryByRole('spinbutton', { name: /精力/ })).toBeNull();
    const cost = screen.getByRole('spinbutton', { name: '每轮对话的社交负担' }) as HTMLInputElement;
    const publish = screen.getByRole('button', { name: '保存并发布' }) as HTMLButtonElement;
    expect(publish.disabled).toBe(true);
    fireEvent.change(cost, { target: { value: '101' } });
    expect(publish.disabled).toBe(true);
    expect(cost.getAttribute('aria-invalid')).toBe('true');
    fireEvent.change(cost, { target: { value: '0.5' } });
    expect(publish.disabled).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '放弃修改' }));
    expect(cost.value).toBe('3');
    expect(publish.disabled).toBe(true);
    expect(container.querySelectorAll('h1')).toHaveLength(1);
    expect(screen.getByRole('heading', { level: 1, name: '世界' })).toBeTruthy();
    expect(gatedCalls).toBe(0);
    expect(ownerProbeCalls).toBe(owner ? 1 : 0);
    expect(calendarCalls).toBe(owner ? 1 : 0);
    expect(screen.queryByTestId('agenda-controls')).toBeNull();
    expect(screen.queryByTestId('private-reflection')).toBeNull();
  });
});
