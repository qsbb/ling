import { useEffect, useState } from 'react';
import type { LifeTimelineOut } from '../types';

/** 计划切换与活动过期使用同一时钟。只在下一个边界重算。 */
export function useTimelineClock(now: Date | undefined, timeline: LifeTimelineOut | null, restUntil?: string | null) {
  const [tick, setTick] = useState(0);
  const current = now ?? new Date();
  const boundaries = [
    ...(timeline?.facts.map(fact => fact.scene_valid_until) ?? []),
    ...(timeline?.segments.flatMap(s => [s.display_start_at, s.display_end_at]) ?? []),
    restUntil,
  ].map(value => value ? Date.parse(value) : NaN).filter(time => time > current.getTime());
  const next = Math.min(...boundaries);
  useEffect(() => {
    if (now || !Number.isFinite(next)) return;
    const delay = Math.min(2_147_483_647, Math.max(0, next - Date.now()) + 1);
    const timer = setTimeout(() => setTick(value => value + 1), delay);
    return () => clearTimeout(timer);
  }, [now, next, tick]);
  return current;
}
