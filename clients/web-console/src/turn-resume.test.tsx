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
 * 3. 续传接口 404 → 只请求一次就退回原有失败展示，不打转。
 *
 * 帧形状照后端 `resume_turn` 的真实输出：`turn.resumed` / `delta`（带 sequence）
 * / `turn.finished`（只有 state，没有 decision、没有 message）。
 */
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useChat } from './useChat';

vi.mock('./personaName', () => ({ usePersonaName: () => '灵' }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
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
  resume: () => Response;
  messages: () => unknown[];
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
      if (url.includes('/resume')) return routes.resume();
      if (method === 'POST' && url === `/v1/sessions/${SESSION_ID}/turns`) {
        sent = true;
        return routes.send();
      }
      if (url.startsWith(`/v1/sessions/${SESSION_ID}/messages`)) {
        return json({ schema_version: 'v1', messages: sent ? routes.messages() : [], active_turn: null });
      }
      if (url === '/v1/sessions' || url.startsWith('/v1/sessions?')) {
        return json({ schema_version: 'v1', sessions: [SESSION] });
      }
      if (url.includes('/recall-proposals')) return json({ schema_version: 'v1', proposals: [] });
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

  it('续传接口 404：只试一次，退回原来的失败展示', async () => {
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
    expect(actor?.state).toBe('failed');
    expect(actor?.text).toBe('在的，');
  });
});
