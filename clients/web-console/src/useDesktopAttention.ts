import { useEffect, useState } from 'react';
import { computer } from './computerUse';
import { startDesktopPolling } from './desktop-polling';

const changed = 'ling:computer-decision-changed';

export function refreshDesktopAttention() {
  window.dispatchEvent(new Event(changed));
}

export function useDesktopAttention(enabled: boolean): boolean {
  const [pending, setPending] = useState(false);
  useEffect(() => {
    if (!enabled) {
      setPending(false);
      return;
    }
    let stop: (() => void) | undefined;
    const restart = () => {
      stop?.();
      if (document.hidden) {
        setPending(false);
        return;
      }
      stop = startDesktopPolling({
        // Match the idle live indicator. A decision in this tab triggers an immediate recheck.
        intervalMs: 6_000,
        fetchOnce: async signal => {
          const next = await computer.attention(signal);
          if (!signal.aborted) setPending(next === true);
        },
        onError: () => setPending(false),
      });
    };
    restart();
    document.addEventListener('visibilitychange', restart);
    window.addEventListener(changed, restart);
    return () => {
      stop?.();
      document.removeEventListener('visibilitychange', restart);
      window.removeEventListener(changed, restart);
    };
  }, [enabled]);
  return enabled && pending;
}
