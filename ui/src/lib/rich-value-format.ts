// Unit-aware value formatting for Rich deliverables.
//
// Unit IDs and custom-unit notation follow Grafana's conventions; the
// implementation is Cognis' own. The Python static renderer
// (packages/common/src/cognis/rendering/value_format.py) implements the same
// rules with Babel, and both are pinned by the shared golden cases in
// tests/fixtures/rich_value_format_golden.json. The unit catalog JSON is
// generated from the Python catalog and checked for equality by its tests.

import unitCategories from './rich-value-units.json';
import { FOOTER_LABELS, type FooterAggregate } from './rich-value-footers';
import { DEFAULT_NUMBER_FORMAT, type ResolvedNumberFormat } from './rich-value-tone';

export {
  DEFAULT_NUMBER_FORMAT, resolveNumberFormat, statusTone, toneLabel,
  type NumberFormatSpec, type ResolvedNumberFormat,
} from './rich-value-tone';

export type UnitSpec = readonly unknown[];

export interface FormatValueOptions {
  unit?: string | UnitSpec | null;
  decimals?: number | null;
  numberFormat?: ResolvedNumberFormat;
  /** Axis form: abbreviate unscaled kinds with the locale's compact notation. */
  compact?: boolean;
  timeZone?: string;
  now?: Date;
}

const NBSP = '\u00a0';
const MAX_DECIMALS = 10;
const SI_PREFIXES = ['f', 'p', 'n', 'µ', 'm', '', 'k', 'M', 'G', 'T', 'P', 'E', 'Z', 'Y'];
const SI_BASE = SI_PREFIXES.indexOf('');
const BIN_PREFIXES = ['', 'Ki', 'Mi', 'Gi', 'Ti', 'Pi', 'Ei', 'Zi', 'Yi'];
const TIME_STEPS: ReadonlyArray<readonly [number, string]> = [
  [1e-9, 'ns'],
  [1e-6, 'µs'],
  [1e-3, 'ms'],
  [1, 's'],
  [60, 'min'],
  [3600, 'h'],
  [86400, 'd'],
  [604800, 'w'],
  [31536000, 'y'],
];
const DURATION_PARTS: ReadonlyArray<readonly [number, string]> = [
  [31536000, 'y'],
  [86400, 'd'],
  [3600, 'h'],
  [60, 'm'],
  [1, 's'],
  [0.001, 'ms'],
];
const MONTHS = [
  'January',
  'February',
  'March',
  'April',
  'May',
  'June',
  'July',
  'August',
  'September',
  'October',
  'November',
  'December',
];
const CUSTOM_UNIT_PREFIXES = ['prefix', 'suffix', 'si', 'count', 'currency', 'time', 'bool'];
const TIME_TOKEN_RE = /\[[^\]]*\]|YYYY|YY|MMMM|MMM|MM|M|DD|D|HH|H|hh|h|mm|m|ss|s|SSS|A|a|Z/g;

// Generated from UNIT_CATEGORIES in value_format.py; JSON cannot express the tuple type.
export const UNIT_CATEGORIES = unitCategories as unknown as ReadonlyArray<[string, ReadonlyArray<[string, UnitSpec]>]>;
const UNIT_CATALOG = new Map<string, UnitSpec>(UNIT_CATEGORIES.flatMap(([, units]) => units));

function isCurrencyCode(code: string): boolean {
  if (!/^[A-Z]{3}$/.test(code)) return false;
  const supported = (Intl as unknown as { supportedValuesOf?: (key: string) => string[] }).supportedValuesOf;
  if (supported) return supported('currency').includes(code);
  return true;
}

/** Resolve a Grafana-style unit ID or custom notation; null when it is not a unit. */
export function parseUnit(unit: string): UnitSpec | null {
  const text = unit.trim();
  const known = UNIT_CATALOG.get(text);
  if (known) return known;
  const catalogCurrency = /^currency([A-Z]{3})$/.exec(text);
  if (catalogCurrency && isCurrencyCode(catalogCurrency[1])) return ['currency', catalogCurrency[1]];
  const colon = text.indexOf(':');
  if (colon <= 0) return null;
  const key = text.slice(0, colon);
  let sub = text.slice(colon + 1).trim();
  if (!CUSTOM_UNIT_PREFIXES.includes(key) || !sub) return null;
  switch (key) {
    case 'prefix':
      return ['prefix', sub];
    case 'suffix':
      return ['fixed', sub];
    case 'count':
      return ['count', sub];
    case 'time':
      return ['date', sub, null];
    case 'bool': {
      const slash = sub.indexOf('/');
      return slash >= 0 ? ['bool', sub.slice(0, slash), sub.slice(slash + 1)] : ['bool', sub, ''];
    }
    case 'si': {
      let offset = 0;
      if (sub.length > 1 && sub[0] && SI_PREFIXES.includes(sub[0])) {
        offset = SI_PREFIXES.indexOf(sub[0]) - SI_BASE;
        sub = sub.slice(1);
      }
      return ['si', sub, offset];
    }
    default: {
      const parts = sub.split(':');
      if (parts[0] === 'financial') {
        if (!parts[1]) return null;
        return ['symbol', parts[1], parts[2] === 'suffix' ? 'suffix' : 'prefix', 'financial'];
      }
      if (isCurrencyCode(sub)) return ['currency', sub];
      return ['symbol', sub, 'prefix'];
    }
  }
}

/** Chart ``y_axis.unit``: a unit when it parses, otherwise a free-text suffix label. */
export function legacyAxisUnit(unit: unknown): UnitSpec | null {
  if (typeof unit !== 'string' || !unit.trim()) return null;
  return parseUnit(unit) ?? ['fixed', unit.trim()];
}

/** Resolve an author-supplied unit field; invalid IDs degrade to plain numbers. */
export function unitSpec(unit: unknown): UnitSpec | null {
  return typeof unit === 'string' && unit.trim() ? parseUnit(unit) : null;
}

const formatterCache = new Map<string, Intl.NumberFormat>();

function numberFormatter(locale: string | undefined, options: Intl.NumberFormatOptions): Intl.NumberFormat {
  const key = `${locale ?? ''}|${JSON.stringify(options)}`;
  let formatter = formatterCache.get(key);
  if (!formatter) {
    // Latin digits in every locale, like the Python/CLDR exports (symbols["latn"]).
    formatter = new Intl.NumberFormat(locale, { signDisplay: 'negative', numberingSystem: 'latn', ...options } as Intl.NumberFormatOptions);
    formatterCache.set(key, formatter);
  }
  return formatter;
}

function intl(value: number, fmt: ResolvedNumberFormat, options: Intl.NumberFormatOptions): string {
  const formatter = numberFormatter(fmt.locale, options);
  if (fmt.grouping === null) return formatter.format(value);
  const grouping = fmt.grouping;
  return formatter
    .formatToParts(value)
    .map((part) => (part.type === 'group' ? grouping : part.value))
    .join('');
}

function autoMaxFraction(magnitude: number): number {
  if (magnitude >= 1000 || magnitude === 0) return 0;
  if (magnitude >= 100) return 1;
  if (magnitude >= 1) return 2;
  return 3;
}

function fractionBounds(magnitude: number, decimals: number | null): [number, number] {
  return decimals !== null ? [decimals, decimals] : [0, autoMaxFraction(magnitude)];
}

function plain(value: number, decimals: number | null, fmt: ResolvedNumberFormat, compact: boolean): string {
  if (compact) return intl(value, fmt, { notation: 'compact' });
  const [min, max] = fractionBounds(Math.abs(value), decimals);
  return intl(value, fmt, { minimumFractionDigits: min, maximumFractionDigits: max });
}

function signed(negative: boolean, text: string, fmt: ResolvedNumberFormat): string {
  if (!negative || !/[1-9]/.test(text)) return text;
  const minus = numberFormatter(fmt.locale, {})
    .formatToParts(-1)
    .find((part) => part.type === 'minusSign')?.value;
  return `${minus ?? '-'}${text}`;
}

function currencyPrecision(code: string): number {
  return numberFormatter('en', { style: 'currency', currency: code }).resolvedOptions().maximumFractionDigits ?? 2;
}

function roundTo(value: number, digits: number): number {
  const factor = 10 ** digits;
  return Math.round(Math.abs(value) * factor) / factor;
}

function currency(value: number, code: string, decimals: number | null, fmt: ResolvedNumberFormat, compact: boolean): string {
  if (compact) return intl(value, fmt, { style: 'currency', currency: code, notation: 'compact' });
  let digits = decimals;
  if (digits === null) {
    const precision = currencyPrecision(code);
    digits = Number.isInteger(roundTo(value, precision)) ? 0 : precision;
  }
  return intl(value, fmt, {
    style: 'currency',
    currency: code,
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function percent(value: number, decimals: number | null, fmt: ResolvedNumberFormat): string {
  const [min, max] = fractionBounds(Math.abs(value), decimals);
  return intl(value / 100, fmt, { style: 'percent', minimumFractionDigits: min, maximumFractionDigits: max });
}

function scaled(
  value: number,
  factor: number,
  labels: string[],
  offset: number,
  decimals: number | null,
  fmt: ResolvedNumberFormat,
): string {
  const magnitude = Math.abs(value);
  let step = magnitude === 0 ? 0 : Math.floor(Math.log(magnitude) / Math.log(factor) + 1e-12);
  step = Math.max(-offset, Math.min(labels.length - 1 - offset, step));
  const amount = magnitude / factor ** step;
  const label = labels[offset + step] ?? '';
  const text = plain(amount, decimals, fmt, false);
  return signed(value < 0, label ? `${text}${NBSP}${label}` : text, fmt);
}

/**
 * Scale a duration to the largest fitting time unit. Only seconds (and
 * timeticks) scale below their own unit; other sources keep small values and
 * zero in the source unit (0 ms, 0.5 h), as Grafana does.
 * Mirrors ``_time`` in value_format.py.
 */
function time(seconds: number, sourceSeconds: number, decimals: number | null, fmt: ResolvedNumberFormat): string {
  const magnitude = Math.abs(seconds);
  const floor = sourceSeconds === 1 || sourceSeconds === 0.01 ? 0 : sourceSeconds;
  const steps = TIME_STEPS.filter(([size]) => size >= floor * (1 - 1e-12));
  let [size, label] = magnitude === 0 && floor === 0 ? TIME_STEPS[3] : steps[0];
  if (magnitude > 0) {
    for (const [stepSize, stepLabel] of steps) {
      if (magnitude >= stepSize * (1 - 1e-12)) [size, label] = [stepSize, stepLabel];
    }
  }
  return signed(seconds < 0, `${plain(magnitude / size, decimals, fmt, false)}${NBSP}${label}`, fmt);
}

function duration(seconds: number, decimals: number | null): string {
  let remaining = Math.abs(Math.round(seconds * 1000)) / 1000;
  const parts: string[] = [];
  const limit = decimals ? decimals : 2;
  for (const [size, label] of DURATION_PARTS) {
    if (parts.length >= limit) break;
    const count = Math.floor(remaining / size + 1e-9);
    if (count) {
      parts.push(`${count}${label}`);
      remaining = Math.round((remaining - count * size) * 1000) / 1000;
    }
  }
  const text = parts.join(' ') || '0s';
  return seconds < 0 && parts.length ? `-${text}` : text;
}

function clock(seconds: number, withDays: boolean): string {
  const total = Math.abs(Math.round(seconds));
  const days = withDays ? Math.floor(total / 86400) : 0;
  let rest = withDays ? total % 86400 : total;
  const hours = Math.floor(rest / 3600);
  rest %= 3600;
  const pad = (n: number) => String(n).padStart(2, '0');
  let text = `${pad(hours)}:${pad(Math.floor(rest / 60))}:${pad(rest % 60)}`;
  if (withDays && days) text = `${days}d ${text}`;
  return seconds < 0 && total ? `-${text}` : text;
}

interface Moment {
  year: number;
  month: number;
  day: number;
  hour: number;
  minute: number;
  second: number;
  millisecond: number;
  offset: string;
}

function moment(epochMs: number, timeZone: string | undefined): Moment {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone,
    hourCycle: 'h23',
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    hour: 'numeric',
    minute: 'numeric',
    second: 'numeric',
    timeZoneName: 'longOffset',
  }).formatToParts(new Date(epochMs));
  const get = (type: string) => parts.find((part) => part.type === type)?.value ?? '';
  const zone = get('timeZoneName').replace('GMT', '');
  return {
    year: Number(get('year')),
    month: Number(get('month')),
    day: Number(get('day')),
    hour: Number(get('hour')) % 24,
    minute: Number(get('minute')),
    second: Number(get('second')),
    millisecond: ((epochMs % 1000) + 1000) % 1000,
    offset: zone || '+00:00',
  };
}

function datePattern(m: Moment, pattern: string): string {
  const pad = (n: number, width = 2) => String(n).padStart(width, '0');
  const hour12 = m.hour % 12 || 12;
  const values: Record<string, string> = {
    YYYY: pad(m.year, 4),
    YY: pad(m.year % 100),
    MMMM: MONTHS[m.month - 1],
    MMM: MONTHS[m.month - 1].slice(0, 3),
    MM: pad(m.month),
    M: String(m.month),
    DD: pad(m.day),
    D: String(m.day),
    HH: pad(m.hour),
    H: String(m.hour),
    hh: pad(hour12),
    h: String(hour12),
    mm: pad(m.minute),
    m: String(m.minute),
    ss: pad(m.second),
    s: String(m.second),
    SSS: pad(Math.floor(m.millisecond), 3),
    A: m.hour < 12 ? 'AM' : 'PM',
    a: m.hour < 12 ? 'am' : 'pm',
    Z: m.offset,
  };
  return pattern.replace(TIME_TOKEN_RE, (token) => (token.startsWith('[') ? token.slice(1, -1) : values[token]));
}

function sameDay(a: Moment, b: Moment): boolean {
  return a.year === b.year && a.month === b.month && a.day === b.day;
}

function fromNow(epochMs: number, now: Date, locale: string | undefined): string {
  const seconds = (epochMs - now.getTime()) / 1000;
  const units: Array<[Intl.RelativeTimeFormatUnit, number]> = [
    ['year', 31536000],
    ['month', 2592000],
    ['week', 604800],
    ['day', 86400],
    ['hour', 3600],
    ['minute', 60],
    ['second', 1],
  ];
  const [unit, size] = units.find(([, s]) => Math.abs(seconds) >= s) ?? ['second', 1];
  return new Intl.RelativeTimeFormat(locale, { numeric: 'auto' }).format(Math.round(seconds / size), unit);
}

function scientific(value: number, decimals: number | null, fmt: ResolvedNumberFormat): string {
  if (value === 0) return '0';
  let exponent = Math.floor(Math.log10(Math.abs(value)));
  let mantissa = Math.abs(value) / 10 ** exponent;
  const places = decimals ?? 2;
  if (roundTo(mantissa, places) >= 10) {
    exponent += 1;
    mantissa /= 10;
  }
  const text = intl(mantissa, fmt, { minimumFractionDigits: decimals ?? 0, maximumFractionDigits: places });
  return signed(value < 0, `${text}e${exponent}`, fmt);
}

function hex(value: number): string {
  const rounded = Math.sign(value) * Math.round(Math.abs(value));
  return rounded < 0 ? `-${Math.abs(rounded).toString(16).toUpperCase()}` : rounded.toString(16).toUpperCase();
}

function ordinal(value: number): string {
  const whole = Math.sign(value) * Math.round(Math.abs(value));
  const tail = Math.abs(whole) % 100;
  const suffix = tail >= 11 && tail <= 13 ? 'th' : ({ 1: 'st', 2: 'nd', 3: 'rd' } as Record<number, string>)[tail % 10] ?? 'th';
  return `${whole}${suffix}`;
}

function formatSpec(
  value: number,
  spec: UnitSpec,
  decimals: number | null,
  fmt: ResolvedNumberFormat,
  compact: boolean,
  timeZone: string | undefined,
  now: Date | undefined,
): string {
  const kind = spec[0] as string;
  const arg = (index: number) => spec[index] as string;
  switch (kind) {
    case 'none':
    case 'short':
      return plain(value, decimals, fmt, compact);
    case 'fixed':
    case 'count':
      return `${plain(value, decimals, fmt, compact)}${NBSP}${arg(1)}`;
    case 'prefix':
      return `${arg(1)}${plain(value, decimals, fmt, compact)}`;
    case 'currency':
      return currency(value, arg(1), decimals, fmt, compact);
    case 'symbol': {
      const body = plain(Math.abs(value), decimals, fmt, compact && spec.length <= 3);
      const text = arg(2) === 'prefix' ? `${arg(1)}${body}` : `${body}${NBSP}${arg(1)}`;
      return signed(value < 0, text, fmt);
    }
    case 'percent':
      return percent(value, decimals, fmt);
    case 'percentunit':
      return percent(value * 100, decimals, fmt);
    case 'si':
      return scaled(value, 1000, SI_PREFIXES.map((p) => p + arg(1)), SI_BASE + (spec[2] as number), decimals, fmt);
    case 'bin':
      return scaled(value, 1024, BIN_PREFIXES.map((p) => p + arg(1)), spec[2] as number, decimals, fmt);
    case 'ladder':
      return scaled(value, spec[1] as number, [...(spec[2] as string[])], 0, decimals, fmt);
    case 'time':
      return time(value * (spec[1] as number), spec[1] as number, decimals, fmt);
    case 'duration':
      return duration(value * (spec[1] as number), decimals);
    case 'hms':
      return clock(value, false);
    case 'dhms':
      return clock(value, true);
    case 'date': {
      const m = moment(value, timeZone);
      const todayPattern = spec[2] as string | null;
      const isToday = todayPattern !== null && sameDay(m, moment((now ?? new Date()).getTime(), timeZone));
      return datePattern(m, isToday ? todayPattern : arg(1));
    }
    case 'datelocal': {
      const m = moment(value, timeZone);
      const isToday = spec[1] === true && sameDay(m, moment((now ?? new Date()).getTime(), timeZone));
      return new Intl.DateTimeFormat(fmt.locale, {
        ...(isToday ? {} : { dateStyle: 'short' }),
        timeStyle: 'medium',
        timeZone,
      }).format(new Date(value));
    }
    case 'fromnow':
      return fromNow(value, now ?? new Date(), fmt.locale);
    case 'hex':
      return hex(value);
    case 'hex0x':
      return `${value < 0 ? '-' : ''}0x${hex(Math.abs(value))}`;
    case 'sci':
      return scientific(value, decimals, fmt);
    case 'ordinal':
      return ordinal(value);
    case 'bool':
      return value ? arg(1) : arg(2);
    case 'string':
      return String(value);
    default:
      return plain(value, decimals, fmt, compact);
  }
}

/**
 * Format ``value`` with a unit. The full form (default) never abbreviates
 * plain numbers, currencies, suffixes or counts; ``compact`` is the axis form.
 * Units that scale by definition (SI, binary, time) scale in both forms.
 * Non-numeric values are returned as text unchanged.
 */
export function formatValue(value: unknown, options: FormatValueOptions = {}): string {
  if (value === null || value === undefined) return '';
  const number = typeof value === 'boolean' ? Number(value) : value;
  if (typeof number !== 'number') return String(value);
  if (!Number.isFinite(number)) return String(number);
  const spec = typeof options.unit === 'string' ? (parseUnit(options.unit) ?? ['none']) : (options.unit ?? ['none']);
  const decimals =
    typeof options.decimals === 'number' && Number.isFinite(options.decimals)
      ? Math.max(0, Math.min(MAX_DECIMALS, Math.trunc(options.decimals)))
      : null;
  return formatSpec(
    number,
    spec,
    decimals,
    options.numberFormat ?? DEFAULT_NUMBER_FORMAT,
    options.compact === true,
    options.timeZone,
    options.now,
  );
}

export { FOOTER_AGGREGATES, FOOTER_LABELS, isFooterAggregate, type FooterAggregate } from './rich-value-footers';

/**
 * Aggregate the numeric values; text such as ``470.000 Kč`` is skipped and
 * ``count`` counts numeric cells. Null when no numeric cell exists.
 * Mirrors ``aggregate_numbers`` in value_format.py.
 */
export function aggregateNumbers(values: readonly unknown[], aggregate: FooterAggregate): number | null {
  const numbers = values.filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
  if (aggregate === 'count') return numbers.length;
  if (numbers.length === 0) return null;
  if (aggregate === 'min') return Math.min(...numbers);
  if (aggregate === 'max') return Math.max(...numbers);
  const sum = compensatedSum(numbers);
  if (aggregate === 'sum') return sum;
  // An overflowing sum can still have a finite mean: scale before adding.
  return Number.isFinite(sum) ? sum / numbers.length : compensatedSum(numbers.map((value) => value / numbers.length));
}

/**
 * Neumaier summation: keeps the low-order bits plain addition drops
 * (`1e16 + 1 - 1e16` is 1). Same steps as `_compensated_sum` in value_format.py.
 */
function compensatedSum(numbers: readonly number[]): number {
  let total = 0;
  let compensation = 0;
  for (const number of numbers) {
    const step = total + number;
    compensation += Math.abs(total) >= Math.abs(number) ? (total - step) + number : (number - step) + total;
    total = step;
  }
  // On overflow the compensation is the opposite infinity; the plain total is the answer.
  return Number.isFinite(total) ? total + compensation : total;
}

export interface ColumnValueFormat {
  unit?: unknown;
  decimals?: unknown;
}

/**
 * Format a numeric cell of a column that declares ``unit`` or ``decimals``;
 * null otherwise. Mirrors ``format_column_value`` in value_format.py.
 */
export function formatColumnValue(
  value: unknown,
  column: ColumnValueFormat,
  numberFormat: ResolvedNumberFormat = DEFAULT_NUMBER_FORMAT,
): string | null {
  if (typeof value !== 'number' || (column.unit === undefined && column.decimals === undefined)) return null;
  return formatValue(value, {
    unit: legacyAxisUnit(column.unit),
    decimals: typeof column.decimals === 'number' ? column.decimals : null,
    numberFormat,
  });
}

/** Footer cell text (``Sum: 1 234 Kč``) for a column aggregate; empty when nothing to aggregate. */
export function formatFooterAggregate(
  values: readonly unknown[],
  aggregate: FooterAggregate,
  column: ColumnValueFormat,
  numberFormat: ResolvedNumberFormat = DEFAULT_NUMBER_FORMAT,
): string {
  const total = aggregateNumbers(values, aggregate);
  if (total === null) return '';
  const text =
    aggregate === 'count'
      ? formatValue(total, { decimals: 0, numberFormat })
      : formatValue(total, {
          unit: legacyAxisUnit(column.unit),
          decimals: typeof column.decimals === 'number' ? column.decimals : null,
          numberFormat,
        });
  return `${FOOTER_LABELS[aggregate]}: ${text}`;
}

export const DELTA_UNITS = ['percent', 'value'] as const;
export const DELTA_POLARITIES = ['higher_is_better', 'lower_is_better', 'neutral'] as const;
const DELTA_ARROWS = { up: '▲', down: '▼', flat: '●' } as const;

/** A typed metric delta: Grafana Stat's change indicator. */
export interface MetricDelta {
  direction: 'up' | 'down' | 'flat';
  arrow: string;
  /** Signed amount, for example `+12,5 %` or `−2.450 km`. */
  text: string;
  /** The colour the direction earns. */
  tone: 'positive' | 'critical' | 'neutral';
}

const wholeDecimals = (value: unknown): number | null =>
  Number.isInteger(value) && (value as number) >= 0 && (value as number) <= 10 ? (value as number) : null;

/**
 * The typed delta of a metric with a numeric `delta` and `delta_unit`; null for a
 * text delta or one without `delta_unit`, which render as plain text. Mirrors
 * `metric_delta` in value_format.py.
 */
export function metricDelta(
  block: Record<string, unknown>,
  numberFormat: ResolvedNumberFormat = DEFAULT_NUMBER_FORMAT,
): MetricDelta | null {
  const delta = block.delta;
  const mode = block.delta_unit;
  if (typeof delta !== 'number' || !Number.isFinite(delta) || !(DELTA_UNITS as readonly unknown[]).includes(mode)) return null;
  let decimals = wholeDecimals(block.delta_decimals);
  let amount: string;
  if (mode === 'percent') {
    amount = formatValue(Math.abs(delta), { unit: 'percent', decimals, numberFormat });
  } else {
    const spec = unitSpec(block.unit);
    if (decimals === null) decimals = wholeDecimals(block.decimals);
    amount = formatValue(Math.abs(delta), { unit: spec, decimals, numberFormat });
    if (spec === null && typeof block.unit === 'string' && block.unit.trim()) amount = `${amount} ${block.unit.trim()}`;
  }
  const direction = delta > 0 ? 'up' : delta < 0 ? 'down' : 'flat';
  const polarity = block.delta_polarity ?? 'higher_is_better';
  const good = polarity === 'higher_is_better' ? 'up' : polarity === 'lower_is_better' ? 'down' : null;
  const tone = good === null || direction === 'flat' ? 'neutral' : direction === good ? 'positive' : 'critical';
  const sign = direction === 'up' ? '+' : direction === 'down' ? '−' : '';
  return { direction, arrow: DELTA_ARROWS[direction], text: `${sign}${amount}`, tone };
}

/** Format a 0–1 share as a locale percentage with up to one decimal. */
export function formatPercentShare(share: number, numberFormat: ResolvedNumberFormat = DEFAULT_NUMBER_FORMAT): string {
  const max = Math.abs(share) * 100 >= 10 ? 0 : 1;
  return intl(share, numberFormat, { style: 'percent', minimumFractionDigits: 0, maximumFractionDigits: max });
}
