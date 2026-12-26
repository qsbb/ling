import type { CalendarAdjustment, CalendarEntry, CalendarSlot, CalendarWrite, LifeCalendar } from '../life-calendar-types';
import { formatFullDayTimeInZone } from './timelineModel';

export const WEEKDAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const DAY = 86_400_000; // Arithmetic on ISO date labels, never on local timestamps.

function isoDate(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

export function calendarCells(month: string): Array<string | null> {
  const [year, m] = month.split('-').map(Number) as [number, number];
  const first = Date.UTC(year, m - 1, 1);
  const next = Date.UTC(year, m, 1);
  const offset = (new Date(first).getUTCDay() + 6) % 7;
  return [...Array<null>(offset).fill(null), ...Array.from({ length: (next - first) / DAY }, (_, i) => isoDate(first + i * DAY))];
}

export function calendarText(text: string, today: string): Pick<CalendarWrite, 'title' | 'date_start' | 'date_end'> | null {
  const match = /^(下个月|今天|明天|后天|\d{4}-\d{2}-\d{2})\s*(.+)$/u.exec(text.trim());
  if (!match?.[1] || !match[2]?.trim()) return null;
  const title = match[2].trim();
  const day = Date.parse(today + 'T00:00:00Z');
  if (match[1] === '下个月') {
    const [year, month] = today.split('-').map(Number) as [number, number];
    return { title, date_start: isoDate(Date.UTC(year, month, 1)), date_end: isoDate(Date.UTC(year, month + 1, 0)) };
  }
  const offset: Record<string, number> = { 今天: 0, 明天: 1, 后天: 2 };
  const date = offset[match[1]] === undefined ? match[1] : isoDate(day + DAY * offset[match[1]]!);
  const value = Date.parse(date + 'T00:00:00Z');
  return Number.isFinite(value) && isoDate(value) === date ? { title, date_start: date, date_end: date } : null;
}

export function moveMonth(month: string, by: number): string {
  const [year, m] = month.split('-').map(Number) as [number, number];
  return isoDate(Date.UTC(year, m - 1 + by, 1)).slice(0, 7);
}

export function uuid(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6]! & 15) | 64;
  bytes[8] = (bytes[8]! & 63) | 128;
  const h = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
  return [h.slice(0, 8), h.slice(8, 12), h.slice(12, 16), h.slice(16, 20), h.slice(20)].join('-');
}

export function clock(value: number | null): string {
  return value === null ? '' : Math.floor(value / 60).toString().padStart(2, '0') + ':' + (value % 60).toString().padStart(2, '0');
}

export function minute(value: string): number {
  const [h, m] = value.split(':').map(Number) as [number, number];
  return h * 60 + m;
}

export const ADJUSTMENTS: Record<CalendarAdjustment['action'], string> = {
  holiday: '假期或统一调休', leave: '已获准的请假或补休', skip: '跳过本次',
  override: '修改本次安排', move: '调到别日', borrow: '按另一天的课表或班表', add: '临时增加',
};

export function weekday(day: string): number {
  return (new Date(day + 'T00:00:00Z').getUTCDay() + 6) % 7;
}

export function firstMonday(day: string): string {
  return isoDate(Date.parse(day + 'T00:00:00Z') - weekday(day) * DAY);
}

export function rangeLabel(start: string, end: string): string {
  return start === end ? start : `${start} 至 ${end}`;
}

export function times(start: number, end: number): string {
  return `${clock(start)}–${end < start ? '次日 ' : ''}${clock(end)}`;
}

/** 以显示时区标注整次班的起止，跨午夜的后半段仍能看出从哪天开始。 */
export function entryTime(entry: CalendarEntry, day: string, timezone: string): string {
  if (!entry.start_at || !entry.end_at) {
    return entry.duration_minutes ? `计划 ${entry.duration_minutes} 分钟` : '';
  }
  const start = formatFullDayTimeInZone(entry.start_at, timezone);
  const end = formatFullDayTimeInZone(entry.end_at, timezone);
  const from = start.slice(0, 10) < day ? '前一天 ' + start.slice(-5) : start.slice(-5);
  const to = end.slice(0, 10) > day
    ? end.endsWith('00:00') ? '24:00' : '次日 ' + end.slice(-5)
    : end.slice(-5);
  return from + '–' + to;
}

export function slotLabel(slot: CalendarSlot): string {
  const days = slot.cycle_days.length
    ? `周期第 ${slot.cycle_days.join('、')} 天`
    : slot.weekdays.map(day => WEEKDAYS[day]).join('、');
  const weeks = slot.week_from && slot.week_to ? `第 ${rangeLabel(String(slot.week_from), String(slot.week_to))} 周`
    : slot.week_from ? `第 ${slot.week_from} 周起` : slot.week_to ? `到第 ${slot.week_to} 周` : '';
  return [
    days, weeks, {odd: '单周', even: '双周', all: ''}[slot.parity],
    times(slot.start_minute, slot.end_minute), slot.location,
    slot.preparation_minutes && `提前 ${slot.preparation_minutes} 分钟准备`,
  ].filter(Boolean).join(' · ');
}

export function adjustmentLabel(item: Omit<CalendarAdjustment, 'id' | 'schedule_id'>): string {
  const period = rangeLabel(item.date_start, item.date_end);
  const day = item.target_day ? `${item.date_start} ${item.exchange ? '↔' : '→'} ${item.target_day}` : period;
  const hours = item.start_minute != null && item.end_minute != null ? times(item.start_minute, item.end_minute) : '';
  return [item.exchange ? '两日互换' : ADJUSTMENTS[item.action], day, hours, item.title, item.location === '' ? '移除地点' : item.location,
    item.pause_cycle && '暂停计数', item.replace_target && '替换目标日的常规时段',
    item.preparation_minutes ? `提前 ${item.preparation_minutes} 分钟准备`
      : item.preparation_minutes === 0 && item.action !== 'add' ? '取消提前准备' : '',
    item.source, item.notice_id && '通知 ' + item.notice_id,
  ].filter(Boolean).join(' · ');
}

export function cycleDays(value: string, length: number): number[] {
  const days = value.trim().split(/[\s,，、]+/u).map(part => /^\d+$/.test(part) ? Number(part) : 0);
  if (days.some(day => day < 1 || day > length || !Number.isSafeInteger(day))) {
    throw new Error(`请填写周期内第 1 到第 ${length} 天的序号，多天用逗号分隔。`);
  }
  return Array.from(new Set(days)).sort((a, b) => a - b);
}

export function readTimes(start: string, end: string) {
  const start_minute = minute(start);
  const end_minute = end === '00:00' ? 1440 : minute(end);
  if (!Number.isFinite(start_minute) || !Number.isFinite(end_minute) || start_minute === end_minute) {
    throw new Error('请核对起止时刻，开始和结束不能相同。');
  }
  return {start_minute, end_minute};
}


export interface CalendarDay {
  day: string;
  notes: string[];
  preparations: { title: string; prepare: string; start: string }[];
}

export function calendarDay(day: string, data: LifeCalendar | null, following?: LifeCalendar): CalendarDay {
  const notes = data?.day_notes?.[day] ?? [];
  if (!data) return {day, notes, preparations: []};
  const preparations: CalendarDay['preparations'] = [];
  const entries = [...data.entries, ...(following?.entries ?? [])];
  const seen = new Set<string>();
  for (const item of entries) {
    if (!item.preparation_minutes || !item.start_at || !item.schedule_id) continue;
    const time = Date.parse(item.start_at) - item.preparation_minutes * 60_000;
    const key = item.id + item.start_at;
    if (!Number.isFinite(time) || seen.has(key)) continue;
    const prepare = new Date(time).toISOString();
    if (!formatFullDayTimeInZone(prepare, data.display_timezone).startsWith(day)) continue;
    seen.add(key);
    preparations.push({title:item.title, prepare, start:item.start_at});
  }
  preparations.sort((a, b) => a.prepare.localeCompare(b.prepare));
  return {day, notes, preparations};
}
