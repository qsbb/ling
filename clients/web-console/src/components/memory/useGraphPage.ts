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
) {
  const [graph, setGraph] = useState<GraphLoadState>(loading);
  const [phase, setPhase] = useState<ThemePhase>('ready');
  const retry = useRef<(() => void) | null>(null);
  const current = useRef<AbortController | null>(null);

  const invalidate = useCallback((cause: unknown) => {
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

    async function loadThemes(page: MemoryGraphResponse) {
      retry.current = null;
      setPhase('loading');
      try {
        const result = await api.memoryGraphThemes(range, signal);
        if (signal.aborted) return;
        if (result.state === 'purging') {
          setGraph({ status: 'ok', error: null, data: {
            ...page, state: 'purging', events: [], total_events: 0, has_more: false, generated_at: null,
          } });
        } else {
          const members = new Set(result.themes.flatMap(theme => theme.event_ids));
          setGraph({ status: 'ok', error: null, data: {
            ...page, themes: result.themes, total_themes: result.total_themes,
            unclustered_event_ids: page.events.map(event => event.id).filter(id => !members.has(id)),
          } });
        }
        setPhase('ready');
      } catch (cause) {
        if (signal.aborted) return;
        if (accessLost(cause)) return invalidate(cause);
        retry.current = () => void loadThemes(page);
        setPhase('failed');
      }
    }

    async function read() {
      if (signal.aborted) return;
      try {
        const response = await api.memoryGraphEvents({ ...range, limit, offset }, signal);
        if (signal.aborted) return;
        if (!('part' in response)) {
          setGraph({ status: 'ok', data: response, error: null });
          return;
        }
        const page = { ...response, themes: [], total_themes: 0, unclustered_event_ids: [] };
        setGraph({ status: 'ok', data: page, error: null });
        if (page.state !== 'purging' && page.total_events > 0) void loadThemes(page);
      } catch (cause) {
        if (!signal.aborted) invalidate(cause);
      }
    }

    // Collapse synchronous remounts and filter changes into one request.
    queueMicrotask(() => void read());
    return () => {
      controller.abort();
      current.current = null;
      retry.current = null;
    };
  }, [active, from_at, to_at, limit, offset, revision, invalidate]);

  return { graph, phase, retryThemes: () => retry.current?.(), invalidate };
}
