import type { SseEvent, StopResponse, TurnDeferredData, TurnFinalData, TurnState } from './types';

export type TerminalState = 'completed' | 'failed' | 'stopped';

export function isTerminalState(value: unknown): value is TerminalState {
  return value === 'completed' || value === 'stopped' || value === 'failed';
}

function isTurnState(value: unknown): value is TurnState {
  return isTerminalState(value) || value === 'pending' || value === 'streaming' || value === 'stopping';
}

/** 旧版省略尝试号时保持未知。格式错误的尝试号不能当作省略。 */
export function attemptOf(data: object): number | null {
  const value = 'attempt' in data ? data.attempt : null;
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 ? value : null;
}

export function matchesTurn(data: object, turnId: string | null, attempt: number | null): boolean {
  if ('turn_id' in data && turnId && data.turn_id !== turnId) return false;
  if (!('attempt' in data) || data.attempt === undefined) return true;
  const actual = attemptOf(data);
  return actual !== null && (attempt === null || actual === attempt);
}

type StopReceipt = StopResponse & { attempt?: number; retriable?: boolean };

/** Stop is a state observation. It carries neither a message nor a recall decision. */
export function readStopReceipt(raw: unknown, expectedAttempt: number | null): StopReceipt | null {
  if (!raw || typeof raw !== 'object' || !('turn_id' in raw) || typeof raw.turn_id !== 'string'
      || !raw.turn_id || !('state' in raw) || !isTurnState(raw.state)
      || ((expectedAttempt !== null || 'attempt' in raw) && attemptOf(raw) === null)
      || ('superseded' in raw && raw.superseded !== false)) return null;
  const wasRunning = 'was_running' in raw ? raw.was_running : undefined;
  const retry = 'retriable' in raw ? raw.retriable : undefined;
  if ((wasRunning !== undefined && typeof wasRunning !== 'boolean')
      || (retry !== undefined && typeof retry !== 'boolean')) return null;
  return { turn_id: raw.turn_id, state: raw.state, attempt: attemptOf(raw) ?? undefined,
    was_running: wasRunning, retriable: retry };
}

export function readRecallResult(raw: unknown): TurnFinalData['recall_result'] {
  if (!raw || typeof raw !== 'object' || !('state' in raw) || typeof raw.state !== 'string') return null;
  return {
    state: raw.state,
    message_id: 'message_id' in raw && typeof raw.message_id === 'string' ? raw.message_id : null,
    recalled_at: 'recalled_at' in raw && typeof raw.recalled_at === 'string' ? raw.recalled_at : null,
    note: 'note' in raw && typeof raw.note === 'string' ? raw.note : '',
  };
}

type Attempt = Record<string, unknown> & { turn_id?: string; attempt?: number };
type ResumeFrame =
  | { event: 'turn.resumed'; data: Attempt & { from?: number; complete?: boolean; state?: TurnState; retriable?: boolean } }
  | { event: 'turn.snapshot'; data: Attempt & { text: string } }
  | { event: 'delta'; data: Attempt & { text: string; sequence?: number } }
  | { event: 'turn.deferred'; data: Attempt & TurnDeferredData }
  | { event: 'turn.finished'; data: Attempt & Pick<TurnFinalData, 'turn_id' | 'decision'>
      & { state: TerminalState; retriable?: boolean } };

export function isResumeFrame(frame: SseEvent): frame is ResumeFrame {
  const { event, data } = frame;
  if (('turn_id' in data && (typeof data.turn_id !== 'string' || !data.turn_id))
      || ('retriable' in data && typeof data.retriable !== 'boolean')
      || ('superseded' in data && data.superseded !== false)
      || ('attempt' in data && attemptOf(data) === null)) return false;
  switch (event) {
    case 'turn.resumed':
      return (!('state' in data) || isTurnState(data.state))
        && (!('from' in data) || (typeof data.from === 'number' && Number.isSafeInteger(data.from) && data.from >= 0))
        && (!('complete' in data) || typeof data.complete === 'boolean');
    case 'turn.snapshot':
      return typeof data.text === 'string';
    case 'delta':
      return typeof data.text === 'string' && (!('sequence' in data) ||
        (typeof data.sequence === 'number' && Number.isSafeInteger(data.sequence) && data.sequence > 0));
    case 'turn.deferred':
      return typeof data.turn_id === 'string'
        && (!('clamped' in data) || typeof data.clamped === 'boolean')
        && ['delay_id', 'due_at', 'hard_deadline_at', 'note'].every(k => !(k in data) || typeof data[k] === 'string')
        && ['requested_seconds', 'applied_seconds'].every(k => !(k in data) || Number.isSafeInteger(data[k]));
    case 'turn.finished':
      return typeof data.turn_id === 'string' && isTerminalState(data.state)
        && (data.decision === undefined || typeof data.decision === 'string');
    default:
      return false;
  }
}
