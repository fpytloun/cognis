import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

import { assignSeriesSlots, buildSeriesPalette, DEFAULT_PALETTE_BASIS } from './rich-chart-colors';
import {
  CHART_SPEC_VERSION,
  chartLegendMode,
  chartSeriesColors,
  chartSeriesStats,
  chartTickLabel,
  chartTooltipRows,
  DEFAULT_CHART_THEME,
  hiddenSeriesFor,
  neutralChartConfig,
  normalizeChartData,
  sortLegendRows,
  toggleSeriesIsolation,
} from './rich-data';

const months = ['2024-11', '2024-12', '2025-01', '2025-02', '2025-03', '2025-04'];

function stacked(series: { label: string; values: Record<string, number> }[], extra: Record<string, unknown> = {}) {
  return {
    type: 'chart',
    spec_version: CHART_SPEC_VERSION,
    chart_type: 'stacked_bar',
    x_axis: { type: 'category' },
    y_axis: { type: 'linear', unit: 'CZK' },
    series: series.map((item, index) => ({
      id: `s${index}`,
      label: item.label,
      points: Object.entries(item.values).map(([x, y]) => ({ x, y })),
    })),
    ...extra,
  };
}

describe('chart label order', () => {
  it('sorts ISO months chronologically even when series first mention them out of order', () => {
    const data = normalizeChartData(stacked([
      { label: 'A', values: { '2025-03': 1, '2024-11': 2 } },
      { label: 'B', values: { '2025-01': 1, '2025-04': 3, '2024-12': 1 } },
    ]));
    expect(data.labels).toEqual(['2024-11', '2024-12', '2025-01', '2025-03', '2025-04']);
  });

  it('keeps the order of the query for other categories', () => {
    const data = normalizeChartData(stacked([
      { label: 'A', values: { Zebra: 1, Apple: 2 } },
      { label: 'B', values: { Mango: 1, Apple: 1 } },
    ]));
    expect(data.labels).toEqual(['Zebra', 'Apple', 'Mango']);
  });

  it('aligns every series to the shared label order, with gaps as null', () => {
    const config = neutralChartConfig(stacked([
      { label: 'A', values: { '2025-03': 1, '2024-11': 2 } },
      { label: 'B', values: { '2025-01': 5 } },
    ]));
    expect(config?.data.labels).toEqual(['2024-11', '2025-01', '2025-03']);
    expect(config?.data.datasets.map((dataset) => dataset.data)).toEqual([[2, null, 1], [null, 5, null]]);
  });
});

describe('label order edge cases', () => {
  it('orders years below 100 correctly', () => {
    const early = normalizeChartData(stacked([{ label: 'A', values: { '0099': 1, '0050': 1 } }]));
    expect(early.labels).toEqual(['0050', '0099']);
  });

  it('orders mixed ISO periods by the start of the period and keeps source order for invalid ones', () => {
    const mixed = normalizeChartData(stacked([{ label: 'A', values: { '2025-08': 1, '2025-Q1': 1, '2025': 1, '2024-12': 1 } }]));
    expect(mixed.labels).toEqual(['2024-12', '2025', '2025-Q1', '2025-08']);
    const invalid = normalizeChartData(stacked([{ label: 'A', values: { '2025-13': 1, '2024-01': 1 } }]));
    expect(invalid.labels).toEqual(['2025-13', '2024-01']);
  });
});

describe('tooltip on numeric axes', () => {
  it('filters by data index, not by the label Chart.js formats', () => {
    const config = neutralChartConfig({
      ...stacked([{ label: 'A', values: {} }]),
      chart_type: 'line',
      x_axis: { type: 'linear' },
      series: [{ id: 'a', label: 'A', points: [{ x: 1000, y: 5 }, { x: 2000, y: 7 }] }],
    });
    const filter = config?.options?.plugins?.tooltip?.filter as (item: { dataIndex: number; datasetIndex: number }) => boolean;
    expect(filter({ dataIndex: 1, datasetIndex: 0 })).toBe(true);
  });
});

describe('line markers', () => {
  const lineOf = (...series: { id: string; points: (number | null)[] }[]) => neutralChartConfig({
    ...stacked([{ label: 'A', values: {} }]),
    chart_type: 'line',
    series: series.map((item) => ({
      id: item.id,
      label: item.id,
      points: item.points.flatMap((y, index) => (y === null ? [] : [{ x: `P${String(index).padStart(2, '0')}`, y }])),
    })),
  });
  const radii = (config: ReturnType<typeof lineOf>, index = 0) =>
    (config?.data.datasets[index] as unknown as { pointRadius: number[]; pointHoverRadius: number });
  const run = (count: number) => Array.from({ length: count }, (_, index) => index);

  it('draws markers on short series and only on hover for dense ones', () => {
    expect(radii(lineOf({ id: 'a', points: run(16) })).pointRadius.every((radius) => radius === 3)).toBe(true);
    const dense = radii(lineOf({ id: 'a', points: run(17) }));
    expect(dense.pointRadius.every((radius) => radius === 0)).toBe(true);
    expect(dense.pointHoverRadius).toBe(5);
  });

  it('decides per series and keeps the marker of an isolated point', () => {
    const sparse: (number | null)[] = run(17).map((index) => (index === 8 ? 5 : null));
    const config = lineOf({ id: 'dense', points: run(17) }, { id: 'sparse', points: sparse });
    expect(radii(config, 0).pointRadius.every((radius) => radius === 0)).toBe(true);
    expect(radii(config, 1).pointRadius.filter((radius) => radius > 0)).toEqual([3]);
  });
});

describe('legend isolation', () => {
  const ids = ['a', 'b', 'c'];

  it('isolates on click and restores all on a second click', () => {
    const isolated = toggleSeriesIsolation(new Set(), 'b', false);
    expect([...hiddenSeriesFor(ids, isolated)]).toEqual(['a', 'c']);
    expect(toggleSeriesIsolation(isolated, 'b', false).size).toBe(0);
    expect(hiddenSeriesFor(ids, new Set()).size).toBe(0);
  });

  it('switches isolation to another series on a plain click', () => {
    const next = toggleSeriesIsolation(new Set(['a']), 'c', false);
    expect([...next]).toEqual(['c']);
  });

  it('adds and removes series with the modifier', () => {
    const two = toggleSeriesIsolation(toggleSeriesIsolation(new Set(), 'a', true), 'c', true);
    expect([...hiddenSeriesFor(ids, two)]).toEqual(['b']);
    const one = toggleSeriesIsolation(two, 'a', true);
    expect([...hiddenSeriesFor(ids, one)]).toEqual(['a', 'b']);
    expect(hiddenSeriesFor(ids, toggleSeriesIsolation(one, 'c', true)).size).toBe(0);
  });
});

describe('tooltip', () => {
  const data = normalizeChartData(stacked([
    { label: 'Small', values: { '2025-01': 5 } },
    { label: 'Zero', values: { '2025-01': 0 } },
    { label: 'Big', values: { '2025-01': 50 } },
    { label: 'Empty', values: { '2025-02': 9 } },
    { label: 'Mid', values: { '2025-01': 20 } },
  ]));

  it('lists non-zero series by value, descending, with a total', () => {
    const rows = chartTooltipRows(data, '2025-01', new Set(), 12);
    expect(rows.shown.map((index) => data.series[index].label)).toEqual(['Big', 'Mid', 'Small']);
    expect(rows.more).toBe(0);
    expect(rows.total).toMatch(/75/);
  });

  it('limits long lists and counts the rest, while the total stays complete', () => {
    const rows = chartTooltipRows(data, '2025-01', new Set(), 2);
    expect(rows.shown).toHaveLength(2);
    expect(rows.more).toBe(1);
    expect(rows.total).toMatch(/75/);
  });

  it('leaves out hidden series and shows no total for a single row', () => {
    const rows = chartTooltipRows(data, '2025-01', new Set(['s0', 's4']), 12);
    expect(rows.shown.map((index) => data.series[index].label)).toEqual(['Big']);
    expect(rows.total).toBeNull();
  });

  it('shows no total for a non-additive chart', () => {
    const line = normalizeChartData({ ...stacked([
      { label: 'A', values: { '2025-01': 5 } }, { label: 'B', values: { '2025-01': 7 } },
    ]), chart_type: 'line' });
    expect(chartTooltipRows(line, '2025-01', new Set(), 12).total).toBeNull();
  });
});

describe('axes', () => {
  it('starts bar axes at zero when only a negligible negative sliver exists', () => {
    const config = neutralChartConfig(stacked([
      { label: 'A', values: { '2025-01': 200, '2025-02': 150 } },
      { label: 'B', values: { '2025-01': -0.3 } },
    ]));
    expect((config?.options?.scales?.y as { min?: number }).min).toBe(0);
  });

  it('keeps a real negative series when the positive one is isolated away', () => {
    const config = neutralChartConfig(stacked([
      { label: 'Big', values: { '2025-01': 1000 } },
      { label: 'Refund', values: { '2025-01': -10 } },
    ]), 'all', new Set(['s0']));
    expect((config?.options?.scales?.y as { min?: number }).min).toBeUndefined();
  });

  it('keeps real negative values', () => {
    const config = neutralChartConfig(stacked([
      { label: 'A', values: { '2025-01': 200 } },
      { label: 'B', values: { '2025-01': -80 } },
    ]));
    expect((config?.options?.scales?.y as { min?: number }).min).toBeUndefined();
  });

  it('abbreviates ISO months on narrow charts only', () => {
    expect(chartTickLabel('2024-11', true)).toBe('11/24');
    expect(chartTickLabel('2024-11', false)).toBe('2024-11');
    expect(chartTickLabel('Q4', true)).toBe('Q4');
  });

  it('uses solid fills with a separator for stacked bars', () => {
    const config = neutralChartConfig(stacked([{ label: 'A', values: { '2025-01': 1 } }]));
    const dataset = config?.data.datasets[0] as unknown as Record<string, unknown>;
    expect(typeof dataset.backgroundColor).toBe('string');
    expect(dataset.borderWidth).toEqual([1]);
  });

  it('draws no separator stroke for zero or empty stacked segments', () => {
    const config = neutralChartConfig(stacked([
      { label: 'Fuel', values: { '2022': 0, '2023': 1200 } },
      { label: 'Service', values: { '2023': 0, '2024': 800 } },
    ]));
    const widths = config?.data.datasets.map((dataset) => (dataset as unknown as Record<string, unknown>).borderWidth);
    // Labels are 2022, 2023, 2024; Fuel has no 2024 point and Service no 2022 point.
    expect(widths).toEqual([[0, 1, 0], [0, 0, 1]]);
  });

  it('draws no stroke for zero-filled yearly buckets', () => {
    const config = neutralChartConfig(stacked([
      { label: 'Fuel', values: { '2021-04-01': 300, '2023-03-01': 1200 } },
      { label: 'Tyres', values: { '2021-06-01': 0, '2023-05-01': 400 } },
    ], { x_axis: undefined, time_bucket: { interval: '1y', aggregate: 'sum', fill: 'zero' } }));
    const widths = config?.data.datasets.map((dataset) => (dataset as unknown as Record<string, unknown>).borderWidth);
    // Buckets 2021, 2022 (filled with zero) and 2023.
    expect(widths).toEqual([[1, 0, 1], [0, 0, 1]]);
  });
});

describe('legend', () => {
  it('keeps few short series inline and collapses many on a phone', () => {
    expect(chartLegendMode(['A', 'B', 'C'], 390)).toBe('inline');
    const many = Array.from({ length: 22 }, (_, index) => `Category number ${index}`);
    expect(chartLegendMode(many, 390)).toBe('collapsed');
    expect(chartLegendMode(many, 700)).toBe('table-bottom');
    expect(chartLegendMode(many, 1200)).toBe('table-right');
  });

  it('moves a few long names to a list when pills would wrap past two rows', () => {
    const longNames = Array.from({ length: 6 }, (_, index) => `A very long category name ${index} (details)`);
    expect(chartLegendMode(longNames, 390)).toBe('collapsed');
  });

  it('sorts rows by a column, nulls last', () => {
    const row = (name: string, last: number | null) => ({ name, stats: { last, max: null, total: null, avg: null } });
    const rows = [row('a', 2), row('b', null), row('c', 9)];
    expect(sortLegendRows(rows, 'last', 'desc').map((item) => item.name)).toEqual(['c', 'a', 'b']);
    expect(sortLegendRows(rows, 'last', 'asc').map((item) => item.name)).toEqual(['a', 'c', 'b']);
    expect(sortLegendRows(rows, 'name', 'desc').map((item) => item.name)).toEqual(['c', 'b', 'a']);
  });

  it('computes last, max and total in label order', () => {
    const data = normalizeChartData(stacked([{ label: 'A', values: { '2025-02': 4, '2025-01': 10 } }]));
    expect(chartSeriesStats(data, data.series[0])).toEqual({ last: 4, max: 10, total: 14, avg: 7 });
  });
});

describe('series colours', () => {
  const names = Array.from({ length: 22 }, (_, index) => `Category ${index}`);
  const wide = normalizeChartData(stacked(names.map((label) => ({ label, values: { '2025-01': 1 } }))));

  it('gives 22 series 22 distinct colours', () => {
    expect(new Set(chartSeriesColors(wide)).size).toBe(22);
  });

  it('keeps a series colour across charts with different series sets, order and isolation', () => {
    const other = normalizeChartData(stacked([
      { label: 'Jídlo a potraviny', values: { '2025-01': 1 } },
      { label: 'Zvířata', values: { '2025-01': 1 } },
    ]));
    const reversed = normalizeChartData(stacked([
      { label: 'Zvířata', values: { '2025-01': 1 } },
      { label: 'jídlo  a Potraviny', values: { '2025-01': 1 } },
    ]));
    const first = chartSeriesColors(other)[0];
    expect(chartSeriesColors(reversed)[1]).toBe(first);
    // Isolation hides datasets but never recolours them.
    const hidden = neutralChartConfig(
      stacked([{ label: 'Jídlo a potraviny', values: { '2025-01': 1 } }, { label: 'Zvířata', values: { '2025-01': 1 } }]),
      'all', new Set(['s1']),
    );
    expect((hidden?.data.datasets[0] as { backgroundColor: string }).backgroundColor).toBe(first);
  });

  it('keeps neighbouring series apart inside a chart, moving only a name whose slot is taken', () => {
    // Two names that claim the same palette slot can only coexist in one chart by moving one of them.
    const slotOf = (name: string) => assignSeriesSlots([name])[0];
    const bySlot = new Map<number, string>();
    let pair: [string, string] | null = null;
    for (let index = 0; index < 200 && !pair; index += 1) {
      const name = `Name ${index}`;
      const slot = slotOf(name);
      if (bySlot.has(slot)) pair = [bySlot.get(slot) as string, name];
      else bySlot.set(slot, name);
    }
    const [first, second] = pair as [string, string];
    const chartOf = (...labels: string[]) => normalizeChartData(stacked(labels.map((label) => ({ label, values: { '2025-01': 1 } }))));
    const together = chartSeriesColors(chartOf(first, second));
    expect(together[0]).not.toBe(together[1]);
    // Alone, each name keeps its own hashed colour; one of them differs from it only in the shared chart.
    const alone = [chartSeriesColors(chartOf(first))[0], chartSeriesColors(chartOf(second))[0]];
    expect(alone[0]).toBe(alone[1]);
  });

  it('derives colours from the theme: skin accent and light or dark surface change them', () => {
    const dark = buildSeriesPalette('default', DEFAULT_PALETTE_BASIS);
    const blueSkin = buildSeriesPalette('default', { ...DEFAULT_PALETTE_BASIS, accent: { r: 37, g: 99, b: 235 } });
    const light = buildSeriesPalette('default', { ...DEFAULT_PALETTE_BASIS, surface: { r: 250, g: 250, b: 250 } });
    expect(blueSkin).not.toEqual(dark);
    expect(light).not.toEqual(dark);
    const themed = chartSeriesColors(wide, { ...DEFAULT_CHART_THEME, basis: { ...DEFAULT_PALETTE_BASIS, accent: { r: 37, g: 99, b: 235 } } });
    expect(themed).not.toEqual(chartSeriesColors(wide));
  });
});

describe('chart sources', () => {
  it('hardcode no colours', () => {
    for (const file of ['rich-data.ts', 'rich-chart-colors.ts', 'components/rich/RichChart.svelte']) {
      const source = readFileSync(resolve(__dirname, file), 'utf8');
      expect(source.match(/#[0-9a-fA-F]{3,8}\b/g) ?? [], file).toEqual([]);
    }
  });
});
