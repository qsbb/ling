/**
 * 断线续传的纯逻辑：帧折叠、轮询节奏与终态拼装。
 *
 * 判据先于实现写定，每条都写了"哪种错误实现会让它红"：
 *
 * - 首次整段重放要**重建**正文：接在实时文字后面 → 同一段显示两遍；
 * - 快照是**替换**：追加 → 半截旧文 + 完整快照；
 * - 不完整又没有快照时**保留**已有正文：一律清空 → 气泡闪成空白；
 * - 第二次续传必须带上第一次报回的序号与尝试号：一直传 0 → 每轮全量重放；
 * - 404/403 立即放弃，网络错误才重试；取消必须以 `StreamAbortError` 结束；
 * - 终态拼装：回复取**本轮**最新的 actor 消息；没有回复且没有正文时，
 *   沉默理由取用户消息上的 `handled_reason`。
 * - 单次请求卡住（迟迟不回响应头）也要按时结束：只靠总时限 → 永远等在那一次请求上；
 * - 断线错过 `turn.deferred` 时按"她说等会儿再回"收尾：一律当沉默 → 显示「她这次没有开口」。
 */
import { describe, expect, it } from 'vitest';
import { StreamAbortError } from './sse';
import {
  applyResumeEvent,
  buildRecoveredFinal,
  DEFERRED_FALLBACK_REASON,
  followTurnResume,
  initialResumeProgress,
  ResumeRequestTimeoutError,
  type ResumeProgress,
} from './turnResume';
import type { ChatMessage, SseEvent } from './types';

const TURN_ID = 'turn-1';

function fold(start: ResumeProgress, events: SseEvent[]): ResumeProgress {
  return events.reduce(applyResumeEvent, start);
}

function resumed(data: Record<string, unknown>): SseEvent {
  return { event: 'turn.resumed', data: { turn_id: TURN_ID, attempt: 1, from: 0, ...data } };
}

function delta(sequence: number, text: string): SseEvent {
  return { event: 'delta', data: { turn_id: TURN_ID, attempt: 1, sequence, text } };
}

function finished(state: string): SseEvent {
  return { event: 'turn.finished', data: { turn_id: TURN_ID, state, attempt: 1 } };
}

function sse(events: SseEvent[]): Response {
  const body = events
    .map((frame) => `event: ${frame.event}\ndata: ${JSON.stringify(frame.data)}\n\n`)
    .join('');
  return new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(body));
        controller.close();
      },
    }),
    { status: 200, headers: { 'content-type': 'text/event-stream' } },
  );
}

const noSleep = async () => undefined;

function message(overrides: Partial<ChatMessage>): ChatMessage {
  return {
    schema_version: 'v1',
    message_id: 'm',
    turn_id: TURN_ID,
    role: 'actor',
    text: '',
    state: 'completed',
    created_at: '2026-11-30T10:00:00Z',
    sequence: 1,
    origin: 'actor_reply',
    error_code: null,
    model_label: null,
    ...overrides,
  };
}

describe('applyResumeEvent', () => {
  it('首次从 0 整段重放时重建正文，而不是接在实时文字后面', () => {
    const progress = fold(initialResumeProgress('在的，'), [
      resumed({ complete: true, state: 'streaming' }),
      delta(1, '在的，'),
      delta(2, '刚忙完。'),
    ]);
    expect(progress.text).toBe('在的，刚忙完。');
    expect(progress.cursor).toBe(2);
    expect(progress.attempt).toBe(1);
    expect(progress.finished).toBe(false);
  });

  it('同一序号的片段重复到达只算一次', () => {
    const progress = fold(initialResumeProgress(''), [
      resumed({ complete: true }),
      delta(1, '一'),
      delta(1, '一'),
      delta(2, '二'),
    ]);
    expect(progress.text).toBe('一二');
  });

  it('片段已清理时用快照整段替换', () => {
    const progress = fold(initialResumeProgress('半截'), [
      resumed({ complete: false }),
      { event: 'turn.snapshot', data: { turn_id: TURN_ID, text: '完整的一句话。' } },
    ]);
    expect(progress.text).toBe('完整的一句话。');
  });

  it('不完整又没有快照时保留已有正文', () => {
    const progress = fold(initialResumeProgress('已经显示的字'), [resumed({ complete: false })]);
    expect(progress.text).toBe('已经显示的字');
  });

  it('接着上次的游标续传时追加在后面', () => {
    const first = fold(initialResumeProgress(''), [resumed({ complete: true }), delta(1, '甲')]);
    const second = fold(first, [resumed({ complete: true, from: 1 }), delta(2, '乙')]);
    expect(second.text).toBe('甲乙');
    expect(second.cursor).toBe(2);
  });

  it('原尝试的续传不能接管另一次尝试', () => {
    const first = fold(initialResumeProgress(''), [resumed({ complete: true }), delta(1, '旧')]);
    const second = fold(first, [
      resumed({ complete: true, from: 1, attempt: 2 }),
      { event: 'delta', data: { turn_id: TURN_ID, attempt: 2, sequence: 1, text: '新' } },
    ]);
    expect(second).toEqual(first);
  });

  it('turn.finished 记下终态', () => {
    const progress = fold(initialResumeProgress('x'), [resumed({ complete: true }), finished('stopped')]);
    expect(progress.finished).toBe(true);
    expect(progress.state).toBe('stopped');
  });
});

describe('followTurnResume', () => {
  it('轮次未结束时按游标与尝试号再要一次，直到 turn.finished', async () => {
    const calls: Array<[number, number | null]> = [];
    const rounds = [
      [resumed({ complete: true, state: 'streaming' }), delta(1, '在的，'), delta(2, '刚忙完。')],
      [resumed({ complete: true, from: 2, state: 'completed' }), delta(3, '你呢？'), finished('completed')],
    ];
    const outcome = await followTurnResume({
      fetchResume: async (since, attempt) => {
        calls.push([since, attempt]);
        return sse(rounds[calls.length - 1] ?? []);
      },
      signal: new AbortController().signal,
      initialText: '在的，',
      sleep: noSleep,
    });
    expect(calls).toEqual([
      [0, null],
      [2, 1],
    ]);
    expect(outcome.kind).toBe('finished');
    expect(outcome.progress.text).toBe('在的，刚忙完。你呢？');
    expect(outcome.progress.state).toBe('completed');
  });

  it('网络错误重试，连续失败到上限后放弃并保留已有正文', async () => {
    let count = 0;
    const outcome = await followTurnResume({
      fetchResume: async () => {
        count += 1;
        throw Object.assign(new Error('offline'), { status: 0 });
      },
      signal: new AbortController().signal,
      initialText: '已有',
      maxConsecutiveErrors: 3,
      sleep: noSleep,
    });
    expect(count).toBe(3);
    expect(outcome.kind).toBe('gave_up');
    if (outcome.kind === 'gave_up') expect(outcome.reason).toBe('errors');
    expect(outcome.progress.text).toBe('已有');
  });

  it('轮次不存在（404）时立即放弃，不重试', async () => {
    let count = 0;
    const outcome = await followTurnResume({
      fetchResume: async () => {
        count += 1;
        throw Object.assign(new Error('not found'), { status: 404 });
      },
      signal: new AbortController().signal,
      initialText: '',
      sleep: noSleep,
    });
    expect(count).toBe(1);
    expect(outcome.kind).toBe('gave_up');
    if (outcome.kind === 'gave_up') expect(outcome.reason).toBe('forbidden');
  });

  it('一直没结束时到点放弃', async () => {
    let clock = 0;
    const outcome = await followTurnResume({
      fetchResume: async () => sse([resumed({ complete: true, state: 'streaming' })]),
      signal: new AbortController().signal,
      initialText: '',
      deadlineMs: 5_000,
      now: () => clock,
      sleep: async (ms) => {
        clock += ms;
      },
      delays: [2_000],
    });
    expect(outcome.kind).toBe('gave_up');
    if (outcome.kind === 'gave_up') expect(outcome.reason).toBe('deadline');
  });

  it('单次请求迟迟不回响应头：按超时计一次失败，连续超时到上限后放弃，不会一直挂着', async () => {
    // 必须失败于：直接 await fetchResume、没有单次超时——这条用例会永远等在第一次请求上。
    const seen: AbortSignal[] = [];
    const outcome = await followTurnResume({
      fetchResume: (_since, _attempt, signal) => {
        seen.push(signal);
        return new Promise<Response>(() => undefined); // 永不返回，也不理会信号
      },
      signal: new AbortController().signal,
      initialText: '已有',
      maxConsecutiveErrors: 3,
      requestTimeoutMs: 30_000,
      setTimer: (callback) => {
        queueMicrotask(callback); // 立刻"到点"
        return 0;
      },
      clearTimer: () => undefined,
      sleep: noSleep,
    });
    expect(outcome.kind).toBe('gave_up');
    if (outcome.kind === 'gave_up') {
      expect(outcome.reason).toBe('errors');
      expect(outcome.error).toBeInstanceOf(ResumeRequestTimeoutError);
    }
    expect(outcome.progress.text).toBe('已有');
    expect(seen).toHaveLength(3);
    // 超时要真的中止那一次请求，而不是丢下它继续占着连接。
    expect(seen.every((signal) => signal.aborted)).toBe(true);
  });

  it('请求卡住时被外部取消：以 StreamAbortError 结束，不算一次失败', async () => {
    // 必须失败于：把外部取消也当成超时/网络错误继续重试。
    const controller = new AbortController();
    let count = 0;
    const pending = followTurnResume({
      fetchResume: () => {
        count += 1;
        queueMicrotask(() => controller.abort());
        return new Promise<Response>(() => undefined);
      },
      signal: controller.signal,
      initialText: '',
      setTimer: () => 0, // 永不到点
      clearTimer: () => undefined,
      sleep: noSleep,
    });
    await expect(pending).rejects.toBeInstanceOf(StreamAbortError);
    expect(count).toBe(1);
  });

  it('取消时以 StreamAbortError 结束', async () => {
    const controller = new AbortController();
    const pending = followTurnResume({
      fetchResume: async () => sse([resumed({ complete: true, state: 'streaming' })]),
      signal: controller.signal,
      initialText: '',
      sleep: async () => {
        controller.abort();
      },
    });
    await expect(pending).rejects.toBeInstanceOf(StreamAbortError);
  });
});

describe('buildRecoveredFinal', () => {
  const finishedProgress = (state: string, text: string): ResumeProgress => ({
    text,
    cursor: 3,
    attempt: 1,
    state,
    finished: true,
  });

  it('完成且已落库：带上本轮最新的 actor 消息（不认别的轮次）', () => {
    const page = [
      message({ message_id: 'other-turn', turn_id: 'turn-0', sequence: 9, text: '别的轮次' }),
      message({ message_id: 'user', role: 'user', sequence: 1, text: '在吗', handled_as: 'replied' }),
      message({ message_id: 'actor-old', sequence: 2, text: '旧' }),
      message({ message_id: 'actor-new', sequence: 3, text: '在的。', model_label: 'studio/chat' }),
    ];
    const recovered = buildRecoveredFinal(TURN_ID, finishedProgress('completed', '在的。'), page);
    expect(recovered.eventName).toBe('turn.completed');
    expect(recovered.data.message?.message_id).toBe('actor-new');
    expect(recovered.data.model_label).toBe('studio/chat');
    expect(recovered.data.decision).toBeUndefined();
  });

  it('完成、没有回复也没有正文：按沉默收尾，理由取自用户消息', () => {
    const page = [
      message({
        message_id: 'user',
        role: 'user',
        text: '在吗',
        handled_as: 'ignored',
        handled_reason: '此刻在休息，这条先放着',
      }),
    ];
    const recovered = buildRecoveredFinal(TURN_ID, finishedProgress('completed', ''), page);
    expect(recovered.eventName).toBe('turn.completed');
    expect(recovered.data.message).toBeNull();
    expect(recovered.data.decision).toBe('silence');
    expect(recovered.data.decision_reason).toBe('此刻在休息，这条先放着');
  });

  it('断线错过 turn.deferred：按"她说等会儿再回"收尾，不落到沉默的默认说法', () => {
    // 必须失败于：完成、无正文、无回复一律只认 ignored 的理由——deferred 拿不到理由，
    // 终态处理给出默认的「她这次没有开口」。
    const page = [
      message({
        message_id: 'user',
        role: 'user',
        text: '在吗',
        handled_as: 'deferred',
        handled_reason: '她选择过一会儿再回',
      }),
    ];
    const recovered = buildRecoveredFinal(TURN_ID, finishedProgress('completed', ''), page);
    expect(recovered.eventName).toBe('turn.completed');
    expect(recovered.data.message).toBeNull();
    expect(recovered.data.decision_reason).toBe('她选择过一会儿再回');

    const withoutReason = [message({ message_id: 'user', role: 'user', handled_as: 'deferred' })];
    expect(
      buildRecoveredFinal(TURN_ID, finishedProgress('completed', ''), withoutReason).data.decision_reason,
    ).toBe(DEFERRED_FALLBACK_REASON);
  });

  it('完成、页里还没有回复但续传拿到了正文：不判沉默，正文交给终态处理', () => {
    const recovered = buildRecoveredFinal(TURN_ID, finishedProgress('completed', '在的。'), []);
    expect(recovered.data.decision).toBeUndefined();
    expect(recovered.data.text).toBe('在的。');
  });

  it('失败：用落库消息上的错误码', () => {
    const page = [message({ message_id: 'actor', state: 'failed', error_code: 'provider_timeout' })];
    const recovered = buildRecoveredFinal(TURN_ID, finishedProgress('failed', ''), page);
    expect(recovered.eventName).toBe('turn.failed');
    expect(recovered.data.error?.code).toBe('provider_timeout');
  });

  it('停止：映射成 turn.stopped', () => {
    const recovered = buildRecoveredFinal(TURN_ID, finishedProgress('stopped', '说到一半'), []);
    expect(recovered.eventName).toBe('turn.stopped');
    expect(recovered.data.text).toBe('说到一半');
  });
});

describe('续传撤回结果的归属', () => {
  const receipt = { state: 'recalled', message_id: 'previous', recalled_at: '2026-12-12T10:00:00Z', note: '撤回了' };

  it.each([
    { turn_id: 'another' }, { attempt: 2 }, { decision: 'silence' }, { state: 'stopped' },
  ])('不能拿错轮、错尝试或非撤回终态的回执 %#', change => {
    const final = finished('completed');
    const data = { ...final.data, decision: 'recall', recall_result: receipt, ...change };
    const progress = fold(initialResumeProgress(''), [resumed({}), { ...final, data }]);
    if ('attempt' in change || 'turn_id' in change) {
      expect(progress.finished).toBe(false);
      expect(() => buildRecoveredFinal(TURN_ID, progress, [])).toThrow();
      return;
    }
    const recovered = buildRecoveredFinal(TURN_ID, progress, []);
    expect(recovered.data.decision).not.toBe('recall');
    expect(recovered.data.recall_result).toBeUndefined();
  });

  it('再次续传新尝试时不沿用前次撤回记录', () => {
    const final = finished('completed');
    const data = { ...final.data, decision: 'recall', recall_result: receipt };
    const progress = fold(initialResumeProgress(''), [resumed({}), { ...final, data }]);
    expect(buildRecoveredFinal(TURN_ID, progress, []).data.recall_result).toEqual(receipt);
    const next = applyResumeEvent(initialResumeProgress(''), resumed({ attempt: 2, state: 'streaming' }));
    expect(next.finished).toBe(false);
    expect(next.recall).toBeUndefined();
    expect(() => buildRecoveredFinal(TURN_ID, next, [])).toThrow();
  });
});

describe('按原尝试查询', () => {
  it('首个 GET 就带已知尝试，不串用其他轮、前次尝试或未知状态', async () => {
    const calls: Array<[number, number | null]> = [];
    const frame = (event: string, data: Record<string, unknown>) =>
      ({ event, data: { turn_id: TURN_ID, attempt: 4, ...data } });
    const outcome = await followTurnResume({
      turnId: TURN_ID, initialAttempt: 4, initialText: '半句', sleep: noSleep,
      signal: new AbortController().signal,
      fetchResume: async (since, attempt) => {
        calls.push([since, attempt]);
        return calls.length === 1 ? sse([
          resumed({ attempt: 4, complete: true }),
          frame('delta', { sequence: 1, text: '新' }),
          frame('delta', { sequence: 2, text: '别轮', turn_id: 'other' }),
          frame('turn.snapshot', { attempt: 3, text: '错' }),
          resumed({ attempt: 3, complete: true }),
          frame('turn.finished', { attempt: 3, state: 'failed' }),
          frame('turn.finished', { state: 'unknown' }),
        ]) : sse([
          frame('delta', { sequence: 2, text: '回复' }),
          frame('turn.finished', { state: 'stopped', retriable: false }),
        ]);
      },
    });
    expect(calls).toEqual([[0, 4], [1, 4]]);
    expect(outcome.progress).toMatchObject({ state: 'stopped', text: '新回复', retriable: false });
    const stale = { ...message({ state: 'stopped', text: '旧' }), attempt: 3 };
    expect(buildRecoveredFinal(TURN_ID, outcome.progress, [stale]).data)
      .toMatchObject({ message: null, retriable: false, text: '新回复' });
  });

  it('409 不改成查询当前尝试，不把部分输出当作失败', async () => {
    let requests = 0;
    const outcome = await followTurnResume({
      turnId: TURN_ID, initialAttempt: 4, initialText: '半句', sleep: noSleep,
      signal: new AbortController().signal,
      fetchResume: async () => { requests++; throw { status: 409 }; },
    });
    expect(requests).toBe(1);
    expect(outcome).toMatchObject({ kind: 'gave_up', reason: 'conflict',
      progress: { finished: false, text: '半句', attempt: 4 } });
  });

  it('保留延期和明确的禁止重试，不从缺失的消息推测沉默', () => {
    const deferred = { turn_id: TURN_ID, attempt: 1, applied_seconds: 90 };
    const progress = fold(initialResumeProgress(''), [
      resumed({}), { event: 'turn.deferred', data: deferred }, finished('completed'),
    ]);
    expect(progress.deferred).toEqual(deferred);
    const empty = fold(initialResumeProgress(''), [resumed({}), finished('completed')]);
    expect(buildRecoveredFinal(TURN_ID, empty, []).data.decision).toBeUndefined();
    const denied = fold(initialResumeProgress(''), [
      resumed({}), { event: 'turn.finished', data: { ...finished('failed').data, retriable: false } },
    ]);
    expect(buildRecoveredFinal(TURN_ID, denied, []).data.error?.retriable).toBe(false);
  });

  it('没有正文仍能按本次终帧显示具体原因，不把早先的失败套到新尝试', () => {
    const error = { code: 'quota_exhausted', message: '模型额度用完', retriable: false };
    const progress = fold(initialResumeProgress(''), [
      resumed({}), { event: 'turn.finished', data: { ...finished('failed').data, retriable: false, error } },
    ]);
    expect(buildRecoveredFinal(TURN_ID, progress, []).data.error).toEqual(error);
  });
});
