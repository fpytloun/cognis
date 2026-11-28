/** Calendar helpers and copy for the shared time-range picker. Dates are `YYYY-MM-DD` strings. */

export type TimeRangeLocale = 'cs' | 'en';

const COPY = {
  en: {
    quick: 'Quick ranges', search: 'Search quick ranges', absolute: 'Absolute range', from: 'From', to: 'To',
    apply: 'Apply', previous: 'Previous range', next: 'Next range', previousMonth: 'Previous month',
    nextMonth: 'Next month', anyTime: 'Any time', noMatch: 'No matching range', invalid: 'Enter valid dates with From before To.',
    datePlaceholder: 'YYYY-MM-DD', dateTimePlaceholder: 'YYYY-MM-DD HH:MM', close: 'Close',
  },
  cs: {
    quick: 'Rychlé volby', search: 'Hledat rozsah', absolute: 'Vlastní rozsah', from: 'Od', to: 'Do',
    apply: 'Použít', previous: 'Předchozí období', next: 'Další období', previousMonth: 'Předchozí měsíc',
    nextMonth: 'Další měsíc', anyTime: 'Kdykoli', noMatch: 'Žádný rozsah neodpovídá', invalid: 'Zadejte platná data, Od musí být před Do.',
    datePlaceholder: 'RRRR-MM-DD', dateTimePlaceholder: 'RRRR-MM-DD HH:MM', close: 'Zavřít',
  },
} as const;

export type TimeRangeCopy = (typeof COPY)[TimeRangeLocale];

/** Czech for a Czech browser, English otherwise. */
export function browserTimeRangeLocale(): TimeRangeLocale {
  const language = typeof navigator === 'undefined' ? 'en' : navigator.language ?? 'en';
  return language.toLowerCase().startsWith('cs') ? 'cs' : 'en';
}

export function timeRangeCopy(locale: TimeRangeLocale): TimeRangeCopy {
  return COPY[locale];
}

const DATE = /^(\d{4})-(\d{2})-(\d{2})$/;
const DATE_TIME = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})$/;

/** A valid calendar date or, with `withTime`, a `YYYY-MM-DDTHH:MM` local time; null otherwise. */
export function parseRangeValue(value: string, withTime: boolean): string | null {
  const text = value.trim();
  const timed = DATE_TIME.exec(text);
  if (withTime && timed) {
    const [hours, minutes] = [Number(timed[2]), Number(timed[3])];
    return validDate(timed[1]) && hours < 24 && minutes < 60 ? `${timed[1]}T${timed[2]}:${timed[3]}` : null;
  }
  if (!validDate(text)) return null;
  return text;
}

function validDate(value: string): boolean {
  const match = DATE.exec(value);
  if (!match) return false;
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  return date.toISOString().slice(0, 10) === value;
}

export function addDays(date: string, days: number): string {
  const [year, month, day] = date.slice(0, 10).split('-').map(Number);
  return new Date(Date.UTC(year, month - 1, day + days)).toISOString().slice(0, 10);
}

export function addMonths(date: string, months: number): string {
  const [year, month, day] = date.slice(0, 10).split('-').map(Number);
  const target = new Date(Date.UTC(year, month - 1 + months, 1));
  const last = new Date(Date.UTC(target.getUTCFullYear(), target.getUTCMonth() + 1, 0)).getUTCDate();
  target.setUTCDate(Math.min(day, last));
  return target.toISOString().slice(0, 10);
}

/** How a range steps: by its length, or by whole calendar weeks or months it touches. */
export type ShiftUnit = 'days' | 'week' | 'month';

/** True when an inclusive range covers whole calendar months exactly. */
export function isWholeMonths(from: string, to: string): boolean {
  return from.endsWith('-01') && addDays(to, 1).endsWith('-01');
}

/**
 * The adjacent range for inclusive dates. The caller states the unit from what is selected
 * (a calendar preset such as "this month" steps to the whole previous month); a rolling
 * range keeps its length.
 */
export function shiftDateRange(from: string, to: string, direction: -1 | 1, unit: ShiftUnit = 'days'): [string, string] {
  const end = addDays(to, 1);
  if (unit === 'month') {
    const months = Math.max(1, (Number(end.slice(0, 4)) - Number(from.slice(0, 4))) * 12
      + Number(end.slice(5, 7)) - Number(from.slice(5, 7)) + (end.endsWith('-01') ? 0 : 1));
    const start = addMonths(from, direction * months);
    return [start, addDays(addMonths(start, months), -1)];
  }
  if (unit === 'week') {
    const weeks = Math.max(1, Math.ceil(rangeDays(from, to) / 7));
    const start = addDays(from, direction * 7 * weeks);
    return [start, addDays(start, 7 * weeks - 1)];
  }
  const days = rangeDays(from, to);
  return [addDays(from, direction * days), addDays(to, direction * days)];
}

/** `YYYY-MM-DD` of today in the browser's time zone. */
export function localToday(now = new Date()): string {
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
}

/** Days in an inclusive date range. */
export function rangeDays(from: string, to: string): number {
  return Math.round((Date.parse(addDays(to, 1)) - Date.parse(from)) / 86_400_000);
}

/** "1. 11. 2026 – 30. 11. 2026" or "Nov 1, 2026 – Nov 30, 2026"; times are shown when present. */
export function formatDateRange(from: string, to: string, locale: TimeRangeLocale): string {
  const format = (value: string) => {
    const date = new Date(`${value.slice(0, 10)}T00:00:00Z`);
    const day = formatter(locale, 'medium').format(date);
    return value.length > 10 ? `${day} ${value.slice(11, 16)}` : day;
  };
  return [from ? format(from) : '…', to ? format(to) : '…'].join(' – ');
}

// Formatter construction dominates calendar rendering, so each style is built once per locale.
const FORMATTERS = new Map<string, Intl.DateTimeFormat>();
const STYLES = {
  medium: { dateStyle: 'medium' }, full: { dateStyle: 'full' }, weekday: { weekday: 'short' },
  month: { month: 'long', year: 'numeric' },
} satisfies Record<string, Intl.DateTimeFormatOptions>;
function formatter(locale: TimeRangeLocale, style: keyof typeof STYLES): Intl.DateTimeFormat {
  const key = `${locale}:${style}`;
  let format = FORMATTERS.get(key);
  if (!format) FORMATTERS.set(key, format = new Intl.DateTimeFormat(locale, { ...STYLES[style], timeZone: 'UTC' }));
  return format;
}

export interface CalendarDay { date: string; day: number; inMonth: boolean }

/** Six Monday-first weeks covering the month of `month` (any date in it). */
export function calendarWeeks(month: string): CalendarDay[][] {
  const first = `${month.slice(0, 7)}-01`;
  const weekday = (new Date(`${first}T00:00:00Z`).getUTCDay() + 6) % 7;
  const start = addDays(first, -weekday);
  return Array.from({ length: 6 }, (_, week) => Array.from({ length: 7 }, (_, index) => {
    const date = addDays(start, week * 7 + index);
    return { date, day: Number(date.slice(8, 10)), inMonth: date.slice(0, 7) === first.slice(0, 7) };
  }));
}

export function weekdayNames(locale: TimeRangeLocale): string[] {
  const format = formatter(locale, 'weekday');
  // 2024-01-01 was a Monday.
  return Array.from({ length: 7 }, (_, index) => format.format(new Date(Date.UTC(2024, 0, 1 + index))));
}

export function monthTitle(month: string, locale: TimeRangeLocale): string {
  return formatter(locale, 'month').format(new Date(`${month.slice(0, 7)}-01T00:00:00Z`));
}

export function fullDateLabel(date: string, locale: TimeRangeLocale): string {
  return formatter(locale, 'full').format(new Date(`${date}T00:00:00Z`));
}
