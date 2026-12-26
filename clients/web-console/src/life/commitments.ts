
import type { PersonalCommitment } from '../types';
import { practiceLocalMinute } from '../privatePractice';
import { formatFullDayTimeInZone } from './timelineModel';

export function commitmentKind(minutes: unknown) {
  if (minutes === 0) return '仅提醒';
  if (typeof minutes === 'number' && Number.isSafeInteger(minutes) && minutes > 0) return `预留 ${minutes} 分钟`;
  return '约定时长未记录';
}

export function commitmentStateLabel(value: unknown): string {
  switch (value) {
    case 'active': return '已安排';
    case 'delivered': return '提醒已送达';
    case 'missed': return '提醒未送达';
    case 'undeliverable': return '提醒无法送达';
    case 'uncertain': return '提醒送达待核实';
    case 'cancelled': return '已取消';
    default: return '状态待核实';
  }
}

export function commitmentStatus(item: { state: unknown; duration_minutes?: unknown; delivery_state?: unknown }) {
  const sent = item.delivery_state === 'sent';
  if (item.state === 'delivered') {
    const label = sent ? '提醒已发出' : '提醒已送达';
    return label + (item.duration_minutes === 0 ? '' : '，履约待核实');
  }
  if (item.state === 'cancelled') {
    if (sent || item.delivery_state === 'delivered') return sent ? '已取消，原提醒已发出' : '已取消，原提醒已送达';
    if (item.delivery_state === 'uncertain') return '已取消，原提醒送达待核实';
  }
  return commitmentStateLabel(item.state);
}

export function commitmentZone(zone: string | null | undefined): string | null {
  if (!zone) return null;
  try {
    new Intl.DateTimeFormat('zh-CN', {timeZone: zone});
    return zone;
  } catch { return null; }
}

/** 提醒送达后，仍在预留的时段可以单独取消。 */
export function canCancelCommitment(item: PersonalCommitment, now: number) {
  if (item.state === 'active') return true;
  if (!['delivered', 'missed', 'undeliverable', 'uncertain'].includes(item.state)) return false;
  const duration = item.duration_minutes;
  return !!duration && duration > 0 && Date.parse(item.due_at) + duration * 60_000 > now;
}

export function newCommitmentTime(item: PersonalCommitment, wall: string, now = Date.now()) {
  const zone = commitmentZone(item.timezone);
  if (!zone) throw new Error('原时区无法识别，请先核对约定。');
  const next = practiceLocalMinute(wall, zone);
  if (next.epoch <= now) throw new Error('请选择未来的时间。');
  if (formatFullDayTimeInZone(item.due_at, zone).replace(' ', 'T') === wall) throw new Error('请改到其他时间。');
  return next.iso;
}
