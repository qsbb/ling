import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type RefObject } from 'react';

export type OverlayId = 'nav' | 'session';

export type OverlayAction =
  | { type: 'open'; overlay: OverlayId }
  | { type: 'toggle'; overlay: OverlayId }
  | { type: 'close' };

export function overlayReducer(current: OverlayId | null, action: OverlayAction): OverlayId | null {
  switch (action.type) {
    case 'open':
      return action.overlay;
    case 'toggle':
      return current === action.overlay ? null : action.overlay;
    case 'close':
      return null;
  }
}

export interface OverlayController {
  active: OverlayId | null;
  open: (overlay: OverlayId) => void;
  close: () => void;
}

export function useOverlay(): OverlayController {
  const [active, setActive] = useState<OverlayId | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);

  const open = useCallback((overlay: OverlayId) => {
    if (typeof document !== 'undefined') {
      const focused = document.activeElement;
      openerRef.current = focused instanceof HTMLElement ? focused : null;
    }
    setActive((current) => overlayReducer(current, { type: 'open', overlay }));
  }, []);

  const close = useCallback(() => {
    const opener = openerRef.current;
    openerRef.current = null;
    setActive((current) => (current === null ? current : overlayReducer(current, { type: 'close' })));
    if (opener && opener.isConnected) {
      // Restore focus after the overlay unmounts.
      window.setTimeout(() => {
        if (opener.isConnected) opener.focus();
      }, 0);
    }
  }, []);

  useEffect(() => {
    if (active === null) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      // 抽屉中的原生弹出层先处理自己的 Escape，第二次才关闭抽屉。
      if ('showPopover' in HTMLElement.prototype && document.querySelector(':popover-open')) return;
      event.stopPropagation();
      close();
    };
    document.addEventListener('keydown', onKeyDown, true);
    return () => document.removeEventListener('keydown', onKeyDown, true);
  }, [active, close]);

  useEffect(() => {
    if (active === null) return;
    const body = document.body;
    const previous = body.style.overflow;
    body.style.overflow = 'hidden';
    return () => {
      body.style.overflow = previous;
    };
  }, [active]);

  return { active, open, close };
}

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function useFocusTrap(ref: RefObject<HTMLElement | null>, active: boolean): void {
  useEffect(() => {
    if (!active) return;
    const root = ref.current;
    if (!root) return;

    const focusables = (): HTMLElement[] =>
      Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
        (element) => element.getAttribute('tabindex') !== '-1' && !element.hasAttribute('hidden'),
      );

    focusables()[0]?.focus();

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Tab') return;
      const items = focusables();
      if (items.length === 0) {
        event.preventDefault();
        return;
      }
      const head = items[0];
      const tail = items[items.length - 1];
      if (!head || !tail) {
        event.preventDefault();
        return;
      }
      const current = document.activeElement;
      const inside = current instanceof Node && root.contains(current);
      if (event.shiftKey && (current === head || !inside)) {
        event.preventDefault();
        tail.focus();
      } else if (!event.shiftKey && (current === tail || !inside)) {
        event.preventDefault();
        head.focus();
      }
    };
    root.addEventListener('keydown', onKeyDown);
    return () => root.removeEventListener('keydown', onKeyDown);
  }, [ref, active]);
}

export const NARROW_QUERY = '(max-width: 900px)';

function subscribeNarrow(onChange: () => void): () => void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return () => undefined;
  }
  const media = window.matchMedia(NARROW_QUERY);
  media.addEventListener('change', onChange);
  return () => media.removeEventListener('change', onChange);
}

function readNarrowSnapshot(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return window.matchMedia(NARROW_QUERY).matches;
}

export function useNarrowLayout(): boolean {
  return useSyncExternalStore(subscribeNarrow, readNarrowSnapshot, () => false);
}

export const NAV_EXPANDED_KEY = 'ling.nav.expanded';

type ReadableStorage = { getItem: (key: string) => string | null };
type WritableStorage = { setItem: (key: string, value: string) => void };

export function readNavExpanded(storage: ReadableStorage | null): boolean {
  if (!storage) return true;
  try {
    return storage.getItem(NAV_EXPANDED_KEY) !== '0';
  } catch {
    return true;
  }
}

export function writeNavExpanded(storage: WritableStorage | null, expanded: boolean): void {
  if (!storage) return;
  try {
    storage.setItem(NAV_EXPANDED_KEY, expanded ? '1' : '0');
  } catch {
    // Ignore storage quota / privacy mode errors.
  }
}

function navigationStorage(): Storage | null {
  // 禁用站点存储时，读取属性本身就可能抛错，早于 getItem。
  try {
    return typeof window === 'undefined' ? null : window.localStorage;
  } catch {
    return null;
  }
}

export function useNavExpanded(): { expanded: boolean; toggle: () => void } {
  const [expanded, setExpanded] = useState<boolean>(() =>
    readNavExpanded(navigationStorage()),
  );

  const toggle = useCallback(() => {
    setExpanded((current) => {
      const next = !current;
      writeNavExpanded(navigationStorage(), next);
      return next;
    });
  }, []);

  return { expanded, toggle };
}
