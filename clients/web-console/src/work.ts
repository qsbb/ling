import { request } from './api';

export interface WorkWindow {
  window_id: string;
  title: string;
  channel: string;
}
export interface Item {
  audience?: WorkWindow | null;
  id: string;
  version: number;
  revision: number;
  state: string;
  objective: string;
  note?: string;
  wake_at?: string;
  waiting?: { condition: 'goal_changed' | 'knowledge_changed'; query?: string; until?: string } | null;
  deadline?: string;
  latest?: number;
  last_cycle?: number;
  question?: string;
  question_id?: string;
  delivery: { mode: string; state: string; message?: string; operation?: string };
  spent: number;
  budget: number;
  source: string;
  private_creation?: boolean;
  external_blocked: boolean;
  sources_changed?: boolean;
  can_deliver?: boolean;
  interval_days?: number;
  series_authorized?: boolean;
  delivery_authorization?: { event: number; at: string; revision: number; mode: string; series: boolean } | null;
}
export interface Assignment {
  id: string;
  runner: string;
  step?: string;
  task?: string;
  calls?: number;
  follow_ups?: number;
  input_ref?: number;
  superseded?: boolean;
  local_stopped?: boolean;
  input_withheld?: boolean;
  tool?: string;
  computer_run?: string;
  tool_proposal?: { name: string; kind: string; destination: string; args: Record<string, unknown>; rewrite?: boolean };
  state: string;
  expires_at: string;
  receipt: { verified?: boolean; data?: string; truncated?: boolean; observed_at?: string;
    check?: ComputerTarget['check']; version?: number; local_version?: number;
    report?: string; review?: string; output_kind?: 'file' | 'message'; assistant_reply?: string;
    native?: string; usage?: string; tokens?: number };
  proposal?: { task: string; input: string; ticket: {
    destination: string; model: string; network: string;
    probe?: { id: string; version: string; handshake: boolean };
  } };
}
export interface TextCheck {
  text: string;
  present: boolean;
}
export interface Invitation {
  current?: {
    event: number;
    grant?: string;
    state: string;
    window_id?: string;
    title?: string;
    expires_at?: string;
    sent_at?: string;
    not_before?: string;
  };
  choices?: Pick<WorkWindow, 'window_id' | 'title'>[];
  unavailable?: string;
}
export interface Detail extends Item {
  invitation?: Invitation;
  direction?: { title: string; state: string; note: string } | null;
  computer_field?: (ComputerTarget & { name: string; revision: number; ready: boolean }) | null;
  job_check?: { kind: 'desktop' | 'media' | 'notepad' | 'video' | 'computer'; required: boolean; passed: boolean };
  job_result?: { kind: 'media' | 'desktop'; state: string; description?: string; origin?: string; verified?: boolean };
  checks?: TextCheck[];
  check_results?: (TextCheck & { passed: boolean })[];
  discrepancies?: { ref: number; text: string; expected: string }[];
  requirements: string;
  plan: { name: string; task: string; requires: string[]; any_of: string[]; optional?: string[]; required?: boolean }[];
  step_results?: { name: string; state: 'ready' | 'waiting' | 'draft' | 'accepted'; ref?: number | string }[];
  plan_required?: boolean;
  attempts: Assignment[];
}
export interface WorkEvent {
  seq: number;
  revision: number;
  kind: string;
  at: string;
  reason?: string;
  readable?: boolean;
  terms?: { from: string; to: string };
  explanation?: string;
}
export interface Options {
  enabled: boolean;
  internal: boolean;
  background_tools?: string[];
  budget: number;
  runners: string[];
}
export interface ComputerTarget {
  mode?: 'operate' | 'read';
  base?: number | null;
  check?: 'artifact' | 'review';
  format?: 'text' | 'json' | 'png' | null;
}
export interface LinkedJob extends ComputerTarget {
  name?: string;
  revision?: number;
  ref: string;
  window_id?: string;
  state: string;
  at: string;
}
export interface Probe {
  id?: string;
  via?: 'worker' | 'api';
  state?: 'queued' | 'running' | 'done' | 'failed' | 'expired';
  available: boolean;
  version?: string;
  handshake?: boolean;
  checked_at?: string;
  reason?: string;
}
export interface Runners {
  revision: number;
  options: Options;
  probes?: Record<string, Probe>;
  binding_issues?: Record<string, string>;
  bindings: Record<string, { engine?: string; image: string; protocol: string; provider: string; model: string; network: string }>;
}

const root = '/v1/work';
const runners = '/v1/agent-runners';
export function requestKey() {
  return Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
}
function body(data: unknown, key = requestKey()): RequestInit {
  return { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key }, body: JSON.stringify(data) };
}
const item = (id: string) => root + '/' + encodeURIComponent(id);
export const work = {
  windows: () => request<WorkWindow[]>('/v1/work-windows'),
  sources: () => request<LinkedJob[]>('/v1/work-sources'),
  list: () => request<Item[]>(root),
  detail: (id: string) => request<Detail>(item(id)),
  events: (id: string, after = 0) => request<WorkEvent[]>(item(id) + '/events?after=' + after),
  artifact: (id: string, ref: number) => request<{ body: string; digest: string }>(item(id) + '/artifacts/' + ref),
  allowInvitation: (target: Item, approval: {
    window_id: string; expires_at: string; ref: number; digest: string; excerpt: string;
  }) => request<{event: number; grant?: string}>(item(target.id) + '/invitation', body({
    version: target.version, revision: target.revision, confirm: 'invite_to_this_private_edition', ...approval,
  })),
  revokeInvitation: (id: string, grant: string) =>
    request(item(id) + '/invitation/' + encodeURIComponent(grant), { method: 'DELETE' }),
  create: (data: object, key: string) => request<Item>(root, body(data, key)),
  command: (target: Item, action: string, data: object) =>
    request<Item>(item(target.id) + '/commands', body({ action, expected: target.version, ...data })),
  runners: () => request<Runners>(runners),
  save: (data: Options, revision: number) =>
    request<Runners>(runners + '?expected=' + revision, { ...body(data), method: 'PUT' }),
  probe: (name: string, revision: number) => request<Probe>(
    runners + '/' + name + '/probe', body({ via: 'worker', expected: revision }),
  ),
};
