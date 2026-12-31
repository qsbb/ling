// @vitest-environment jsdom
/**
 * 对话回归：沉默轮次与语音轮的正文。
 *
 * ## 这两条在钉什么
 *
 * 1. `turn.completed.decision === 'silence'`：**不留空回复气泡**，用户消息
 *    还留着，理由挂在那条用户消息上；普通回复照常渲染。实时 SSE 与重连
 *    回放都要成立。
 * 2. 语音轮：气泡正文只显示对话。`<speech>` 里的朗读稿与 `<SILENCE/>`
 *    不出现，前端语音播放器照常工作（播放器本身另有测试）。
 *
 * ## 为什么回放要用"真实回放帧"
 *
 * `GET /turns/{id}/resume` 发的是 `turn.resumed` / `delta` /
 * `turn.finished`，**没有** `decision`。如果测试直接用 `turn.completed`
 * 假装回放，就会证明一个后端不会给出的形状——那种"绿"是假的。
 */
import { act, cleanup, fireEvent, render, renderHook, waitFor } from '@testing-library/react';
import { useTypingText } from './components/chat/useTypingText';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { buildServerMessage, useChat } from './useChat';
import { renderToStaticMarkup } from 'react-dom/server';
import { bubbleText, stripSpeechArtifacts } from './displayText';
import { MessageList } from './components/MessageList';
import { ChatPage } from './components/ChatPage';
import type { UiMessage } from './useChat';

vi.mock('./personaName', () => ({ usePersonaName: () => '灵' }));
import { consumeSse } from './sse';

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
  message_count: 2,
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
  handled_as: 'ignored',
  handled_reason: '她选择不回复',
};

function sseBody(frames: Array<{ event: string; data: unknown }>): Response {
  const text = frames
    .map((frame) => `event: ${frame.event}\ndata: ${JSON.stringify(frame.data)}\n\n`)
    .join('');
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(text));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'content-type': 'text/event-stream' },
  });
}

interface Routes {
  frames: (request?: RequestInit) => Response;
  messagesAfter?: () => unknown[];
  /**
   * 模拟"列表比写库早一拍"：服务端**还没有**这一轮的用户消息。
   *
   * 真实世界经常这样：`GET /sessions/{id}/messages` 在终态事件之后几乎同时
   * 发出，而用户消息的写入可能在别的事务里。界面对这种情况的唯一正确反应
   * 是「这一轮还没确认，先别把本地气泡删掉」。
   */
  beforeUserLands?: boolean;
}

/** 记录 URL，按路径给出响应；顺序敏感（`/generate` 之类用前缀匹配也行）。 */
function installRoutes(routes: Routes): string[] {
  const calls: string[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    calls.push(`${method} ${url}`);
    if (url.startsWith('/v1/sessions') && url.includes('/messages')) {
      const messages = routes.beforeUserLands ? [] : (routes.messagesAfter ? routes.messagesAfter() : []);
      return new Response(JSON.stringify({ schema_version: 'v1', messages, active_turn: null }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      });
    }
    if (url === '/v1/sessions' || url.startsWith('/v1/sessions?')) {
      return new Response(JSON.stringify({ schema_version: 'v1', sessions: [SESSION] }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      });
    }
    if (url.includes('/turns') && (url.includes('/resume') || method === 'POST')) {
      return routes.frames(init);
    }
    if (url.includes('/recall-proposals')) {
      return new Response(JSON.stringify({ schema_version: 'v1', proposals: [] }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      });
    }
    if (url.includes('/voice-messages')) {
      return new Response(JSON.stringify({ schema_version: 'v1', voice_messages: [] }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      });
    }
    return new Response(JSON.stringify({ schema_version: 'v1' }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    });
  });
  vi.stubGlobal('fetch', fetchMock);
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

it('首帧前断流按请求号核对本人的历史，主动连发同文仍有两条', async () => {
  const saved: object[] = [];
  const calls = installRoutes({
    frames: (request) => {
      const body = JSON.parse(String(request?.body));
      const sequence = saved.length + 1;
      saved.push({
        ...USER_MESSAGE, message_id: 'm' + sequence, turn_id: 't' + sequence,
        client_turn_id: body.client_turn_id, sequence,
      });
      return sseBody([]);
    },
    messagesAfter: () => saved,
  });
  const view = await mountChat();
  for (const count of [1, 2]) {
    act(() => view.result.current.send('在吗'));
    await waitFor(() => expect(view.result.current.messages.filter(m => m.messageId)).toHaveLength(count));
    expect(view.result.current.messages).toHaveLength(count);
    expect(view.result.current.messages.every(m => !m.local && !m.checking)).toBe(true);
    expect(view.result.current.notice).toBeNull();
  }
  expect(calls.filter(url => url.includes('POST') && url.includes('/turns'))).toHaveLength(2);
});

describe('Web 实时回复的打字节奏', () => {
  afterEach(() => { vi.useRealTimers(); });

  it.each([2.5, 5, 10, 20])('每秒 %s 字，后续增量不重置下一字的时间', (speed) => {
    vi.useFakeTimers();
    const interval = 1000 / speed;
    const view = renderHook((text) => useTypingText(text, speed), { initialProps: '看' });
    expect(view.result.current.shown).toBe('看');
    act(() => vi.advanceTimersByTime(interval / 2));
    view.rerender('看👩🏽‍💻好');
    act(() => vi.advanceTimersByTime(interval / 2 - 1));
    expect(view.result.current.shown).toBe('看');
    act(() => vi.advanceTimersByTime(1));
    expect(view.result.current.shown).toBe('看👩🏽‍💻');
    act(() => vi.advanceTimersByTime(interval));
    expect(view.result.current.shown).toBe('看👩🏽‍💻好');
  });

  it('逗号、句末和换行后逐级延长停顿，连续标点不会停两次', () => {
    vi.useFakeTimers();
    const text = '等，来！？好\n走';
    const view = renderHook(() => useTypingText(text, 10));
    const next = (expected: string) => {
      const before = performance.now();
      act(() => vi.advanceTimersToNextTimer());
      expect(view.result.current.shown).toBe(expected);
      return performance.now() - before;
    };
    const base = next('等，');
    const comma = next('等，来');
    expect(next('等，来！')).toBe(base);
    expect(next('等，来！？')).toBe(base);
    const sentence = next('等，来！？好');
    expect(next('等，来！？好\n')).toBe(base);
    const newline = next(text);
    expect(comma).toBeGreaterThan(base);
    expect(sentence).toBeGreaterThan(comma);
    expect(newline).toBeGreaterThan(sentence);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('终帧更正已显示的正文后不再补出旧内容，减少动态时直接显示', () => {
    vi.useFakeTimers();
    const view = renderHook((text) => useTypingText(text, 10), { initialProps: '旧的草稿' });
    expect(view.result.current.shown).toBe('旧');
    view.rerender('新的答复');
    act(() => vi.advanceTimersByTime(1000));
    expect(view.result.current.shown).toBe('新的答复');
    vi.stubGlobal('matchMedia', () => ({ matches: true }));
    const reduced = renderHook(() => useTypingText('无需等待', 10));
    expect(reduced.result.current.shown).toBe('无需等待');
    expect(vi.getTimerCount()).toBe(0);
  });

  it('气泡还在打字时，侧栏正文和悬停提示都不抢先展示回复', async () => {
    const user = { ...USER_MESSAGE, handled_as: 'replied', handled_reason: null };
    const actor = { ...user, role: 'actor', message_id: 'm2', sequence: 2, text: '好呀，等我一下！' };
    let sent = false;
    installRoutes({
      frames: () => {
        sent = true;
        return sseBody([
          { event: 'turn.started', data: { turn_id: TURN_ID, user_message: user, typing_chars_per_second: 0.1 } },
          { event: 'delta', data: { turn_id: TURN_ID, text: actor.text } },
          { event: 'turn.completed', data: { turn_id: TURN_ID, state: 'completed', message: actor, decision: 'reply' } },
        ]);
      },
      messagesAfter: () => sent ? [user, actor] : [],
    });
    const page = render(<ChatPage mode="agent" sessionId={SESSION_ID} sidebarOpen
      user={{ id: 'u', username: 'demo', role: 'owner', subject_id: 'demo', display_name: '测试' }}
      onCloseSidebar={vi.fn()} onTestMode={vi.fn()} onOpenSettings={vi.fn()} />);
    const composer = () => page.container.querySelector<HTMLTextAreaElement>('.composer__input');
    await waitFor(() => expect(composer()?.disabled).toBe(false));
    fireEvent.change(composer()!, { target: { value: user.text } });
    fireEvent.click(page.container.querySelector('.composer__send')!);
    const skip = await page.findByRole('button', { name: '显示全文' });
    const preview = () => page.container.querySelector<HTMLElement>('.session__preview');
    expect(page.container.querySelector('[data-role="actor"] .message__text')?.textContent).toBe('好');
    expect(preview()?.textContent).toBe('正在输入…');
    expect(preview()?.title).toBe('正在输入…');
    fireEvent.click(skip);
    await waitFor(() => expect(preview()?.textContent).toBe(actor.text));
    expect(preview()?.title).toBe(actor.text);
  });

  it('实时首段先显示，终帧和历史合并不抢跑，显示全文不触发第二次发送', async () => {
    const answer = '谢谢你。\n明天再聊吧。';
    const user = { ...USER_MESSAGE, handled_as: 'replied', handled_reason: null };
    const actor = { ...user, message_id: 'm2', sequence: 2, role: 'actor', text: answer };
    let controller!: ReadableStreamDefaultController<Uint8Array>;
    let done = false;
    const calls = installRoutes({
      frames: () => new Response(new ReadableStream({ start(c) { controller = c; } })),
      messagesAfter: () => done ? [user, actor] : [],
    });
    const frame = (event: string, value: object) => controller.enqueue(
      new TextEncoder().encode(`event: ${event}\ndata: ${JSON.stringify({turn_id: TURN_ID, ...value})}\n\n`),
    );
    const view = await mountChat();
    act(() => view.result.current.send('在吗'));
    await waitFor(() => expect(controller).toBeDefined());
    const renderList = () => {
      const { messages, live, typing } = view.result.current;
      return <MessageList messages={messages} live={live} typing={typing} activeTurn={null}
        loading={false} onRetry={vi.fn()} onResend={vi.fn()} onStop={vi.fn()} onOpenSettings={vi.fn()} />;
    };
    await act(async () => {
      frame('turn.started', { state: 'streaming', user_message: user, typing_chars_per_second: 0.1 });
      frame('delta', { text: '谢谢你。' });
    });
    const list = render(renderList());
    const visible = () => list.container.querySelector('[data-role="actor"] .message__text')?.textContent;
    expect(visible()).toBe('谢');
    await act(async () => {
      done = true;
      frame('turn.completed', { state: 'completed', message: actor });
      controller.close();
    });
    await waitFor(() => expect(view.result.current.messages.at(-1)?.key).toBe('m2'));
    list.rerender(renderList());
    expect(view.result.current.messages.at(-1)?.text).toBe(answer);
    expect(visible()).toBe('谢');
    fireEvent.click(list.getByRole('button', { name: '显示全文' }));
    expect(visible()).toBe(answer);
    expect(list.container.querySelectorAll('[data-role="actor"]')).toHaveLength(1);
    expect(calls.filter(c => c.includes('POST') && c.includes('/turns'))).toHaveLength(1);
    list.unmount();
    view.unmount();
    const history = await mountChat();
    expect(history.result.current.typing).toBeNull();
    expect(history.result.current.messages.at(-1)?.text).toBe(answer);
  });
});

it.each([
  ['private', '私聊动作码与本次请求不匹配，未发送（private_action_code）'],
  ['group', '群聊动作格式无效，未发送（group_format）'],
] as const)('%s 历史在原来信下方保留具体动作错误码', (variant, reason) => {
  const message = buildServerMessage({
    ...USER_MESSAGE, role: 'user', state: 'completed', handled_as: 'failed', handled_reason: reason,
  });
  const list = render(<MessageList variant={variant} messages={[message]} activeTurn={null} live={null}
    loading={false} onRetry={vi.fn()} onResend={vi.fn()} onStop={vi.fn()} onOpenSettings={vi.fn()} />);
  expect(list.getByText(reason).closest('[data-role]')?.getAttribute('data-role')).toBe('user');
  expect(list.container.querySelector('[data-role="actor"]')).toBeNull();
});

describe('沉默轮次（实时 SSE）', () => {
  it('拆掉空回复气泡、保留用户消息、理由挂在用户消息上', async () => {
    installRoutes({
      // 写库那一刻用户消息还没回来：这正是不变量要拦的情况。
      beforeUserLands: true,
      frames: () =>
        sseBody([
          {
            event: 'turn.started',
            data: {
              turn_id: TURN_ID,
              state: 'streaming',
              user_message: { ...USER_MESSAGE, message_id: 'msg-live', handled_as: null },
              test_mode: false,
            },
          },
          {
            event: 'turn.completed',
            data: {
              turn_id: TURN_ID,
              state: 'completed',
              model_label: null,
              decision: 'silence',
              decision_reason: '此刻在休息，这条先放着',
              message: null,
            },
          },
        ]),
      messagesAfter: () => [USER_MESSAGE],
    });
    const view = await mountChat();

    act(() => {
      view.result.current.send('在吗');
    });

    await waitFor(() => {
      expect(view.result.current.live).toBeNull();
    });
    const messages = view.result.current.messages;
    /*
     * 一个回复气泡都没有：既不是空回复，也不是生成失败。
     * 用户那条**还在**——列表这一拍还没确认它，删掉它等于把用户的话也吞了。
     */
    expect(messages.filter((message) => message.role === 'actor')).toHaveLength(0);
    const user = messages.filter((message) => message.role === 'user');
    expect(user).toHaveLength(1);
    expect(user[0]?.text).toBe('在吗');
    expect(user[0]?.silenceReason).toBe('此刻在休息，这条先放着');
  });

  it('普通回复照常渲染，并且不挂沉默理由', async () => {
    installRoutes({
      beforeUserLands: true,
      frames: () =>
        sseBody([
          {
            event: 'turn.started',
            data: {
              turn_id: TURN_ID,
              state: 'streaming',
              user_message: { ...USER_MESSAGE, message_id: 'msg-live', handled_as: null },
              test_mode: false,
            },
          },
          { event: 'delta', data: { text: '在的。', turn_id: TURN_ID } },
          {
            event: 'turn.completed',
            data: {
              turn_id: TURN_ID,
              state: 'completed',
              model_label: 'studio/chat',
              decision: 'reply',
              message: {
                ...USER_MESSAGE,
                message_id: 'msg-actor',
                role: 'actor',
                turn_id: TURN_ID,
                text: '在的。',
                sequence: 2,
                handled_as: null,
                handled_reason: null,
              },
            },
          },
        ]),
      messagesAfter: () => [
        { ...USER_MESSAGE, handled_as: 'replied', handled_reason: null },
        {
          ...USER_MESSAGE,
          message_id: 'msg-actor',
          role: 'actor',
          text: '在的。',
          sequence: 2,
          handled_as: null,
          handled_reason: null,
        },
      ],
    });
    const view = await mountChat();

    act(() => {
      view.result.current.send('在吗');
    });

    await waitFor(() => {
      expect(view.result.current.messages.some((message) => message.role === 'actor')).toBe(true);
    });
    const actor = view.result.current.messages.filter((message) => message.role === 'actor');
    expect(actor).toHaveLength(1);
    expect(actor[0]?.text).toBe('在的。');
    const user = view.result.current.messages.find((message) => message.role === 'user');
    expect(user?.silenceReason).toBeNull();
  });

  it('列表比写库早一拍时，用户消息不会被删掉', async () => {
    installRoutes({
      beforeUserLands: true,
      frames: () =>
        sseBody([
          {
            event: 'turn.started',
            data: {
              turn_id: TURN_ID,
              state: 'streaming',
              user_message: { ...USER_MESSAGE, message_id: 'msg-live', handled_as: null },
              test_mode: false,
            },
          },
          {
            event: 'turn.completed',
            data: {
              turn_id: TURN_ID,
              state: 'completed',
              model_label: null,
              decision: 'silence',
              decision_reason: '此刻在休息，这条先放着',
              message: null,
            },
          },
        ]),
    });
    const view = await mountChat();
    act(() => {
      view.result.current.send('在吗');
    });
    await waitFor(() => {
      expect(view.result.current.live).toBeNull();
    });
    // 用户刚说的话必须还在：一次"比写库早"的刷新不能把它抹掉。
    expect(view.result.current.messages.filter((message) => message.role === 'user')).toHaveLength(1);
  });
});

describe('沉默轮次（终态后对账）', () => {
  it('列表已带回被忽略的用户消息时，本地副本不会把它挡住', async () => {
    /*
     * 场景：`turn.started` 给了本地气泡一个 `message_id`，终态之后
     * `loadMessages` 取回的列表里已经有这条**权威版本**（带 `sequence`、
     * `handled_as=ignored`、`handled_reason`），但本地副本还没有 `sequence`。
     *
     * 缺陷形状：`mergeLatestPage` 把"没有序号"当成"服务端还没它"，
     * 于是本地副本被留下、权威版本被挡在门外——界面上只剩一个没有理由的
     * 用户气泡，而"她为什么没回"永远不会出现。断言"全都带理由"就是为了
     * 让这种实现无法通过：`find` 会恰好命中两条里的任意一条。
     */
    installRoutes({
      frames: () =>
        sseBody([
          {
            event: 'turn.started',
            data: {
              turn_id: TURN_ID,
              state: 'streaming',
              user_message: { ...USER_MESSAGE, message_id: 'msg-live', handled_as: null },
              test_mode: false,
            },
          },
          {
            event: 'turn.completed',
            data: {
              turn_id: TURN_ID,
              state: 'completed',
              model_label: null,
              decision: 'silence',
              decision_reason: '此刻在休息，这条先放着',
              message: null,
            },
          },
        ]),
      messagesAfter: () => [USER_MESSAGE],
    });
    const view = await mountChat();
    act(() => {
      view.result.current.send('在吗');
    });

    await waitFor(() => {
      expect(view.result.current.live).toBeNull();
    });
    const users = view.result.current.messages.filter((message) => message.role === 'user');
    expect(users.length).toBeGreaterThan(0);
    // 同一 `messageId` 不该同时留两份（本地副本 + 服务端权威记录）。
    const ids = users.map((message) => message.messageId).filter(Boolean);
    expect(new Set(ids).size).toBe(ids.length);
    // 留下的每一条都必须带着理由，而不是"其中一条带就行"。
    expect(users.every((message) => message.silenceReason !== null)).toBe(true);
    expect(users.some((message) => message.silenceReason === '她选择不回复'));

    expect(view.result.current.messages.filter((message) => message.role === 'actor')).toHaveLength(0);
  });
});

describe('语音轮正文', () => {
  it('剥掉 <speech> 块与 <SILENCE/>，只留对话', () => {
    const raw = '今天风很大。<speech>今天风很大，你出门记得加件外套。</speech><SILENCE/>';
    expect(bubbleText(raw)).toBe('今天风很大。');
  });

  it('多个 speech 块、跨行、大小写混用都剥干净', () => {
    const raw = '好啊。\n<SPEECH>\n朗读一\n</SPEECH>\n<speech>朗读二</speech>';
    const out = stripSpeechArtifacts(raw);
    expect(out).toBe('好啊。');
    expect(out).not.toContain('朗读');
  });

  it('半截标记（流被截断）不会残留到屏上', () => {
    expect(stripSpeechArtifacts('晚安<spee')).toBe('晚安');
    expect(stripSpeechArtifacts('晚安</speech')).toBe('晚安');
    expect(stripSpeechArtifacts('晚安<SILENC')).toBe('晚安');
  });

  it('只有标记、没有对话时正文为空（交给「语音 · 已生成」那条分支）', () => {
    expect(bubbleText('<speech>只说朗读稿</speech>')).toBe('');
  });

  it('正文里的普通尖括号不会被误删', () => {
    expect(stripSpeechArtifacts('她写了 3 < 5 这个结论')).toBe('她写了 3 < 5 这个结论');
  });
});

describe('语音轮正文（真实渲染）', () => {
  function voiceMessage(text: string): UiMessage {
    return {
      key: 'msg-voice',
      messageId: 'msg-voice',
      turnId: TURN_ID,
      clientTurnId: null,
      role: 'actor',
      system: false,
      text,
      outputModality: 'voice',
      speechState: 'ready',
      speechDeliveryState: null,
      state: 'completed',
      createdAt: '2026-11-30T10:00:00Z',
      modelLabel: null,
      errorCode: null,
      errorMessage: null,
      errorDetail: null,
      errorTraceId: null,
      retriable: false,
      local: false,
      attempt: 1,
      silenceReason: null,
      senderName: null,
      senderId: null,
      recalledAt: null,
      recalledByActor: false,
      sequence: 2,
    };
  }

  function render(text: string): string {
    return renderToStaticMarkup(
      <MessageList
        messages={[voiceMessage(text)]}
        activeTurn={null}
        live={null}
        loading={false}
        onRetry={() => undefined}
        onResend={() => undefined}
        onStop={() => undefined}
        onOpenSettings={() => undefined}
      />,
    );
  }

  it('气泡里只有对话：朗读稿与 <SILENCE/> 都不出现在 DOM 里', () => {
    const html = render('今天风很大。<speech>今天风很大，你出门记得加件外套。</speech><SILENCE/>');
    expect(html).toContain('今天风很大。');
    expect(html).not.toContain('出门记得加件外套');
    expect(html).not.toContain('SILENCE');
    expect(html).not.toContain('<speech');
  });

  it('正文只剩朗读稿时，气泡退回「语音 · 已生成」而不是一片空白', () => {
    const html = render('<speech>只有朗读稿</speech>');
    expect(html).not.toContain('只有朗读稿');
    expect(html).toContain('已生成');
  });
});

describe('SSE 解析对回放帧的处理', () => {
  it('resumed / delta / finished 都能被解析器顺序吐出', async () => {
    const events: string[] = [];
    await consumeSse(
      sseBody([
        { event: 'turn.resumed', data: { turn_id: TURN_ID, complete: true } },
        { event: 'delta', data: { text: '在的。', turn_id: TURN_ID, sequence: 1 } },
        { event: 'turn.finished', data: { turn_id: TURN_ID, state: 'completed' } },
      ]),
      (event) => events.push(event.event),
    );
    expect(events).toEqual(['turn.resumed', 'delta', 'turn.finished']);
  });
});
