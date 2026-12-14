import { request } from '../../api';
import type { InboundTraceEntry, InboundTraceResponse, LogEntry } from '../../types';

export type Trace = InboundTraceEntry & { previous_id?: string | null; next_id?: string | null };
interface RecordedModel { model_id: string; provider_id: string }
export interface RecordedCall {
  id: string; created_at: string; reference: string; attempt: number | null;
  purpose: string; profile: string; revision: number; endpoint: string | null;
  source: string | null; resolution: string; follows: string | null; primary: RecordedModel | null;
  attempts: (RecordedModel & { called: boolean; fallback: boolean; result: string })[];
  policy: string | null; result: string; delivery: string | null;
}
export interface Timing {
  turn_id: string;
  created_at: string;
  channel: string;
  model_id: string | null;
  recall_ms: number | null;
  compile_ms: number | null;
  llm_ms: number | null;
  delivery_ms: number | null;
  ttft_ms: number | null;
  total_ms: number | null;
  first_delivery_ms: number | null;
  floor_wait_ms: number | null;
  attempt: number | null;
  first_delta_ms: number | null;
  last_delivery_ms: number | null;
  parts_sent: number | null;
  parts_total: number | null;
  recall_status: string | null;
  delivery_status: string | null;
}

export interface Check {
  id: string;
  title: string;
  status: 'ok' | 'warning' | 'critical' | 'unknown';
  detail: string;
  advice: string;
  action: string | null;
  target: string | null;
  href: string | null;
}

export interface Task {
  id: string;
  title: string;
  target: string;
  action: string;
  operator: string;
  created_at: string;
  status: 'pending' | 'verified' | 'failed';
  detail: string;
}

export interface Preview {
  token: string;
  title: string;
  impact: string;
  expires_at: string;
}

export type Event = LogEntry & { cursor: number; process: string };
export interface EventBatch { items: Event[]; cursor: number; gap: boolean; has_more: boolean }

function read<T>(path: string, signal: AbortSignal, params: Record<string, string> = {}) {
  const query = new URLSearchParams(Object.entries(params).filter(([, value]) => value !== ''));
  return request<T>('/v1/' + path + (query.size ? '?' + query : ''), { cache: 'no-store', signal });
}

function write<T>(path: string, payload: object) {
  return request<T>('/v1/maintenance/' + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  });
}

export const system = {
  modelCalls: (signal: AbortSignal, params: Record<string, string>) =>
    read<{ items: RecordedCall[] }>('logs/model-calls', signal, params),
  traces: (signal: AbortSignal, entry_id = '', message_id = '', onebot = '') =>
    read<Omit<InboundTraceResponse, 'items'> & {
      items: Trace[]; onebot?: string; intake?: import('../../types').GroupIntake | null;
      last_group_frame_at?: string | null; last_private_frame_at?: string | null;
      last_reason?: string | null; last_rejection_at?: string | null;
    }>('logs/inbound', signal, { limit: '200', entry_id, message_id, onebot }),
  performance: (signal: AbortSignal, turn_id = '') =>
    read<{ items: Timing[] }>('logs/performance', signal, { limit: '200', turn_id }),
  events: (signal: AbortSignal, filters: Record<string, string>, after?: number) =>
    read<EventBatch>('logs/events', signal, { ...filters, limit: '100', after: after == null ? '' : String(after) }),
  overview: (signal: AbortSignal) => read<{ checks: Check[] }>('maintenance/overview', signal),
  tasks: (signal: AbortSignal) => read<{ items: Task[] }>('maintenance/tasks', signal),
  preview: (action: string, target: string) => write<Preview>('preview', { action, target }),
  run: (token: string) => write<Task>('tasks', { token }),
  verify: (id: string) => write<Task>('tasks/' + encodeURIComponent(id) + '/verify', {}),
};
