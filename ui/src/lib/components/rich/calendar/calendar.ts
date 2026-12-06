/** Model of the Rich `calendar` block: rows, categories, yearly occurrences and the month grid. */
import { browserTimeRangeLocale } from '$lib/time-range';
import { CHART_HUE_TOKENS, type ChartHueToken } from '$lib/rich-chart-colors';

export type Row = Record<string, unknown>;
export type Language = 'cs' | 'en';

export interface CalendarEvent {
  /** Typed key: integer 1 and string "1" stay distinct; actions still map the original row.id. */
  key: string;
  start: string;
  /** Inclusive last day; equals start for one-day events. */
  end: string;
  title: string;
  category: string;
  detail: string;
  yearly: boolean;
  row: Row;
}

export interface Occurrence {
  key: string;
  event: CalendarEvent;
  start: string;
  end: string;
  /** Years since the original date for a yearly event (0 is the event itself); null otherwise. */
  n: number | null;
}

export interface CalendarCategory {
  value: string;
  label: string;
  color: ChartHueToken;
  anniversary: string;
  count: number;
}

const COPY = {
  cs: {
    calendar: 'Kalendář', month: 'Měsíc', agenda: 'Agenda', today: 'Dnes', previous: 'Předchozí měsíc', next: 'Další měsíc',
    search: 'Hledat událost', add: 'Přidat událost', addHint: 'Klepněte na den nové události.', cancel: 'Zrušit',
    close: 'Zavřít', open: 'Otevřít', filter: 'Kategorie', loading: 'Načítám kalendář…', empty: 'Žádné události',
    noUpcoming: (days: number) => `Žádné události v příštích ${days} dnech.`, more: (count: number) => `+${count} další`,
    anniversary: (n: number) => `${n}. výročí`, since: (date: string) => `od ${date}`,
    events: (count: number) => `${count} ${count === 1 ? 'událost' : count >= 2 && count <= 4 ? 'události' : 'událostí'}`,
    failed: 'Data se nepodařilo vyhodnotit.', unavailable: 'Zdroj není dostupný.', untitled: '(bez názvu)',
  },
  en: {
    calendar: 'Calendar', month: 'Month', agenda: 'Agenda', today: 'Today', previous: 'Previous month', next: 'Next month',
    search: 'Search events', add: 'Add event', addHint: 'Click the day of the new event.', cancel: 'Cancel',
    close: 'Close', open: 'Open', filter: 'Categories', loading: 'Loading calendar…', empty: 'No events',
    noUpcoming: (days: number) => `No events in the next ${days} days.`, more: (count: number) => `+${count} more`,
    anniversary: (n: number) => `${n}${ordinalSuffix(n)} anniversary`, since: (date: string) => `since ${date}`,
    events: (count: number) => `${count} ${count === 1 ? 'event' : 'events'}`,
    failed: 'Data evaluation failed.', unavailable: 'Source unavailable.', untitled: '(untitled)',
  },
} as const;
export type Copy = (typeof COPY)[Language];

function ordinalSuffix(n: number): string {
  const tens = n % 100;
  if (tens >= 11 && tens <= 13) return 'th';
  return ['th', 'st', 'nd', 'rd'][n % 10] ?? 'th';
}

export function calendarCopy(language: Language | undefined): Copy {
  return COPY[language ?? browserTimeRangeLocale()];
}

const text = (value: unknown): string =>
  typeof value === 'string' ? value : typeof value === 'number' ? String(value) : '';
const ISO_DAY = /^\d{4}-\d{2}-\d{2}$/;

/** Days as UTC midnight milliseconds, so arithmetic never crosses a DST change. */
function toTime(day: string): number {
  // setUTCFullYear, unlike Date.UTC, keeps years 0–99 as written.
  return new Date(0).setUTCFullYear(Number(day.slice(0, 4)), Number(day.slice(5, 7)) - 1, Number(day.slice(8, 10)));
}
function fromTime(time: number): string {
  return new Date(time).toISOString().slice(0, 10);
}
export function addDays(day: string, days: number): string {
  return fromTime(toTime(day) + days * 86_400_000);
}
function dayDiff(from: string, to: string): number {
  return Math.round((toTime(to) - toTime(from)) / 86_400_000);
}
const isLeap = (year: number) => (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0;

export function rowsOf(value: unknown): Row[] {
  return Array.isArray(value) ? value.filter((row): row is Row => !!row && typeof row === 'object' && !Array.isArray(row)) : [];
}

/** Rows as events; rows without an id or a valid date are dropped (the server validates them). */
export function toEvents(rows: Row[], defaultRepeat: unknown, copy: Copy): CalendarEvent[] {
  const events: CalendarEvent[] = [];
  for (const row of rows) {
    const raw = text(row.id);
    const start = text(row.date);
    if (!raw || !ISO_DAY.test(start)) continue;
    const end = ISO_DAY.test(text(row.end)) && text(row.end) >= start ? text(row.end) : start;
    const repeat = row.repeat === 'yearly' || row.repeat === 'none' ? row.repeat : defaultRepeat;
    events.push({
      key: `${typeof row.id === 'number' ? 'n' : 's'}:${raw}`, start, end,
      title: text(row.title).trim() || copy.untitled, category: text(row.category), detail: text(row.detail),
      yearly: repeat === 'yearly', row,
    });
  }
  return events;
}

/** The day a yearly event falls on in `year`: February 29 is February 28 in other years. */
export function yearlyDay(start: string, year: number): string {
  const monthDay = start.slice(5);
  const shifted = monthDay === '02-29' && !isLeap(year) ? '02-28' : monthDay;
  return `${String(year).padStart(4, '0')}-${shifted}`;
}

/** An occurrence is its event and start day, encoded so no id can imitate another pair. */
const occurrenceKey = (event: CalendarEvent, start: string) => JSON.stringify([event.key, start]);

/** Occurrences overlapping the inclusive range [from, to], ordered by start, then title. */
export function occurrences(events: CalendarEvent[], from: string, to: string): Occurrence[] {
  const found: Occurrence[] = [];
  const firstYear = Number(from.slice(0, 4)) - 1;
  const lastYear = Number(to.slice(0, 4));
  for (const event of events) {
    if (!event.yearly) {
      if (event.end >= from && event.start <= to) found.push({ key: occurrenceKey(event, event.start), event, start: event.start, end: event.end, n: null });
      continue;
    }
    const length = dayDiff(event.start, event.end);
    const origin = Number(event.start.slice(0, 4));
    for (let year = Math.max(firstYear, origin); year <= lastYear; year++) {
      const start = yearlyDay(event.start, year);
      const end = addDays(start, length);
      if (end >= from && start <= to) found.push({ key: occurrenceKey(event, start), event, start, end, n: year - origin });
    }
  }
  return found.sort((a, b) => a.start.localeCompare(b.start) || a.event.title.localeCompare(b.event.title));
}

/** The anniversary label of an occurrence, or '' for a one-off event or the original date. */
export function anniversaryLabel(occurrence: Occurrence, category: CalendarCategory | undefined, copy: Copy): string {
  if (!occurrence.n) return '';
  return category?.anniversary ? category.anniversary.replaceAll('{n}', String(occurrence.n)) : copy.anniversary(occurrence.n);
}

const AUTO_HUES: ChartHueToken[] = ['blue', 'orange', 'teal', 'violet', 'rose', 'green', 'amber', 'cyan', 'pink', 'indigo', 'lime', 'red'];
const isHue = (value: unknown): value is ChartHueToken =>
  typeof value === 'string' && (CHART_HUE_TOKENS as readonly string[]).includes(value);

/** Declared categories first, then undeclared ones the rows use; events without one count under ''. */
export function calendarCategories(declared: unknown, events: CalendarEvent[]): CalendarCategory[] {
  const spec = declared && typeof declared === 'object' && !Array.isArray(declared) ? declared as Record<string, unknown> : {};
  const counts = new Map<string, number>();
  for (const event of events) counts.set(event.category, (counts.get(event.category) ?? 0) + 1);
  const entries: { value: string; label: string; color: ChartHueToken | null; anniversary: string }[] = [];
  for (const [value, raw] of Object.entries(spec)) {
    const entry = raw && typeof raw === 'object' ? raw as Record<string, unknown> : {};
    entries.push({ value, label: text(entry.label) || value, color: isHue(entry.color) ? entry.color : null, anniversary: text(entry.anniversary) });
  }
  for (const value of counts.keys()) {
    if (value && !Object.hasOwn(spec, value)) entries.push({ value, label: value, color: null, anniversary: '' });
  }
  const used = new Set(entries.map(entry => entry.color));
  const free = AUTO_HUES.filter(hue => !used.has(hue));
  const pool = free.length ? free : AUTO_HUES;
  let next = 0;
  return entries.map(entry => ({ ...entry, color: entry.color ?? pool[next++ % pool.length], count: counts.get(entry.value) ?? 0 }));
}

/** Lower case without diacritics, for accent-insensitive search. */
function fold(value: string): string {
  return value.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();
}

/** Events of shown categories whose title, detail or category label contain every word of the query. */
export function filterEvents(
  events: CalendarEvent[], categories: CalendarCategory[], hidden: ReadonlySet<string>, query: string,
): CalendarEvent[] {
  const words = fold(query).split(/\s+/).filter(Boolean);
  const labels = new Map(categories.map(category => [category.value, category.label]));
  return events.filter(event => !hidden.has(event.category) && (!words.length || words.every(word =>
    fold(`${event.title} ${event.detail} ${labels.get(event.category) ?? event.category}`).includes(word))));
}

/** First day of the month containing `day`. */
export function monthOf(day: string): string {
  return `${day.slice(0, 7)}-01`;
}

/** First day of the month `delta` months from `month`. */
export function shiftMonth(month: string, delta: number): string {
  const index = Number(month.slice(0, 4)) * 12 + Number(month.slice(5, 7)) - 1 + delta;
  return `${String(Math.floor(index / 12)).padStart(4, '0')}-${String((index % 12) + 1).padStart(2, '0')}-01`;
}

/** Whole weeks covering the month, each seven ISO days starting on the week start. */
export function monthWeeks(month: string, weekStart: 'monday' | 'sunday'): string[][] {
  const first = toTime(month);
  const weekday = new Date(first).getUTCDay();
  const offset = weekStart === 'monday' ? (weekday + 6) % 7 : weekday;
  let day = addDays(month, -offset);
  const next = shiftMonth(month, 1);
  const weeks: string[][] = [];
  while (day < next) {
    const week: string[] = [];
    for (let index = 0; index < 7; index++) { week.push(day); day = addDays(day, 1); }
    weeks.push(week);
  }
  return weeks;
}

/** Today's ISO day in a time zone. */
export function todayIn(timeZone: string, now = new Date()): string {
  try {
    return new Intl.DateTimeFormat('en-CA', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' }).format(now);
  } catch {
    return new Intl.DateTimeFormat('en-CA', { year: 'numeric', month: '2-digit', day: '2-digit' }).format(now);
  }
}

const locale = (language: Language) => (language === 'cs' ? 'cs-CZ' : 'en-GB');

export function formatDay(day: string, language: Language, options: Intl.DateTimeFormatOptions = { day: 'numeric', month: 'numeric', year: 'numeric' }): string {
  return new Intl.DateTimeFormat(locale(language), { ...options, timeZone: 'UTC' }).format(new Date(toTime(day)));
}

export function formatRange(start: string, end: string, language: Language): string {
  return start === end ? formatDay(start, language) : `${formatDay(start, language)} – ${formatDay(end, language)}`;
}

export function monthTitle(month: string, language: Language): string {
  return formatDay(month, language, { month: 'long', year: 'numeric' });
}

export function weekdayNames(weekStart: 'monday' | 'sunday', language: Language): string[] {
  // 2024-01-01 was a Monday.
  const first = weekStart === 'monday' ? '2024-01-01' : '2023-12-31';
  return Array.from({ length: 7 }, (_, index) => formatDay(addDays(first, index), language, { weekday: 'short' }));
}
