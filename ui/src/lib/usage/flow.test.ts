import { describe, expect, it, vi } from 'vitest';
import type { UsageDataSource } from './api';
import { fixtureQuery } from './fixtures';
import { flowPaths, layoutFlow, loadFlow } from './flow';
import type { UsageGroup } from './model';
import type * as W from './wire';

const group = (id: string | null, label: string, amount: number): UsageGroup =>
  ({ id, label, attempts: 1, cost: { amount: String(amount), currency: 'USD', basis: 'api_estimate' }, costs: [{ amount: String(amount), currency: 'USD', basis: 'api_estimate' }] }) as unknown as UsageGroup;

describe('cost flow', () => {
  it('reads each link with its full ancestor path and folds the tail into Other', async () => {
    const ranking = vi.fn<NonNullable<UsageDataSource['ranking']>>(async (_query, level, filters: W.Filters) => {
      if (level === 'model') return [group('opus', 'claude-opus', 10), group('sol', 'gpt-sol', 6), group(null, 'Unknown model', 0)];
      // Agents under each model.
      return filters.model_ids?.[0] === 'opus'
        ? [group('laforge', 'LaForge', 5), group('lumi', 'Lumi', 3), group('riker', 'Riker', 1), group('a4', 'A4', .5), group('a5', 'A5', .5)]
        : [group('laforge', 'LaForge', 4), group('lumi', 'Lumi', 2)];
    });
    const flow = await loadFlow({ ranking } as unknown as UsageDataSource, fixtureQuery, ['model', 'agent'], new AbortController().signal);
    expect(ranking.mock.calls.map((call) => [call[1], call[2]])).toEqual([['model', {}], ['agent', { model_ids: ['opus'] }], ['agent', { model_ids: ['sol'] }]]);
    const node = (key: string) => flow.nodes.find((item) => item.key === key)!;
    // A shared agent merges across models; its total is the sum of incoming links.
    expect(node('1:laforge').value).toBe(9);
    expect(flow.nodes.find((item) => item.depth === 1 && item.other)).toMatchObject({ label: 'Other', value: .5 });
    expect(flow.links.find((item) => item.source === '0:opus' && item.target === '1:lumi')?.value).toBe(3);
    // Zero-cost groups carry no flow.
    expect(flow.nodes.some((item) => item.label === 'Unknown model')).toBe(false);
    expect(flow.currency).toBe('USD');
  });
  it('carries cost that is not broken down on through Other so every level keeps the total', async () => {
    const ranking = vi.fn<NonNullable<UsageDataSource['ranking']>>(async (_q, level, filters: W.Filters) => {
      if (level === 'provider') return [1, 2, 3, 4, 5, 6].map((n) => group(`p${n}`, `P${n}`, 10 - n));
      if (level === 'agent') return [group(`${filters.provider_ids?.[0]}-a`, 'A', 10 - Number(filters.provider_ids![0].slice(1)))];
      return [];
    });
    const flow = await loadFlow({ ranking } as unknown as UsageDataSource, fixtureQuery, ['provider', 'agent', 'model'], new AbortController().signal);
    const total = (depth: number) => flow.nodes.filter((item) => item.depth === depth).reduce((acc, item) => acc + item.value, 0);
    // 9 + 8 + 7 + 6 + 5 + 4 (the sixth provider folds into Other).
    expect(total(0)).toBe(39);
    expect(total(1)).toBe(39);
    expect(total(2)).toBe(39);
    const others = flow.nodes.filter((item) => item.other).map((item) => item.key);
    expect(flow.links.find((item) => item.source === others[0] && item.target === others[1])?.value).toBe(4);
  });
  it('keeps a group named other apart from Other and never lets children outgrow their parent', async () => {
    const ranking = vi.fn<NonNullable<UsageDataSource['ranking']>>(async (_q, level) =>
      // Usage recorded between the reads: the agents add up to more than the provider.
      level === 'provider' ? [group('anthropic', 'anthropic', 10)] : [1, 2, 3, 4, 5].map((n) => group(n === 1 ? 'other' : `a${n}`, `A${n}`, 3)));
    const flow = await loadFlow({ ranking } as unknown as UsageDataSource, fixtureQuery, ['provider', 'agent'], new AbortController().signal);
    expect(flow.nodes.filter((item) => item.depth === 1).map((item) => [item.label, item.value])).toEqual(
      [['A1', 2], ['A2', 2], ['A3', 2], ['A4', 2], ['Other', 2]]);
  });
  it('highlights every full path through the hovered node or link', async () => {
    const ranking = vi.fn<NonNullable<UsageDataSource['ranking']>>(async (_q, level, filters: W.Filters) => {
      if (level === 'provider') return [group('anthropic', 'anthropic', 10), group('codex', 'codex', 4)];
      if (level === 'agent') return filters.provider_ids?.[0] === 'anthropic' ? [group('laforge', 'LaForge', 6), group('lumi', 'Lumi', 4)] : [group('laforge', 'LaForge', 4)];
      if (filters.agent_ids?.[0] === 'lumi') return [group('opus', 'opus', 4)];
      return filters.provider_ids?.[0] === 'anthropic' ? [group('opus', 'opus', 6)] : [group('sol', 'sol', 4)];
    });
    const flow = await loadFlow({ ranking } as unknown as UsageDataSource, fixtureQuery, ['provider', 'agent', 'model'], new AbortController().signal);
    const pair = (a: string, b: string) => `${a}\u0001${b}`;
    const lumi = flowPaths(flow, { node: '1:lumi' });
    expect([...lumi.links].sort()).toEqual([pair('0:anthropic', '1:lumi'), pair('1:lumi', '2:opus')].sort());
    expect([...lumi.nodes].sort()).toEqual(['0:anthropic', '1:lumi', '2:opus']);
    // Hovering codex → LaForge follows only codex's own cost downstream, not Anthropic's through the shared LaForge node.
    const codex = flowPaths(flow, { source: '0:codex', target: '1:laforge' });
    expect([...codex.links].sort()).toEqual([pair('0:codex', '1:laforge'), pair('1:laforge', '2:sol')].sort());
  });
  it('lays nodes out proportionally with link widths that fill their source', async () => {
    const ranking = vi.fn<NonNullable<UsageDataSource['ranking']>>(async (_q, level) =>
      level === 'model' ? [group('opus', 'claude-opus', 10)] : [group('laforge', 'LaForge', 6), group('lumi', 'Lumi', 4)]);
    const flow = await loadFlow({ ranking } as unknown as UsageDataSource, fixtureQuery, ['model', 'agent'], new AbortController().signal);
    const layout = layoutFlow(flow, 400, 200, ['red'], 10, 10);
    const opus = layout.nodes.find((item) => item.key === '0:opus')!;
    const widths = layout.links.map((item) => item.width).reduce((acc, value) => acc + value, 0);
    expect(widths).toBeCloseTo(opus.h);
    expect(layout.nodes.find((item) => item.key === '1:laforge')!.x).toBe(390);
  });
});
