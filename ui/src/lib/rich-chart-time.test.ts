import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { CHART_SPEC_VERSION, neutralChartConfig, normalizeChartData } from './rich-data';
import { parseInterval, parseTime, resolveInterval, timeTicks } from './rich-chart-time';

// Shared with tests/unit/test_chart_time.py so the viewer and the static renderer agree.
const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), '../tests/fixtures/chart_time.json'), 'utf8'),
) as {
  intervals: { valid: Record<string, unknown>; invalid: string[] };
  auto: { name: string; interval: string; span_ms: number; width: number; expected: string }[];
  buckets: {
    name: string;
    time_zone: string;
    time_bucket: Record<string, unknown>;
    points: [string, number][];
    labels: string[];
    values: (number | null)[];
  }[];
  ticks: { name: string; time_zone: string; locale?: string; low: string; high: string; width: number; labels: string[] }[];
};

const ODOMETER: [string, number][] = [
  ['2021-05-24', 10000], ['2023-06-09', 40000], ['2024-07-23', 55000], ['2025-06-24', 70000],
  ['2026-08-04', 88000], ['2026-08-13', 88500], ['2026-11-27', 92000],
];

function chart(points: [string, number][], fields: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    type: 'chart',
    spec_version: CHART_SPEC_VERSION,
    chart_type: 'line',
    series: [{ label: 'km', points: points.map(([x, y]) => ({ x, y })) }],
    ...fields,
  };
}

describe('rich chart time axis', () => {
  it('plots ISO date x values without an x-axis type on a proportional time scale', () => {
    const config = neutralChartConfig(chart(ODOMETER));
    const x = config?.options?.scales?.x as { type: string; min: number; max: number };

    expect(x.type).toBe('linear');
    expect(x.min).toBe(Date.UTC(2021, 4, 24));
    expect(x.max).toBe(Date.UTC(2026, 10, 27));
    expect(config?.data.datasets[0].data[4]).toEqual({ x: Date.UTC(2026, 7, 4), y: 88000 });
  });

  it.each([
    ['bar', { chart_type: 'bar' }],
    ['explicit category', { x_axis: { type: 'category' } }],
  ])('keeps %s x values as category slots', (_name, fields) => {
    const config = neutralChartConfig(chart(ODOMETER, fields));

    expect((config?.options?.scales?.x as { type: string }).type).toBe('category');
    expect(config?.data.datasets[0].data[0]).toBe(10000);
  });

  it('labels a five year range with years in the document timezone', () => {
    const config = neutralChartConfig(chart(ODOMETER), 'all', new Set(), undefined, false, undefined, { timeZone: 'Europe/Prague' });
    const x = config?.options?.scales?.x as unknown as {
      afterBuildTicks: (scale: { width: number; ticks: { value: number }[] }) => void;
      ticks: { callback: (value: number) => string };
    };
    const scale = { width: 520, ticks: [] as { value: number }[] };
    x.afterBuildTicks(scale);

    expect(scale.ticks.map((tick) => x.ticks.callback(tick.value))).toEqual(['2022', '2024', '2026']);
  });

  it('labels dates in the document locale with the year where it changes', () => {
    const points: [string, number][] = [['2025-11-20', 1], ['2026-01-20', 2], ['2026-02-20', 3]];
    const config = neutralChartConfig(
      chart(points), 'all', new Set(), undefined, false, { locale: 'cs-CZ' }, { timeZone: 'Europe/Prague' },
    );
    const x = config?.options?.scales?.x as unknown as {
      afterBuildTicks: (scale: { width: number; ticks: { value: number }[] }) => void;
      ticks: { callback: (value: number) => string };
    };
    const scale = { width: 520, ticks: [] as { value: number }[] };
    x.afterBuildTicks(scale);

    expect(scale.ticks.map((tick) => x.ticks.callback(tick.value))).toEqual(['1. 12. 2025', '1. 1. 2026', '1. 2.']);
  });

  it('leaves a gap only for an empty bucket of a null fill', () => {
    const gaps = neutralChartConfig(chart(ODOMETER, { time_bucket: { interval: '1y', aggregate: 'last', fill: 'null' } }));
    const joined = neutralChartConfig(chart(ODOMETER, { time_bucket: { interval: '1y', aggregate: 'last' } }));

    expect(gaps?.data.datasets[0]).toMatchObject({ spanGaps: false });
    expect((gaps?.data.datasets[0].data as unknown as { y: number | null }[]).map((point) => point.y))
      .toEqual([10000, null, 40000, 55000, 70000, 92000]);
    expect(joined?.data.datasets[0]).toMatchObject({ spanGaps: true });
  });

  it('applies a series aggregate over the bucket aggregate', () => {
    const block = chart([['2026-01-01', 1], ['2026-01-02', 3]], { time_bucket: { interval: '1M' } });
    (block.series as Record<string, unknown>[]).push({
      label: 'cost', aggregate: 'sum', points: [{ x: '2026-01-01', y: 1 }, { x: '2026-01-02', y: 3 }],
    });

    expect(normalizeChartData(block).series.map((series) => series.points[0].y)).toEqual([2, 4]);
  });

  it('re-buckets an auto interval for the chart width', () => {
    const points: [string, number][] = [];
    for (let day = 1; day <= 7; day += 1) {
      for (let hour = 0; hour < 24; hour += 1) {
        points.push([`2026-11-0${day}T${String(hour).padStart(2, '0')}:00:00Z`, 1]);
      }
    }
    const block = chart(points, { time_bucket: { aggregate: 'count' } });

    expect(normalizeChartData(block, 'all', undefined, { width: 100 }).labels.slice(0, 2))
      .toEqual(['2026-11-01 00:00', '2026-11-01 02:00']);
    expect(normalizeChartData(block, 'all', undefined, { width: 600 }).labels.slice(0, 2))
      .toEqual(['2026-11-01 00:00', '2026-11-01 01:00']);
  });

  it('orders connect-filled monthly buckets across series by time', () => {
    const block = chart([['2026-03-10', 1], ['2026-05-10', 1]], { time_bucket: { interval: '1M' } });
    (block.series as Record<string, unknown>[]).push({
      label: 'b', points: [{ x: '2026-06-10', y: 1 }, { x: '2026-04-10', y: 1 }],
    });

    expect(normalizeChartData(block).labels).toEqual(['2026-03', '2026-04', '2026-05', '2026-06']);
  });

  it('reads short ISO offsets like the static renderer', () => {
    expect(parseTime('2026-01-01T12:30:00+01')).toBe(Date.UTC(2026, 0, 1, 11, 30));
    expect(parseTime('2026-01-01T12:30:00+0130')).toBe(Date.UTC(2026, 0, 1, 11));
    expect(parseTime('2026-01-01T12:30:00')).toBe(Date.UTC(2026, 0, 1, 12, 30));
    expect(parseTime('1970-01-01T00:00:01.001Z')).toBe(1001);
    expect(parseTime('2026-01-01T123000Z')).toBe(1767270600000);
    expect(parseTime('0001-01-01')).toBe(-62135596800000);
    expect(parseTime('9999-12-31')).toBe(253402214400000);
    expect(parseTime('0000-01-01')).toBeNull();
  });

  it.each(fixture.buckets)('$name', (bucketCase) => {
    const normalized = normalizeChartData(
      chart(bucketCase.points, { time_bucket: bucketCase.time_bucket }),
      'all',
      undefined,
      { timeZone: bucketCase.time_zone },
    );
    const byLabel = new Map(normalized.series[0].points.map((point) => [point.x, point.y]));

    expect(normalized.labels).toEqual(bucketCase.labels);
    expect(bucketCase.labels.map((label) => byLabel.get(label) ?? null)).toEqual(bucketCase.values);
  });

  it.each(fixture.auto)('$name', (autoCase) => {
    const spec = parseInterval(autoCase.interval);
    expect(spec).not.toBeNull();
    const resolved = resolveInterval(spec!, 0, autoCase.span_ms, autoCase.width);

    expect(`${resolved.count}${resolved.unit}`).toBe(autoCase.expected);
  });

  it.each(fixture.ticks)('ticks: $name', (tickCase) => {
    const { labels } = timeTicks(
      parseTime(tickCase.low)!, parseTime(tickCase.high)!, tickCase.width, tickCase.time_zone, tickCase.locale ?? 'en-US',
    );

    expect(labels).toEqual(tickCase.labels);
  });

  it('accepts the Grafana interval syntax and nothing else', () => {
    for (const value of Object.keys(fixture.intervals.valid)) expect(parseInterval(value), value).not.toBeNull();
    for (const value of fixture.intervals.invalid) expect(parseInterval(value), value).toBeNull();
    expect(normalizeChartData(chart(ODOMETER, { time_bucket: { interval: 'month' } })).series).toEqual([]);
  });
});
