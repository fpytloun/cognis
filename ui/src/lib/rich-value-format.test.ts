import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { describe, expect, it } from 'vitest';

import {
  formatFooterAggregate,
  formatPercentShare,
  formatValue,
  legacyAxisUnit,
  parseUnit,
  resolveNumberFormat,
  type FooterAggregate,
} from './rich-value-format';

interface GoldenCase {
  value: number;
  unit: string;
  decimals?: number;
  compact?: boolean;
  number_format: { locale: string; grouping?: string };
  expected: string;
}

interface GoldenShare {
  share: number;
  number_format: { locale: string; grouping?: string };
  expected: string;
}

interface GoldenFooter {
  values: unknown[];
  aggregate: FooterAggregate;
  column: { unit?: string; decimals?: number };
  number_format: { locale: string; grouping?: string };
  expected: string;
}

const golden = JSON.parse(
  readFileSync(resolve(process.cwd(), '../tests/fixtures/rich_value_format_golden.json'), 'utf8'),
) as { time_zone: string; cases: GoldenCase[]; percent_shares: GoldenShare[]; footers: GoldenFooter[] };

describe('rich value formatting golden cases (shared with Python)', () => {
  it.each(golden.cases)('$unit $value → $expected', (item) => {
    expect(
      formatValue(item.value, {
        unit: item.unit,
        decimals: item.decimals ?? null,
        compact: item.compact === true,
        numberFormat: resolveNumberFormat(item.number_format),
        timeZone: golden.time_zone,
      }),
    ).toBe(item.expected);
  });

  it.each(golden.percent_shares)('share $share → $expected', (item) => {
    expect(formatPercentShare(item.share, resolveNumberFormat(item.number_format))).toBe(item.expected);
  });

  it.each(golden.footers)('footer $aggregate → $expected', (item) => {
    expect(formatFooterAggregate(item.values, item.aggregate, item.column, resolveNumberFormat(item.number_format))).toBe(item.expected);
  });
});

describe('unit parsing', () => {
  it('accepts any ISO 4217 currency through the currency<CODE> form', () => {
    expect(parseUnit('currencyHUF')).toEqual(['currency', 'HUF']);
  });

  it('rejects unknown unit IDs and prefixes', () => {
    expect(parseUnit('currencyCZX')).toBeNull();
    expect(parseUnit('kilowatts')).toBeNull();
    expect(parseUnit('unit:Kč')).toBeNull();
  });

  it('keeps legacy free-text axis units as suffix labels', () => {
    expect(legacyAxisUnit('tis. Kč')).toEqual(['fixed', 'tis. Kč']);
    expect(legacyAxisUnit('percent')).toEqual(['percent']);
  });

  it('passes non-numeric values through unchanged', () => {
    expect(formatValue('470.000 Kč', { unit: 'currencyCZK' })).toBe('470.000 Kč');
    expect(formatValue(null, { unit: 'currencyCZK' })).toBe('');
  });
});
