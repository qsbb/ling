import type { CalendarAdjustment, CalendarEntry, CalendarSchedule, CalendarSlot, ScheduleCommand } from '../life-calendar-types';
import { ADJUSTMENTS, cycleDays, readTimes, uuid, weekday } from './calendarModel';

export type ScheduleEdit =
  | { action: 'save'; schedule?: CalendarSchedule }
  | { action: 'cancel'; schedule: CalendarSchedule }
  | { action: 'adjust'; schedule: CalendarSchedule; entry?: CalendarEntry }
  | { action: 'restore'; schedule: CalendarSchedule; adjustment: CalendarAdjustment };

export function field(form: FormData, name: string) {
  return String(form.get(name) ?? '').trim();
}

function scheduleFields(form: FormData): NonNullable<ScheduleCommand['schedule']> {
  const get = (name: string) => field(form, name);
  const title = get('title');
  if (!title) throw new Error('请填写常规安排名称。');
  const mode = get('mode');
  const week_start = mode === 'term' ? get('week_start') : null;
  const cycle_start = mode === 'cycle' ? get('cycle_start') : null;
  const cycle_length = cycle_start ? Number(get('cycle_length')) : null;
  if (week_start && weekday(week_start) !== 0) throw new Error('请用第一教学周的周一作为起点。');
  const slots = form.getAll('slot').map((key, i): CalendarSlot => {
    const id = String(key);
    const value = (name: string) => get(id + '.' + name);
    const weekdays = cycle_start ? [] : form.getAll(id + '.days').map(Number);
    if (!cycle_start && !weekdays.length) throw new Error(`请为时段 ${i + 1} 选择星期。`);
    const week_from = week_start && value('from') ? Number(value('from')) : null;
    const week_to = week_start && value('to') ? Number(value('to')) : null;
    if (week_from && week_to && week_from > week_to) throw new Error(`时段 ${i + 1} 的结束周不能早于起始周。`);
    return {
      id, title: value('title') || title, ...readTimes(value('start'), value('end')),
      weekdays, cycle_days: cycle_length ? cycleDays(value('cycle'), cycle_length) : [],
      parity: week_start ? value('parity') as CalendarSlot['parity'] : 'all',
      week_from, week_to, location: value('location') || null, preparation_minutes: Number(value('preparation')),
    };
  });
  return {
    title, category: get('category') as CalendarSchedule['category'], timezone: get('timezone'),
    date_start: get('date_start'), date_end: get('date_end'), source: get('source'),
    week_start, cycle_start, cycle_length, slots,
  };
}

function adjustmentFields(form: FormData, entry?: CalendarEntry): NonNullable<ScheduleCommand['adjustment']> {
  const get = (name: string) => field(form, name);
  const action = get('adjust') as CalendarAdjustment['action'];
  const source = get('source');
  if (!source) throw new Error('请填入这次调整的依据。');
  const date_start = get('date_start');
  const item: NonNullable<ScheduleCommand['adjustment']> = {
    action, source, date_start, date_end: get('date_end') || date_start,
    scope: action === 'leave' ? 'personal' : get('scope') as CalendarAdjustment['scope'],
  };
  if (get('notice_id')) item.notice_id = get('notice_id');
  if (get('slot_id')) item.slot_id = get('slot_id');
  if (entry && (action === 'skip' || action === 'override')) item.occurrence_id = entry.id;
  if (action === 'move' || action === 'borrow') {
    item.target_day = get('target_day');
    if (item.target_day === date_start) throw new Error('原日期和目标日期须不同。');
    item.replace_target = form.has('replace_target');
    if (form.has('exchange')) item.exchange = true;
  }
  if (form.has('pause_cycle')) item.pause_cycle = true;
  if (form.has('start')) Object.assign(item, readTimes(get('start'), get('end')));
  if (form.has('title')) {
    item.title = get('title');
    if (!item.title) throw new Error('请填写本次安排的名称。');
  }
  if (form.has('location') && (get('location') || action !== 'add')) item.location = get('location');
  if (form.has('preparation')) item.preparation_minutes = Number(get('preparation'));
  if (action === 'override' && !item.title && !form.has('location') && !form.has('start') && !form.has('preparation')) {
    throw new Error('请选择要改的名称、时间、地点或准备时长。');
  }
  return item;
}

export function buildScheduleCommand(task: ScheduleEdit, form: FormData): ScheduleCommand {
  const body: ScheduleCommand = { request_key: uuid(), action: task.action };
  if (task.schedule) {
    body.schedule_id = task.schedule.id;
    body.revision = task.schedule.revision;
  }
  if (task.action === 'save') body.schedule = scheduleFields(form);
  if (task.action === 'adjust') body.adjustment = adjustmentFields(form, task.entry);
  if (task.action === 'restore') body.adjustment_id = task.adjustment.id;
  return body;
}

export function adjustmentTitle(task: ScheduleEdit) {
  if (task.action === 'save') return task.schedule ? '编辑常规安排' : '新增常规安排';
  if (task.action === 'cancel') return '停用常规安排';
  if (task.action === 'restore') return task.adjustment.exchange ? '撤销两日互换' : '撤销' + ADJUSTMENTS[task.adjustment.action];
  return task.entry ? '调整这一次' : '调整班表或课表';
}
