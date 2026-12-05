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
