import { useEffect, useLayoutEffect, useRef, useState } from 'react';

// Base map coordinates are CSS pixels in the fully fitted sky. Camera
// translation is in screen pixels, so linear interpolation keeps the point
// under the pointer fixed at every intermediate frame, including reversals.
export const origin = { z: 1, x: 0, y: 0 };
export const maximum = 64;
export type View = typeof origin;
type Place = { x: number; y: number };
export const clamp = (a: number, b: number, c: number) => Math.min(c, Math.max(a, b));
export function around(v: View, z: number, at: Place, to: Place = at): View {
  z = clamp(z, 1, maximum);
  return { z, x: to.x - ((at.x - v.x) * z) / v.z, y: to.y - ((at.y - v.y) * z) / v.z };
}
export function useLinearCamera(
  ref: React.RefObject<HTMLDivElement | null>,
  onTap: (point: Place, view: View) => boolean,
  unfocus: () => void,
  track: (point: Place, view: View) => void,
) {
  const [v, paint] = useState(origin);
  const current = useRef(origin),
    aim = useRef(origin),
    frame = useRef(0);
  const fingers = useRef(new Map<number, Place>());
  const drag = useRef<(Place & { id: number; from: View; button: boolean }) | null>(null),
    pinch = useRef<(Place & { from: View; d: number }) | null>(null),
    wasDrag = useRef(false);
  const stop = () => {
    cancelAnimationFrame(frame.current);
    frame.current = 0;
    aim.current = current.current;
  };
  const update = (p: View) => {
    current.current = p;
    paint(p);
  };
  const midpoint = () => ({ x: ref.current!.clientWidth / 2, y: ref.current!.clientHeight / 2 });
  const screen = (x: number, y: number) => {
    const r = ref.current!.getBoundingClientRect();
    return { x: x - r.left, y: y - r.top };
  };
  function fly(dest: View, ms = 0) {
    stop();
    aim.current = dest;
    const from = current.current;
    if (!ms || matchMedia('(prefers-reduced-motion: reduce)').matches) {
      update(dest);
      return;
    }
    const start = performance.now();
    function animate(now: number) {
      const t = clamp((now - start) / ms, 0, 1);
      if (t === 1) {
        frame.current = 0;
        update(dest);
        return;
      }
      const mix = (a: number, b: number) => a + (b - a) * t;
      update({ z: mix(from.z, dest.z), x: mix(from.x, dest.x), y: mix(from.y, dest.y) });
      frame.current = requestAnimationFrame(animate);
    }
    frame.current = requestAnimationFrame(animate);
  }
  function zoom(step: number, at = midpoint(), ms = 140, exact = false) {
    const prev = aim.current,
      z = clamp(exact ? step : prev.z + step, 1, maximum);
    if (prev.z === z && z !== 1) return;
    if (z > prev.z) track(at, current.current);
    if (z <= 1) {
      unfocus();
      fly(origin, ms);
    } else fly(around(prev, z, at), ms);
  }
  function home() {
    unfocus();
    fly(origin, 280);
  }
  function pan(dx: number, dy: number) {
    const c = aim.current;
    fly({ ...c, x: c.x + dx, y: c.y + dy }, 100);
  }
  const latest = useRef({ zoom, unfocus, track });
  useLayoutEffect(() => {
    latest.current = { zoom, unfocus, track };
  });
  useLayoutEffect(() => stop, []);
  useEffect(() => {
    const box = ref.current!;
    // Normalize line and page wheel units. Each equal movement adds the
    // same number of scale units irrespective of the current zoom level.
    const wheel = (event: WheelEvent) => {
      if ((event.target as Element).closest('.mg-sky-zoom,.mg-sky-options,.mg-sky-top') || event.deltaY === 0) return;
      const pinchWheel = event.ctrlKey || event.metaKey;
      if (!pinchWheel && Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
      if (!pinchWheel && aim.current.z <= 1 && event.deltaY > 0) return;
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? box.clientHeight : 1;
      const delta = -event.deltaY * unit * (pinchWheel ? 0.024 : 0.005);
      latest.current.zoom(delta, screen(event.clientX, event.clientY), pinchWheel ? 0 : 76);
    };
    let safari: null | { view: View; at: Place } = null;
    const start = (event: Event) => {
      const e = event as MouseEvent;
      if (fingers.current.size > 1) return;
      e.preventDefault();
      stop();
      safari = { view: current.current, at: screen(e.clientX, e.clientY) };
      latest.current.track(safari.at, current.current);
    };
    const change = (event: Event) => {
      const e = event as MouseEvent & { scale: number };
      if (!safari || fingers.current.size > 1) return;
      e.preventDefault();
      const dest = around(safari.view, safari.view.z * e.scale, safari.at, screen(e.clientX, e.clientY));
      fly(dest.z === 1 ? origin : dest);
    };
    const end = () => {
      if (safari && current.current.z === 1) latest.current.unfocus();
      safari = null;
    };
    box.addEventListener('wheel', wheel, { passive: false });
    box.addEventListener('gesturestart', start, { passive: false });
    box.addEventListener('gesturechange', change, { passive: false });
    box.addEventListener('gestureend', end);
    return () => {
      box.removeEventListener('wheel', wheel);
      box.removeEventListener('gesturestart', start);
      box.removeEventListener('gesturechange', change);
      box.removeEventListener('gestureend', end);
    };
  }, []);
  const pair = () => {
    const [a, b] = [...fingers.current.values()] as [Place, Place];
    return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2, d: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)) };
  };
  const capture = (el: Element, id: number) => {
    if (el.hasPointerCapture?.(id) === false) el.setPointerCapture(id);
  };
  function down(e: React.PointerEvent<HTMLDivElement>) {
    if (e.button !== 0 || (e.target as Element).closest('.mg-sky-top,.mg-sky-options,.mg-sky-zoom,.mg-sky-empty'))
      return;
    if (fingers.current.size >= 2) return;
    const p = screen(e.clientX, e.clientY);
    stop();
    fingers.current.set(e.pointerId, p);
    if (fingers.current.size === 2) {
      pinch.current = { ...pair(), from: current.current };
      track(pinch.current, current.current);
      drag.current = null;
      wasDrag.current = true;
      for (const id of fingers.current.keys()) capture(e.currentTarget, id);
      return;
    }
    wasDrag.current = false;
    const button = !!(e.target as Element).closest('button');
    drag.current = { id: e.pointerId, ...p, from: current.current, button };
    if (!button) capture(e.currentTarget, e.pointerId);
  }
  function move(e: React.PointerEvent<HTMLDivElement>) {
    if (!fingers.current.has(e.pointerId)) return;
    const p = screen(e.clientX, e.clientY);
    fingers.current.set(e.pointerId, p);
    const two = pinch.current;
    if (two && fingers.current.size === 2) {
      const q = pair();
      const dest = around(two.from, (two.from.z * q.d) / two.d, two, q);
      fly(dest.z === 1 ? origin : dest);
      return;
    }
    const start = drag.current;
    if (!start || start.id !== e.pointerId) return;
    const dx = p.x - start.x,
      dy = p.y - start.y;
    if (!wasDrag.current && Math.hypot(dx, dy) < 5) return;
    wasDrag.current = true;
    capture(e.currentTarget, e.pointerId);
    if (start.from.z > 1) fly({ ...start.from, x: start.from.x + dx, y: start.from.y + dy });
  }
  function end(e: React.PointerEvent<HTMLDivElement>) {
    if (!fingers.current.delete(e.pointerId)) return;
    if (pinch.current) {
      pinch.current = null;
      if (current.current.z === 1) latest.current.unfocus();
      if (fingers.current.size) {
        const [id, p] = fingers.current.entries().next().value!;
        drag.current = { id, ...p, from: current.current, button: false };
      }
      return;
    }
    const start = drag.current;
    drag.current = null;
    if (!start || start.id !== e.pointerId || e.type !== 'pointerup' || wasDrag.current || start.button) return;
    const p = screen(e.clientX, e.clientY);
    if (Math.hypot(start.x - p.x, start.y - p.y) > 5) return;
    if (!onTap(p, current.current)) zoom(1, p);
  }
  function key(e: React.KeyboardEvent<HTMLDivElement>) {
    if (e.metaKey || e.ctrlKey || e.altKey || (e.target as Element).closest('input')) return;
    const delta = e.shiftKey ? 150 : 72;
    if (e.key === '+' || e.key === '=') zoom(1);
    else if (e.key === '-') zoom(-1);
    else if (e.key === '0' || e.key === 'Home') home();
    else if (current.current.z > 1 && ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'].includes(e.key)) {
      pan(
        e.key === 'ArrowLeft' ? delta : e.key === 'ArrowRight' ? -delta : 0,
        e.key === 'ArrowUp' ? delta : e.key === 'ArrowDown' ? -delta : 0,
      );
    } else return;
    e.preventDefault();
  }
  return {
    v,
    aim,
    current,
    fly,
    home,
    zoom,
    handlers: {
      onPointerDown: down,
      onPointerMove: move,
      onPointerUp: end,
      onPointerCancel: end,
      onClickCapture: (e: React.MouseEvent<HTMLDivElement>) => {
        if (
          wasDrag.current &&
          e.detail &&
          !(e.target as Element).closest('.mg-sky-top,.mg-sky-zoom,.mg-sky-options')
        ) {
          e.preventDefault();
          e.stopPropagation();
        }
      },
      onKeyDown: key,
    },
  };
}
