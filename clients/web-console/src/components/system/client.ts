import { request } from '../../api';
import type { InboundTraceEntry, InboundTraceResponse, LogEntry } from '../../types';

export type Trace = InboundTraceEntry & { previous_id?: string | null; next_id?: string | null };
interface RecordedModel { model_id: string; provider_id: string }
export interface RecordedCall {
  id: string; created_at: string; reference: string; attempt: number | null;
  purpose: string; profile: string; revision: number; endpoint: string | null;
  source: string | null; resolution: string; follows: string | null; primary: RecordedModel | null;
  call_id?: string;
  attempts: (RecordedModel & {
    called: boolean; fallback: boolean; result: string;
    http_status?: number; duration_ms?: number; output_chars?: number; retryable?: boolean;
    tokens?: number; estimated?: boolean;
  })[];
  policy: string | null; result: string; delivery: string | null;
}
interface DatabaseOperation {
  count: number;
  median_ms: number | null;
  p95_ms: number | null;
  trend_ms: number[];
}

export interface DatabaseTiming {
  query: DatabaseOperation;
  acquire: DatabaseOperation;
}

export interface Timing {
  reply_wait_ms?: number | null;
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

interface Registration {
  id: string;
  expected_processes: string[];
  state: string;
}

export interface AssemblyCatalog {
  checked_at: string;
  observation_minutes: number;
  processes: { id: string; evidence: string; observed_at: string | null; queue_state: string | null }[];
  topics: { id: string; sources: string[]; consumer: string | null; state: string }[];
  tools: (Registration & { source: string; binding: string })[];
  platforms: (Registration & { sources: string[]; binding: string; local_instances: number | null })[];
  models: (Registration & { source: string; capability: string | null; fell_back: boolean })[];
  issues: { component: string; id: string | null; code: string }[];
}

export interface WindowAssembly {
  checked_at: string;
  capabilities: { id: string; state: string; reasons: string[] }[];
  pending: {
    delivery_uncertain: number;
    delivery_expired: number;
    turn_checking: number;
    action_receipts: number;
    action_confirmation: number;
  };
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

export type DiagnosticView = 'events' | 'incidents' | 'calls' | 'tasks';
export interface Diagnostic {
  cursor: number; timestamp: string; process: string; level: string;
  message: string; advice: string; domain: string; action: string; outcome: string;
  event_id?: string; connection_id?: string; operation_id: string; stage?: string; code?: string; instance_id?: string; service_instance_id?: string;
  task?: string; turn_id?: string; entry_id?: string; call_id?: string; run_id?: string;
  trace_id?: string; attempt_id?: string; request_id?: string;
  media_id?: string; download_recovered_at?: string;
  model_id?: string; provider_id?: string; profile?: string; next_retry_at?: string;
  group?: string; first_at?: string; occurrences?: number; affected?: number;
  duration_ms?: number; timeout_ms?: number; http_status?: number; output_chars?: number;
  attempt?: number; revision?: number; parts_sent?: number; parts_total?: number; count?: number;
  called?: boolean; executed?: boolean; retryable?: boolean; fallback?: boolean; is_group?: boolean;
}
export interface DiagnosticPage {
  items: Diagnostic[]; before: number | null; gap: boolean; oldest: string | null; latest: string | null;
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
  readiness: async (signal: AbortSignal) => {
    const state = await request<{ status?: string; database?: string; backend?: string }>('/readyz', { cache: 'no-store', signal });
    return { db: state.status === 'ready' && state.database === 'ok', pgsql: state.backend === 'postgresql' };
  },
  assembly: async (signal: AbortSignal) => {
    const result = await read<AssemblyCatalog>('health/assembly', signal);
    for (const rows of [result.processes, result.topics, result.tools, result.platforms, result.models, result.issues]) {
      if (!Array.isArray(rows) || rows.some(row => !row || typeof row !== 'object')) throw Error();
    }
    return result;
  },
  windowAssembly: async (signal: AbortSignal, windowId: string) => {
    const result = await read<WindowAssembly>('health/assembly/windows/' + encodeURIComponent(windowId), signal);
    if (!Array.isArray(result.capabilities) || result.capabilities.some(row => !row || typeof row.id !== 'string')) {
      throw Error();
    }
    return result;
  },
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
  diagnostics: (signal: AbortSignal, params: Record<string, string>) =>
    read<DiagnosticPage>('logs/diagnostics', signal, params),
  exportDiagnostics: (signal: AbortSignal, params: Record<string, string>) =>
    read<DiagnosticPage>('logs/diagnostics/export', signal, params),
  overview: (signal: AbortSignal) => read<{ checks: Check[]; database_timing?: DatabaseTiming; checked_at?: string; diagnostics?: boolean }>('maintenance/overview', signal),
  tasks: (signal: AbortSignal) => read<{ items: Task[] }>('maintenance/tasks', signal),
  preview: (action: string, target: string) => write<Preview>('preview', { action, target }),
  run: (token: string) => write<Task>('tasks', { token }),
  verify: (id: string) => write<Task>('tasks/' + encodeURIComponent(id) + '/verify', {}),
};
