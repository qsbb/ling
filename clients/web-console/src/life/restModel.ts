import type { RestPeriod } from '../types';
import { formatFullDayTimeInZone } from './timelineModel';

interface ScheduleItem {
  anchor_kind?: string;
  source?: string | null;
  title: string;
  start_at: string;
  rest_periods?: RestPeriod[];
}

export function activeBodyRest<T extends {mode:string; since?:string; until?:string}>(body: T | null | undefined, now: Date) {
  return body?.until && (body.mode === 'sleep' || body.mode === 'rest') && Date.parse(body.until) > now.getTime()
    && (!body.since || Date.parse(body.since) <= now.getTime()) ? body : null;
}

export function isResting(period: RestPeriod, now: Date) {
  return !period.interrupted && !period.ended_at && Date.parse(period.started_at) <= now.getTime()
    && !!period.valid_until && Date.parse(period.valid_until) > now.getTime();
}

/** 同一次跨夜休息可能关联两段。只在本次展示中合并，另一天仍展示完整起止。 */
export function restByItem<T extends ScheduleItem>(items: readonly T[], now: Date, owner: boolean) {
  const result = new Map<T, RestPeriod[]>();
  if (!owner) return result;
  const seen = new Set<string>();
  for (const item of items) {
    const periods = (item.rest_periods ?? []).filter(p => {
      const start = Date.parse(p.started_at);
      return (p.kind === 'sleep' || p.kind === 'rest') && start <= now.getTime()
        && (!p.ended_at || Date.parse(p.ended_at) >= start && Date.parse(p.ended_at) <= now.getTime());
    });
    if (!periods.length) continue;
    result.set(item, periods.filter(p => {
      const id = p.kind + '/' + Date.parse(p.started_at);
      if (seen.has(id)) return false;
      seen.add(id);
      return true;
    }).sort((a, b) => Date.parse(a.started_at) - Date.parse(b.started_at)));
  }
  return result;
}

/** 只识别系统默认标题。自填文案和来源失效提示照原文显示。 */
export function isRoutineSleep(item: ScheduleItem) {
  return item.anchor_kind === 'sleep' && item.source !== 'user'
    && ['睡觉', '预计休息', '预计睡眠', '休息时段'].includes(item.title);
}

export function planTitle(item: ScheduleItem, now: Date) {
  if (!isRoutineSleep(item)) return item.title;
  return Date.parse(item.start_at) > now.getTime() ? '预计休息' : '休息时段';
}

export function restTitle(period: RestPeriod, now: Date) {
  const sleep = period.kind === 'sleep';
  if (period.interrupted) return sleep ? '睡眠已中断' : '小休已中断';
  if (isResting(period, now)) return sleep ? '正在睡觉' : '正在小休';
  if (!period.ended_at) return sleep ? '曾入睡' : '有小休记录';
  return sleep ? '睡眠已结束' : '小休已结束';
}

/** 相对展示日表述跨夜。使用本地日期标签的差，夏令时日也按日历日算。 */
export function eventTime(iso: string, zone: string, day: string) {
  const local = formatFullDayTimeInZone(iso, zone);
  if (!local) return '';
  const date = local.slice(0, 10);
  const time = local.slice(-5);
  const days = (Date.parse(date) - Date.parse(day)) / 86_400_000;
  if (days === 0) return time;
  if (days === -1) return '前一天 ' + time;
  if (days === 1) return '次日 ' + time;
  return local;
}

export function restTimes(period: RestPeriod, now: Date, zone: string, day: string) {
  const start = eventTime(period.started_at, zone, day);
  const end = period.ended_at && eventTime(period.ended_at, zone, day);
  const until = isResting(period, now) && period.valid_until && eventTime(period.valid_until, zone, day);
  const finish = end ? '至 ' + end : until ? '计划至 ' + until : '结束时间未记录';
  const range = end ? start + '–' + end : start + ' 起 · ' + finish;
  return {start, finish, range};
}

/** 日常摘要和时间轴共用同一段的休息口径。小休不能把其他安排改名成休息。 */
export function restSummary(
  item: ScheduleItem, periods: RestPeriod[], alreadyRecorded: boolean, now: Date, zone: string, day: string,
) {
  const night = isRoutineSleep(item);
  const episode = night ? periods.at(-1) : undefined;
  const title = episode ? restTitle(episode, now)
    : night && alreadyRecorded ? '休息时段' : planTitle(item, now);
  return {
    night, title, episode,
    times: episode ? restTimes(episode, now, zone, day) : null,
    others: episode ? periods.slice(0, -1) : periods,
    unrecorded: night && !periods.length && !alreadyRecorded && Date.parse(item.start_at) <= now.getTime(),
  };
}
