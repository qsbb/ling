import { useLayoutEffect, useState } from 'react';
import { onNavigationAttempt } from '../../route';

export function useModelGuard(dirty: boolean, saving: boolean) {
  const [pending, setPending] = useState<(() => void) | null>(null);
  useLayoutEffect(() => {
    if (!dirty && !saving) return;
    const leave = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = true; };
    window.addEventListener('beforeunload', leave);
    const release = onNavigationAttempt(proceed => {
      if (!saving) setPending(() => proceed);
    });
    return () => {
      release();
      window.removeEventListener('beforeunload', leave);
    };
  }, [dirty, saving]);
  function guard(next: () => void) {
    if (saving) return;
    if (dirty) setPending(() => next); else next();
  }
  return { pending, setPending, guard };
}
