import { jsonInit, request } from './api';

export type Claim = {
  id: string; status: 'waiting' | 'received' | 'confirmed' | 'cancelled' | 'expired';
  account: string; receiver: string; instance_id: string; existing: boolean;
  subject_id: string; expires_at: string; command?: string;
};
export type LoginAccount = {
  id: string; account: string; namespace: string; receiver: string | null; instance: string | null;
  proof: string; revoked: boolean; window: string | null; archive?: boolean; binding_revision?: string;
};
export type Receiver = {
  id: string; receiver: string; name: string; namespace: string; pending: Claim | null;
};
export type Identity = {
  subject_id: string; subject: string; accounts: LoginAccount[]; endpoints: Receiver[];
};
export type Impact = {
  revision: string;
  personal: number; groups: number; statements: number; segments: number; windows: number; directions: number;
};

export type Destination = {
  id: string; title: string; instance: string | null; receiver: string | null; channel: string;
};
export type SharedSource = Destination & {
  enabled: boolean; preview: string; original: boolean; experiences: number; until: string | null;
  batches: { id: string; originals: number; statements: number; exporter: string | null;
    first_at: string; last_at: string }[];
  selected: string[];
};
export type Sharing = {
  targets: Destination[]; sources: SharedSource[]; active: boolean; grant?: boolean;
  revision?: number; mode?: string; valid_until?: string | null;
};

const base = '/v1/onebot/private-identity';
const path = (instance: string) => '/v1/onebot/instances/' + encodeURIComponent(instance) + '/private-claims';
const pending = (row: Claim) => path(row.instance_id) + '/' + encodeURIComponent(row.id);
const privacy = '/v1/consents/private-continuity';
const archive = (id: string) => base + '/' + encodeURIComponent(id) + '/archive';

export type ArchiveChoice = { batch: string; proof: string; target: string | null };
export type ArchivePreview = ArchiveChoice & {
  receiver: string; exporter: string; originals: number; statements: number;
  segments: number; pending: number; protected: number;
};
export type ReviewInventory = {
  account: string;
  proofs: {id: string; receiver: string; instance: string}[];
  targets: (Destination & {persona: string})[];
  batches: {id: string; persona: string; exporter: string; originals: number; statements: number;
    first_at: string; last_at: string}[];
  reviews: (ArchivePreview & {id: string; valid: boolean; sharing: boolean})[];
};
export type CheckedArchive = ArchivePreview & {preview: string};


export const identityApi = {
  archive: (account: string, signal: AbortSignal) =>
    request<ReviewInventory>(archive(account), { signal, cache: 'no-store' }),
  preview: (account: string, choice: ArchiveChoice) =>
    request<CheckedArchive>(archive(account) + '/preview', jsonInit('POST', choice)),
  approve: (account: string, choice: ArchiveChoice, preview: string) =>
    request<ArchivePreview>(archive(account) + '/confirm', jsonInit('POST', {...choice, preview})),
  withdraw: (account: string, id: string) =>
    request<{revoked: boolean}>(archive(account) + '/' + encodeURIComponent(id), {method: 'DELETE'}),
  overview: (signal: AbortSignal) => request<Identity>(base, { cache: 'no-store', signal }),
  issue: (instance: string, account: string) => request<Claim>(path(instance), jsonInit('POST', { account })),
  check: (row: Claim) => request<Claim>(pending(row), { cache: 'no-store' }),
  confirm: (row: Claim) => request<Claim>(pending(row) + '/confirm', { method: 'POST' }),
  cancel: (row: Claim) => request<Claim>(pending(row), { method: 'DELETE' }),
  impact: (id: string) => request<Impact>(base + '/' + encodeURIComponent(id) + '/impact', { cache: 'no-store' }),
  remove: (id: string, revision: string) => request<{ revoked: boolean }>('/v1/accounts/' + encodeURIComponent(id), {
    method: 'DELETE', headers: { 'If-Match': '"' + revision + '"' },
  }),
  review: (signal: AbortSignal, target?: string) => request<Sharing>(
    privacy + (target ? '?target=' + encodeURIComponent(target) : ''), { signal, cache: 'no-store' }),
  save: (target: string, source: SharedSource, enabled: boolean, batches: string[], until: string | null) =>
    request<{enabled: boolean; revision: number}>(privacy, jsonInit('PUT', {
      target, source: source.id, preview: source.preview, enabled, batches: enabled ? batches : [], until,
    })),
  mode: (mode: string) => request<{mode: string}>('/v1/isolation', jsonInit('PUT', { mode })),
};
