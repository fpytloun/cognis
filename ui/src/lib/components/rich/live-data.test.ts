import { describe, expect, it } from 'vitest';
import { applyEvaluation } from './live-data';

function sourcesOf(series: Record<string, string>): unknown {
  const evaluated = applyEvaluation({
    data_sources: { sales: {}, forecast: {} },
    blocks: [{ type: 'chart', series }],
  }, null) as { blocks: Array<{ __data_sources?: string[] }> };
  return evaluated.blocks[0].__data_sources ?? [];
}

describe('chart data source provenance', () => {
  it('names the sources a query reads, case-insensitively, ignoring string literals', () => {
    expect(sourcesOf({ query: "SELECT region AS x, 'forecast' AS series, amount AS y FROM SALES" })).toEqual(['sales']);
  });

  it('names the source a binding reads, including bracket access', () => {
    expect(sourcesOf({ bind: "{{ data['forecast'] }}" })).toEqual(['forecast']);
    expect(sourcesOf({ bind: '{{ data.sales }}' })).toEqual(['sales']);
    // Only `data` access names a source; other literals in the expression do not.
    expect(sourcesOf({ bind: "{{ data.sales if params.kind == 'forecast' else [] }}" })).toEqual(['sales']);
  });
});
