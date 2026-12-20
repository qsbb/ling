// @vitest-environment jsdom
/**
 * 断线续传接线：实时流断了之后，`useChat` 必须走 `GET /turns/{id}/resume`
 * 把这一轮接回来，而不是当场画"生成失败"。
 *
 * 每条都写明它**必须失败于**哪个缺陷：
 *
 * 1. 流在 `turn.started` + 半句之后网络断开 → 续传补齐并收尾。
 *    未接线时：回复气泡停在 `failed` 并带错误文案（原行为）→ 本条红。
 * 2. 流正常关闭但没有终态 → 续传报完成、没有正文 → 按沉默收尾，
 *    理由来自用户消息的 `handled_reason`，**不留空气泡**。
 *    未接线时：本地空气泡留下（只做 loadMessages，本地气泡无 messageId 不会被替换）→ 红。
 * 3. 续传接口 404 → 只请求一次，保留未确认状态和已收到的正文。
 *
 * 帧形状照后端 `resume_turn` 的真实输出：`turn.resumed` / `delta`（带 sequence）
 * / `turn.finished`（只有 state，没有 decision、没有 message）。
 */
import { readFileSync } from 'node:fs';
import { URL as NodeURL } from 'node:url';
import { act, cleanup, fireEvent, render, renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MessageList } from './components/MessageList';
import { useChat } from './useChat';

vi.mock('./personaName', () => ({ usePersonaName: () => '灵' }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
  window.history.replaceState(null, '', '/');
});

const SESSION_ID = 'sess-1';
const TURN_ID = 'turn-1';

const SESSION = {
  schema_version: 'v1',
  session_id: SESSION_ID,
  window_id: SESSION_ID,
  actor_id: 'actor_ling',
  subject_id: 'subject_owner',
  title: '和灵聊天',
  created_at: '2026-11-30T10:00:00Z',
  updated_at: '2026-11-30T10:00:00Z',
  message_count: 0,
  channel: 'web',
  kind: 'private',
  pinned: false,
  archived: false,
};

const USER_MESSAGE = {
  schema_version: 'v1',
  message_id: 'msg-user',
  turn_id: TURN_ID,
  role: 'user',
  text: '在吗',
  state: 'completed',
  created_at: '2026-11-30T10:00:01Z',
  sequence: 1,
  origin: 'user_statement',
  error_code: null,
  model_label: null,
  handled_as: 'replied',
  handled_reason: null,
};

const ACTOR_MESSAGE = {
  ...USER_MESSAGE,
  message_id: 'msg-actor',
  role: 'actor',
  text: '在的，刚忙完。',
  sequence: 2,
  origin: 'actor_reply',
  model_label: 'studio/chat',
  handled_as: null,
};

type Frame = { event: string; data: unknown };

function encode(frames: Frame[]): Uint8Array {
  return new TextEncoder().encode(
    frames.map((frame) => `event: ${frame.event}\ndata: ${JSON.stringify(frame.data)}\n\n`).join(''),
  );
}

function sse(frames: Frame[]): Response {
  return new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encode(frames));
        controller.close();
      },
    }),
    { status: 200, headers: { 'content-type': 'text/event-stream' } },
  );
}

/** 先吐出这些帧，下一次读取时网络断开（`controller.error` 会清队列，所以分两次 pull）。 */
function brokenSse(frames: Frame[]): Response {
  let sent = false;
  return new Response(
    new ReadableStream<Uint8Array>({
      pull(controller) {
        if (!sent) {
          sent = true;
          controller.enqueue(encode(frames));
        } else {
          controller.error(new TypeError('network error'));
        }
      },
    }),
    { status: 200, headers: { 'content-type': 'text/event-stream' } },
  );
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

interface Routes {
  send: () => Response;
  resume: () => Response | Promise<Response>;
  stop?: () => Response | Promise<Response>;
  retry?: () => Response;
  messages: () => unknown[];
  initial?: unknown[];
  active?: object;
}

function installRoutes(routes: Routes): string[] {
  const calls: string[] = [];
  let sent = false;
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      calls.push(`${method} ${url}`);
      if (url.includes('/stop')) return routes.stop?.();
      if (url.includes('/retry')) return routes.retry?.();
      if (url.includes('/resume')) return routes.resume();
      if (method === 'POST' && url === `/v1/sessions/${SESSION_ID}/turns`) {
        sent = true;
        return routes.send();
      }
      if (url.startsWith(`/v1/sessions/${SESSION_ID}/messages`)) {
        return json({ schema_version: 'v1', messages: sent ? routes.messages() : routes.initial ?? [], active_turn: routes.active ?? null });
      }
      if (url === '/v1/sessions' || url.startsWith('/v1/sessions?')) {
        return json({ schema_version: 'v1', sessions: [SESSION, { ...SESSION, session_id: 'other' }] });
      }
      if (url.startsWith('/v1/sessions/other/messages')) return json({ messages: [], active_turn: null });
      if (url.includes('/recall-proposals')) return json([]);
      if (url.includes('/voice-messages')) return json({ schema_version: 'v1', voice_messages: [] });
      return json({ schema_version: 'v1' });
    }),
  );
  return calls;
}

async function mountChat() {
  const view = renderHook(() => useChat(SESSION_ID, () => undefined));
  await waitFor(() => {
    expect(view.result.current.bootstrapping).toBe(false);
  });
  await waitFor(() => {
    expect(view.result.current.currentId).toBe(SESSION_ID);
  });
  return view;
}

const STARTED: Frame = {
  event: 'turn.started',
  data: {
    turn_id: TURN_ID,
    state: 'streaming',
    user_message: { ...USER_MESSAGE, handled_as: null },
    test_mode: false,
  },
};

describe('断线续传', () => {
  it('流中途断网：续传补齐正文并以权威回复收尾，不报失败', async () => {
    const calls = installRoutes({
      send: () => brokenSse([STARTED, { event: 'delta', data: { text: '在的，', turn_id: TURN_ID } }]),
      resume: () =>
        sse([
          {
            event: 'turn.resumed',
            data: { turn_id: TURN_ID, attempt: 1, from: 0, complete: true, state: 'completed' },
          },
          { event: 'delta', data: { turn_id: TURN_ID, attempt: 1, sequence: 1, text: '在的，' } },
          { event: 'delta', data: { turn_id: TURN_ID, attempt: 1, sequence: 2, text: '刚忙完。' } },
          { event: 'turn.finished', data: { turn_id: TURN_ID, state: 'completed', attempt: 1 } },
        ]),
      messages: () => [USER_MESSAGE, ACTOR_MESSAGE],
    });
    const view = await mountChat();

    act(() => {
      view.result.current.send('在吗');
    });

    await waitFor(() => {
      expect(view.result.current.live).toBeNull();
    });
    await waitFor(() => {
      const actors = view.result.current.messages.filter((message) => message.role === 'actor');
      expect(actors).toHaveLength(1);
      expect(actors[0]?.messageId).toBe('msg-actor');
    });
    const actor = view.result.current.messages.find((message) => message.role === 'actor');
    expect(actor?.text).toBe('在的，刚忙完。');
    expect(actor?.state).toBe('completed');
    expect(actor?.errorMessage).toBeNull();
    // 第一次续传从 0 起步：实时 delta 不带序号，前端不知道自己读到了第几段。
    expect(calls).toContain(`GET /v1/turns/${TURN_ID}/resume?since=0`);
  });

  it('流关闭却没有终态：续传报完成且无正文 → 按沉默收尾，不留空气泡', async () => {
    installRoutes({
      send: () => sse([STARTED]),
      resume: () =>
        sse([
          {
            event: 'turn.resumed',
            data: { turn_id: TURN_ID, attempt: 1, from: 0, complete: true, state: 'completed' },
          },
          { event: 'turn.finished', data: { turn_id: TURN_ID, state: 'completed', attempt: 1 } },
        ]),
      messages: () => [
        { ...USER_MESSAGE, handled_as: 'ignored', handled_reason: '此刻在休息，这条先放着' },
      ],
    });
    const view = await mountChat();

    act(() => {
      view.result.current.send('在吗');
    });

    await waitFor(() => {
      expect(view.result.current.live).toBeNull();
    });
    await waitFor(() => {
      const user = view.result.current.messages.filter((message) => message.role === 'user');
      expect(user).toHaveLength(1);
      expect(user[0]?.silenceReason).toBe('此刻在休息，这条先放着');
    });
    expect(view.result.current.messages.filter((message) => message.role === 'actor')).toHaveLength(0);
  });

  it('续传接口 404：只试一次，保留未确认状态', async () => {
    const calls = installRoutes({
      send: () => brokenSse([STARTED, { event: 'delta', data: { text: '在的，', turn_id: TURN_ID } }]),
      resume: () =>
        json({ schema_version: 'v1', error: { code: 'not_found', message: '轮次不存在', retriable: false } }, 404),
      messages: () => [USER_MESSAGE],
    });
    const view = await mountChat();

    act(() => {
      view.result.current.send('在吗');
    });

    await waitFor(() => {
      expect(view.result.current.live).toBeNull();
    });
    expect(calls.filter((call) => call.includes('/resume'))).toHaveLength(1);
    const actor = view.result.current.messages.find((message) => message.role === 'actor');
    expect(actor?.state).not.toBe('failed');
    expect(actor?.retriable).toBe(false);
    expect(view.result.current.notice?.text).toContain('核对');
    expect(actor?.text).toBe('在的，');
  });
});

function frame(event: string, attempt: number, data: Record<string, unknown> = {}): Frame {
  return { event, data: { turn_id: TURN_ID, attempt, ...data } };
}

function started(attempt: number): Frame {
  return frame('turn.started', attempt, { state: 'streaming', user_message: USER_MESSAGE });
}

const conflict = () => json({ error: { code: 'conflict', message: '尝试已过期', retriable: false } }, 409);

describe('实际聊天与轮次请求', () => {
  it.each(['turn.checking', 'turn.resumed'])('%s 不终结，在原尝试上核对并忽略过期结果', async event => {
    let resolve!: (value: Response) => void;
    const calls = installRoutes({
      send: () => sse([
        frame('turn.started', 4, { replayed: true }),
        frame('delta', 4, { text: '半句' }),
        frame('delta', 3, { text: '旧' }),
        frame('turn.failed', 3, { state: 'failed' }),
        frame(event, 4, { retriable: false, complete: false }),
      ]),
      resume: () => new Promise(done => { resolve = done; }),
      messages: () => [USER_MESSAGE],
    });
    const { result } = await mountChat();
    act(() => result.current.send('在吗'));
    await waitFor(() => expect(calls).toContain(`GET /v1/turns/${TURN_ID}/resume?since=0&attempt=4`));
    expect(result.current.live?.state).toBe('checking');
    expect(result.current.messages.at(-1)).toMatchObject({ text: '半句', attempt: 4, retriable: false });
    act(() => result.current.retry(TURN_ID));
    resolve(sse([
      frame('turn.resumed', 4, { complete: true, from: 0 }),
      frame('turn.snapshot', 4, { text: '整句' }),
      frame('turn.finished', 4, { state: 'completed' }),
    ]));
    await waitFor(() => expect(result.current.live).toBeNull());
    expect(result.current.messages.map(m => m.text)).toEqual(['在吗', '整句']);
    expect(calls.filter(c => c.endsWith('/turns') || c.includes('/retry'))).toHaveLength(1);
  });

  it('重试按实际尝试号，旧帧、二次重试被拒都不覆盖上次结果', async () => {
    let count = 0;
    const calls = installRoutes({
      send: () => sse([started(3), frame('turn.stopped', 3, { state: 'stopped', text: '初稿' })]),
      retry: () => ++count === 1 ? sse([
        started(5), frame('turn.completed', 3, { state: 'completed' }),
        frame('turn.failed', 5, { state: 'failed', text: '新稿', retriable: true }),
      ]) : conflict(),
      resume: conflict,
      messages: () => [USER_MESSAGE],
    });
    const { result } = await mountChat();
    act(() => result.current.send('在吗'));
    await waitFor(() => expect(result.current.live).toBeNull());
    const list = () => <MessageList messages={result.current.messages} activeTurn={null}
      live={result.current.live} loading={false} onStop={result.current.stop}
      onRetry={result.current.retry} onResend={result.current.resend} onOpenSettings={vi.fn()} />;
    const ui = render(list());
    fireEvent.click(ui.getByText('继续这一轮'));
    await waitFor(() => expect(result.current.live).toBeNull());
    expect(result.current.messages.at(-1)).toMatchObject({ attempt: 5, state: 'failed', text: '新稿' });
    ui.rerender(list());
    expect(ui.queryByText('继续这一轮')).toBeNull();
    act(() => result.current.retry(TURN_ID));
    await waitFor(() => expect(result.current.live).toBeNull());
    expect(calls.filter(c => c.includes('/retry'))).toEqual([
      `POST /v1/turns/${TURN_ID}/retry?attempt=3`, `POST /v1/turns/${TURN_ID}/retry?attempt=5`,
    ]);
    expect(result.current.messages.at(-1)).toMatchObject({ state: 'failed', text: '新稿', retriable: false });
    expect(result.current.messages[0]?.text).toBe('在吗');
    expect(result.current.notice?.text).toContain('拒绝');
  });

  it('失败回执禁止重试时，消息页刷新后也不能重放', async () => {
    const actor = { ...ACTOR_MESSAGE, state: 'failed', attempt: 6 };
    const calls = installRoutes({
      send: () => sse([started(6), frame('turn.failed', 6, {
        state: 'failed', message: actor, error: { code: 'internal', retriable: false },
      })]),
      messages: () => [USER_MESSAGE, actor], resume: conflict,
    });
    const { result } = await mountChat();
    act(() => result.current.send('在吗'));
    await waitFor(() => expect(result.current.live).toBeNull());
    expect(result.current.messages.at(-1)).toMatchObject({ attempt: 6, retriable: false });
    act(() => result.current.retry(TURN_ID));
    expect(calls.some(c => c.includes('/retry'))).toBe(false);
  });

  it.each(['stopping', 'stopped', 'completed', 'failed', 'unknown', 'rejected'])(
    '停止返回 %s 时按证据更新', async state => {
      let stream!: ReadableStreamDefaultController<Uint8Array>;
      const calls = installRoutes({
        send: () => new Response(new ReadableStream({ start(controller) {
          stream = controller;
          stream.enqueue(encode([started(7), frame('delta', 7, { text: '一半' })]));
        } })),
        stop: () => state === 'rejected' ? conflict() : json({ turn_id: TURN_ID, attempt: 7, state }),
        resume: () => sse([frame('turn.finished', 7, { state: 'stopped' })]),
        messages: () => [USER_MESSAGE],
      });
      const { result } = await mountChat();
      act(() => result.current.send('在吗'));
      await waitFor(() => expect(result.current.messages.at(-1)?.text).toBe('一半'));
      await act(async () => { await result.current.stop(); });
      expect(calls).toContain(`POST /v1/turns/${TURN_ID}/stop?attempt=7`);
      if (state === 'stopping') {
        expect(result.current.live?.state).toBe('stopping');
        stream.close();
        await waitFor(() => expect(result.current.live).toBeNull());
        expect(calls).toContain(`GET /v1/turns/${TURN_ID}/resume?since=0&attempt=7`);
        expect(result.current.messages.at(-1)?.state).toBe('stopped');
      } else if (state === 'unknown' || state === 'rejected') {
        expect(result.current.messages.at(-1)?.state).not.toBe('stopped');
        expect(result.current.notice?.text).toContain(state === 'unknown' ? '确认' : '拒绝');
        stream.enqueue(encode([frame('turn.completed', 7, { state: 'completed' })]));
        stream.close();
        await waitFor(() => expect(result.current.live).toBeNull());
        expect(result.current.messages.at(-1)?.state).toBe('completed');
      } else {
        await waitFor(() => expect(result.current.live).toBeNull());
        expect(result.current.messages.at(-1)).toMatchObject({ state, text: '一半' });
      }
    },
  );
});

it('停止等不到终帧只改为核对；旧版不发送虚构尝试号，完成仍有效', async () => {
  let resume!: (response: Response) => void;
  const calls = installRoutes({
    send: () => new Response(new ReadableStream({ start(c) {
      c.enqueue(encode([STARTED, { event: 'delta', data: { text: '部分' } }]));
    } })),
    stop: () => json({ turn_id: TURN_ID, state: 'stopping' }),
    resume: () => new Promise(done => { resume = done; }),
    messages: () => [USER_MESSAGE, ACTOR_MESSAGE],
  });
  const { result } = await mountChat();
  act(() => result.current.send('在吗'));
  await waitFor(() => expect(result.current.messages.at(-1)?.text).toBe('部分'));
  vi.useFakeTimers();
  await act(async () => { await result.current.stop(); });
  await act(async () => { await vi.advanceTimersByTimeAsync(5_100); });
  expect(calls).toContain(`POST /v1/turns/${TURN_ID}/stop`);
  expect(calls).toContain(`GET /v1/turns/${TURN_ID}/resume?since=0`);
  expect(result.current.messages.at(-1)).toMatchObject({ state: 'stopping', retriable: false, text: '部分' });
  vi.useRealTimers();
  resume(sse([{ event: 'turn.finished', data: { turn_id: TURN_ID, state: 'completed' } }]));
  await waitFor(() => expect(result.current.live).toBeNull());
  expect(result.current.messages.at(-1)).toMatchObject({ state: 'completed', text: ACTOR_MESSAGE.text });
});

it('恢复流保留真实延期，过期尝试的撤回回执无效', async () => {
  installRoutes({
    send: () => sse([started(2), frame('turn.checking', 2)]),
    resume: () => sse([
      frame('turn.finished', 1, { state: 'completed', decision: 'recall' }),
      frame('turn.deferred', 2, { applied_seconds: 90 }),
      frame('turn.finished', 2, { state: 'completed' }),
    ]),
    messages: () => [USER_MESSAGE],
  });
  const { result } = await mountChat();
  act(() => result.current.send('在吗'));
  await waitFor(() => expect(result.current.live).toBeNull());
  expect(result.current.messages).toHaveLength(1);
  expect(result.current.messages[0]?.silenceReason).toContain('等会儿');
  expect(result.current.notice).toBeNull();
});

it('切走再回来，旧停止回执和旧流都不可结算新消息', async () => {
  let stop!: (response: Response) => void;
  let next = false;
  installRoutes({
    send: () => next ? sse([started(6), frame('turn.completed', 6, { text: '本次' })])
      : new Response(new ReadableStream({ start(c) { c.enqueue(encode([started(2)])); } })),
    stop: () => new Promise(done => { stop = done; }),
    resume: conflict,
    messages: () => [],
  });
  const { result, rerender } = renderHook((id: string) => useChat(id, () => undefined), { initialProps: SESSION_ID });
  await waitFor(() => expect(result.current.currentId).toBe(SESSION_ID));
  act(() => result.current.send('在吗'));
  await waitFor(() => expect(result.current.live?.turnId).toBe(TURN_ID));
  act(() => { void result.current.stop(); });
  rerender('other');
  await waitFor(() => expect(result.current.currentId).toBe('other'));
  expect(result.current.messages).toEqual([]);
  rerender(SESSION_ID);
  await waitFor(() => expect(result.current.currentId).toBe(SESSION_ID));
  next = true;
  act(() => result.current.send('在吗'));
  await waitFor(() => expect(result.current.live).toBeNull());
  await act(async () => stop(conflict()));
  expect(result.current.notice).toBeNull();
  expect(result.current.messages.at(-1)).toMatchObject({ text: '本次', attempt: 6 });
});

it('已停止的同 ID 回放也服从错误体内的重试限制', async () => {
  const calls = installRoutes({
    send: () => sse([frame('turn.started', 4, { replayed: true }),
      frame('turn.stopped', 4, { state: 'stopped', text: '已暂停', error: { retriable: false } })]),
    resume: conflict,
    messages: () => [USER_MESSAGE],
  });
  const { result } = await mountChat();
  act(() => result.current.send('在吗'));
  await waitFor(() => expect(result.current.live).toBeNull());
  expect(result.current.messages.at(-1)).toMatchObject({ state: 'stopped', retriable: false, attempt: 4 });
  act(() => result.current.retry(TURN_ID));
  expect(calls.filter(c => c.includes('/retry'))).toHaveLength(0);
});

it.each([true, false, null])('重开窗口后按已保存的尝试核对重试资格，许可为 %s', async allowed => {
  const original = { ...ACTOR_MESSAGE, attempt: 4, state: 'failed', text: '半句' };
  const calls = installRoutes({
    send: conflict, initial: [USER_MESSAGE, original], messages: () => [],
    resume: () => allowed === null ? conflict() : sse([
      frame('turn.resumed', 4, { state: 'failed', retriable: allowed }),
      frame('turn.finished', 4, { state: 'failed', retriable: allowed }),
    ]),
    retry: () => sse([started(5), frame('turn.completed', 5, { text: '完整' })]),
  });
  const { result } = await mountChat();
  await waitFor(() => expect(result.current.messages.at(-1)?.attempt).toBe(4));
  act(() => result.current.retry(TURN_ID, 2));
  expect(calls.filter(c => c.includes('/retry'))).toHaveLength(0);
  act(() => result.current.retry(TURN_ID, 4));
  await waitFor(() => expect(result.current.live).toBeNull());
  expect(calls.filter(c => c.includes('/turns/'))).toEqual([
    'GET /v1/turns/turn-1/resume?since=0&attempt=4',
    ...(allowed ? ['POST /v1/turns/turn-1/retry?attempt=4'] : []),
  ]);
  expect(result.current.messages.at(-1)?.text).toBe(allowed ? '完整' : '半句');
});

it('撤回了原消息的轮次不可从历史点击重试', async () => {
  const calls = installRoutes({
    send: conflict, retry: conflict, resume: conflict, messages: () => [],
    initial: [{ ...USER_MESSAGE, retracted_at: USER_MESSAGE.created_at },
      { ...ACTOR_MESSAGE, state: 'stopped', attempt: 2 }],
  });
  const { result } = await mountChat();
  await waitFor(() => expect(result.current.messages.at(-1)?.attempt).toBe(2));
  expect(result.current.messages.at(-1)?.retriable).toBe(false);
  act(() => result.current.retry(TURN_ID, 2));
  expect(calls.some(c => c.includes('/retry'))).toBe(false);
});

it('从历史接回后停止使用服务端尝试号，被拒时不清空消息', async () => {
  const calls = installRoutes({
    send: conflict, stop: conflict, resume: conflict, messages: () => [],
    initial: [USER_MESSAGE], active: { turn_id: TURN_ID, attempt: 8, state: 'streaming' },
  });
  const { result } = await mountChat();
  await waitFor(() => expect(result.current.activeTurn?.attempt).toBe(8));
  await act(async () => { await result.current.stop(); });
  expect(calls).toContain('POST /v1/turns/turn-1/stop?attempt=8');
  expect(result.current.activeTurn?.state).toBe('streaming');
  expect(result.current.messages[0]?.text).toBe('在吗');
  expect(result.current.notice?.text).toContain('拒绝');
});

describe('两端共用的轮次回执', () => {
  // The production Web build runs tsc without the repository's test fixtures.
  const samples: { resume: Record<string, Frame[]>; stop: Record<string, object> } =
    JSON.parse(readFileSync(new NodeURL('../../../tests/fixtures/turn_receipts.json', import.meta.url), 'utf8'));
  const frames = (name: string) => {
    const data = samples.resume[name];
    if (!data) throw new Error(`Missing resume fixture: ${name}`);
    return data;
  };
  const start = (legacy: boolean) => [
    { event: 'turn.started', data: { turn_id: 't', state: 'streaming', ...(!legacy && { attempt: 2 }) } },
    { event: 'delta', data: { turn_id: 't', text: '半句' } },
  ];

  it.each(['snapshot', 'duplicate', 'legacy', 'deferred', 'failed', 'stopped'] as const)(
    '通过真实续传处理 %s', async key => {
      const calls = installRoutes({
        send: () => sse(start(key === 'legacy')),
        resume: () => sse(frames(key)),
        messages: () => [],
      });
      const { result } = await mountChat();
      act(() => result.current.send('在吗'));
      await waitFor(() => expect(result.current.live).toBeNull());
      expect(calls.filter(c => c.includes('/resume'))).toEqual([
        'GET /v1/turns/t/resume?since=0' + (key === 'legacy' ? '' : '&attempt=2'),
      ]);
      const actors = result.current.messages.filter(m => m.role === 'actor');
      if (key === 'deferred') {
        expect(actors).toHaveLength(0);
        expect(result.current.messages.at(-1)?.silenceReason).toContain('等会儿再回');
      } else if (key === 'failed' || key === 'stopped') {
        expect(actors).toMatchObject([{ state: key, text: '半句', retriable: true }]);
      } else {
        expect(actors).toMatchObject([{ state: 'completed', text: '完整答复' }]);
      }
    },
  );

  it.each(['missing', 'invalid', 'late', 'truncated', 'stopping'] as const)(
    '续传 %s 时保留已有文本，继续查同一尝试', async key => {
      let rounds = 0;
      const calls = installRoutes({
        send: () => sse(start(false)),
        resume: () => {
          if (++rounds > 1) return sse(frames('snapshot'));
          if (key === 'missing') return sse([...frames('missing'), ...frames('legacy').slice(-1)]);
          if (key !== 'truncated') return sse(frames(key));
          const raw = encode([...frames('truncated'), frames('failed')[1]!]);
          return new Response(raw.slice(0, -2));
        },
        messages: () => [],
      });
      const { result } = await mountChat();
      act(() => result.current.send('在吗'));
      await waitFor(() => expect(rounds).toBe(1));
      expect(result.current.live?.state).toBe(key === 'stopping' ? 'stopping' : 'checking');
      expect(result.current.messages.at(-1)).toMatchObject({ text: '半句', retriable: false });
      await waitFor(() => expect(result.current.live).toBeNull(), { timeout: 3000 });
      expect(calls.filter(c => c.includes('/resume'))).toEqual(Array(2).fill('GET /v1/turns/t/resume?since=0&attempt=2'));
      expect(result.current.messages.at(-1)).toMatchObject({ text: '完整答复', state: 'completed' });
    },
  );

  it.each([[409, '无法核对这次尝试'], [403, '当前无法访问']] as const)(
    '续传被拒 %s 后保留进度并按原因提示', async (status, message) => {
      const calls = installRoutes({
        send: () => sse(start(false)),
        resume: () => json({ error: { message: '不要展示服务端细节' } }, status),
        messages: () => [],
      });
      const { result } = await mountChat();
      act(() => result.current.send('在吗'));
      await waitFor(() => expect(result.current.live).toBeNull());
      expect(calls.filter(c => c.includes('/resume'))).toHaveLength(1);
      expect(result.current.messages.at(-1)).toMatchObject({ text: '半句', retriable: false });
      expect(result.current.notice?.text).toContain(message);
      expect(result.current.notice?.text).not.toContain('不要展示');
    },
  );

  it.each(['stopping', 'failed', 'completed', 'stopped', 'missing', 'late', 'invalid', 'legacy',
    'unbound', 'badSignal', 'conflict', 'denied'] as const)(
    '停止请求 %s 不依赖 was_running', async key => {
      let stream!: ReadableStreamDefaultController<Uint8Array>;
      const calls = installRoutes({
        send: () => new Response(new ReadableStream({ start(controller) {
          stream = controller;
          controller.enqueue(encode(start(key === 'legacy')));
        } })),
        stop: () => {
          if (key === 'conflict') return conflict();
          if (key === 'denied') return json({}, 403);
          if (key === 'unbound') return json(samples.stop.legacy);
          if (key === 'badSignal') return json({ ...samples.stop.stopped, was_running: 'true' });
          return json(samples.stop[key]);
        },
        resume: () => sse(frames('stopped')),
        messages: () => [],
      });
      const { result } = await mountChat();
      act(() => result.current.send('在吗'));
      await waitFor(() => expect(result.current.messages.at(-1)?.text).toBe('半句'));
      await act(async () => { await result.current.stop(); });
      expect(calls).toContain('POST /v1/turns/t/stop' + (key === 'legacy' ? '' : '?attempt=2'));
      const pending = ['late', 'missing', 'invalid', 'unbound', 'badSignal', 'conflict', 'denied'].includes(key);
      if (pending) {
        expect(result.current.live?.state).toBe('streaming');
        const detail = key === 'conflict' ? '尝试已失效' : key === 'denied' ? '请求被拒绝' : '确认';
        expect(result.current.notice?.text).toContain(detail);
        stream.enqueue(encode([{ event: 'turn.completed', data: { turn_id: 't', attempt: 2, state: 'completed' } }]));
        stream.close();
      } else if (key === 'stopping') {
        expect(result.current.live?.state).toBe('stopping');
        stream.close();
      }
      await waitFor(() => expect(result.current.live).toBeNull());
      const state = pending ? 'completed'
        : key === 'stopping' || key === 'legacy' ? 'stopped' : key;
      expect(result.current.messages.at(-1)).toMatchObject({ state, text: '半句' });
    },
  );
});
