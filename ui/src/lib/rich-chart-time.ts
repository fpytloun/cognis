/**
 * Time axis and Grafana-style interval bucketing for rich charts.
 *
 * Mirrors packages/common/src/cognis/rendering/chart_time.py; change and test both.
 * Instants are epoch milliseconds. Calendar work (day, week, month and year
 * boundaries, labels and ticks) happens on the wall clock of the document timezone.
 */

export type IntervalUnit = 'ms' | 's' | 'm' | 'h' | 'd' | 'w' | 'M' | 'y';
export const BUCKET_AGGREGATES = ['last', 'first', 'sum', 'avg', 'min', 'max', 'count'] as const;
export type BucketAggregate = (typeof BUCKET_AGGREGATES)[number];
export const BUCKET_FILLS = ['connect', 'null', 'zero'] as const;
export type BucketFill = (typeof BUCKET_FILLS)[number];
export const DEFAULT_BUCKET_AGGREGATE: BucketAggregate = 'avg';
export const DEFAULT_BUCKET_FILL: BucketFill = 'connect';
export const TIME_BUCKET_CHART_TYPES = ['line', 'area', 'sparkline', 'bar', 'grouped_bar', 'stacked_bar'];
export const TIME_AXIS_CHART_TYPES = ['line', 'area', 'sparkline'];
/** A filled interval never draws more buckets than this; a finer exact interval is widened. */
export const MAX_TIME_BUCKETS = 5000;
/** Width an auto interval divides the range by when the chart width is unknown. */
export const DEFAULT_TIME_PLOT_WIDTH = 600;
/** Longest accepted interval, with months as 30 days and years as 365 days. */
export const MAX_INTERVAL_MS = 1000 * 365 * 86_400_000;
/** Pixels per axis tick label. */
export const TICK_SPACING = 90;
const MAX_TICKS = 1000;

export interface Interval {
  count: number;
  unit: IntervalUnit;
}

/** Parsed `time_bucket.interval`: exact, or auto with an optional minimum. */
export interface IntervalSpec {
  exact: Interval | null;
  minimum: Interval | null;
}

export interface TimeBucket {
  interval: IntervalSpec;
  aggregate: BucketAggregate;
  fill: BucketFill;
}

const DAY_MS = 86_400_000;
const UNIT_MS: Record<IntervalUnit, number> = {
  ms: 1, s: 1000, m: 60_000, h: 3_600_000, d: DAY_MS, w: 7 * DAY_MS, M: 30 * DAY_MS, y: 365 * DAY_MS,
};
// 1970-01-05 was a Monday: ISO weeks count from it.
const FIRST_MONDAY = 4;
const INTERVAL_RE = /^(>)?([1-9][0-9]{0,5})(ms|s|m|h|d|w|M|y)$/;
// ISO 8601 date, or date and time in extended or basic form with an optional
// fraction and offset: the grammar chart_time.py accepts.
const TIME_RE = new RegExp(
  '^\\d{4}-\\d{2}-\\d{2}(?:T\\d{2}'
  + '(?:(?::\\d{2}(?::\\d{2}(?:[.,]\\d{1,6})?)?)|(?:\\d{2}(?:\\d{2}(?:[.,]\\d{1,6})?)?))?'
  + '(?:Z|[+-]\\d{2}(?::?\\d{2})?)?)?$',
);

export function nominalMs(interval: Interval): number {
  return interval.count * UNIT_MS[interval.unit];
}

const interval = (count: number, unit: IntervalUnit): Interval => ({ count, unit });

// Grafana's rangeutil.roundInterval; a rounded 30 days and 365 days become calendar months and years.
const ROUNDED_INTERVALS: [number, Interval][] = [
  [15, interval(10, 'ms')], [35, interval(20, 'ms')], [75, interval(50, 'ms')], [150, interval(100, 'ms')],
  [350, interval(200, 'ms')], [750, interval(500, 'ms')], [1_500, interval(1, 's')], [3_500, interval(2, 's')],
  [7_500, interval(5, 's')], [12_500, interval(10, 's')], [17_500, interval(15, 's')], [25_000, interval(20, 's')],
  [45_000, interval(30, 's')], [90_000, interval(1, 'm')], [210_000, interval(2, 'm')], [450_000, interval(5, 'm')],
  [750_000, interval(10, 'm')], [1_050_000, interval(15, 'm')], [1_500_000, interval(20, 'm')],
  [2_700_000, interval(30, 'm')], [5_400_000, interval(1, 'h')], [9_000_000, interval(2, 'h')],
  [16_200_000, interval(3, 'h')], [32_400_000, interval(6, 'h')], [86_400_000, interval(12, 'h')],
  [604_800_000, interval(1, 'd')], [1_814_400_000, interval(1, 'w')], [3_628_800_000, interval(1, 'M')],
];
const LONGEST_ROUNDED = interval(1, 'y');

const TICK_STEPS: Interval[] = [
  ...[1, 2, 5, 10, 20, 50, 100, 200, 500].map((count) => interval(count, 'ms')),
  ...[1, 2, 5, 10, 15, 30].map((count) => interval(count, 's')),
  ...[1, 2, 5, 10, 15, 30].map((count) => interval(count, 'm')),
  ...[1, 2, 3, 6, 12].map((count) => interval(count, 'h')),
  ...[1, 2, 3].map((count) => interval(count, 'd')),
  ...[1, 2].map((count) => interval(count, 'w')),
  ...[1, 2, 3, 6].map((count) => interval(count, 'M')),
  ...[1, 2, 5, 10, 20, 50, 100].map((count) => interval(count, 'y')),
];

/** Parse `auto`, `15m` or `>15m`; null when it is not one of them. */
export function parseInterval(value: string): IntervalSpec | null {
  if (value === 'auto') return { exact: null, minimum: null };
  const match = INTERVAL_RE.exec(value);
  if (!match) return null;
  const parsed = interval(Number(match[2]), match[3] as IntervalUnit);
  if (nominalMs(parsed) > MAX_INTERVAL_MS) return null;
  return match[1] ? { exact: null, minimum: parsed } : { exact: parsed, minimum: null };
}

/** The named IANA zone, UTC when it is missing or unknown. */
export function timeZone(name: string | null | undefined): string {
  if (!name) return 'UTC';
  try {
    new Intl.DateTimeFormat('en-US', { timeZone: name });
    return name;
  } catch {
    return 'UTC';
  }
}

/** Epoch milliseconds of an ISO 8601 date or datetime; naive values are UTC. */
export function parseTime(value: string): number | null {
  // Python dates start in year 1.
  if (!TIME_RE.test(value) || value.startsWith('0000')) return null;
  // Date.parse reads a datetime without an offset as local time and rejects the
  // basic ISO forms (T1230, +01, +0100) that Python accepts; rebuild the time in
  // the extended form, and read a missing offset as UTC like Python does.
  if (!value.includes('T')) {
    const parsed = Date.parse(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  const [date, time] = [value.slice(0, 10), value.slice(11)];
  const match = /^(\d{2})(?::?(\d{2})(?::?(\d{2})(?:[.,](\d{1,6}))?)?)?(Z|[+-]\d{2}(?::?\d{2})?)?$/.exec(time);
  if (!match) return null;
  const [, hour, minute = '00', second = '00', fraction = '', zone = 'Z'] = match;
  const offset = zone === 'Z' ? 'Z' : `${zone.slice(0, 3)}:${zone.slice(3).replace(':', '') || '00'}`;
  const parsed = Date.parse(`${date}T${hour}:${minute}:${second}.${fraction.padEnd(3, '0').slice(0, 3)}${offset}`);
  return Number.isFinite(parsed) ? parsed : null;
}

/** Grafana's nice interval for a raw `range / max data points`. */
export function roundInterval(rawMs: number): Interval {
  for (const [threshold, rounded] of ROUNDED_INTERVALS) if (rawMs < threshold) return rounded;
  return LONGEST_ROUNDED;
}

/**
 * The interval that buckets `[low, high]`: exact, or auto for `width` pixels. An
 * exact interval that would draw more than MAX_TIME_BUCKETS is widened to the
 * smallest multiple that fits.
 */
export function resolveInterval(spec: IntervalSpec, low: number, high: number, width: number): Interval {
  let resolved: Interval;
  if (spec.exact) {
    resolved = spec.exact;
  } else {
    resolved = roundInterval((high - low) / Math.max(1, Math.floor(width)));
    if (spec.minimum && nominalMs(spec.minimum) > nominalMs(resolved)) resolved = spec.minimum;
  }
  const buckets = (high - low) / nominalMs(resolved);
  if (buckets > MAX_TIME_BUCKETS) {
    resolved = interval(resolved.count * Math.ceil(buckets / MAX_TIME_BUCKETS), resolved.unit);
  }
  return resolved;
}

const formatters = new Map<string, Intl.DateTimeFormat>();

/**
 * The zone's wall clock at `instant`, as epoch ms of the same reading in UTC,
 * clamped to years 1 to 9999 like in Python: an instant whose clock in a far zone
 * leaves that range lands in the first or last bucket.
 */
export function wallMs(instant: number, zone: string): number {
  const probe = Math.min(Math.max(instant, (FIRST_DAY + 1) * DAY_MS), LAST_DAY * DAY_MS - 1);
  const wall = instant + zoneClock(probe, zone) - probe;
  return Math.min(Math.max(wall, FIRST_DAY * DAY_MS), (LAST_DAY + 1) * DAY_MS - 1);
}

function zoneClock(instant: number, zone: string): number {
  if (zone === 'UTC') return instant;
  let formatter = formatters.get(zone);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat('en-US', {
      timeZone: zone, hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit',
    });
    formatters.set(zone, formatter);
  }
  const parts = formatter.formatToParts(instant);
  const get = (type: string) => Number(parts.find((part) => part.type === type)?.value);
  const wall = new Date(0);
  wall.setUTCFullYear(get('year'), get('month') - 1, get('day'));
  wall.setUTCHours(get('hour'), get('minute'), get('second'), ((instant % 1000) + 1000) % 1000);
  return wall.getTime();
}

/**
 * The instant the zone's wall clock reads `wall`. An ambiguous reading takes its
 * earlier instant, a skipped one the offset before the change (Python's fold=0).
 */
export function instantOf(wall: number, zone: string): number {
  if (zone === 'UTC') return wall;
  const before = wallMs(wall - DAY_MS, zone) - (wall - DAY_MS);
  const after = wallMs(wall + DAY_MS, zone) - (wall + DAY_MS);
  const candidates = [wall - before, wall - after].filter((instant) => wallMs(instant, zone) === wall);
  return candidates.length ? Math.min(...candidates) : wall - before;
}

function wallDate(year: number, month: number, day: number): number {
  const date = new Date(0);
  date.setUTCFullYear(year, month, day);
  return date.getTime();
}

const mod = (value: number, divisor: number) => ((value % divisor) + divisor) % divisor;

// Like Grafana, fixed intervals (ms, s, m, h) step on absolute time from the epoch,
// and calendar intervals (d, w, M, y) on the document timezone's calendar. A
// calendar bucket is keyed by its start on that zone's wall clock ("wall ms"); a
// fixed bucket by its instant. Keys only grow, so DST changes neither drop nor
// reorder buckets. Calendar buckets start in years 1 to 9999, as in Python.
const MAX_YEAR = 9999;
const FIRST_DAY = Math.floor(wallDate(1, 0, 1) / DAY_MS);
const LAST_DAY = Math.floor(wallDate(MAX_YEAR, 11, 31) / DAY_MS);
const isCalendar = (step: Interval) => ['d', 'w', 'M', 'y'].includes(step.unit);

/** Key of the bucket holding `instant`. */
export function bucketKey(instant: number, step: Interval, zone: string): number {
  return isCalendar(step) ? floorCalendar(wallMs(instant, zone), step) : instant - mod(instant, nominalMs(step));
}

/** Start instant of the bucket with `key`. */
export function keyInstant(key: number, step: Interval, zone: string): number {
  return isCalendar(step) ? instantOf(key, zone) : key;
}

/** Key of the bucket after `key`; infinity past the last calendar year. */
export function nextKey(key: number, step: Interval): number {
  if (!isCalendar(step)) return key + nominalMs(step);
  return indexWall(calendarIndex(key, step) + 1, step);
}

function floorCalendar(wall: number, step: Interval): number {
  return indexWall(calendarIndex(wall, step), step);
}

/** Number of whole intervals from the calendar origin to `wall`. */
function calendarIndex(wall: number, step: Interval): number {
  const date = new Date(wall);
  const { count, unit } = step;
  if (unit === 'y') return Math.floor(date.getUTCFullYear() / count);
  if (unit === 'M') return Math.floor((date.getUTCFullYear() * 12 + date.getUTCMonth()) / count);
  const day = Math.floor(wall / DAY_MS);
  return unit === 'd' ? Math.floor(day / count) : Math.floor(Math.floor((day - FIRST_MONDAY) / 7) / count);
}

/** Wall start of interval `index`, clamped to year 1; infinity after year 9999. */
function indexWall(index: number, step: Interval): number {
  const { count, unit } = step;
  if (unit === 'y' || unit === 'M') {
    const months = index * count * (unit === 'y' ? 12 : 1);
    if (Math.floor(months / 12) > MAX_YEAR) return Infinity;
    const clamped = Math.max(12, months);
    return wallDate(Math.floor(clamped / 12), mod(clamped, 12), 1);
  }
  const day = unit === 'd' ? index * count : index * count * 7 + FIRST_MONDAY;
  if (day > LAST_DAY) return Infinity;
  return Math.max(day, FIRST_DAY) * DAY_MS;
}

const pad = (value: number, size = 2) => String(value).padStart(size, '0');

function wallFields(wall: number) {
  const date = new Date(wall);
  return {
    year: pad(date.getUTCFullYear(), 4), month: pad(date.getUTCMonth() + 1), day: pad(date.getUTCDate()),
    hour: pad(date.getUTCHours()), minute: pad(date.getUTCMinutes()), second: pad(date.getUTCSeconds()),
    millisecond: pad(date.getUTCMilliseconds(), 3),
  };
}

/** Readable label of the bucket with `key` for its interval unit. */
export function bucketLabel(key: number, step: Interval, zone: string): string {
  if (isCalendar(step)) return wallLabel(key, step);
  // A fixed bucket in the second pass of a repeated DST hour adds its UTC offset
  // (`01:10 -05:00`) so labels stay unique.
  const wall = wallMs(key, zone);
  const label = wallLabel(wall, step);
  // Within a day of the key: a key clamped by wallMs gets no suffix.
  if (instantOf(wall, zone) === key || Math.abs(wall - key) >= DAY_MS) return label;
  const minutes = Math.round((wall - key) / 60_000);
  return `${label} ${minutes >= 0 ? '+' : '-'}${pad(Math.floor(Math.abs(minutes) / 60))}:${pad(Math.abs(minutes) % 60)}`;
}

function wallLabel(wall: number, step: Interval): string {
  const f = wallFields(wall);
  const date = `${f.year}-${f.month}-${f.day}`;
  if (step.unit === 'y') return f.year;
  if (step.unit === 'M') return step.count === 3 ? quarter(wall) : `${f.year}-${f.month}`;
  if (step.unit === 'd' || step.unit === 'w') return date;
  if (step.unit === 'h' || step.unit === 'm') return `${date} ${f.hour}:${f.minute}`;
  if (step.unit === 's') return `${date} ${f.hour}:${f.minute}:${f.second}`;
  return `${date} ${f.hour}:${f.minute}:${f.second}.${f.millisecond}`;
}

/** Reduce one bucket's values, given in time order. */
export function aggregate(values: number[], how: BucketAggregate): number {
  switch (how) {
    case 'last': return values[values.length - 1];
    case 'first': return values[0];
    case 'sum': return values.reduce((total, value) => total + value, 0);
    case 'avg': return values.reduce((total, value) => total + value, 0) / values.length;
    case 'min': return Math.min(...values);
    case 'max': return Math.max(...values);
    default: return values.length;
  }
}

/** Aggregate `[instant, value]` points, in time order, by bucket key. */
export function bucketSeries(
  points: [number, number][], step: Interval, how: BucketAggregate, zone: string,
): Map<number, number> {
  const grouped = new Map<number, number[]>();
  for (const [instant, value] of points) {
    const start = bucketKey(instant, step, zone);
    const values = grouped.get(start);
    if (values) values.push(value);
    else grouped.set(start, [value]);
  }
  return new Map([...grouped].map(([start, values]) => [start, aggregate(values, how)]));
}

/** Every bucket key from the one holding instant `low` to the one holding instant `high`. */
export function bucketGrid(low: number, high: number, step: Interval, zone: string): number[] {
  const grid: number[] = [];
  const end = bucketKey(high, step, zone);
  for (let key = bucketKey(low, step, zone); key <= end && grid.length <= MAX_TIME_BUCKETS; key = nextKey(key, step)) {
    // A calendar day a timezone skipped entirely (Pacific/Apia, 2011-12-30) has
    // no instant of its own: its start falls in the next bucket.
    if (bucketKey(keyInstant(key, step, zone), step, zone) === key) grid.push(key);
  }
  return grid;
}

export type TickFormat = 'HH:mm:ss' | 'HH:mm' | 'MM/DD HH:mm' | 'MM/DD' | 'YYYY-MM' | 'QQ' | 'YYYY';

/**
 * Axis tick instants inside `[low, high]` and their labels: the finest step that
 * leaves at least TICK_SPACING pixels per tick, in Grafana's time axis formats
 * except that yearly steps show only the year and quarterly steps the quarter.
 * Dates and months follow `locale`.
 */
export function timeTicks(
  low: number, high: number, width: number, zone: string, locale = 'en-US',
): { ticks: number[]; labels: string[] } {
  const { ticks, format } = tickInstants(low, high, width, zone);
  return { ticks, labels: tickLabels(ticks, format, zone, locale, low, high) };
}

function tickInstants(low: number, high: number, width: number, zone: string): { ticks: number[]; format: TickFormat } {
  const target = Math.max(2, Math.floor(width / TICK_SPACING));
  const span = high - low;
  const step = TICK_STEPS.find((candidate) => span / nominalMs(candidate) <= target) ?? TICK_STEPS[TICK_STEPS.length - 1];
  const ticks: number[] = [];
  const format = step.unit === 'M' && step.count === 3 ? 'QQ' : tickFormat(nominalMs(step), span);
  if (isCalendar(step)) {
    let key = bucketKey(low, step, zone);
    for (let index = 0; index < MAX_TICKS; index += 1, key = nextKey(key, step)) {
      const tick = Number.isFinite(key) ? instantOf(key, zone) : Infinity;
      if (tick > high) break;
      if (tick >= low && (!ticks.length || tick > ticks[ticks.length - 1])) ticks.push(tick);
    }
    return { ticks, format };
  }
  // Fixed steps start on the zone's clock at low (06:00, not 05:00 UTC) and then
  // advance in absolute time, so ticks stay evenly spaced across DST changes.
  const stepMs = nominalMs(step);
  const wall = wallMs(low, zone);
  const first = instantOf(wall - mod(wall, stepMs), zone);
  for (let tick = first >= low ? first : first + stepMs * Math.ceil((low - first) / stepMs);
    tick <= high && ticks.length < MAX_TICKS; tick += stepMs) {
    ticks.push(tick);
  }
  return { ticks, format };
}

/** Grafana's time axis label format for a tick step and visible range. */
export function tickFormat(stepMs: number, spanMs: number): TickFormat {
  const seconds = stepMs / 1000;
  if (seconds <= 45) return 'HH:mm:ss';
  if (seconds <= 7200 || spanMs <= DAY_MS) return 'HH:mm';
  if (seconds <= 80000) return 'MM/DD HH:mm';
  if (seconds <= 2_419_200 || spanMs <= 365 * DAY_MS) return 'MM/DD';
  if (seconds < 31_536_000) return 'YYYY-MM';
  return 'YYYY';
}

/**
 * Labels of ticks on the zone's wall clock. Dates use the locale's numeric day and
 * month (`30. 11.` in cs-CZ). When the range crosses a year, the first tick and each
 * tick in a new year add the year, as Grafana does.
 */
function tickLabels(ticks: number[], format: TickFormat, zone: string, locale: string, low: number, high: number): string[] {
  const walls = ticks.map((tick) => wallMs(tick, zone));
  const year = (wall: number) => new Date(wall).getUTCFullYear();
  const crossesYear = year(wallMs(low, zone)) !== year(wallMs(high, zone));
  return walls.map((wall, index) => {
    const f = wallFields(wall);
    switch (format) {
      case 'HH:mm:ss': return `${f.hour}:${f.minute}:${f.second}`;
      case 'HH:mm': return `${f.hour}:${f.minute}`;
      case 'YYYY-MM': return localDate(wall, locale, 'month');
      case 'QQ': return quarter(wall);
      case 'YYYY': return f.year;
    }
    const withYear = crossesYear && (index === 0 || year(wall) !== year(walls[index - 1]));
    const date = localDate(wall, locale, withYear ? 'date' : 'day');
    return format === 'MM/DD HH:mm' ? `${date} ${f.hour}:${f.minute}` : date;
  });
}

function quarter(wall: number): string {
  const date = new Date(wall);
  return `Q${Math.floor(date.getUTCMonth() / 3) + 1} ${pad(date.getUTCFullYear(), 4)}`;
}

const DATE_PARTS = {
  day: { month: 'numeric', day: 'numeric' },
  date: { year: 'numeric', month: 'numeric', day: 'numeric' },
  month: { year: 'numeric', month: 'numeric' },
} as const;
const dateFormats = new Map<string, Intl.DateTimeFormat>();

/** A wall time as the locale's numeric date in Gregorian years and Latin digits, like the static renderer. */
function localDate(wall: number, locale: string, parts: keyof typeof DATE_PARTS): string {
  const key = `${locale} ${parts}`;
  let format = dateFormats.get(key);
  if (!format) {
    // The static renderer accepts cs_CZ as cs-CZ too.
    format = new Intl.DateTimeFormat(locale.replaceAll('_', '-'), { ...DATE_PARTS[parts], timeZone: 'UTC', calendar: 'gregory', numberingSystem: 'latn' });
    dateFormats.set(key, format);
  }
  return format.format(new Date(wall));
}
