import { describe, expect, it } from 'vitest';

import {
  buildSeriesPalette,
  CHART_HUE_TOKENS,
  DEFAULT_PALETTE_BASIS,
  deriveHueColor,
  type ChartPaletteBasis,
} from './rich-chart-colors';
import {
  CHART_SPEC_VERSION,
  chartCategoryColors,
  chartSeriesColors,
  DEFAULT_CHART_THEME,
  documentSeriesColors,
  normalizeChartData,
} from './rich-data';

function chart(names: string[], extra: Record<string, unknown> = {}) {
  return {
    type: 'chart',
    spec_version: CHART_SPEC_VERSION,
    chart_type: 'bar',
    x_axis: { type: 'category' },
    series: names.map((label, index) => ({ id: `s${index}`, label, points: [{ x: 'A', y: index + 1 }] })),
    ...extra,
  };
}

function donut(categories: string[]) {
  return {
    type: 'chart',
    spec_version: CHART_SPEC_VERSION,
    chart_type: 'donut',
    x_axis: { type: 'category' },
    series: [{ id: 's', label: 'Share', points: categories.map((x) => ({ x, y: 3 })) }],
  };
}

const colorsOf = (block: Record<string, unknown>, documentColors: Record<string, number | string>, theme = DEFAULT_CHART_THEME) => {
  const data = normalizeChartData(block);
  return Object.fromEntries(data.series.map((series, index) => [series.label, chartSeriesColors(data, theme, documentColors)[index]]));
};

const LIGHT: ChartPaletteBasis = { ...DEFAULT_PALETTE_BASIS, accent: { r: 3, g: 105, b: 161 }, surface: { r: 246, g: 248, b: 251 } };

describe('document chart colours', () => {
  it('derives the same map as the server for every chart on every page', () => {
    const names = ['Jídlo a potraviny', 'Bydlení', 'Doprava', 'Zdraví', 'Děti', 'Oblečení', 'Zábava', 'Restaurace', 'Energie', 'Pojištění', 'Dárky', 'Domácnost'];
    const payload = {
      chart_colors: { Doprava: 'cyan' },
      pages: [
        { id: 'a', title: 'A', blocks: [chart(names.slice(0, 7))] },
        { id: 'b', title: 'B', blocks: [{ type: 'section', title: 'S', blocks: [donut(names.slice(6))] }] },
      ],
    };

    // From cognis.rendering.rich_visuals.document_series_colors on the same payload.
    expect(documentSeriesColors(payload)).toEqual({
      doprava: 'cyan', zabava: 4, zdravi: 7, darky: 0, domacnost: 35, obleceni: 14, deti: 25,
      'jidlo a potraviny': 24, energie: 17, bydleni: 26, restaurace: 13, pojisteni: 30,
    });
  });

  it('keeps a series colour in charts whose own assignment would collide, and after isolation', () => {
    // "Bydlení" and "Elektronika" hash to the same slot.
    const both = chart(['Bydlení', 'Elektronika']);
    const housing = chart(['Bydlení', 'Doprava']);
    const electronics = chart(['Elektronika', 'Doprava']);
    const lone = (map: Record<string, number | string>) => ({ ...colorsOf(housing, map), ...colorsOf(electronics, map) });
    const map = documentSeriesColors({ blocks: [both, housing, electronics] });

    // Chart by chart, the series that lost the slot in the shared chart has another colour there.
    const perChart = colorsOf(both, {});
    const alone = lone({});
    expect(perChart.Bydlení === alone.Bydlení && perChart.Elektronika === alone.Elektronika).toBe(false);
    // The document map gives each one colour everywhere, distinct from each other.
    expect(colorsOf(both, map)).toEqual({ Bydlení: lone(map).Bydlení, Elektronika: lone(map).Elektronika });
    expect(colorsOf(both, map).Bydlení).not.toBe(colorsOf(both, map).Elektronika);
    // Isolating draws a chart with fewer series; the map keeps their colours.
    expect(colorsOf(chart(['Elektronika']), map).Elektronika).toBe(colorsOf(both, map).Elektronika);
  });

  it('maps a slot to the active theme palette', () => {
    const dark = colorsOf(chart(['Bydlení']), { bydleni: 5 });
    const light = colorsOf(chart(['Bydlení']), { bydleni: 5 }, { ...DEFAULT_CHART_THEME, basis: LIGHT });

    expect(dark.Bydlení).toBe(buildSeriesPalette('default', DEFAULT_PALETTE_BASIS)[5]);
    expect(light.Bydlení).toBe(buildSeriesPalette('default', LIGHT)[5]);
    expect(light.Bydlení).not.toBe(dark.Bydlení);
  });

  it('renders a hue token in the theme rendition and an exact colour as written; block pins win', () => {
    const theme = { ...DEFAULT_CHART_THEME, hues: { cyan: 'rgb(1, 2, 3)' } };
    const block = chart(['Jídlo', 'Nájem', 'Auto'], { series_colors: { Auto: 'cyan' } });

    const colors = colorsOf(block, { jidlo: 'cyan', najem: '#7C3AED', auto: '#000000' }, theme);

    expect(colors).toEqual({ Jídlo: 'rgb(1, 2, 3)', Nájem: '#7C3AED', Auto: 'rgb(1, 2, 3)' });
    // A palette without its own rendition derives one from its basis.
    expect(colorsOf(block, { jidlo: 'teal' }).Jídlo).toBe(deriveHueColor('teal', DEFAULT_PALETTE_BASIS));
  });

  it('draws two series that share a document slot apart within one chart', () => {
    // Evaluated on their own, "Bydlení" and "Elektronika" share a slot (see the server test).
    const map = { bydleni: 5, elektronika: 5 };
    const colors = colorsOf(chart(['Bydlení', 'Elektronika']), map);
    expect(Object.values(colors)).toContain(buildSeriesPalette('default', DEFAULT_PALETTE_BASIS)[5]);
    expect(colors.Elektronika).not.toBe(colors.Bydlení);
    // The order the series come in does not swap them.
    expect(colorsOf(chart(['Elektronika', 'Bydlení']), map)).toEqual(colors);
  });

  it('keeps a series named __proto__ in the derived map', () => {
    expect(Object.hasOwn(documentSeriesColors({ blocks: [chart(['__proto__', 'Jídlo'])] }), '__proto__')).toBe(true);
  });

  it('keeps a pinned catch-all slice and mutes an unpinned one', () => {
    const labels = ['Nájem', 'Ostatní'];
    expect(chartCategoryColors(labels, 'default', DEFAULT_CHART_THEME, {})[1]).toBe(DEFAULT_CHART_THEME.mutedColor);
    expect(chartCategoryColors(labels, 'default', DEFAULT_CHART_THEME, { ostatni: '#123456' })[1]).toBe('#123456');
  });

  it('uses the map an offline export embeds', () => {
    expect(documentSeriesColors({ __series_colors: { najem: 3 }, blocks: [chart(['Jídlo'])] })).toEqual({ najem: 3 });
  });
});

describe('theme hue renditions', () => {
  it('derives every token for a palette without its own, distinct from each other', () => {
    for (const basis of [DEFAULT_PALETTE_BASIS, LIGHT]) {
      const colors = CHART_HUE_TOKENS.map((token) => deriveHueColor(token, basis));
      expect(colors.every((color) => /^rgb\(/.test(color))).toBe(true);
      expect(new Set(colors).size).toBe(CHART_HUE_TOKENS.length);
    }
    expect(deriveHueColor('black', LIGHT)).not.toBe('rgb(0, 0, 0)');
  });
});
