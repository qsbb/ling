// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { useChat } from './useChat';

const time = '2026-12-12T10:00:00Z';
const target = {
  turn_id: 'old', text: '十点见',
  created_at: time, state: 'completed',
};
// 相同正文、不同角色。回执只按消息编号和本人身份落标。
const history = ['actor', 'actor', 'user', 'system'].map((role, index) => ({
  ...target, message_id: 'm' + (index + 1), sequence: index + 1, role,
}));
const receipt = { state: 'recalled', message_id: 'm1', recalled_at: time, note: '撤回了' };
const legacy = { proposal_id: 'earlier', message_id: 'm2', created_at: time, note: '待处理' };

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

type Source = 'live' | 'replay' | 'resume';
const stream = (body: string) => new Response(body, { headers: { 'Content-Type': 'text/event-stream' } });
const frame = (event: string, data: unknown) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

async function finish(result: unknown, pending = false, source: Source = 'live') {
  let resumed = false;
  const started = { turn_id: 'new', state: 'streaming' };
  const completed = {
    turn_id: 'new', state: 'completed', decision: 'recall', message: null, recall_result: result,
    // 即使旧字段意外混入，独占撤回也不能再生成一张待确认卡。
    recall_proposals: pending ? [{ proposal_id: 'new', message_id: 'm1' }] : [],
  };
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split('?')[0];
    switch (path) {
      case '/v1/sessions': return Response.json({ sessions: [{ session_id: 's', message_count: history.length }] });
      case '/v1/sessions/s/messages':
        // 恢复时即使历史页不可用，也要按明确的执行结果收尾。
        if (resumed) throw new Error('暂时无法读取历史');
        return Response.json({ messages: history, active_turn: null });
      case '/v1/sessions/s/recall-proposals': return Response.json(pending ? [legacy] : []);
      case '/v1/sessions/s/voice-messages': return Response.json([]);
      case '/v1/sessions/s/turns':
        if (source === 'replay') {
          return stream(
            frame('turn.started', { turn_id: 'new', state: 'completed', replayed: true }) +
            frame('turn.completed', { ...completed, replayed: true }),
          );
        }
        return stream(frame('turn.started', started) + (source === 'resume' ? '' : frame('turn.completed', completed)));
      case '/v1/turns/new/resume':
        resumed = true;
        return stream(
          frame('turn.resumed', { turn_id: 'new', state: 'completed', attempt: 1, from: 0, complete: true }) +
          frame('turn.finished', {
            turn_id: 'new', state: 'completed', attempt: 1, decision: 'recall', recall_result: result,
          }),
        );
      default: throw new Error('未预期的请求 ' + path);
    }
  }));
  const view = renderHook(() => useChat('s', () => undefined));
  await waitFor(() => expect(view.result.current.messages).toHaveLength(history.length));
  act(() => view.result.current.send('时间记错了'));
  await waitFor(() => expect(view.result.current.live).toBeNull());
  expect(resumed).toBe(source === 'resume');
  const chat = view.result.current;
  expect(chat.messages.map(m => m.text)).toEqual([...history.map(m => m.text), '时间记错了']);
  expect(chat.messages.at(-1)).toMatchObject({ role: 'user', state: 'completed', local: false, silenceReason: null });
  expect(chat.recallProposals.map(p => p.proposalId)).toEqual(pending ? ['earlier'] : []);
  return chat;
}

it.each(['live', 'replay', 'resume'] as const)('%s 自主撤回只标记回执对应的消息，保留历史提议', async source => {
  const chat = await finish(receipt, true, source);
  expect(chat.messages[0]).toMatchObject({ recalledAt: time, recalledByActor: true, state: 'completed' });
  expect(chat.messages[1]?.recalledAt).toBeNull();
  expect(chat.notice).toBeNull();
});

it.each(['m3', 'm4', 'missing'])('不能标记用户、系统或不存在的目标 %s', async message_id => {
  const chat = await finish({ ...receipt, message_id });
  expect(chat.messages.every(m => !m.recalledAt && !m.recalledByActor)).toBe(true);
});

it.each(['uncertain', 'unsupported', 'expired', 'not_found', 'rejected', 'failed'])(
  '%s 即便带了时间也不标记，显示服务端说明',
  async state => {
    const note = '当前无法确认撤回';
    const chat = await finish({ ...receipt, state, note });
    expect(chat.messages.every(m => !m.recalledAt && !m.recalledByActor)).toBe(true);
    expect(chat.notice?.text).toBe(note);
  },
);

it.each([null, { ...receipt, message_id: null }, { ...receipt, recalled_at: null },
  { ...receipt, recalled_at: 'invalid' }])('回执缺失或不完整时不推断成功 %#', async result => {
  const chat = await finish(result);
  expect(chat.messages.every(m => !m.recalledAt && !m.recalledByActor)).toBe(true);
  expect(chat.notice?.text).toContain('无法确认');
});

it.each(['replay', 'resume'] as const)('%s 撤回不确定时保留原消息并提示', async source => {
  const note = '未收到回执';
  const chat = await finish({ ...receipt, state: 'uncertain', note }, false, source);
  expect(chat.messages.every(m => !m.recalledAt && !m.recalledByActor)).toBe(true);
  expect(chat.notice?.text).toBe(note);
});

it('续传明确决定撤回但缺失回执时显示未知，不误判沉默', async () => {
  const chat = await finish(undefined, false, 'resume');
  expect(chat.notice?.text).toContain('无法确认');
});
