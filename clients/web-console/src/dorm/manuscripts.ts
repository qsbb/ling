import { useCallback, useEffect, useState } from 'react';
import { ApiError, request } from '../api';
import { watchPrivateSources } from '../privateWorks';

export interface Paper {
  kind: 'draft' | 'work';
  id: string;
  version: number;
  at: string | null;
  sealed: boolean;
}

type Shelf = { clock: string; pages: Paper[] };
type Snapshot = { status: 'loading' | 'unavailable' | 'denied' } | { status: 'ready'; shelf: Shelf };
export type Desk = { snapshot: Snapshot; refresh: () => void };
const loading = { status: 'loading' } as const;

export function paperKey(item: Paper) {
  return item.kind + ':' + item.id + ':' + item.version;
}

export async function openPaper(item: Pick<Paper, 'id' | 'kind' | 'version'>, signal: AbortSignal) {
  const id = encodeURIComponent(item.id);
  const options = { signal, cache: 'no-store' } as const;
  const text = item.kind === 'draft'
    ? (await request<{text: string}>(`/v1/life/drafts/${id}?version=${item.version}`, options)).text
    : (await request<{body: string}>(`/v1/work/${id}/artifacts/${item.version}?current_creation=true`, options)).body;
  if (!text?.trim()) throw new Error('未能读到正文');
  return text;
}

// The API serializes the role's local wall time with its own offset. Passing
// through the browser's time zone could put the calendar on a different day.
export function wallDate(when: string) {
  return when.slice(5, 7) + ' 月 ' + when.slice(8, 10) + ' 日';
}

export function wallTime(when: string) {
  return wallDate(when) + ' ' + when.slice(11, 16);
}

export function useDesk(enabled: boolean, reading: boolean, overviewTime?: string): Desk {
  const [snapshot, set] = useState<Snapshot>(loading);
  const [revision, reload] = useState(0);
  const refresh = useCallback(() => {
    set(loading);
    reload(n => n + 1);
  }, []);
  useEffect(() => {
    if (!enabled) { set(loading); return; }
    let live = true;
    let pending: AbortController | undefined;
    const check = async () => {
      if (!live || pending || document.hidden) return;
      pending = new AbortController();
      const { signal } = pending;
      try {
        const shelf = await request<Shelf>('/v1/life/manuscripts', { signal, cache: 'no-store' });
        if (!Number.isFinite(Date.parse(shelf.clock)) || !Array.isArray(shelf.pages) ||
          !shelf.pages.every(p => (p.kind === 'draft' || p.kind === 'work')
            && typeof p.id === 'string' && p.id && Number.isSafeInteger(p.version)
            && typeof p.sealed === 'boolean' && (p.at === null || Number.isFinite(Date.parse(p.at))))) {
          throw new Error('手稿索引不完整');
        }
        if (!signal.aborted) set({ status: 'ready', shelf });
      } catch (error) {
        if (!signal.aborted) set({ status: error instanceof ApiError && [401, 403].includes(error.status)
          ? 'denied' : 'unavailable' });
      } finally {
        if (!signal.aborted) pending = undefined;
      }
    };
    const invalidate = () => {
      pending?.abort();
      pending = undefined;
      set(loading);
      void check();
    };
    // The owner keeps access to the original if only a reader's invitation is withdrawn.
    const stop = watchPrivateSources(change => { if (change === 'source') invalidate(); });
    document.addEventListener('visibilitychange', invalidate);
    window.addEventListener('focus', check);
    queueMicrotask(check);
    // The overview already refreshes every minute and can also be reloaded by hand.
    // While reading, recheck on the workbench cadence in either room.
    const timer = reading || !overviewTime ? window.setInterval(check, reading ? 5_000 : 60_000) : undefined;
    return () => {
      live = false;
      stop();
      pending?.abort();
      window.clearInterval(timer);
      window.removeEventListener('focus', check);
      document.removeEventListener('visibilitychange', invalidate);
    };
  }, [enabled, reading, revision, overviewTime]);
  return { snapshot: enabled ? snapshot : loading, refresh };
}
