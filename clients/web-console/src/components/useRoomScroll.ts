import { useLayoutEffect, useRef, type RefObject } from 'react';
import type { DormMemory } from '../dorm/Dorm';

const clamp = (t: number) => Math.max(0, Math.min(t, 1));
const ease = (t: number) => t * t * (3 - 2 * t);
const px = (n: number) => n.toFixed(2) + 'px';

// The sticky overview occupies its final layout throughout. The first part of
// native scrolling only scales the same room into its slot. After that, the
// entire overview scrolls normally, including on touch screens.
export function useRoomScroll(
  pairRef: RefObject<HTMLDivElement | null>,
  memory: DormMemory,
  narrow: boolean,
  dismiss: () => void,
  setOpened: (value: boolean) => void,
) {
  const move = useRef<(compact: boolean, focus?: boolean) => void>(() => {});
  useLayoutEffect(() => {
    const pair = pairRef.current;
    const page = pair?.closest<HTMLElement>('.room-overview');
    if (!pair || !page || typeof ResizeObserver === 'undefined') return;
    const pin = page.querySelector<HTMLElement>('.overview-pin')!;
    const slot = pair.querySelector<HTMLElement>('.dw-seat')!;
    const reveal = pair.querySelector<HTMLButtonElement>('.dw-reveal')!;
    const expand = pair.querySelector<HTMLButtonElement>('.dw-expand')!;
    const content = page.querySelectorAll<HTMLElement>('.dw-side, .dw-under, .dw-meta');
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    let frame = 0, settle = 0, travel = 0, last = -1, direction = 0;
    let fullWidth = 0, fullHeight = 0, restWidth = 0, restHeight = 0, span = 0;
    let focus: HTMLButtonElement | null = null;
    let dragging = false;
    const style = pin.style;

    const draw = () => {
      frame = 0;
      const progress = clamp(page.scrollTop / travel);
      if (last === progress) return;
      if (last >= 0) direction = progress - last;
      last = progress;
      const p = reduced.matches ? Number(progress > 0.4) : ease(progress);
      const show = ease(clamp(1 - (1 - p) / (narrow ? 0.66 : 0.38)));
      const drift = (fullHeight - restHeight) * (1 - p);
      style.setProperty('--spread', px((fullWidth - span) * (1 - p) / 2));
      style.setProperty('--scene-w', px(restWidth + (fullWidth - restWidth) * (1 - p)));
      style.setProperty('--scene-h', px(restHeight + drift));
      style.setProperty('--drift', px(drift));
      style.setProperty('--state', String(show));
      style.setProperty('--above', String(1 - ease(clamp(p * 3))));
      style.setProperty('--shrink', String(p));
      const stage = p <= 0.001 ? 'large' : p >= 0.999 ? 'compact' : 'moving';
      page.dataset.mode = stage;
      content.forEach(el => { el.inert = p < 0.85; });
      reveal.inert = p > 0.1;
      expand.inert = p < 0.94;
      if (stage === 'moving') return;
      if (stage === 'compact' && !memory.compact) setOpened(true);
      if (stage === 'large' && memory.compact && !narrow) dismiss();
      memory.compact = stage === 'compact';
      if (focus && !focus.inert) {
        focus.focus({ preventScroll: true });
        focus = null;
      }
    };

    let previousEnd = -1;
    const measure = () => {
      const top = pair.getBoundingClientRect().top - pin.getBoundingClientRect().top;
      const available = page.clientHeight - top;
      const rect = slot.getBoundingClientRect();
      restWidth = rect.width;
      restHeight = rect.height;
      span = pair.getBoundingClientRect().width - 2;
      fullWidth = Math.max(span, Math.min(page.clientWidth - (narrow ? 34 : 50),
        Math.max(1200, Math.min(1480, available * 1.635))));
      fullHeight = Math.max(restHeight + (narrow ? 72 : 50), available - (narrow ? 20 : 26));
      const previous = travel, scroll = page.scrollTop;
      travel = Math.round(Math.max(150, Math.min(350, available * 0.355)));
      style.setProperty('--screen', px(page.clientHeight));
      page.style.setProperty('--travel', px(travel));
      // A late draft can shift the last card after the alert link jumped
      // there. Follow that target only while the reader is still at the end.
      const end = page.scrollHeight - page.clientHeight;
      if (previousEnd > 0 && Math.abs(scroll - previousEnd) < 1 && end > previousEnd &&
          page.querySelector('#dash-connectivity:target')) page.scrollTop = end;
      else if (!previous && memory.compact) page.scrollTop = travel;
      else if (previous && previous !== travel && scroll > 0) {
        page.scrollTop = scroll >= previous ? travel + scroll - previous : travel * scroll / previous;
      }
      previousEnd = end;
      last = -1;
      draw();
    };

    const go = (compact: boolean, keyboard = false) => {
      clearTimeout(settle);
      focus = keyboard ? (compact ? expand : reveal) : null;
      page.scrollTo({ top: compact ? travel : 0, behavior: reduced.matches ? 'instant' : 'smooth' });
      if (reduced.matches) draw();
    };
    move.current = go;
    // Snap only a partially completed gesture. Never consume the wheel or
    // scroll to the room again while the user is reading below it.
    const finish = () => {
      const y = page.scrollTop;
      if (dragging || y < 1 || y >= travel - 1) return;
      const threshold = Math.min(35, travel * 0.18);
      go(direction < 0 ? y > travel - threshold : y >= threshold, !!focus);
    };
    const scroll = () => {
      if (!frame) frame = requestAnimationFrame(draw);
      clearTimeout(settle);
      settle = window.setTimeout(finish, 150);
    };
    const controller = new AbortController();
    const { signal } = controller;
    page.addEventListener('scroll', scroll, { signal });
    page.addEventListener('pointerdown', () => { dragging = true; }, { signal });
    const release = () => { dragging = false; scroll(); };
    window.addEventListener('pointerup', release, { signal });
    window.addEventListener('pointercancel', release, { signal });
    document.addEventListener('keydown', event => {
      if (!(event.target instanceof HTMLElement) ||
          (event.target !== document.body && !page.contains(event.target)) ||
          document.querySelector('dialog[open], .nav-drawer')) return;
      if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey ||
          event.target.closest('input,textarea,select,dialog,.dorm-content,[contenteditable]')) return;
      if (['PageDown', 'ArrowDown'].includes(event.key) && page.scrollTop < travel) {
        event.preventDefault();
        go(true, true);
      } else if (event.key === 'Home' || (['PageUp', 'ArrowUp'].includes(event.key) && page.scrollTop <= travel)) {
        event.preventDefault();
        go(false, true);
      }
    }, { signal });
    page.addEventListener('toggle', event => {
      const target = event.target;
      if (target instanceof HTMLDetailsElement && target.open && target.parentElement?.classList.contains('dw-meta') &&
          page.dataset.mode === 'compact') {
        for (const other of target.parentElement.querySelectorAll('details')) {
          if (other !== target) other.open = false;
        }
        requestAnimationFrame(() => target.scrollIntoView({ block: 'nearest' }));
      }
    }, { capture: true, signal });
    reduced.addEventListener('change', measure, { signal });
    const observer = new ResizeObserver(measure);
    for (const el of [page, pin, slot, ...pin.querySelectorAll('.dash__head, .dash-jump')]) observer.observe(el);
    measure();
    return () => {
      controller.abort();
      observer.disconnect();
      cancelAnimationFrame(frame);
      clearTimeout(settle);
    };
  }, [pairRef, memory, narrow, dismiss, setOpened]);
  return move;
}
