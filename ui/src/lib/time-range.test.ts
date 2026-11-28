import { describe, expect, it } from 'vitest';
import { calendarWeeks, parseRangeValue, shiftDateRange } from './time-range';
import { datePresetLabel } from './components/rich/date-presets';

describe('time range helpers', () => {
  it('shifts calendar ranges by their unit and rolling ranges by their length', () => {
    // "This month" so far steps to the whole previous month; whole months step by months.
    expect(shiftDateRange('2026-11-01', '2026-11-17', -1, 'month')).toEqual(['2026-10-01', '2026-10-31']);
    expect(shiftDateRange('2026-03-01', '2026-03-31', -1, 'month')).toEqual(['2026-02-01', '2026-02-28']);
    expect(shiftDateRange('2026-01-01', '2026-12-31', 1, 'month')).toEqual(['2027-01-01', '2027-12-31']);
    // "This week" so far (Mon–Wed) steps to the whole previous week.
    expect(shiftDateRange('2026-11-16', '2026-11-18', -1, 'week')).toEqual(['2026-11-09', '2026-11-15']);
    // Rolling ranges keep their length, also when they happen to start on the first.
    expect(shiftDateRange('2026-11-10', '2026-11-16', -1)).toEqual(['2026-11-03', '2026-11-09']);
    expect(shiftDateRange('2026-11-01', '2026-11-07', -1)).toEqual(['2026-10-25', '2026-10-31']);
    expect(shiftDateRange('2026-11-01', '2026-11-01', -1)).toEqual(['2026-10-31', '2026-10-31']);
  });

  it('accepts only real dates and, when asked, local times', () => {
    expect(parseRangeValue(' 2026-02-28 ', false)).toBe('2026-02-28');
    expect(parseRangeValue('2026-02-30', false)).toBeNull();
    expect(parseRangeValue('2026-02-28 07:30', true)).toBe('2026-02-28T07:30');
    expect(parseRangeValue('2026-02-28 24:00', true)).toBeNull();
    expect(parseRangeValue('2026-02-28 07:30', false)).toBeNull();
  });

  it('lays out Monday-first weeks', () => {
    const weeks = calendarWeeks('2026-11-17');
    expect(weeks[0][0]).toEqual({ date: '2026-10-26', day: 26, inMonth: false });
    expect(weeks[0][6]).toEqual({ date: '2026-11-01', day: 1, inMonth: true });
  });

  it('labels presets in Czech with the right plural', () => {
    expect(datePresetLabel('last_365_days', 'cs')).toBe('Posledních 365 dní');
    expect(datePresetLabel('last_3_days', 'cs')).toBe('Poslední 3 dny');
    expect(datePresetLabel('last_12_days', 'cs')).toBe('Posledních 12 dní');
    expect(datePresetLabel('this_month', 'cs')).toBe('Tento měsíc');
    expect(datePresetLabel('this_month')).toBe('This month');
  });
});
