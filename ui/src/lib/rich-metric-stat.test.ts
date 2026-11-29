import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { metricSparkline } from './rich-data';
import { metricDelta, resolveNumberFormat } from './rich-value-format';

// Shared with tests/unit/test_metric_stat.py so the viewer and the static renderer agree.
const fixture = JSON.parse(
  readFileSync(resolve(process.cwd(), '../tests/fixtures/metric_stat.json'), 'utf8'),
) as {
  delta: { name: string; locale: string; block: Record<string, unknown>; expected: Record<string, string> | null }[];
  sparkline: { name: string; time_zone: string; block: Record<string, unknown>; expected: number[][][] }[];
};

describe('metric delta', () => {
  it.each(fixture.delta)('$name', ({ locale, block, expected }) => {
    expect(metricDelta(block, resolveNumberFormat({ locale }))).toEqual(expected);
  });
});

describe('metric sparkline', () => {
  it.each(fixture.sparkline)('$name', ({ time_zone: timeZone, block, expected }) => {
    const rounded = metricSparkline(block, { timeZone }).map((segment) =>
      segment.map(([x, y]) => [Math.round(x * 1e4) / 1e4, Math.round(y * 1e4) / 1e4]));

    expect(rounded).toEqual(expected);
  });
});
