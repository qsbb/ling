import { parseErrorResponse } from './api';

const ROOT = '/v1/role-inheritance';

export type RoleSource = 'wechat' | 'qq' | 'game' | 'novel' | 'mixed';
export type ArchiveRole = 'focus' | 'counterpart' | 'narrator' | 'uncertain';

export interface ModelPreview {
  model_ref: string;
  provider_id: string;
  model_id: string;
  destination: string;
  transfer_requires_confirmation: boolean;
}

export interface ArchiveEvidence {
  span_id: string;
  quote: string;
  line: number;
  document?: string | null;
  document_line?: number | null;
}

export interface ArchivePerson {
  id: string;
  label: string;
  role: ArchiveRole;
  aliases?: string[];
  evidence: ArchiveEvidence[];
}

export interface ArchiveClaim {
  id: string;
  kind: 'style' | 'value' | 'boundary' | 'relationship' | 'experience' | 'world' | 'contact' | 'worldbook' | 'plot';
  text: string;
  people: string[];
  keys?: string[];
  known_by?: string[];
  awareness: 'witnessed' | 'told' | 'narrator_only' | 'unknown';
  strength: 'explicit' | 'inferred' | 'conflict';
  review: 'model_proposed' | 'owner_edited' | 'owner_added';
  accepted: boolean;
  evidence: ArchiveEvidence[];
}

export interface ArchiveSummary {
  id: string;
  display_name: string;
  source_kind: RoleSource;
  state: 'review_ready' | 'committed' | 'withdrawn';
  focus: string;
  base_persona_id: string;
  persona_id: string | null;
  revision: number;
  expires_at: string | null;
}

export type Shelf = 'persona' | 'contacts' | 'world' | 'worldbook' | 'plot';
export interface ShelfItem {
  id: string; text: string; sources: string[]; hypothetical: boolean;
  people: { ref: string; label: string }[]; keys: string[];
}
export interface ArchiveBatch extends ArchiveSummary {
  draft: { people: ArchivePerson[]; claims: ArchiveClaim[]; parts?: { first: string; last: string; status: string; document?: string | null; start_line?: number | null; start_column?: number | null; end_line?: number | null; end_column?: number | null }[] } | null;
  published?: ArchiveSummary;
  review_ref: string | null;
}

export interface ArchiveAnalysis {
  source_kind: RoleSource;
  source_format: 'text' | 'jsonl';
  source_text: string;
  documents?: { first_line: number; label: string }[];
  focus: string;
  display_name: string;
  base_persona_id: string;
  model_ref: string;
  allow_model_transfer: boolean;
  remap_job_id?: string;
  expected_revision?: number;
}

export interface ArchiveReview {
  revision: number;
  display_name: string;
  people: (Pick<ArchivePerson, 'id' | 'label' | 'role'> & { merge_into?: string })[];
  claims: (Pick<ArchiveClaim, 'id' | 'text' | 'accepted'> & {
    as_plot?: boolean; reverse?: boolean; private_to_author?: boolean; keys?: string[];
  })[];
  additions: string[];
}

async function call<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const response = await fetch(ROOT + path, {
    method, credentials: 'same-origin', cache: 'no-store',
    ...(body === undefined ? {} : {
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  });
  if (!response.ok) throw await parseErrorResponse(response);
  return (await response.json()) as T;
}

export const inheritanceApi = {
  model: (purpose: 'extract' | 'trial') => call<ModelPreview>('/model?purpose=' + purpose),
  list: () => call<{ items: ArchiveSummary[] }>(''),
  detail: (id: string) => call<ArchiveBatch>('/' + encodeURIComponent(id)),
  analyze: (payload: ArchiveAnalysis) => call<ArchiveBatch>('/analyze', 'POST', payload),
  review: (id: string, payload: ArchiveReview) =>
    call<ArchiveBatch>('/' + encodeURIComponent(id), 'PATCH', payload),
  commit: (id: string, payload: { revision: number; review_ref: string; accept_partial?: boolean; shelf?: Shelf }) =>
    call<ArchiveBatch>('/' + encodeURIComponent(id) + '/commit', 'POST', payload),
  revoke: (id: string, revision: number) =>
    call<ArchiveBatch>('/' + encodeURIComponent(id) + '/revoke', 'POST', { revision }),
  withdrawShelf: (id: string, revision: number, shelf: Shelf) =>
    call<ArchiveBatch>('/' + encodeURIComponent(id) + '/withdraw-shelf', 'POST', { revision, shelf }),
  lookup: (id: string, shelf: Shelf, query: string) =>
    call<{ items: ShelfItem[]; worldline: string }>('/' + encodeURIComponent(id)
      + '/shelves/' + shelf + '?query=' + encodeURIComponent(query)),
  trial: (id: string, payload: {
    revision: number; model_ref: string; allow_model_transfer: boolean; message: string; mode?: "plot"; perspective?: string;
  }) => call<{ reply: string }>('/' + encodeURIComponent(id) + '/trial', 'POST', payload),
};
