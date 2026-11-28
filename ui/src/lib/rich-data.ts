import type { ChartConfiguration, ChartType as ChartJsType } from 'chart.js';
import {
  assignSlots,
  buildSeriesPalette,
  colorPins,
  cssRgb,
  DEFAULT_PALETTE_BASIS,
  parseCssColor,
  resolveSeriesColors,
  seriesKey,
  type ChartHueColors,
  type ChartPaletteBasis,
  type SeriesColorValue,
} from './rich-chart-colors';
import {
  DEFAULT_NUMBER_FORMAT,
  formatPercentShare,
  formatValue,
  legacyAxisUnit,
  resolveNumberFormat,
  unitSpec,
  type ResolvedNumberFormat,
  type UnitSpec,
} from './rich-value-format';

export const CHART_SPEC_VERSION = 'cognis.chart.v1' as const;
export const CANONICAL_CHART_TYPES = [
  'line',
  'area',
  'bar',
  'grouped_bar',
  'stacked_bar',
  'sparkline',
  'progress',
  'range',
  'donut',
] as const;
export const CHART_AXIS_TYPES = ['time', 'category', 'linear'] as const;
export const CHART_LEGEND_POSITIONS = ['top', 'right', 'bottom', 'none'] as const;
export const CHART_PALETTE_TOKENS = ['default', 'cool', 'warm', 'categorical'] as const;

export type ChartType = (typeof CANONICAL_CHART_TYPES)[number];
export type ChartAxisType = (typeof CHART_AXIS_TYPES)[number];
export type ChartLegendPosition = (typeof CHART_LEGEND_POSITIONS)[number];
export type ChartPaletteToken = (typeof CHART_PALETTE_TOKENS)[number];
export type ChartYValue = number | readonly [number, number];
export type RichRangeId = '7d' | '30d' | 'all' | string;

export interface NormalizedChartPoint {
  x: string | number;
  y: ChartYValue;
  label: string | null;
}

export interface NormalizedChartSeries {
  id: string;
  label: string;
  points: NormalizedChartPoint[];
  stack: string | null;
  /** Unit ID or custom notation; overrides the y-axis unit for this series. */
  unit: string | null;
  decimals: number | null;
  /** The author gave a label; otherwise ``label`` is the (possibly generated) id. */
  named: boolean;
}

export interface NormalizedChartAxis {
  type: ChartAxisType;
  label: string | null;
  unit: string | null;
  min: number | null;
  max: number | null;
  decimals: number | null;
}

export interface NormalizedChartData {
  specVersion: typeof CHART_SPEC_VERSION;
  chartType: ChartType;
  labels: string[];
  series: NormalizedChartSeries[];
  xAxis: NormalizedChartAxis;
  yAxis: NormalizedChartAxis;
  stack: boolean;
  legendPosition: ChartLegendPosition;
  paletteToken: ChartPaletteToken;
  sourceIds: string[];
  source: string | null;
  sourceUrl: string | null;
  observedAt: string | null;
  description: string;
  numberFormat: ResolvedNumberFormat;
  /** The block's own `series_colors` pins, by series key. */
  colorPins: Record<string, string>;
}

export interface RangeOption {
  id: RichRangeId;
  label: string;
}

export interface PinnedChartPoint {
  label: string;
  values: { series: string; value: ChartYValue }[];
}

/** The 12 base hues of a palette on the theme; custom blocks use them as their series colours. */
export function chartPaletteColors(
  token: ChartPaletteToken,
  basis: ChartPaletteBasis = DEFAULT_PALETTE_BASIS,
): readonly string[] {
  return buildSeriesPalette(token, basis).slice(0, 12);
}

const OTHER_SLICE_LABELS = new Set(['other', 'others', 'rest', 'ostatní', 'ostatné', 'zbytek', 'sonstige', 'autres', 'otros']);

/**
 * One colour per series, by series name: the document map (`series_colors` of the
 * evaluation, or derived from the payload) keeps it stable across charts, order and
 * isolation; the chart's own pins win.
 */
export function chartSeriesColors(
  data: Pick<NormalizedChartData, 'series' | 'paletteToken' | 'colorPins'>,
  theme: ChartThemeColors = DEFAULT_CHART_THEME,
  documentColors: Readonly<Record<string, SeriesColorValue>> = {},
): string[] {
  const basis = theme.basis ?? DEFAULT_PALETTE_BASIS;
  return resolveSeriesColors(
    data.series.map((series) => series.label),
    buildSeriesPalette(data.paletteToken, basis),
    theme.hues ?? {},
    basis,
    documentColors,
    data.colorPins,
  );
}

/**
 * Donut slice colours by category name, from the same assignment as series, so a
 * category keeps its colour wherever it appears. A trailing "Other"/"Ostatní"
 * slice takes the theme's muted neutral.
 */
export function chartCategoryColors(
  labels: readonly string[],
  paletteToken: ChartPaletteToken,
  theme: ChartThemeColors = DEFAULT_CHART_THEME,
  documentColors: Readonly<Record<string, SeriesColorValue>> = {},
  blockPins: Readonly<Record<string, string>> = {},
): string[] {
  const basis = theme.basis ?? DEFAULT_PALETTE_BASIS;
  const colors = resolveSeriesColors(labels, buildSeriesPalette(paletteToken, basis), theme.hues ?? {}, basis, documentColors, blockPins);
  const last = labels.length - 1;
  const lastKey = labels.length ? seriesKey(labels[last]) : '';
  const pinned = Object.hasOwn(blockPins, lastKey) || typeof documentColors[lastKey] === 'string';
  if (labels.length > 1 && !pinned && OTHER_SLICE_LABELS.has(labels[last].trim().toLowerCase())) colors[last] = theme.mutedColor;
  return colors;
}

const documentColorCache = new WeakMap<object, Record<string, SeriesColorValue>>();

/**
 * Document-wide colours of a payload that has no live evaluation: pins of
 * `chart_colors`, then one slot per series and donut category key of every chart
 * on every page. Mirrors `document_series_colors` on the server, whose map an
 * evaluation returns instead.
 */
export function documentSeriesColors(payload: unknown): Record<string, SeriesColorValue> {
  if (!payload || typeof payload !== 'object') return {};
  const cached = documentColorCache.get(payload);
  if (cached) return cached;
  const record = payload as Record<string, unknown>;
  // An offline export of an evaluated document embeds the evaluation's map.
  const embedded = record.__series_colors;
  if (embedded && typeof embedded === 'object' && !Array.isArray(embedded)) return embedded as Record<string, SeriesColorValue>;
  const keys: string[] = [];
  const visit = (items: unknown) => {
    if (!Array.isArray(items)) return;
    for (const block of items) {
      if (!block || typeof block !== 'object') continue;
      const value = block as Record<string, unknown>;
      if (value.type === 'chart') {
        const data = normalizeChartData(value);
        keys.push(...(data.chartType === 'donut' ? data.labels : data.series.map((series) => series.label)).map(seriesKey));
      }
      for (const key of ['blocks', 'children', 'items']) visit(value[key]);
    }
  };
  if (Array.isArray(record.pages)) for (const page of record.pages) visit((page as Record<string, unknown> | null)?.blocks);
  else visit(record.blocks);
  const pins = colorPins(record.chart_colors);
  // Built as own data properties: a series may be named "__proto__".
  const result: Record<string, SeriesColorValue> = Object.fromEntries([
    ...Object.entries(pins),
    ...assignSlots(keys.filter((key) => !Object.hasOwn(pins, key))),
  ]);
  documentColorCache.set(payload, result);
  return result;
}

function blockType(block: Record<string, unknown>): string {
  return String(block.type ?? 'unknown');
}

function recordList(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value)
    ? value.filter(
        (item): item is Record<string, unknown> =>
          Boolean(item) && typeof item === 'object' && !Array.isArray(item),
      )
    : [];
}

function toNumber(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string' && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function toTimestamp(value: string): number | null {
  if (!/^\d{4}-\d{2}-\d{2}(?:T.*)?$/.test(value)) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function dateLabel(timestamp: number): string {
  return new Date(timestamp).toISOString().slice(0, 10);
}

function text(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const normalized = value.trim();
  return normalized || null;
}

function memberOf<T extends string>(value: unknown, values: readonly T[]): value is T {
  return typeof value === 'string' && values.includes(value as T);
}

function emptyChartData(): NormalizedChartData {
  return {
    specVersion: CHART_SPEC_VERSION,
    chartType: 'line',
    labels: [],
    series: [],
    xAxis: { type: 'category', label: null, unit: null, min: null, max: null, decimals: null },
    yAxis: { type: 'linear', label: null, unit: null, min: null, max: null, decimals: null },
    stack: false,
    legendPosition: 'bottom',
    paletteToken: 'default',
    sourceIds: [],
    source: null,
    sourceUrl: null,
    observedAt: null,
    description: 'Chart',
    numberFormat: DEFAULT_NUMBER_FORMAT,
    colorPins: {},
  };
}

function decimalsValue(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 && value <= 10 ? value : null;
}

function normalizeAxis(value: unknown, fallback: ChartAxisType): NormalizedChartAxis | null {
  if (value === undefined || value === null) {
    return { type: fallback, label: null, unit: null, min: null, max: null, decimals: null };
  }
  if (typeof value !== 'object' || Array.isArray(value)) return null;
  const axis = value as Record<string, unknown>;
  const type = axis.type ?? fallback;
  if (!memberOf(type, CHART_AXIS_TYPES)) return null;
  return {
    type,
    label: text(axis.label),
    unit: text(axis.unit),
    min: toNumber(axis.min),
    max: toNumber(axis.max),
    decimals: decimalsValue(axis.decimals),
  };
}

function normalizeX(value: unknown, axisType: ChartAxisType): string | number | null {
  if (axisType === 'linear') {
    return toNumber(value);
  }
  if (axisType === 'category' && typeof value === 'number') {
    return Number.isFinite(value) ? numberXText(value) : null;
  }
  if (typeof value !== 'string' && typeof value !== 'number') return null;
  const normalized = String(value).trim();
  if (!normalized) return null;
  if (axisType === 'time' && toTimestamp(normalized) === null) return null;
  return normalized;
}

function numberXText(value: number): string {
  if (Number.isInteger(value)) return String(value);
  const [mantissa, exponent] = value.toExponential(15).split('e');
  return `${mantissa.replace(/0+$/, '').replace(/\.$/, '')}e${Number(exponent)}`;
}

export function chartXLabel(value: string | number): string {
  return typeof value === 'number' ? numberXText(value) : value;
}

function normalizeY(value: unknown, chartType: ChartType): ChartYValue | null {
  if (chartType === 'range') {
    if (!Array.isArray(value) || value.length !== 2) return null;
    const first = toNumber(value[0]);
    const second = toNumber(value[1]);
    if (first === null || second === null) return null;
    return first <= second ? [first, second] : [second, first];
  }
  return toNumber(value);
}

function yValue(value: ChartYValue): number {
  return typeof value === 'number' ? value : (value[0] + value[1]) / 2;
}

function pointTimestamp(point: NormalizedChartPoint): number | null {
  return typeof point.x === 'string' ? toTimestamp(point.x) : null;
}

function orderPoints(points: NormalizedChartPoint[], axisType: ChartAxisType): NormalizedChartPoint[] {
  const deduplicated = Array.from(new Map(points.map((point) => [point.x, point])).values());
  if (axisType === 'category') return deduplicated;
  return deduplicated.sort((a, b) => {
    if (axisType === 'linear') return Number(a.x) - Number(b.x);
    return (pointTimestamp(a) ?? 0) - (pointTimestamp(b) ?? 0);
  });
}

const ISO_PERIOD = /^(\d{4})(?:-(\d{2})(?:-(\d{2}))?|-Q([1-4]))?$/;

/** Start of an ISO year, month, date or quarter label in ms, or null when it is not a valid one. */
function isoPeriodStart(label: string): number | null {
  const match = ISO_PERIOD.exec(label);
  if (!match) return null;
  const year = Number(match[1]);
  const month = match[4] ? (Number(match[4]) - 1) * 3 : match[2] ? Number(match[2]) - 1 : 0;
  const day = match[3] ? Number(match[3]) : 1;
  // Date.UTC maps years 0-99 to 1900-1999.
  const start = new Date(0);
  start.setUTCFullYear(year, month, day);
  // Date rolls over 2025-13 or 2025-02-31; a valid label reads back unchanged.
  const valid = start.getUTCFullYear() === year && start.getUTCMonth() === month && start.getUTCDate() === day;
  return valid && month <= 11 ? start.getTime() : null;
}

function orderedLabels(series: NormalizedChartSeries[], axisType: ChartAxisType): string[] {
  const values = Array.from(new Set(series.flatMap((item) => item.points.map((point) => point.x))));
  if (axisType !== 'category') {
    values.sort((a, b) =>
      axisType === 'linear'
        ? Number(a) - Number(b)
        : (toTimestamp(String(a)) ?? 0) - (toTimestamp(String(b)) ?? 0),
    );
  }
  const labels = values.map(chartXLabel);
  // Categories keep the order of the query unless every label is an ISO period:
  // series with gaps would otherwise interleave months by first appearance.
  const starts = labels.map(isoPeriodStart);
  if (axisType === 'category' && labels.length > 1 && starts.every((start) => start !== null)) {
    const order = new Map(labels.map((label, index) => [label, starts[index] as number]));
    labels.sort((a, b) => (order.get(a)! - order.get(b)!) || (a.length - b.length) || (a < b ? -1 : 1));
  }
  return labels;
}

/**
 * Resolve just the x-axis type from a raw block, without full validation.
 * Used to gate chart chrome (range picker, trend baseline, point pinning)
 * that only makes sense for a real time series — never for categorical or
 * linear-numeric x-axes.
 */
function resolveXAxisType(block: Record<string, unknown>): ChartAxisType {
  const value = block.x_axis;
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const type = (value as Record<string, unknown>).type;
    if (memberOf(type, CHART_AXIS_TYPES)) return type;
  }
  return 'category';
}

export function isTimeSeriesChart(block: Record<string, unknown>): boolean {
  return resolveXAxisType(block) === 'time';
}

export function chartRangeOptions(block: Record<string, unknown>): RangeOption[] {
  if (!isTimeSeriesChart(block)) return [];
  const configured = block.range_selector ?? block.ranges;
  if (Array.isArray(configured) && configured.length > 0) {
    return configured
      .map((item): RangeOption | null => {
        if (typeof item === 'string') return { id: item, label: item.toUpperCase() };
        if (!item || typeof item !== 'object' || Array.isArray(item)) return null;
        const record = item as Record<string, unknown>;
        const id = String(record.id ?? record.value ?? '').trim();
        if (!id) return null;
        return { id, label: String(record.label ?? id.toUpperCase()) };
      })
      .filter((item): item is RangeOption => Boolean(item));
  }
  return [
    { id: '7d', label: '7D' },
    { id: '30d', label: '30D' },
    { id: 'all', label: 'All' },
  ];
}

export function normalizeChartData(
  block: Record<string, unknown>,
  activeRange: RichRangeId = 'all',
  documentNumberFormat: unknown = undefined,
): NormalizedChartData {
  if (
    blockType(block) !== 'chart' ||
    block.spec_version !== CHART_SPEC_VERSION ||
    !memberOf(block.chart_type, CANONICAL_CHART_TYPES)
  ) {
    return emptyChartData();
  }
  const xAxis = normalizeAxis(block.x_axis, 'category');
  const yAxis = normalizeAxis(block.y_axis, 'linear');
  const legendPosition = block.legend_position ?? 'bottom';
  const paletteToken = block.palette_token ?? 'default';
  if (
    !xAxis ||
    !yAxis ||
    !memberOf(legendPosition, CHART_LEGEND_POSITIONS) ||
    !memberOf(paletteToken, CHART_PALETTE_TOKENS)
  ) {
    return emptyChartData();
  }

  const chartType = block.chart_type;
  let series = recordList(block.series)
    .map((item, seriesIndex): NormalizedChartSeries | null => {
      const id = text(item.id) ?? `series-${seriesIndex + 1}`;
      const points = recordList(item.points)
        .map((point): NormalizedChartPoint | null => {
          const x = normalizeX(point.x, xAxis.type);
          const y = normalizeY(point.y, chartType);
          if (x === null || y === null) return null;
          return { x, y, label: text(point.label) };
        })
        .filter((point): point is NormalizedChartPoint => Boolean(point));
      if (points.length === 0) return null;
      return {
        id,
        label: text(item.label) ?? id,
        points: orderPoints(points, xAxis.type),
        stack: text(item.stack),
        unit: unitSpec(item.unit) ? text(item.unit) : null,
        decimals: decimalsValue(item.decimals),
        named: text(item.label) !== null,
      };
    })
    .filter((item): item is NormalizedChartSeries => Boolean(item));

  if (xAxis.type === 'time') series = filterSeriesByRange(series, activeRange);
  return {
    specVersion: CHART_SPEC_VERSION,
    chartType,
    labels: orderedLabels(series, xAxis.type),
    series,
    xAxis,
    yAxis,
    stack: block.stack === true,
    legendPosition,
    paletteToken,
    sourceIds: Array.isArray(block.source_ids)
      ? block.source_ids.map(text).filter((item): item is string => item !== null)
      : [],
    source: text(block.source),
    sourceUrl: text(block.source_url),
    observedAt: text(block.observed_at),
    description: text(block.description) ?? 'Chart',
    numberFormat: resolveNumberFormat(documentNumberFormat, block.number_format),
    colorPins: colorPins(block.series_colors),
  };
}

function chartUnit(data: NormalizedChartData, series: NormalizedChartSeries | null): UnitSpec | null {
  if (series?.unit) return unitSpec(series.unit);
  const axisUnit = legacyAxisUnit(data.yAxis.unit);
  if (axisUnit || series) return axisUnit;
  // Axis ticks without a y-axis unit use the unit every series shares.
  const units = new Set(data.series.map((item) => item.unit));
  const [shared] = units;
  return units.size === 1 && shared ? unitSpec(shared) : null;
}

/**
 * Format a chart value with the series unit, else the y-axis unit. Tooltips and
 * the data table use the full form; axis ticks pass ``compact``.
 * Mirrors ``chart_value_text`` in rich_visuals.py.
 */
export function chartValueText(
  data: NormalizedChartData,
  series: NormalizedChartSeries | null,
  value: ChartYValue,
  compact = false,
): string {
  const decimals = series?.decimals ?? data.yAxis.decimals;
  const one = (number: number) =>
    formatValue(number, { unit: chartUnit(data, series), decimals, numberFormat: data.numberFormat, compact });
  return Array.isArray(value) ? `${one(value[0])}–${one(value[1])}` : one(value as number);
}

/**
 * Slice shares of one donut ring by label (absolute values). A repeated label
 * keeps its last point, exactly as the plotted dataset does.
 */
function seriesShares(series: NormalizedChartSeries): Map<string, number> {
  const values = new Map(series.points.map((point) => [chartXLabel(point.x), Math.abs(yValue(point.y))] as const));
  const total = [...values.values()].reduce((sum, value) => sum + value, 0);
  return total > 0 ? new Map([...values].map(([label, value]) => [label, value / total])) : new Map();
}

function sliceShare(series: NormalizedChartSeries | null, label: string): number | undefined {
  return series ? seriesShares(series).get(label) : undefined;
}

/** Slice shares of a single-series donut by label (absolute values); empty otherwise. */
export function donutShares(data: NormalizedChartData): Map<string, number> {
  const series = data.chartType === 'donut' && data.series.length === 1 ? data.series[0] : null;
  return series ? seriesShares(series) : new Map();
}

export function filterSeriesByRange(
  series: NormalizedChartSeries[],
  range: RichRangeId,
): NormalizedChartSeries[] {
  if (range === 'all') return series;
  const match = /^(\d+)d$/.exec(String(range));
  if (!match) return series;
  const days = Number(match[1]);
  const timestamps = series.flatMap((item) =>
    item.points.map(pointTimestamp).filter((value): value is number => value !== null),
  );
  if (!timestamps.length) return series;
  const max = Math.max(...timestamps);
  const min = max - (days - 1) * 24 * 60 * 60 * 1000;
  return series.map((item) => ({
    ...item,
    points: item.points.filter((point) => {
      const timestamp = pointTimestamp(point);
      return timestamp === null || timestamp >= min;
    }),
  }));
}

export function fillEmptyTimeBuckets(series: NormalizedChartSeries[]): NormalizedChartSeries[] {
  const timestamps = series.flatMap((item) =>
    item.points.map(pointTimestamp).filter((value): value is number => value !== null),
  );
  if (!timestamps.length) return series;
  const start = Math.min(...timestamps);
  const end = Math.max(...timestamps);
  const dayMs = 24 * 60 * 60 * 1000;
  const labels: string[] = [];
  for (let current = start; current <= end; current += dayMs) labels.push(dateLabel(current));

  return series.map((item) => {
    const pointsByLabel = new Map(item.points.map((point) => [point.x, point]));
    return {
      ...item,
      points: labels.map(
        (label) => pointsByLabel.get(label) ?? { x: label, y: 0, label: null },
      ),
    };
  });
}

export function chartPointSummary(
  data: Pick<NormalizedChartData, 'labels' | 'series'>,
  label: string,
): PinnedChartPoint {
  return {
    label,
    values: data.series
      .map((series) => {
        const point = series.points.find((candidate) => chartXLabel(candidate.x) === label);
        return point ? { series: series.label, value: point.y } : null;
      })
      .filter((item): item is { series: string; value: ChartYValue } => item !== null),
  };
}


// --- Series isolation (Grafana legend behaviour) ---------------------------

/**
 * Next set of isolated series after a legend activation. A plain activation
 * isolates the series, or restores everything when it is already the only one
 * shown; an additive one (Cmd/Ctrl-click, long-press) adds or removes it.
 * An empty set means every series is shown.
 */
export function toggleSeriesIsolation(
  selected: ReadonlySet<string>,
  id: string,
  additive: boolean,
): Set<string> {
  if (additive) {
    const next = new Set(selected);
    if (!next.delete(id)) next.add(id);
    return next;
  }
  return selected.size === 1 && selected.has(id) ? new Set() : new Set([id]);
}

/** Series the chart must hide for an isolation set; selections that match no series hide nothing. */
export function hiddenSeriesFor(allIds: readonly string[], selected: ReadonlySet<string>): Set<string> {
  if (!allIds.some((id) => selected.has(id))) return new Set();
  return new Set(allIds.filter((id) => !selected.has(id)));
}

// --- Legend table ----------------------------------------------------------

export type ChartLegendMode = 'inline' | 'table-right' | 'table-bottom' | 'collapsed';
export type LegendColumn = 'last' | 'max' | 'total' | 'avg';

/**
 * Legend presentation for a measured chart width. Pills stay while they fit in
 * two rows; otherwise a narrow chart collapses the legend behind one control,
 * a medium one lists it below, and a wide one lists it beside the plot.
 */
export function chartLegendMode(labels: readonly string[], width: number): ChartLegendMode {
  const available = Math.max(width, 320);
  const pillWidths = labels.reduce((sum, label) => sum + label.length * 6.8 + 40, 0);
  if (labels.length <= 8 && Math.ceil(pillWidths / available) <= 2) return 'inline';
  if (width > 0 && width < 560) return 'collapsed';
  return width >= 900 ? 'table-right' : 'table-bottom';
}

export function legendColumns(data: Pick<NormalizedChartData, 'chartType' | 'stack'>): LegendColumn[] {
  const additive = data.stack || ['bar', 'grouped_bar', 'stacked_bar'].includes(data.chartType);
  return additive ? ['last', 'max', 'total'] : ['last', 'max', 'avg'];
}

export const LEGEND_COLUMN_LABELS: Record<LegendColumn, string> = {
  last: 'Last', max: 'Max', total: 'Total', avg: 'Avg',
};

/** Aggregates of one series in label order; null when it has no numeric point. */
export function chartSeriesStats(
  data: Pick<NormalizedChartData, 'labels'>,
  series: NormalizedChartSeries,
): Record<LegendColumn, number | null> {
  const byLabel = new Map(series.points.map((point) => [chartXLabel(point.x), yValue(point.y)] as const));
  const values = data.labels.map((label) => byLabel.get(label)).filter((value): value is number => value !== undefined);
  if (values.length === 0) return { last: null, max: null, total: null, avg: null };
  const total = values.reduce((sum, value) => sum + value, 0);
  return { last: values[values.length - 1], max: Math.max(...values), total, avg: total / values.length };
}

export function sortLegendRows<T extends { name: string; stats: Record<LegendColumn, number | null> }>(
  rows: readonly T[],
  key: 'name' | LegendColumn | null,
  direction: 'asc' | 'desc',
): T[] {
  if (key === null) return [...rows];
  const sign = direction === 'asc' ? 1 : -1;
  return [...rows].sort((a, b) => {
    if (key === 'name') return sign * a.name.localeCompare(b.name);
    const left = a.stats[key];
    const right = b.stats[key];
    if (left === null || right === null) return left === right ? 0 : left === null ? 1 : -1;
    return sign * (left - right);
  });
}

// --- Tooltip ---------------------------------------------------------------

export interface ChartTooltipRows {
  /** Dataset indexes the tooltip lists, largest value first. */
  shown: number[];
  /** Non-zero series cut by the row limit. */
  more: number;
  /** Formatted sum of every listed and cut value, for additive charts. */
  total: string | null;
}

/**
 * Rows of the tooltip at one x label: visible series with a non-zero value,
 * sorted by value descending and limited to ``limit``. Zero and empty series
 * carry no information and are left out.
 */
export function chartTooltipRows(
  data: NormalizedChartData,
  label: string,
  hidden: ReadonlySet<string>,
  limit: number,
): ChartTooltipRows {
  const entries = data.series
    .map((series, index) => {
      if (hidden.has(series.id)) return null;
      const point = series.points.findLast((candidate) => chartXLabel(candidate.x) === label);
      const value = point ? yValue(point.y) : 0;
      return value === 0 ? null : { index, value };
    })
    .filter((entry): entry is { index: number; value: number } => entry !== null)
    .sort((a, b) => b.value - a.value || a.index - b.index);
  const additive = data.stack || data.chartType === 'stacked_bar';
  const sum = entries.reduce((acc, entry) => acc + entry.value, 0);
  return {
    shown: entries.slice(0, limit).map((entry) => entry.index),
    more: Math.max(0, entries.length - limit),
    total: additive && entries.length > 1 ? chartValueText(data, null, sum) : null,
  };
}

/** Short x tick text: ISO months become MM/YY on narrow charts. */
export function chartTickLabel(label: string, compact: boolean): string {
  const month = compact ? /^(\d{4})-(\d{2})$/.exec(label) : null;
  return month ? `${month[2]}/${month[1].slice(2)}` : label;
}

/** Tiny negative values would stretch a bar axis to the next tick below zero. */
function barAxisFloor(data: NormalizedChartData, stacked: boolean, hidden: ReadonlySet<string>): 0 | undefined {
  const positive = new Map<string, number>();
  const negative = new Map<string, number>();
  let largest = 0;
  let smallest = 0;
  for (const series of data.series) {
    if (hidden.has(series.id)) continue;
    for (const point of series.points) {
      const value = yValue(point.y);
      const key = stacked ? `${series.stack ?? 'default'}|${chartXLabel(point.x)}` : `${series.id}|${chartXLabel(point.x)}`;
      const bucket = value < 0 ? negative : positive;
      const next = (bucket.get(key) ?? 0) + value;
      bucket.set(key, next);
      if (value < 0) smallest = Math.min(smallest, next);
      else largest = Math.max(largest, next);
    }
  }
  return smallest < 0 && -smallest <= largest * 0.02 ? 0 : undefined;
}

type RenderedChartType = 'line' | 'bar' | 'doughnut';

function renderedChartType(chartType: ChartType): RenderedChartType {
  if (chartType === 'donut') return 'doughnut';
  return ['line', 'area', 'sparkline'].includes(chartType) ? 'line' : 'bar';
}

function colorWithAlpha(color: string, alpha: number): string {
  const rgb = parseCssColor(color);
  return rgb ? `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, ${alpha})` : color;
}

interface CanvasGradientContext {
  chart: {
    ctx: CanvasRenderingContext2D;
    chartArea?: { top: number; bottom: number };
  };
}

function canvasGradient(
  context: CanvasGradientContext,
  color: string,
  topAlpha: number,
  bottomAlpha = 0.03,
): CanvasGradient | string {
  const { chart } = context;
  if (!chart.chartArea) return colorWithAlpha(color, topAlpha);
  const gradient = chart.ctx.createLinearGradient(0, chart.chartArea.top, 0, chart.chartArea.bottom);
  gradient.addColorStop(0, colorWithAlpha(color, topAlpha));
  gradient.addColorStop(1, colorWithAlpha(color, bottomAlpha));
  return gradient;
}

function axisTitle(axis: NormalizedChartAxis, valueAxis: boolean): string | undefined {
  // A value axis carries its unit in every tick, so its title is the label only.
  if (valueAxis) return axis.label ?? undefined;
  const parts = [axis.label, axis.unit ? `(${axis.unit})` : null].filter(
    (value): value is string => value !== null,
  );
  return parts.length > 0 ? parts.join(' ') : undefined;
}

/** Shown for a point a series does not have; mirrors ``MISSING_VALUE`` in rich_visuals.py. */
export const MISSING_CHART_VALUE = '–';

/**
 * Data table heading of a series: a lone series without an authored label is named by the
 * y-axis label, else the chart title, never by its id. Mirrors ``chart_series_heading``.
 */
export function chartSeriesHeading(
  normalized: Pick<NormalizedChartData, 'series' | 'yAxis'>,
  series: NormalizedChartSeries,
  title: string,
): string {
  if (normalized.series.length === 1 && !series.named) {
    return normalized.yAxis.label || title || series.label;
  }
  return series.label;
}

/**
 * Theme-resolved colors for chart chrome and series. Charts are drawn on a
 * <canvas> and cannot read CSS custom properties, so the host component
 * (RichChart.svelte) resolves the live `--rich-*` tokens of the current theme
 * and skin and passes concrete colour strings in. The defaults describe the
 * dark slate theme for callers (and tests) without a live theme.
 */
export interface ChartThemeColors {
  /** Gridline stroke color, should already include the desired opacity. */
  gridColor: string;
  /** Axis tick label color. */
  tickColor: string;
  /** Axis title / donut-center / high-emphasis text color. */
  textColor: string;
  /** Muted neutral for a trailing catch-all ("Other") donut slice. */
  mutedColor: string;
  /** Card surface: the separator between stacked bar segments and donut slices. */
  surfaceColor?: string;
  /** Font family of the surrounding Rich document. */
  fontFamily?: string;
  /** Theme colours series palettes are derived from. */
  basis?: ChartPaletteBasis;
  /** The theme's renditions of the chart hue tokens (`--chart-hue-*`). */
  hues?: ChartHueColors;
}

export const DEFAULT_CHART_THEME: ChartThemeColors = {
  gridColor: `color-mix(in srgb, ${cssRgb({ r: 148, g: 163, b: 184 })} 28%, transparent)`,
  tickColor: cssRgb({ r: 203, g: 213, b: 225 }),
  textColor: cssRgb({ r: 248, g: 250, b: 252 }),
  surfaceColor: cssRgb(DEFAULT_PALETTE_BASIS.surface),
  basis: DEFAULT_PALETTE_BASIS,
  get mutedColor() { return this.tickColor; },
};

function axisTicks(
  axis: NormalizedChartAxis,
  category: boolean,
  theme: ChartThemeColors,
  valueText: ((value: number) => string) | null,
  compact = false,
  longLabels = false,
): {
  color: string;
  maxRotation: number;
  autoSkip: boolean;
  autoSkipPadding: number;
  padding: number;
  font: { size: number };
  maxTicksLimit?: number;
  callback: (this: { getLabelForValue(value: number): string }, value: string | number) => string;
} {
  return {
    color: theme.tickColor,
    // Skipping labels beats rotating them: overlapping 45° text is unreadable.
    maxRotation: category && !compact && longLabels ? 45 : 0,
    autoSkip: true,
    autoSkipPadding: 10,
    padding: 6,
    font: { size: 11 },
    ...(!category ? { maxTicksLimit: 8 } : {}),
    callback: function (this: { getLabelForValue(value: number): string }, value: string | number): string {
      if (valueText && !category) return valueText(Number(value));
      const label = category ? chartTickLabel(this.getLabelForValue(Number(value)), compact) : value;
      return axis.unit ? `${label} ${axis.unit}` : String(label);
    },
  };
}

export interface ChartLayoutOptions {
  /** Phone-sized chart: shorter tooltip, abbreviated and unrotated ticks. */
  compact?: boolean;
  /** Touch screen: a tap keeps its tooltip until the next tap, because browsers send a mouseout right after it. */
  touch?: boolean;
  /** Draw the tooltip as DOM in the host instead of on the canvas. */
  externalTooltip?: (context: { chart: unknown; tooltip: unknown }) => void;
}

/** Marker radius per point: none on a dense series, except on isolated points. */
function markerRadii(values: readonly (unknown | null)[], sparkline: boolean): number[] {
  const present = (index: number) => values[index] !== null && values[index] !== undefined;
  const dense = values.filter((_, index) => present(index)).length > DENSE_LINE_POINTS;
  return values.map((_, index) => {
    if (sparkline || !present(index)) return 0;
    const isolated = !present(index - 1) && !present(index + 1);
    return dense && !isolated ? 0 : 3;
  });
}

/** Series with more points than this draw no markers except on hover. */
export const DENSE_LINE_POINTS = 16;

export function neutralChartConfig(
  block: Record<string, unknown>,
  activeRange: RichRangeId = 'all',
  hiddenSeries: Set<string> = new Set(),
  theme: ChartThemeColors = DEFAULT_CHART_THEME,
  reducedMotion = false,
  documentNumberFormat: unknown = undefined,
  layout: ChartLayoutOptions = {},
  documentColors: Readonly<Record<string, SeriesColorValue>> = {},
): ChartConfiguration<ChartJsType> | null {
  if (blockType(block) !== 'chart') return null;
  const compact = layout.compact ?? false;
  const normalized = normalizeChartData(block, activeRange, documentNumberFormat);
  if (normalized.series.length === 0) return null;
  const chartType = renderedChartType(normalized.chartType);
  const isArea = normalized.chartType === 'area';
  const isSparkline = normalized.chartType === 'sparkline';
  const isDonut = normalized.chartType === 'donut';
  const isRange = normalized.chartType === 'range';
  const isProgress = normalized.chartType === 'progress';
  const stacked = normalized.chartType === 'stacked_bar' || normalized.stack;
  const colors = chartSeriesColors(normalized, theme, documentColors);
  const xAxis = isProgress ? normalized.yAxis : normalized.xAxis;
  const yAxis = isProgress ? normalized.xAxis : normalized.yAxis;
  const tickValue = (value: number) => chartValueText(normalized, null, value, true);
  const shares = donutShares(normalized);
  const sliceColorList = isDonut
    ? chartCategoryColors(normalized.labels, normalized.paletteToken, theme, documentColors, normalized.colorPins)
    : [];
  const separator = theme.surfaceColor ?? DEFAULT_CHART_THEME.surfaceColor;
  const denseBars = chartType === 'bar' && normalized.labels.length > 12;
  const axisFloor = chartType === 'bar' && !isProgress && normalized.yAxis.min === null
    ? barAxisFloor(normalized, stacked, hiddenSeries)
    : undefined;
  // Short labels (months, dates) are skipped instead of rotated.
  const longLabels = normalized.labels.some((label) => label.length > 10);
  // A dense series reads as a line: markers appear only on the point under the pointer.
  // A lone observation has no segment, so it keeps its marker.
  // The tooltip lists the top rows only; a phone chart is short, so it gets fewer.
  const tooltipLimit = compact ? 4 : 12;
  const sortedTooltip = !isDonut && !isRange && !isProgress && !isSparkline;
  const tooltipRows = (label: string) => chartTooltipRows(normalized, label, hiddenSeries, tooltipLimit);

  return {
    type: chartType,
    data: {
      labels: normalized.labels,
      datasets: normalized.series.map((series, index) => {
        const color = colors[index];
        const valuesByLabel = new Map<string, number | [number, number]>(
          series.points.map((point) => {
            const value = isRange && Array.isArray(point.y)
              ? [point.y[0], point.y[1]] as [number, number]
              : yValue(point.y);
            return [chartXLabel(point.x), value];
          }),
        );
        const data = normalized.labels.map((label) => valuesByLabel.get(label) ?? null);
        return {
          cognisSeriesId: series.id,
          label: series.label,
          data,
          borderColor: isDonut ? separator : stacked && chartType === 'bar' ? separator : color,
          backgroundColor: isDonut
            ? sliceColorList
            : chartType === 'bar'
              ? color
              : (context: CanvasGradientContext) => canvasGradient(context, color, 0.32),
          borderWidth: isDonut ? 2 : chartType === 'bar' ? (stacked ? 1 : 0) : 2,
          tension: 0.28,
          fill: isArea,
          pointRadius: markerRadii(data, isSparkline),
          pointHoverRadius: isSparkline ? 0 : 5,
          pointBackgroundColor: color,
          pointBorderColor: separator,
          stack: series.stack ?? (stacked ? 'default' : undefined),
          hidden: hiddenSeries.has(series.id),
          ...(chartType === 'bar'
            ? {
                borderRadius: stacked ? 0 : 2,
                borderSkipped: false,
                // Cap bar thickness so a handful of categories don't stretch into
                // oversized blocks; many categories use the width they have.
                maxBarThickness: denseBars ? 48 : 96,
                categoryPercentage: denseBars ? 0.9 : stacked ? 0.7 : 0.6,
                barPercentage: denseBars ? 0.92 : 0.86,
              }
            : {}),
          ...(isDonut ? { hoverOffset: 4 } : {}),
        };
      }),
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      ...(layout.touch ? { events: ['mousemove', 'click', 'touchstart', 'touchmove'] as ('mousemove' | 'click' | 'touchstart' | 'touchmove')[] } : {}),
      font: { family: theme.fontFamily, size: 12 },
      color: theme.tickColor,
      // Doughnut arcs otherwise meet the canvas edge exactly in constrained
      // cards, where antialiasing can visibly crop the lower curve.
      layout: { padding: isDonut ? 14 : { top: 4, right: 6 } },
      indexAxis: isProgress ? 'y' : 'x',
      animation: { duration: reducedMotion || isSparkline ? 0 : 240, easing: 'easeOutQuart' },
      // Index mode with intersect:false picks the slice whose centre is nearest
      // along x, not the slice under the pointer, so donuts hit-test by arc.
      interaction: isDonut
        ? { mode: 'point', intersect: true }
        : { mode: 'index', axis: isProgress ? 'y' : 'x', intersect: false },
      plugins: {
        legend: {
          display: false,
          position: normalized.legendPosition === 'none' ? 'top' : normalized.legendPosition,
        },
        tooltip: {
          enabled: !isSparkline && !layout.externalTooltip,
          ...(layout.externalTooltip && !isSparkline
            ? { external: layout.externalTooltip as never }
            : {}),
          ...(isDonut ? { mode: 'point' as const, intersect: true } : { mode: 'index' as const, intersect: false }),
          ...(sortedTooltip
            ? {
                itemSort: (a: { raw: unknown }, b: { raw: unknown }) => Number(b.raw) - Number(a.raw),
                filter: (item: { dataIndex: number; datasetIndex: number }) =>
                  tooltipRows(normalized.labels[item.dataIndex]).shown.includes(item.datasetIndex),
              }
            : {}),
          callbacks: {
            labelColor: (context) => {
              const color = isDonut ? sliceColorList[context.dataIndex] : colors[context.datasetIndex];
              return { borderColor: color, backgroundColor: color, borderWidth: 0, borderRadius: 2 };
            },
            footer: (items) => {
              if (!sortedTooltip || items.length === 0) return [];
              const rows = tooltipRows(normalized.labels[items[0].dataIndex]);
              return [
                ...(rows.more > 0 ? [`… and ${rows.more} more`] : []),
                ...(rows.total ? [`Total: ${rows.total}`] : []),
              ];
            },
            label: (context) => {
              const series = normalized.series[context.datasetIndex] ?? null;
              if (isRange && Array.isArray(context.raw)) {
                return `${context.dataset.label ?? ''}: ${chartValueText(normalized, series, context.raw as [number, number])}`;
              }
              const value = isDonut
                ? Number(context.parsed)
                : isProgress
                  ? context.parsed.x
                  : context.parsed.y;
              const text = chartValueText(normalized, series, value ?? 0);
              if (isDonut) {
                // A slice is named by its category; the series label is often a generated id.
                // Each ring is its own whole, so the share is within the hovered series.
                const share = normalized.series.length === 1
                  ? shares.get(String(context.label))
                  : sliceShare(series, String(context.label));
                // A series without an explicit label only has its id, which is not shown.
                const named = series !== null && series.label !== series.id;
                const name = normalized.series.length > 1 && named ? `${context.label} · ${series.label}` : String(context.label);
                return `${name}: ${text}${share === undefined ? '' : ` (${formatPercentShare(share, normalized.numberFormat)})`}`;
              }
              return `${context.dataset.label ?? ''}: ${text}`;
            },
          },
        },
      },
      scales: isDonut || isSparkline
        ? {}
        : {
            x: {
              type: xAxis.type === 'time' ? 'category' : xAxis.type,
              beginAtZero: isProgress || xAxis.min === null,
              min: xAxis.min ?? undefined,
              max: xAxis.max ?? undefined,
              stacked,
              title: {
                display: Boolean(axisTitle(xAxis, isProgress)),
                text: axisTitle(xAxis, isProgress),
                color: theme.textColor,
                font: { size: 12, weight: 600 },
              },
              grid: { color: theme.gridColor, display: isProgress || xAxis.type === 'linear', drawTicks: false },
              border: { color: theme.gridColor },
              ticks: axisTicks(xAxis, xAxis.type !== 'linear', theme, isProgress ? tickValue : null, compact, longLabels),
            },
            y: {
              type: yAxis.type === 'time' ? 'category' : yAxis.type,
              beginAtZero: !isProgress && yAxis.min === null,
              min: yAxis.min ?? (isProgress ? undefined : axisFloor),
              max: yAxis.max ?? undefined,
              stacked,
              title: {
                display: Boolean(axisTitle(yAxis, !isProgress)),
                text: axisTitle(yAxis, !isProgress),
                color: theme.textColor,
                font: { size: 12, weight: 600 },
              },
              grid: { color: theme.gridColor, drawTicks: false },
              border: { display: false },
              ticks: axisTicks(yAxis, yAxis.type !== 'linear', theme, isProgress ? null : tickValue, compact, longLabels),
            },
          },
    },
  };
}
