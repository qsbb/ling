import { describe, expect, it } from 'vitest';
import { calendarCells, calendarText } from './components/LifeCalendar';
import { calendarDay, entryTime } from './life/calendarModel';
import type { CalendarEntry, LifeCalendar } from './life-calendar-types';

describe('calendar local date labels', () => {
  it('turns relative date into one explicit date even at month end', () => {
    expect(calendarText('后天逛商场', '2026-12-31')).toEqual({
      title: '逛商场', date_start: '2027-01-02', date_end: '2027-01-02',
    });
    expect(calendarText('下个月买书', '2028-01-31')).toEqual({
      title: '买书', date_start: '2028-02-01', date_end: '2028-02-29',
    });
    expect(calendarText('2026-02-31 错误', '2026-01-01')).toBeNull();
  });

  it('generates a Monday-start month without local timezone arithmetic', () => {
    const month = calendarCells('2026-12');
    expect(month.slice(0, 3)).toEqual([null, '2026-12-01', '2026-12-02']);
    expect(month.at(-1)).toBe('2026-12-31');
  });
});

describe('常规安排按显示时区落到当地日期', () => {
  const zone = 'Asia/Shanghai';
  const shift: CalendarEntry = {
    id:'shift', kind:'weekly', title:'夜班', schedule_id:'shop', state:'active', revision:1, timezone:zone,
    date_start:'2027-03-31', date_end:'2027-04-01', display_dates:['2027-03-31', '2027-04-01'],
    start_at:'2027-03-31T20:00:00+08:00', end_at:'2027-04-01T06:00:00+08:00',
    start_minute:1200, end_minute:360, weekday:null, occurrence_day:'2027-03-31',
    overridden:false, conflict:false, selected_day:null, duration_minutes:null,
  };
  const month: LifeCalendar = {
    month:'2027-03-01', display_today:'2027-03-31', actor_today:'2027-03-31', display_timezone:zone,
    actor_timezone:zone, entries:[shift], rules:[], plan_states:{}, skipped:{},
  };

  it('单日意向的分钟数始终表示计划时长，不呈现虚构的执行时刻', () => {
    const item: CalendarEntry = {...shift, kind:'intent', start_at:null, end_at:null, duration_minutes:35,
      date_start:'2026-01-01', date_end:'2026-01-01'};
    expect(entryTime(item, item.date_start, zone)).toBe('计划 35 分钟');
    expect(entryTime({...item, duration_minutes:null}, item.date_start, zone)).toBe('');
  });

  it('跨夜前后不截成两次，另一个时区按当地时刻显示', () => {
    expect(entryTime(shift, '2027-03-31', zone)).toBe('20:00–次日 06:00');
    expect(entryTime(shift, '2027-04-01', zone)).toBe('前一天 20:00–06:00');
    expect(entryTime(shift, '2027-03-31', 'UTC')).toBe('12:00–22:00');
  });

  it('月末读到次月提前准备的班次，跨月夜班只出现一次，未写准备时长不推断', () => {
    const late = {...shift, preparation_minutes:30};
    const early = {...shift, id:'early', title:'凌晨换班', start_at:'2027-04-01T00:10:00+08:00', preparation_minutes:20};
    const following = {...month, month:'2027-04-01', entries:[late, early]};
    expect(calendarDay('2027-03-31', month).preparations).toHaveLength(0);
    expect(calendarDay('2027-03-31', {...month, entries:[late]}, following).preparations).toEqual([
      {title:'夜班', prepare:'2027-03-31T11:30:00.000Z', start:late.start_at},
      {title:'凌晨换班', prepare:'2027-03-31T15:50:00.000Z', start:early.start_at},
    ]);
  });
});
