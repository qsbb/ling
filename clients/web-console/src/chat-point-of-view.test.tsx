// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { ChatPointOfView } from './components/chat/ChatPointOfView';
import type { SelfAccount, SessionRecord } from './types';
import type { UiMessage } from './useChat';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const quote = '明天我准备画两颗蓝莓，除非下雨。';
const draft = '草稿里的字';
const date = '2026-03-03T01:00:00Z';
const reply = { messageId: 'one', state: 'completed', role: 'actor', text: '上一次回复' } as UiMessage;
const preview: SelfAccount = {
  scope: 'private', entries: [{
    entry_id: 'one', category: 'plan', source: 'reply', basis: 'said', visibility: 'subject_private',
    created_at: date, expires_at: null, statement: '我准备画两颗蓝莓', quote, progress: '进行中',
  }], drafts: [{
    draft_id: 'mine', text: draft, reason_unsent: '', created_at: date, expires_at: date, mentioned: false,
  }],
  experiences: [{ summary: 'independent：保存了一幅画', origin: 'tool_receipt', occurred_at: date }],
  simulation: '在公园里画画',
};

function view(id: string | null, group = false, latest = reply) {
  const session: SessionRecord | null = id === null ? null : {
    window_id: id, schema_version: 'v1', actor_id: 'actor', session_id: 's', subject_id: 'me',
    message_count: 1, title: '对话', created_at: date, updated_at: date, archived: false,
  };
  return <ChatPointOfView
    user={{ id: 'u', username: 'test', display_name: '甲', role: 'owner', subject_id: 'me' }}
    variant={group ? 'group' : 'web'} heading={null} session={session} messages={[latest]}
    latestActorMessage={latest} onOpenPromptForMessage={vi.fn()}
  />;
}

it('按窗口读取，原句、实际活动、模拟生活和草稿分开，刷新失败清掉旧资料', async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json(preview))
    .mockRejectedValue(new Error('offline'));
  vi.stubGlobal('fetch', fetcher);
  render(view('w + #'));
  expect(await screen.findByText(quote)).toBeTruthy();
  expect(fetcher.mock.calls.map(c => c[0])).toEqual(['/v1/living/self-canon?window_id=w%20%2B%20%23']);
  expect(screen.getByText(/关联活动 · 进行中/)).toBeTruthy();
  const activity = within(screen.getByText('最近一天的经历').parentElement!);
  expect(activity.getByText(/工具回执/)).toBeTruthy();
  expect(activity.getByText('自主活动 · 保存了一幅画')).toBeTruthy();
  expect(activity.getByText('模拟生活').parentElement?.textContent).toContain('在公园里画画');
  expect(screen.getByText(draft)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: '刷新' }));
  expect(screen.queryByText(quote)).toBeNull();
  expect(await screen.findByText(/暂时无法核对/)).toBeTruthy();
  expect(screen.queryByText(draft)).toBeNull();
});

it('旧请求晚到、群聊、隔离和无会话都不能加载个人内容', async () => {
  let resolve!: (r: Response) => void;
  const fetcher = vi.fn()
    .mockReturnValueOnce(new Promise<Response>(r => { resolve = r; }))
    .mockResolvedValueOnce(Response.json({ ...preview, scope: 'group' }))
    .mockResolvedValueOnce(Response.json({ ...preview, scope: 'sealed' }))
    .mockResolvedValueOnce(Response.json({ entries: preview.entries }));
  vi.stubGlobal('fetch', fetcher);
  const { rerender } = render(view('a'));
  rerender(view('g', true));
  expect(await screen.findByText(/群聊只显示/)).toBeTruthy();
  expect(fetcher.mock.calls[0]?.[1].signal.aborted).toBe(true);
  await act(async () => resolve(Response.json(preview)));
  expect(screen.queryByText(quote)).toBeNull();
  expect(screen.queryByText(draft)).toBeNull();
  expect(screen.queryByText('最近一天的经历')).toBeNull();
  rerender(view('secret'));
  expect(await screen.findByText(/已隔离/)).toBeTruthy();
  expect(screen.queryByText(quote)).toBeNull();
  rerender(view('old'));
  expect(await screen.findByText(/暂时无法核对/)).toBeTruthy();
  expect(screen.queryByText(quote)).toBeNull();
  rerender(view(null));
  expect(screen.getByText('请打开一个可用会话。')).toBeTruthy();
  expect(fetcher).toHaveBeenCalledTimes(4);
});

it('在同一会话撤回消息也立即更新，移除原回复预览', async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json(preview))
    .mockResolvedValueOnce(Response.json({ scope: 'private', entries: [] }));
  vi.stubGlobal('fetch', fetcher);
  const { rerender } = render(view('same'));
  await screen.findByText(quote);
  rerender(view('same', false, { ...reply, recalledAt: date }));
  expect(screen.queryByText(quote)).toBeNull();
  expect(screen.queryByTestId('chat-pov-open-prompt')).toBeNull();
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
  expect(await screen.findByText('这里还没有可回看的自述。')).toBeTruthy();
});

it('正在查看时同步另一端的清理，受限后停止自动读取', async () => {
  vi.useFakeTimers();
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json(preview))
    .mockResolvedValueOnce(Response.json({ scope: 'clearing', entries: [] }));
  vi.stubGlobal('fetch', fetcher);
  await act(async () => { render(view('same')); });
  expect(screen.getByText(quote)).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(5000));
  expect(screen.queryByText(quote)).toBeNull();
  expect(screen.queryByText(draft)).toBeNull();
  expect(screen.getByText(/清理中/)).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(15000));
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it('隐藏期间清空视角并停止复查，回到前台先核实', async () => {
  vi.useFakeTimers();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json(preview))
    .mockResolvedValueOnce(Response.json({ scope: 'sealed', entries: [] }));
  vi.stubGlobal('fetch', fetcher);
  await act(async () => { render(view('same')); });
  expect(screen.getByText(quote)).toBeTruthy();
  hidden.mockReturnValue(true);
  fireEvent(document, new Event('visibilitychange'));
  expect(screen.queryByText(quote)).toBeNull();
  await act(() => vi.advanceTimersByTimeAsync(20000));
  expect(fetcher).toHaveBeenCalledTimes(1);
  hidden.mockReturnValue(false);
  await act(async () => { fireEvent(document, new Event('visibilitychange')); });
  expect(screen.getByText(/已隔离/)).toBeTruthy();
  expect(screen.queryByText(draft)).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(2);
});
