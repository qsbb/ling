export type CalendarKind = 'intent' | 'appointment' | 'weekly';

export interface CalendarEntry {
  id: string;
  kind: CalendarKind;
  title: string;
  state: string;
  revision: number;
  timezone: string;
  date_start: string;
  date_end: string;
  display_dates: string[];
  start_at: string | null;
  end_at: string | null;
  start_minute: number | null;
  end_minute: number | null;
  weekday: number | null;
  occurrence_day: string | null;
  overridden: boolean;
  conflict: boolean;
  selected_day: string | null;
  duration_minutes: number | null;
  schedule_id?: string | null;
  slot_id?: string | null;
  origin_day?: string | null;
  adjustment_ids?: string[];
  location?: string | null;
  preparation_minutes?: number;
  teaching_week?: number | null;
  explanation?: string | null;
}

export interface LifeCalendar {
  month: string;
  display_today: string;
  actor_today: string;
  display_timezone: string;
  actor_timezone: string;
  entries: CalendarEntry[];
  rules: CalendarEntry[];
  plan_states: Record<string, string>;
  skipped: Record<string, string[]>;
  schedules?: CalendarSchedule[];
  adjustments?: CalendarAdjustment[];
  day_notes?: Record<string, string[]>;
}

export interface CalendarWrite {
  kind: CalendarKind;
  title: string;
  date_start: string;
  date_end: string;
  request_key: string;
  start_minute?: number;
  end_minute?: number;
  weekday?: number;
  revision?: number;
  duration_minutes?: number;
}

export interface CalendarSlot {
  id: string;
  title: string;
  start_minute: number;
  end_minute: number;
  weekdays: number[];
  cycle_days: number[];
  parity: 'all' | 'odd' | 'even';
  week_from?: number | null;
  week_to?: number | null;
  location?: string | null;
  preparation_minutes: number;
}

export interface CalendarSchedule {
  id: string;
  revision: number;
  title: string;
  category: 'work' | 'school' | 'other';
  timezone: string;
  date_start: string;
  date_end: string;
  source: string;
  week_start?: string | null;
  cycle_start?: string | null;
  cycle_length?: number | null;
  slots: CalendarSlot[];
}

export interface CalendarAdjustment {
  id: string;
  schedule_id: string;
  action: 'holiday' | 'leave' | 'skip' | 'override' | 'move' | 'borrow' | 'add';
  date_start: string;
  date_end: string;
  source: string;
  scope: 'region' | 'organization' | 'personal';
  occurrence_id?: string | null;
  slot_id?: string | null;
  target_day?: string | null;
  replace_target?: boolean;
  exchange?: boolean;
  start_minute?: number | null;
  end_minute?: number | null;
  title?: string | null;
  location?: string | null;
  preparation_minutes?: number | null;
  pause_cycle?: boolean;
  notice_id?: string | null;
}

export interface ScheduleCommand {
  request_key: string;
  action: 'save' | 'cancel' | 'adjust' | 'restore';
  schedule_id?: string;
  revision?: number;
  schedule?: Omit<CalendarSchedule, 'id' | 'revision'>;
  adjustment?: Omit<CalendarAdjustment, 'id' | 'schedule_id'>;
  adjustment_id?: string;
  preview_token?: string;
}

export interface SchedulePreview {
  replayed: boolean;
  preview_token: string;
  days: {day: string; before: CalendarEntry[]; after: CalendarEntry[]}[];
  truncated: boolean;
  timezone: string;
}

export interface ScheduleReceipt { id: string; revision: number; adjustment_id: string | null; replayed: boolean }
