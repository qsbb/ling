import { jsonInit, request } from './api';

export type SwitchAction = 'prepare' | 'disconnect' | 'activate' | 'restore' | 'release';
type Phase = 'preparing' | 'offline' | 'paused' | 'active' | 'restored' | 'released';
type Endpoint = { instance: string; receiver: string; namespace: string };
export type Transition = {
  state: Phase; from: Endpoint; to: Endpoint; began: string;
  effective?: string; gap_start?: string; gap_end?: string;
};
export type Choices = {
  instances: { instance: string; name: string; enabled: boolean }[];
  groups: { id: string; number: string; state: Phase | null }[];
};
export type Activity = {
  last_send: string | null; first_received: string | null; last_received: string | null;
  last_occurred: string | null; lag_seconds: number | null; pending: string[];
  unread: number; read_through: number | null;
  connections: { opened_at: string; closed_at: string | null; verified_at: string | null;
    reason: string | null; generation: number; unprocessed: number }[];
};
export type RouteCheck = Endpoint & Activity & {
  mode: string; generation: number; held: boolean; enabled_at: string; opened_at: string | null;
  private_verified: boolean; worker: string; login: boolean; issue: string | null; ready: boolean;
  queue: number | null; stale_inputs: number; dedicated: boolean; epoch: number | null;
  intake_revision: number | null; intake_since: string | null;
};
type GroupRef = { group: string; number: string };
export type Check = GroupRef & {
  token: string; source: RouteCheck; target: RouteCheck; paused: boolean;
  transition: Transition | null; policy: string;
};
export type SwitchResult = GroupRef & {
  transition: Transition; at: string; boundaries: {instance: string; generation: number;
    pending: string[]; unread: number; read_through: number | null; received: string | null}[];
};
export type Period = { start: string; end: string; candidates: number | null };
export const historyCoverage: Record<string, string> = {
  unavailable: '原账号暂时无法读取历史', unsupported: '平台不支持历史读取', empty: '平台没有返回原件',
  partial: '只取到部分历史，剩余情况不明', reached_start: '已查到起点附近，仍以逐条核实为准',
};
export type Gap = GroupRef & {
  instance: string; receiver: string; token?: string; expires?: string;
  disconnects?: [string, string][];
  period: [string, string, number | null]; cutoff: string | null; coverage: string;
  local: { stored: number; late: number; archived: number };
  native: number; counts: Record<string, number>; eligible: number;
  state?: 'archived' | 'recorded'; added: number; skipped?: number;
};
export type Ledger = GroupRef & {
  instance: string; receiver: string; transition: Transition | null; activity: Activity;
  dedicated: boolean; partial: boolean; held: boolean; records: (Gap & {at: string; receipt: string})[];
};
const path = (instance: string, group?: string) =>
  '/v1/onebot/instances/' + encodeURIComponent(instance) + '/handover' + (group ? '/' + encodeURIComponent(group) : '');

export const handover = {
  list(instance: string, signal: AbortSignal) {
    return request<Choices>(path(instance), { signal, cache: 'no-store' });
  },
  records(instance: string, group: string, signal: AbortSignal) {
    return request<Ledger>(path(instance, group) + '/records', { signal, cache: 'no-store' });
  },
  inspect(instance: string, group: string, target: string) {
    return request<Check>(path(instance, group) + '/inspect', jsonInit('POST', { target }));
  },
  save(check: Check, action: SwitchAction) {
    return request<SwitchResult>(path(check.source.instance, check.group),
      jsonInit('PUT', { action, token: check.token, target: check.target.instance }));
  },
  history(record: Pick<Ledger, 'instance' | 'group'>, period: Period, action: 'preview' | 'record' | 'archive', token?: string) {
    return request<Gap>(path(record.instance, record.group) + '/history/' + action,
      jsonInit('POST', { ...period, token }));
  },
};
