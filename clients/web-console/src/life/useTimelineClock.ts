import { useEffect, useState } from 'react';
import type { LifeTimelineOut } from '../types';

function nextChange(timeline: LifeTimelineOut | null, now: number, extra: (string | null | undefined)[]) {
  const boundaries = [
    timeline?.display_window_start_at, timeline?.display_window_end_at, timeline?.plan_window_end_at,
    ...(timeline?.facts.flatMap(fact => [fact.started_at, fact.ended_at, fact.scene_valid_until]) ?? []),
    ...(timeline?.segments.flatMap(s => [s.start_at, s.end_at, s.display_start_at, s.display_end_at,
      ...(s.rest_periods ?? []).flatMap(p => [p.started_at, p.ended_at, p.valid_until])]) ?? []),
    ...extra,
  ].map(value => value ? Date.parse(value) : NaN).filter(time => time > now);
  return Math.min(...boundaries);
}

/** 时间到了只表示需要核实。用服务端的新记录判断是否做过。 */
export function useTimelineRead(timeline: LifeTimelineOut | null, read: () => void, requestedAt?: number) {
  useEffect(() => {
    if (!timeline) return;
    const now = Date.now();
    // 读的过程中也可能换日、结束活动。下一次请求从新的时刻起算，不重放错过的每个边界。
    const next = nextChange(timeline, requestedAt ?? now, []);
    if (next <= now) {
      if (!document.hidden) read();
      return;
    }
    if (!Number.isFinite(next) || next - now >= 2_147_483_647) return;
    const timer = window.setTimeout(() => {
      if (!document.hidden) read();
    }, next - now + 1);
    return () => window.clearTimeout(timer);
  }, [timeline, read, requestedAt]);
}

/** 计划切换与活动过期使用同一时钟。只在下一个边界重算。 */
export function useTimelineClock(now: Date | undefined, timeline: LifeTimelineOut | null, ...extra: (string | null | undefined)[]) {
  const [tick, setTick] = useState(0);
  const current = now ?? new Date();
  const next = nextChange(timeline, current.getTime(), extra);
  useEffect(() => {
    if (now || !Number.isFinite(next)) return;
    const delay = Math.min(2_147_483_647, Math.max(0, next - Date.now()) + 1);
    const timer = setTimeout(() => setTick(value => value + 1), delay);
    return () => clearTimeout(timer);
  }, [now, next, tick]);
  return current;
}
