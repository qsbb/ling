import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { api, ApiError } from '../../api';
import { explainError } from '../../errors';
import type { MemoryGraphQuery, MemoryGraphResponse } from '../../types';
import type { GraphLoadState } from './graphUtils';

export type ThemePhase = 'loading' | 'failed' | 'ready';

export function accessLost(error: unknown): boolean {
  return (error instanceof ApiError && [401, 403, 404, 410].includes(error.status)) ||
    ['unauthorized', 'forbidden', 'not_found'].includes(explainError(error).code);
}

const loading: GraphLoadState = { status: 'loading', data: null, error: null };

// The controller belongs to one mounted identity, range and page. Never reuse
// previously authorized text across activations, even for the same login.
export function useGraphPage(
  active: boolean,
  { from_at, to_at, limit, offset }: MemoryGraphQuery,
  revision: number,
  onExpired?: () => void,
) {
  const [graph, setGraph] = useState<GraphLoadState>(loading);
  const [phase, setPhase] = useState<ThemePhase>('ready');
  const retry = useRef<(() => void) | null>(null);
  const current = useRef<AbortController | null>(null);

  // Keep only the opaque browsing position, never a cache of earlier titles.
  const snapshot = useRef<string | undefined>(undefined);
  useLayoutEffect(() => {
    snapshot.current = undefined;
  }, [active, from_at, to_at, limit, revision]);

  const invalidate = useCallback((cause: unknown) => {
    snapshot.current = undefined;
    current.current?.abort();
    retry.current = null;
    setPhase('ready');
    setGraph({ status: 'error', data: null, error: explainError(cause) });
  }, []);

  useLayoutEffect(() => {
    setGraph(loading);
    setPhase('ready');
    if (!active) return;
    const controller = new AbortController();
    const { signal } = controller;
    current.current = controller;
    const range = { from_at, to_at };
    const stamp = snapshot.current;

    function expired(cause: unknown, token?: string) {
      if (!token || !(cause instanceof ApiError) || cause.status !== 422) return false;
      invalidate(cause);
      // One retry from the first page. A repeated failure there stays visible.
      if (offset) onExpired?.();
      return true;
    }

    async function loadThemes(page: MemoryGraphResponse) {
      retry.current = null;
      setPhase('loading');
      try {
        const result = await api.memoryGraphThemes(
          page.snapshot ? { ...range, snapshot: page.snapshot } : range, signal,
        );
        if (signal.aborted) return;
        if (result.state === 'purging') {
          snapshot.current = undefined;
          setGraph({ status: 'ok', error: null, data: {
            ...page, state: 'purging', events: [], total_events: 0, has_more: false, generated_at: null,
          } });
        } else {
          // Reconcile the first page against the newer visibility check. A
          // withdrawn title or a partial group must not survive in the map.
          const visible = result.points && new Map(result.points.map(([id, date, title]) => [id, { date, title }]));
          const events = visible ? page.events.filter(event => {
            const live = visible.get(event.id);
            return live && live.date === event.occurred_start && live.title === event.summary;
          }) : page.events;
          const themes = visible ? result.themes.filter(theme =>
            theme.event_ids.every(id => visible.has(id))) : result.themes;
          const members = new Set(themes.flatMap(theme => theme.event_ids));
          setGraph({ status: 'ok', error: null, data: {
            ...page, events, themes, total_themes: themes.length,
            ...(result.points ? { points: result.points, total_events: result.points.length } : {}),
            unclustered_event_ids: events.map(event => event.id).filter(id => !members.has(id)),
          } });
        }
        setPhase('ready');
      } catch (cause) {
        if (signal.aborted) return;
        if (expired(cause, page.snapshot)) return;
        if (accessLost(cause)) return invalidate(cause);
        retry.current = () => void loadThemes(page);
        setPhase('failed');
      }
    }

    async function read() {
      if (signal.aborted) return;
      try {
        const response = await api.memoryGraphEvents({
          ...range, limit, offset, ...(stamp ? { snapshot: stamp } : {}),
        }, signal);
        if (signal.aborted) return;
        snapshot.current = response.state === 'purging' ? undefined : response.snapshot;
        if (!('part' in response)) {
          setGraph({ status: 'ok', data: response, error: null });
          return;
        }
        const page = { ...response, themes: [], total_themes: 0, unclustered_event_ids: [] };
        setGraph({ status: 'ok', data: page, error: null });
        if (page.state !== 'purging' && page.total_events > 0) void loadThemes(page);
      } catch (cause) {
        if (!signal.aborted && !expired(cause, stamp)) invalidate(cause);
      }
    }

    // Collapse synchronous remounts and filter changes into one request.
    queueMicrotask(() => void read());
    return () => {
      controller.abort();
      current.current = null;
      retry.current = null;
    };
  }, [active, from_at, to_at, limit, offset, revision, invalidate, onExpired]);

  return { graph, phase, retryThemes: () => retry.current?.(), invalidate };
}
