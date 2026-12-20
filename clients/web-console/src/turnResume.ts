/**
 * 断线续传：实时流断了，但这一轮还在服务端跑（或已经跑完）时，用
 * `GET /turns/{id}/resume` 把它接回来。
 *
 * ## 为什么第一次一定从 `since=0` 起步
 *
 * 实时流里的 `delta` **不带序号**（只有续传帧带），前端不知道自己读到了
 * 第几段。所以第一次续传要整段重放：`turn.resumed.complete=true` 且
 * `from=0` 时，用重放出来的片段**重建**全文，而不是接在已有文字后面——
 * 接在后面就是同一段话显示两遍。之后的轮询才按续传帧里的序号 `since=n`。
 *
 * 自主撤回以 `turn.finished` 的决定与执行结果为准，不能把没有回复的动作
 * 误判为沉默。其他轮次仍从权威消息页恢复正文、消息编号和沉默或延后原因。
 *
 * ## 续传接口是一次性的
 *
 * 服务端回放"到此刻为止"的片段后就关流，不会一直跟随。轮次没结束时，
 * 隔一会儿按游标再要一次，直到 `turn.finished`、连续失败或超时。
 */
import { consumeSse, StreamAbortError } from './sse';
import type { ChatMessage, SseEvent, TurnDeferredData, TurnFinalData } from './types';

export type TerminalState = 'completed' | 'failed' | 'stopped';
export type TurnReceipt = TurnFinalData & { attempt?: number; retriable?: boolean };

export function isTerminalState(value: unknown): value is TerminalState {
  return value === 'completed' || value === 'stopped' || value === 'failed';
}

/** 老版服务端可能省略尝试号；不得把未知当作第一次。 */
export function attemptOf(data: object): number | null {
  const value = 'attempt' in data ? data.attempt : null;
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 ? value : null;
}

export function matchesTurn(data: object, turnId: string | null, attempt: number | null): boolean {
  if ('turn_id' in data && turnId && data.turn_id !== turnId) return false;
  if (!('attempt' in data) || data.attempt == null) return true;
  const actual = attemptOf(data);
  return actual !== null && (attempt === null || actual === attempt);
}

export interface ResumeProgress {
  turnId?: string;
  deferred?: TurnDeferredData;
  decision?: string;
  retriable?: boolean;
  /** 目前能拼出来的正文。 */
  text: string;
  /** 已拿到的最后一段续传序号；0 表示还没拿到任何带序号的片段。 */
  cursor: number;
  /** 优先沿用实时流给出的尝试号。 */
  attempt: number | null;
  /** 服务端最后报的轮次状态。 */
  state: string | null;
  /** 收到了 `turn.finished`。 */
  finished: boolean;
  /** 明确选择撤回时保留结果，即使结果本身缺失，也不能当作沉默。 */
  recall?: { turnId: string; result: TurnFinalData['recall_result'] };
}

export function initialResumeProgress(text: string): ResumeProgress {
  return { text, cursor: 0, attempt: null, state: null, finished: false };
}

function numberField(data: Record<string, unknown>, key: string): number | null {
  const value = data[key];
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function stringField(data: Record<string, unknown>, key: string): string | null {
  const value = data[key];
  return typeof value === 'string' ? value : null;
}

/** 把一帧续传事件折进进度里。纯函数：同一帧重复到达不会让正文重复。 */
export function applyResumeEvent(progress: ResumeProgress, event: SseEvent): ResumeProgress {
  const data = event.data;
  const turnId = progress.turnId ?? stringField(data, 'turn_id') ?? undefined;
  if (!matchesTurn(data, turnId ?? null, progress.attempt) || progress.finished) return progress;
  const attempt = attemptOf(data) ?? progress.attempt;
  const current = { ...progress, turnId, attempt };
  switch (event.event) {
    case 'turn.resumed': {
      const reset = data.complete === true && (numberField(data, 'from') ?? 0) === 0;
      return {
        ...current,
        state: stringField(data, 'state') ?? progress.state,
        retriable: typeof data.retriable === 'boolean' ? data.retriable : progress.retriable,
        ...(reset ? { text: '', cursor: 0 } : {}),
      };
    }
    case 'turn.deferred':
      return { ...current, deferred: data as unknown as TurnDeferredData };
    case 'turn.snapshot': {
      // 片段已清理，服务端给的是权威快照：整段替换，不是追加。
      const text = stringField(data, 'text');
      return text === null ? progress : { ...current, text };
    }
    case 'delta': {
      const chunk = stringField(data, 'text');
      if (!chunk) return progress;
      const sequence = numberField(data, 'sequence');
      if (sequence === null) return { ...current, text: progress.text + chunk };
      if (sequence <= progress.cursor) return progress;
      return { ...current, text: progress.text + chunk, cursor: sequence };
    }
    case 'turn.finished': {
      if (!isTerminalState(data.state) || data.superseded === true) return progress;
      const decision = stringField(data, 'decision') ?? undefined;
      const recall = data.state === 'completed' && decision === 'recall' && turnId === data.turn_id && turnId
        ? { turnId, result: data.recall_result as TurnFinalData['recall_result'] }
        : undefined;
      return {
        ...current, state: data.state, finished: true, decision, recall,
        retriable: typeof data.retriable === 'boolean' ? data.retriable : progress.retriable,
      };
    }
    default:
      return progress;
  }
}

export type FollowOutcome =
  | { kind: 'finished'; progress: ResumeProgress }
  | {
      kind: 'gave_up';
      progress: ResumeProgress;
      /** deadline：等太久；errors：连续失败；forbidden：轮次不存在或无权访问。 */
      reason: 'deadline' | 'errors' | 'forbidden' | 'conflict';
      error: unknown;
    };

export interface FollowOptions {
  fetchResume: (since: number, attempt: number | null, signal: AbortSignal) => Promise<Response>;
  signal: AbortSignal;
  initialText: string;
  turnId?: string;
  initialAttempt?: number | null;
  onProgress?: (progress: ResumeProgress) => void;
  /** 两次续传之间的等待（毫秒），用完后沿用最后一个。 */
  delays?: readonly number[];
  maxConsecutiveErrors?: number;
  /** 总等待上限：与服务端片段日志的保留期（10 分钟）同量级。 */
  deadlineMs?: number;
  idleMs?: number;
  /**
   * 单次续传等响应头的上限（毫秒）。`idleMs` 只在拿到响应之后才开始计时，
   * 网关迟迟不回响应头时，没有这道上限就会一直等下去，总时限也检查不到。
   */
  requestTimeoutMs?: number;
  now?: () => number;
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
  /** 测试注入用的计时器；默认 `setTimeout` / `clearTimeout`。 */
  setTimer?: (callback: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
}

export const RESUME_DELAYS_MS: readonly number[] = [600, 1_200, 2_000, 3_000];
export const RESUME_REQUEST_TIMEOUT_MS = 30_000;

/** 单次续传在 `requestTimeoutMs` 内没拿到响应：按一次网络错误计，不是取消。 */
export class ResumeRequestTimeoutError extends Error {
  constructor(ms: number) {
    super(`续传请求 ${ms} ms 内没有响应`);
    this.name = 'ResumeRequestTimeoutError';
  }
}

/**
 * 发一次续传请求，等响应头最多 `timeoutMs`。
 *
 * - 超时：中止这一次请求，以 `ResumeRequestTimeoutError` 结束（计入连续失败）；
 * - 外部取消：中止这一次请求，以 `StreamAbortError` 结束（与实时流的取消语义一致）。
 *
 * 用竞速而不是只靠 `AbortSignal`：调用方的 `fetchResume` 不一定理会信号，
 * 不理会时也必须按时返回。拿到响应之后的读流由 `consumeSse` 按外部信号取消。
 */
function requestWithTimeout(
  start: (signal: AbortSignal) => Promise<Response>,
  outer: AbortSignal,
  timeoutMs: number,
  setTimer: (callback: () => void, ms: number) => unknown,
  clearTimer: (handle: unknown) => void,
): Promise<Response> {
  return new Promise<Response>((resolve, reject) => {
    if (outer.aborted) {
      reject(new StreamAbortError());
      return;
    }
    const inner = new AbortController();
    let settled = false;
    let handle: unknown = null;
    const settle = (finish: () => void) => {
      if (settled) return;
      settled = true;
      if (handle !== null) clearTimer(handle);
      outer.removeEventListener('abort', onAbort);
      finish();
    };
    const onAbort = () => {
      inner.abort();
      settle(() => reject(new StreamAbortError()));
    };
    outer.addEventListener('abort', onAbort, { once: true });
    handle = setTimer(() => {
      inner.abort();
      settle(() => reject(new ResumeRequestTimeoutError(timeoutMs)));
    }, timeoutMs);
    let pending: Promise<Response>;
    try {
      pending = start(inner.signal);
    } catch (error) {
      settle(() => reject(error));
      return;
    }
    pending.then(
      (response) => settle(() => resolve(response)),
      (error: unknown) => settle(() => reject(error)),
    );
  });
}

function abortableSleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new StreamAbortError());
      return;
    }
    const onAbort = () => {
      clearTimeout(handle);
      reject(new StreamAbortError());
    };
    const handle = setTimeout(() => {
      signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

function isAbort(error: unknown): boolean {
  return (
    error instanceof StreamAbortError
    || (error instanceof DOMException && error.name === 'AbortError')
  );
}

function httpStatus(error: unknown): number | null {
  const status = (error as { status?: unknown } | null)?.status;
  return typeof status === 'number' ? status : null;
}

/**
 * 反复续传直到这一轮结束。取消（切会话、卸载）时抛 `StreamAbortError`，
 * 与实时流的取消语义一致。
 */
export async function followTurnResume(options: FollowOptions): Promise<FollowOutcome> {
  const {
    fetchResume,
    signal,
    onProgress,
    delays = RESUME_DELAYS_MS,
    maxConsecutiveErrors = 3,
    deadlineMs = 10 * 60_000,
    idleMs = 0,
    requestTimeoutMs = RESUME_REQUEST_TIMEOUT_MS,
    now = () => Date.now(),
    sleep = abortableSleep,
    setTimer = (callback: () => void, ms: number): unknown => setTimeout(callback, ms),
    clearTimer = (handle: unknown) => clearTimeout(handle as ReturnType<typeof setTimeout>),
  } = options;
  let progress: ResumeProgress = {
    ...initialResumeProgress(options.initialText),
    turnId: options.turnId,
    attempt: options.initialAttempt ?? null,
  };
  const startedAt = now();
  let consecutiveErrors = 0;
  let lastError: unknown = null;
  for (let round = 0; ; round += 1) {
    if (signal.aborted) throw new StreamAbortError();
    try {
      const { cursor, attempt } = progress;
      const response = await requestWithTimeout(
        (requestSignal) => fetchResume(cursor, attempt, requestSignal),
        signal,
        requestTimeoutMs,
        setTimer,
        clearTimer,
      );
      await consumeSse(
        response,
        (event) => {
          progress = applyResumeEvent(progress, event);
        },
        { signal, idleMs },
      );
      consecutiveErrors = 0;
      onProgress?.(progress);
      if (progress.finished) return { kind: 'finished', progress };
    } catch (error) {
      if (isAbort(error) && signal.aborted) throw new StreamAbortError();
      if (progress.finished) return { kind: 'finished', progress };
      onProgress?.(progress);
      lastError = error;
      const status = httpStatus(error);
      if (status === 409) return { kind: 'gave_up', progress, reason: 'conflict', error };
      if (status === 401 || status === 403 || status === 404) {
        return { kind: 'gave_up', progress, reason: 'forbidden', error };
      }
      consecutiveErrors += 1;
      if (consecutiveErrors >= maxConsecutiveErrors) {
        return { kind: 'gave_up', progress, reason: 'errors', error };
      }
    }
    if (now() - startedAt >= deadlineMs) {
      return { kind: 'gave_up', progress, reason: 'deadline', error: lastError };
    }
    const delay = delays[Math.min(round, delays.length - 1)] ?? 1_000;
    await sleep(delay, signal);
  }
}

/** 用户消息标了 `deferred` 却没带理由时的说法（与服务端写入的理由同义）。 */
export const DEFERRED_FALLBACK_REASON = '她说等会儿再回';

export interface RecoveredFinal {
  eventName: 'turn.completed' | 'turn.stopped' | 'turn.failed';
  data: TurnReceipt;
}

/**
 * 用续传终态 + 权威消息页，拼出与实时终态事件同形的载荷，交给原有的
 * 终态处理（`applyFinal`）——两条路径共用一份"怎么画终态"的逻辑。
 */
export function buildRecoveredFinal(
  turnId: string,
  progress: ResumeProgress,
  page: readonly ChatMessage[],
): RecoveredFinal {
  const { state } = progress;
  if (!progress.finished || !isTerminalState(state) || (progress.turnId && progress.turnId !== turnId)) {
    throw new Error('轮次结果尚未确认');
  }
  const eventName: RecoveredFinal['eventName'] =
    state === 'completed' ? 'turn.completed' : state === 'stopped' ? 'turn.stopped' : 'turn.failed';
  if (eventName === 'turn.completed' && progress.recall?.turnId === turnId) {
    return {
      eventName,
      data: { turn_id: turnId, state, decision: 'recall', message: null, recall_result: progress.recall.result },
    };
  }
  let actor: ChatMessage | null = null;
  let user: ChatMessage | null = null;
  for (const message of page) {
    if (message.turn_id !== turnId) continue;
    if (message.role === 'actor' && matchesTurn(message, turnId, progress.attempt)
        && message.state === state && (actor === null || message.sequence > actor.sequence)) {
      actor = message;
    } else if (message.role === 'user' && user === null) {
      user = message;
    }
  }
  const data: TurnReceipt = {
    retriable: progress.retriable,
    attempt: progress.attempt ?? undefined,
    turn_id: turnId,
    state,
    message: actor,
    model_label: actor?.model_label ?? null,
  };
  if (actor === null) data.text = progress.text;
  if (eventName === 'turn.completed' && actor === null && (
    progress.decision === 'silence' || user?.handled_as === 'ignored' || user?.handled_as === 'deferred'
  )) {
    // 完成了、没有正文、也没有落库的回复：这一轮是她选择不回，或者她说了
    // 过一会儿再回。两者都不留空气泡、把说明挂到用户消息上（处置同沉默），
    // 区别只在说法——理由以用户消息上的处置为准。
    data.decision = 'silence';
    if (user?.handled_as === 'deferred') {
      // 断线错过了 `turn.deferred` 事件：不能落到沉默的默认说法「她这次没有开口」，
      // 那会让人以为她不想理人，而她其实说了会回。
      data.decision_reason = user.handled_reason || DEFERRED_FALLBACK_REASON;
    } else if (user?.handled_as === 'ignored' && user.handled_reason) {
      data.decision_reason = user.handled_reason;
    }
  }
  if (eventName === 'turn.failed') {
    data.error = { code: actor?.error_code ?? 'internal', message: '生成失败', retriable: progress.retriable ?? true };
  }
  return { eventName, data };
}
