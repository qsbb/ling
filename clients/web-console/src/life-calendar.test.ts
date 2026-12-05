import { describe, expect, it } from 'vitest';
import { calendarCells, calendarText } from './components/LifeCalendar';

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
