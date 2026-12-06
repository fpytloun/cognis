import { describe, expect, it } from 'vitest';
import {
  anniversaryLabel, calendarCategories, calendarCopy, filterEvents, monthWeeks, occurrences, shiftMonth, toEvents, todayIn,
} from './calendar';

const cs = calendarCopy('cs');
const en = calendarCopy('en');

describe('calendar events', () => {
  it('keeps integer and string ids apart, drops invalid rows and applies the block repeat', () => {
    const events = toEvents([
      { id: 1, date: '1950-03-14', title: 'Jan' },
      { id: '1', date: '2026-07-01', end: '2026-07-03', title: 'Trip', repeat: 'none' },
      { id: 2, date: '1950', title: 'Partial' },
      { date: '2026-01-01', title: 'No id' },
    ], 'yearly', cs);
    expect(events.map(event => [event.key, event.yearly, event.end])).toEqual([
      ['n:1', true, '1950-03-14'],
      ['s:1', false, '2026-07-03'],
    ]);
  });

  it('numbers yearly occurrences and never shows them before the original date', () => {
    const [birth] = toEvents([{ id: 'b', date: '1950-03-14', title: 'Jan', category: 'birth' }], 'yearly', cs);
    const categories = calendarCategories({ birth: { label: 'Narozeniny', anniversary: '{n}. narozeniny' } }, [birth]);
    const [march] = occurrences([birth], '2025-03-01', '2025-03-31');
    expect(march.start).toBe('2025-03-14');
    expect(anniversaryLabel(march, categories[0], cs)).toBe('75. narozeniny');
    expect(occurrences([birth], '1949-01-01', '1949-12-31')).toEqual([]);
    const [original] = occurrences([birth], '1950-03-01', '1950-03-31');
    expect(original.n).toBe(0);
    expect(anniversaryLabel(original, categories[0], cs)).toBe('');
  });

  it('places February 29 on February 28 outside leap years', () => {
    const [leap] = toEvents([{ id: 1, date: '2000-02-29', title: 'Leap', repeat: 'yearly' }], null, en);
    expect(occurrences([leap], '2001-02-01', '2001-03-31').map(item => [item.start, item.n])).toEqual([['2001-02-28', 1]]);
    expect(occurrences([leap], '2004-02-01', '2004-03-31').map(item => item.start)).toEqual(['2004-02-29']);
    expect(anniversaryLabel(occurrences([leap], '2021-02-01', '2021-02-28')[0], undefined, en)).toBe('21st anniversary');
  });

  it('includes multi-day events overlapping the range, also across the new year', () => {
    const events = toEvents([
      { id: 1, date: '2025-12-30', end: '2026-01-02', title: 'New year', repeat: 'yearly' },
      { id: 2, date: '2026-02-27', end: '2026-03-02', title: 'Trip' },
    ], null, en);
    expect(occurrences(events, '2026-01-01', '2026-01-31').map(item => [item.start, item.end, item.n]))
      .toEqual([['2025-12-30', '2026-01-02', 0]]);
    expect(occurrences(events, '2026-03-01', '2026-03-31').map(item => item.event.title)).toEqual(['Trip']);
  });

  it('keeps years below 100 as written', () => {
    const [old] = toEvents([{ id: 1, date: '0050-06-01', title: 'Old', repeat: 'yearly' }], null, en);
    expect(occurrences([old], '0051-06-01', '0051-06-30').map(item => [item.start, item.n])).toEqual([['0051-06-01', 1]]);
  });

  it('gives every occurrence of distinct ids a distinct key', () => {
    const events = toEvents([
      { id: 'booking', date: '2020-03-10', title: 'Yearly', repeat: 'yearly' },
      { id: 'booking@2026', date: '2026-03-10', title: 'Once' },
      { id: 'booking@2026-03-10', date: '2026-03-10', title: 'Once more' },
    ], null, en);
    const keys = occurrences(events, '2026-03-01', '2026-03-31').map(item => item.key);
    expect(keys).toHaveLength(3);
    expect(new Set(keys).size).toBe(3);
  });
});

describe('calendar categories and filters', () => {
  it('gives undeclared categories distinct automatic hues and filters by category and accent-free search', () => {
    const events = toEvents([
      { id: 1, date: '2026-01-01', title: 'Třebíč', category: 'a' },
      { id: 2, date: '2026-01-02', title: 'Brno', category: 'b' },
    ], null, cs);
    const categories = calendarCategories({ a: { label: 'A', color: 'blue' } }, events);
    expect(categories.map(category => [category.value, category.color])).toEqual([['a', 'blue'], ['b', 'orange']]);
    expect(filterEvents(events, categories, new Set(), 'trebic').map(event => event.title)).toEqual(['Třebíč']);
    expect(filterEvents(events, categories, new Set(['a']), '').map(event => event.title)).toEqual(['Brno']);
  });
});

describe('month grid', () => {
  it('covers the month in whole weeks from the week start', () => {
    const monday = monthWeeks('2026-03-01', 'monday');
    expect(monday[0][0]).toBe('2026-02-23');
    expect(monday.at(-1)?.at(-1)).toBe('2026-04-05');
    const sunday = monthWeeks('2026-03-01', 'sunday');
    expect(sunday[0][0]).toBe('2026-03-01');
    expect(sunday.length).toBe(5);
  });

  it('shifts months across years', () => {
    expect(shiftMonth('2026-01-01', -1)).toBe('2025-12-01');
    expect(shiftMonth('2026-12-01', 1)).toBe('2027-01-01');
  });

  it('reads today in the document time zone', () => {
    const instant = new Date('2026-03-01T23:30:00Z');
    expect(todayIn('Europe/Prague', instant)).toBe('2026-03-02');
    expect(todayIn('UTC', instant)).toBe('2026-03-01');
  });
});
