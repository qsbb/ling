import type {
  ForgetAcceptedResponse,
  ForgetResponse,
  PurgeStatusItem,
  PurgeStatusResponse,
} from '../api';
import type { ExplainedError } from '../errors';
import { AWARENESS_TERM } from './memoryHelpers';

export type { ForgetAcceptedResponse, ForgetResponse, PurgeStatusItem, PurgeStatusResponse };

export const PURGE_POLL_INTERVAL_MS = 2_000;
export const PURGE_POLL_MAX_ATTEMPTS = 20;

export type PurgePollDecision = 'continue' | 'done' | 'failed' | 'gone';

/** Match a purge tombstone status response for the given tombstoneId. */
export function decidePurgePoll(
  response: PurgeStatusResponse,
  tombstoneId: string,
): { decision: PurgePollDecision; item: PurgeStatusItem | null } {
  const items = Array.isArray(response?.items) ? response.items : [];
  const item = items.find((row) => row.tombstone_id === tombstoneId) ?? null;
  if (!item) return { decision: 'gone', item: null };
  if (item.state === 'done') return { decision: 'done', item };
  if (item.state === 'failed') return { decision: 'failed', item };
  return { decision: 'continue', item };
}

export interface PurgeCounts {
  memories: number;
  episodes: number;
  core: number;
  awareness: number;
  embeddings: number;
  entities: number;
  retrievalLogs: number;
  eventsScrubbed: number;
}

/** Map raw purge status fields to normalized numeric counts. */
export function purgeCountsOf(item: PurgeStatusItem | null): PurgeCounts {
  return {
    memories: item?.memories_deleted ?? 0,
    episodes: item?.episodes_deleted ?? 0,
    core: item?.core_deleted ?? 0,
    awareness: item?.awareness_deleted ?? 0,
    embeddings: item?.embeddings_deleted ?? 0,
    entities: item?.entities_deleted ?? 0,
    retrievalLogs: item?.retrieval_logs_deleted ?? 0,
    eventsScrubbed: item?.events_scrubbed ?? 0,
  };
}

/** Format non-zero purge counts into a user-facing summary string. */
export function describePurgeCounts(counts: PurgeCounts): string {
  const parts: string[] = [];
  if (counts.memories > 0) parts.push(`${counts.memories} 条记忆`);
  if (counts.episodes > 0) parts.push(`${counts.episodes} 条情节`);
  if (counts.core > 0) parts.push(`${counts.core} 条核心记忆`);
  if (counts.awareness > 0) parts.push(`${counts.awareness} 条${AWARENESS_TERM}`);
  if (counts.embeddings > 0) parts.push(`${counts.embeddings} 条向量`);
  if (counts.entities > 0) parts.push(`${counts.entities} 条实体关联`);
  if (counts.retrievalLogs > 0) parts.push(`${counts.retrievalLogs} 条检索记录`);
  if (counts.eventsScrubbed > 0) parts.push(`${counts.eventsScrubbed} 条待处理事件`);
  if (parts.length === 0) {
    return '清理已完成：这次没有删到任何行（原本没有可清理的记录，或未提供计数）。';
  }
  return `已删除 ${parts.join('、')}。`;
}

/** Type guard distinguishing async tombstone acceptance from legacy soft-retract responses. */
export function isForgetAccepted(response: ForgetResponse): response is ForgetAcceptedResponse {
  return typeof (response as ForgetAcceptedResponse)?.tombstone_id === 'string';
}

export type ForgetStep =
  | 'idle'
  | 'confirm'
  | 'purging'
  | 'failed'
  | 'done'
  | 'timeout'
  | 'unsupported';

export interface ForgetState {
  step: ForgetStep;
  ack: boolean;
  pending: boolean;
  tombstoneId: string | null;
  eventsCancelled: number | null;
  counts: PurgeCounts | null;
  errorCode: string | null;
  legacyRetracted: number | null;
  error: ExplainedError | null;
  polls: number;
}

export type ForgetAction =
  | { type: 'begin' }
  | { type: 'cancel' }
  | { type: 'ack'; value: boolean }
  | { type: 'submit' }
  | { type: 'accepted'; accepted: ForgetAcceptedResponse }
  | { type: 'legacy'; retracted: number }
  | { type: 'poll'; decision: PurgePollDecision; item: PurgeStatusItem | null }
  | { type: 'timeout' }
  | { type: 'failed'; error: ExplainedError }
  | { type: 'retry' }
  | { type: 'reset' };

export const INITIAL_FORGET: ForgetState = {
  step: 'idle',
  ack: false,
  pending: false,
  tombstoneId: null,
  eventsCancelled: null,
  counts: null,
  errorCode: null,
  legacyRetracted: null,
  error: null,
  polls: 0,
};

const CONFIRMED = { ...INITIAL_FORGET, step: 'confirm' as const, ack: true, pending: true };

function withPollResult(state: ForgetState, action: Extract<ForgetAction, { type: 'poll' }>): ForgetState {
  if (state.step !== 'purging') return state;
  const polls = state.polls + 1;
  switch (action.decision) {
    case 'done':
      return {
        ...state,
        step: 'done',
        pending: false,
        polls,
        counts: purgeCountsOf(action.item),
        errorCode: null,
        error: null,
      };
    case 'failed':
      return {
        ...state,
        step: 'failed',
        pending: false,
        polls,
        counts: null,
        errorCode: action.item?.error_code ?? 'purge_failed',
        error: null,
      };
    case 'gone':
      return { ...state, step: 'timeout', pending: false, polls };
    case 'continue':
    default:
      return { ...state, polls };
  }
}

/** Pure state machine driving the two-step forget confirmation and background purge polling. */
export function forgetReducer(state: ForgetState, action: ForgetAction): ForgetState {
  switch (action.type) {
    case 'begin':
      return { ...INITIAL_FORGET, step: 'confirm' };
    case 'cancel':
      return { ...INITIAL_FORGET };
    case 'ack':
      return state.step === 'confirm' ? { ...state, ack: action.value } : state;
    case 'submit':
      if (!canSubmitForget(state)) return state;
      return CONFIRMED;
    case 'retry':
      if (state.step !== 'failed' || state.pending) return state;
      return CONFIRMED;
    case 'accepted':
      if (!state.pending) return state;
      return {
        ...state,
        step: 'purging',
        pending: false,
        ack: true,
        tombstoneId: action.accepted.tombstone_id,
        eventsCancelled: action.accepted.events_cancelled ?? 0,
        counts: null,
        errorCode: null,
        legacyRetracted: null,
        error: null,
        polls: 0,
      };
    case 'legacy':
      if (!state.pending) return state;
      return {
        ...INITIAL_FORGET,
        step: 'unsupported',
        ack: true,
        legacyRetracted: action.retracted,
      };
    case 'poll':
      return withPollResult(state, action);
    case 'timeout':
      return state.step === 'purging' ? { ...state, step: 'timeout', pending: false } : state;
    case 'failed':
      if (state.step === 'purging') return state;
      return { ...state, pending: false, error: action.error };
    case 'reset':
      return { ...INITIAL_FORGET };
    default:
      return state;
  }
}

export function canSubmitForget(state: ForgetState): boolean {
  return state.step === 'confirm' && state.ack && !state.pending;
}

export function isForgetPolling(state: ForgetState): boolean {
  return state.step === 'purging';
}

export function canRetryForget(state: ForgetState): boolean {
  return state.step === 'failed' && !state.pending;
}

export function forgetButtonLabel(state: ForgetState): string {
  return state.pending ? '正在提交…' : '确认遗忘全部';
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** Bounded, cancellable polling loop for background memory purge progress. */
export async function pollForgetProgress(options: {
  tombstoneId: string;
  handler: (signal?: AbortSignal) => Promise<PurgeStatusResponse>;
  intervalMs: number;
  attempts: number;
  isCancelled: () => boolean;
  onUpdate: (result: { decision: PurgePollDecision; item: PurgeStatusItem | null }) => void;
  sleep?: (ms: number) => Promise<void>;
}): Promise<void> {
  const {
    tombstoneId,
    handler,
    intervalMs,
    attempts,
    isCancelled,
    onUpdate,
    sleep = defaultSleep,
  } = options;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    if (attempt > 0) {
      await sleep(intervalMs);
      if (isCancelled()) return;
    }
    const controller = new AbortController();
    try {
      const response = await handler(controller.signal);
      if (isCancelled()) return;
      const result = decidePurgePoll(response, tombstoneId);
      onUpdate(result);
      if (result.decision !== 'continue') return;
    } catch {
      if (isCancelled()) return;
    }
  }
  if (!isCancelled()) onUpdate({ decision: 'gone', item: null });
}
