import { jsonInit, request } from './api';
import { routePath } from './route';
import type { ChatMessage } from './types';

export interface GroupSource {
  id: string;
  window_id: string;
  receiver: string;
  instance: string | null;
  generation: number | null;
  origin_generation: number | null;
  evidence: 'native' | 'import';
  start: number;
  end: number | null;
  excluded: boolean;
  enabled: boolean;
  contact: string | null;
  send_unavailable_reason: string | null;
  can_participate: boolean;
  imports: number;
  persona: string;
  name: string;
}

export interface Group {
  id: string;
  external_id: string;
  namespace: string;
  primary: string | null;
  preferred: string | null;
  ended_at?: string | null;
  revision: number;
  paused: boolean;
  sources: GroupSource[];
}

export interface Received extends ChatMessage {
  window_id: string;
  source_id: string;
  receiver: string;
  occurred_at: string;
  received_at: string;
  record_only: boolean;
  history_only?: boolean;
  delivery_confirmed_at?: string | null;
}

export type Timeline = { revision: number; messages: Received[]; next_before: string | null };

const path = (id: string) => '/v1/groups/' + encodeURIComponent(id);
export function groupPath(sessionId: string, id: string, speaker?: string) {
  const params = new URLSearchParams({ group: id });
  if (speaker !== undefined) params.set('speaker', speaker);
  return routePath({ name: 'chat', sessionId }) + '?' + params;
}

export type GroupField = 'relationship' | 'impression' | 'advice';
export type GroupFields = Record<GroupField, string | null>;
export interface AuthorContext {
  group: string;
  window: string;
  persona: string;
  accounts: ({ window: string; receiver: string; instance: string } & Record<GroupField, string>)[];
  shared: GroupFields;
  revision: string;
}

const authorPath = (group: string, windowId: string) => path(group) + '/context/' + encodeURIComponent(windowId);

export type GroupForgetPreview = {
  group_id: string; revision: number; token: string; receivers: string[];
  messages: number; memories: number; episodes: number; partial: boolean;
};

export const groupSessions = {
  previewForget(id: string) {
    return request<GroupForgetPreview>(path(id) + '/forget');
  },
  forget(preview: GroupForgetPreview, number: string) {
    return request<{ revision: number; forgotten_at: string }>(path(preview.group_id) + '/forget',
      jsonInit('POST', { token: preview.token, revision: preview.revision, confirm_group: number }));
  },
  context(group: string, windowId: string, signal: AbortSignal) {
    return request<AuthorContext>(authorPath(group, windowId), { signal });
  },
  saveContext(context: AuthorContext, fields: GroupFields) {
    return request<AuthorContext>(authorPath(context.group, context.window),
      jsonInit('PUT', { revision: context.revision, ...fields }));
  },
  get(id: string, signal?: AbortSignal) {
    return request<Group>(path(id), { signal });
  },
  list(id: string, search: string, source: string, signal: AbortSignal, before?: string, speaker?: string | null) {
    const params = new URLSearchParams({ limit: '50' });
    if (search) params.set('search', search);
    if (source) params.set('source', source);
    if (before) params.set('before', before);
    if (speaker != null) params.set('speaker', speaker);
    return request<Timeline>(path(id) + '/messages?' + params, { signal });
  },
  change(group: Group, primary: string | null, paused: boolean) {
    return request<{ revision: number; primary: string | null }>(path(group.id) + '/participation',
      jsonInit('PUT', { revision: group.revision, primary, paused }));
  },
  amend(group: Group, source: GroupSource, start: number | null, end: number | null) {
    return request<{ revision: number }>(path(group.id) + '/sources/' + encodeURIComponent(source.id),
      jsonInit('PUT', { revision: group.revision, excluded: !source.excluded, start, end }));
  },
};
