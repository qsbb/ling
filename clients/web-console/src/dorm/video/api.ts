import { ApiError, jsonInit, request } from '../../api';
import { explainError } from '../../errors';

export type Platform = 'bilibili' | 'douyin';
export type Kind = 'frames' | 'album' | 'intro' | 'subtitles';
export type Evidence = {
  kind: Kind; note: string; more: boolean; seen_ms?: number[]; total?: number; page?: number;
  next_sec?: number; earlier_sec?: number;
  language?: string; count?: number; start_sec?: number; last_sec?: number;
};
export type Description = {
  kind: 'bilibili' | 'link' | 'clip' | 'album'; url?: string; page?: number; parts?: number;
  type?: 'note' | 'video'; id?: string;
  part_title?: string; bvid?: string; cid?: number; duration_sec?: number;
  tags?: string[]; category?: string; intro?: string; samples?: number; saved_starts?: number[]; popular_page?: number;
};
export type Suggestion = {
  id: string; message: string; start_sec: number; state: 'pending' | 'skipped' | 'later' | 'opened';
};
export type Item = {
  id: string; platform: Platform; revision: number; title: string; author: string; details: Description;
  origin: 'owner' | 'autonomous'; saved: boolean; favorite: boolean; hidden: boolean;
  updated_at: string; last_seen_at: string | null; progress: Partial<Record<Kind, Evidence>>; suggestions: Suggestion[];
  latest?: Observation | null; can_continue?: boolean; local_points_ms?: number[];
};
export type Observation = { id: string; at: string; activity_id: string; evidence: Evidence; can_review: boolean };
export type HistoryRow = Observation & {
  item_id: string; author: string; title: string; source: 'owner' | 'popular' | 'autonomous';
  page?: number | null; part_title?: string | null; hidden: boolean;
};
export type ReviewChoice = {
  id: string; at: string; title: string; page: number | null; evidence: Evidence;
  windows: {id: string; title: string | null}[]; can_create: boolean;
};
export type Detail = { item: Item; history: Observation[]; next: string | null };
export type Session = {
  id: string; version: number; state: string; stage: 'queued' | 'paused' | 'reading' | 'choosing' | 'ended';
  reason: string; current: string | null; count: number; manual: boolean; not_before: string | null;
  popular?: {page: number; more: boolean; remaining: number | null} | null;
};
export type Overview = {
  platform: Platform; pending: Item[]; recent: Item[]; session: (Session & { items: Item[] }) | null;
  last_session: Session | null; other_platform: Platform | null;
  capabilities: { search: boolean; read: boolean; local_clips: boolean; can_analyze_uploads: boolean; account: boolean };
};
export type Part = { page: number; cid: number; title: string; duration_sec: number };
export type Preview = {
  line: number; issue: string; parts: Part[]; start_sec?: number; title?: string;
  author?: string; details?: Description;
};
export type Hit = { url: string; title: string; author: string; snippet: string; published_at: string };
export type Player = { video_id: string; title: string; width: number | null; height: number | null };
export type Discovery = { source: 'search' | 'popular' | 'related'; query?: string; bvid?: string; page: number };
export type Materials = {
  title: string; comments: string[]; danmaku: string; subtitles: {start_sec: number; text: string}[]; intro: string;
  missing?: string[];
};
export type Added = { line: number; issue?: string; changed?: boolean; item_id?: string; start_sec?: number };
export type Mutation = 'save' | 'unsave' | 'favorite' | 'unfavorite' | 'hide' | 'unhide' | 'withdraw' | 'remove';
export type Control = 'pause' | 'resume' | 'end';
export type ListResult = { items: Item[]; next: string | null };
export type Tab = 'now' | 'discover' | 'library';

export function failure(error: unknown) {
  return error instanceof ApiError && error.message ? error.message : explainError(error).reason;
}

const home = (platform: Platform) => '/v1/media/videos/' + platform;
const itemPath = (platform: Platform, id: string) => home(platform) + '/items/' + encodeURIComponent(id);
function read<T>(path: string, signal?: AbortSignal) {
  return request<T>(path, { cache: 'no-store', signal });
}
function post<T>(path: string, body: unknown, signal?: AbortSignal) {
  return request<T>(path, { ...jsonInit('POST', body), signal });
}

// The app drawer shares the screen with unrelated apps. Reject incomplete or
// mismatched summaries here so only the video pane needs a retry.
async function overview(platform: Platform, signal?: AbortSignal): Promise<Overview> {
  const summary = await read<Overview | null>(home(platform), signal);
  const validItems = (items: Item[]) => Array.isArray(items) && items.every(item =>
    item?.platform === platform && item.details && item.progress && Array.isArray(item.suggestions));
  if (summary?.platform !== platform || !summary.capabilities ||
      !validItems(summary.pending) || !validItems(summary.recent) ||
      (summary.session && !validItems(summary.session.items))) {
    throw new ApiError(0, 'invalid_response', '片库数据不完整，请重新载入', true);
  }
  return summary;
}

export const videoApi = {
  player: (id: string, signal: AbortSignal) =>
    request<Player>(itemPath('douyin', id) + '/preview', { method: 'POST', cache: 'no-store', signal }),
  overview,
  history(platform: Platform, filters: {q: string; kind: string; source: string; day: string},
          before: string | null, signal: AbortSignal) {
    const params = new URLSearchParams();
    for (const field of ['q', 'kind', 'source'] as const) {
      if (filters[field]) params.set(field, filters[field]);
    }
    if (filters.day) {
      const date = new Date(filters.day + 'T00:00:00');
      params.set('start', date.toISOString());
      date.setDate(date.getDate() + 1);
      params.set('end', date.toISOString());
    }
    if (before) params.set('before', before);
    return read<{items: HistoryRow[]; next: string | null}>(home(platform) + '/history?' + params, signal);
  },
  list(platform: Platform, view: string, q: string, before?: string | null, signal?: AbortSignal) {
    const query = new URLSearchParams({ view, q });
    if (before) query.set('before', before);
    return read<ListResult>(home(platform) + '/items?' + query.toString(), signal);
  },
  detail(platform: Platform, id: string, before?: string | null, signal?: AbortSignal, activity?: string | null) {
    const query = new URLSearchParams();
    if (before) query.set('before', before);
    if (activity) query.set('activity_id', activity);
    return read<Detail>(itemPath(platform, id) + (query.size ? '?' + query : ''), signal);
  },
  review: (platform: Platform, id: string, signal?: AbortSignal) =>
    read<ReviewChoice>(home(platform) + '/reviews/' + encodeURIComponent(id), signal),
  change: (item: Item, action: Mutation, suggestion_id?: string, start_sec?: number) =>
    post<{item: Item | null}>(itemPath(item.platform, item.id), { action, revision: item.revision, suggestion_id, start_sec }),
  invite: (platform: Platform, request_id: string, item_id?: string, replay = false, start_sec?: number, popular_page?: number) =>
    post<Session>(home(platform) + '/sessions', { request_id, item_id, replay, start_sec, popular_page }),
  control: (platform: Platform, session: Session, action: Control) =>
    post<Session>(home(platform) + '/sessions/' + encodeURIComponent(session.id), { action, version: session.version }),
  resolve: (platform: Platform, links: string[], signal?: AbortSignal) =>
    post<{results: Preview[]}>(home(platform) + '/resolve', { links }, signal),
  add: (platform: Platform, links: string[], action: 'suggest' | 'save', message: string, expected_cids: (number | null)[]) =>
    post<{results: Added[]}>(home(platform) + '/items', { links, action, message, expected_cids }),
  discover: (body: Discovery, signal?: AbortSignal) =>
    post<{items: Hit[]; next: number | null}>(home('bilibili') + '/discover', body, signal),
  materials: (url: string, expected_cid?: number, signal?: AbortSignal) =>
    post<Materials>(home('bilibili') + '/materials', { links: [url], expected_cid }, signal),
  upload: (body: FormData) => request<{item_id: string; changed: boolean}>(home('douyin') + '/local', { method: 'POST', body }),
  sample: (id: string, page: number) => home('douyin') + '/local/' + encodeURIComponent(id) + '/' + page,
};
