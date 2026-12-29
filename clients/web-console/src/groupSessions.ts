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
  delivery_confirmed_at?: string | null;
}

export type Timeline = { revision: number; messages: Received[]; next_before: string | null };

const path = (id: string) => '/v1/groups/' + encodeURIComponent(id);
export const groupPath = (sessionId: string, id: string) => routePath({ name: 'chat', sessionId }) + '?group=' + encodeURIComponent(id);

export const groupSessions = {
  get(id: string, signal?: AbortSignal) {
    return request<Group>(path(id), { signal });
  },
  list(id: string, search: string, source: string, signal: AbortSignal, before?: string) {
    const params = new URLSearchParams({ limit: '50' });
    if (search) params.set('search', search);
    if (source) params.set('source', source);
    if (before) params.set('before', before);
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
