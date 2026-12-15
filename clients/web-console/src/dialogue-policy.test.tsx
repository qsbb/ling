// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DialoguePage } from './components/DialoguePage';
import { ToolStatus } from './components/ToolStatus';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

describe('dialogue policy & tool status', () => {
  it('fetches /v1/settings/config only once when mounting DialoguePage', async () => {
    let configCalls = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/v1/settings/config') {
          configCalls += 1;
          return json({
            dialogue: {
              group_turn_budget: 3,
              proactive_daily_limit: 2,
              quiet_start_minute: 1380,
              quiet_end_minute: 420,
              private_may_stay_silent: 0,
              group_mention_requires_reply: 1,
              proactive_delivery_enabled: 0,
              group_reply_delivery_enabled: 0,
              tools_enabled: 0,
              rest_may_skip: 1,
              inbound_merge_enabled: 1,
              reply_when_available: 0,
              voice_willingness: 'natural',
              voice: { kind: 'none' },
            },
            memory: {},
            life: {},
            providers: [],
          });
        }
        return json({});
      }),
    );

    render(<DialoguePage onBack={() => {}} />);
    await screen.findByText('私聊里可以不回');
    expect(screen.queryByText('群聊发言预算')).toBeNull();
    expect(screen.queryByText('她用谁的声音')).toBeNull();
    expect(screen.queryByText('允许对话调用工具')).toBeNull();
    expect(configCalls).toBe(1);
  });

  it('distinguishes direct processing, mandatory group replies and the rolling turn limit', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({
      dialogue: { direct_inbound_debug: false, group_mention_requires_reply: false, group_turn_budget: 3 },
    })));
    render(<DialoguePage onBack={() => {}} />);
    await screen.findByText(/私聊直接回复，群聊立即判断是否开口/);
    fireEvent.click(screen.getByTestId('dialogue-tab-groups'));
    await screen.findByText('群里被点名必须回');
    expect(screen.getByText(/只 @ 别人时仍由她判断/)).toBeTruthy();
    expect(screen.getByText(/最近 5 分钟内的发言轮数上限/)).toBeTruthy();
  });

  it('loads tool status via api.toolStatus()', async () => {
    const fetchMock = vi.fn(async () =>
      json({
        tools_enabled: true,
        search_configured: false, browser_search_enabled: true, bilibili_search_enabled: true,
        profiles: { 'dialogue.fast': 'ready' },
        manifest_valid: true,
        manifest_revision: 'rev-1',
        plugins: [{ id: 'catalog', name: '目录', enabled: true }],
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const { container } = render(<ToolStatus />);
    const details = container.querySelector('details')!;
    details.open = true;
    fireEvent(details, new Event('toggle'));

    await waitFor(() => expect(screen.getByText(/网页浏览、B 站/)).toBeTruthy());
    expect(screen.queryByRole('button', { name: /授权普通私聊/ })).toBeNull();
    expect(fetchMock).toHaveBeenCalledWith(
      '/v1/settings/tool-status',
      expect.objectContaining({ cache: 'no-store', credentials: 'same-origin' }),
    );
  });
});
