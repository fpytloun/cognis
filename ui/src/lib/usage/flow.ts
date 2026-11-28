/**
 * Cost flow between attribution levels (for example model → agent → conversation).
 * Each link is the priced cost of the requests matching the whole path, read with
 * ancestor filters; the long tail of each level is folded into "Other", and cost
 * that is not broken down further flows on through "Other", so every column sums
 * to the same total.
 */
import type { UsageDataSource } from './api';
import { emptyGroupLabel, type UsageGroup, type UsageQuery } from './model';
import type * as W from './wire';

export type FlowLevel = 'provider' | 'model' | 'agent' | 'project' | 'conversation' | 'schedule';
export interface FlowNode { key: string; depth: number; id: string | null; label: string; value: number; other?: boolean }
/** `paths` are the root-to-target node-key chains whose cost this link carries, with the cost of each. */
export interface FlowLink { source: string; target: string; value: number; paths: { chain: string[]; value: number }[] }
export interface Flow { levels: FlowLevel[]; nodes: FlowNode[]; links: FlowLink[]; currency: string | null }

const FILTER: Record<FlowLevel, keyof W.Filters> = {
  provider: 'provider_ids', model: 'model_ids', agent: 'agent_ids', project: 'project_ids', conversation: 'conversation_ids', schedule: 'schedule_ids'
};
/**
 * Nodes shown per parent, and paths expanded per level, largest first: bounded reads
 * (at most 1 + 5 + 8 + 8 calls for four levels). Paths beyond the budget flow into Other.
 */
const ROOTS = 5, CHILDREN = 4, EXPAND = [5, 8, 8];

/** One ancestor path: its last node, the cost on this path, and the filters that select it (null when it cannot be expanded). */
interface Branch { key: string; value: number; filters: W.Filters | null; chain: string[] }

const amountOf = (group: UsageGroup) => {
  const cost = [...(group.costs ?? []), group.cost].find((item) => item.amount !== null && item.currency);
  const value = Number(cost?.amount ?? 0);
  return { value: Number.isFinite(value) ? value : 0, currency: cost?.currency ?? null };
};

export async function loadFlow(source: UsageDataSource, query: UsageQuery, levels: FlowLevel[], signal: AbortSignal): Promise<Flow> {
  if (!source.ranking || levels.length < 2) return { levels, nodes: [], links: [], currency: null };
  const ranking = source.ranking.bind(source);
  const nodes = new Map<string, FlowNode>();
  const links = new Map<string, FlowLink>();
  let currency: string | null = null;
  const add = (node: FlowNode) => {
    const current = nodes.get(node.key);
    if (current) current.value += node.value; else nodes.set(node.key, { ...node });
    return node.key;
  };
  const link = (sourceKey: string, target: string, value: number, chain: string[]) => {
    if (value <= 0) return;
    const key = `${sourceKey}\u0001${target}`;
    const current = links.get(key);
    if (current) { current.value += value; current.paths.push({ chain, value }); } else links.set(key, { source: sourceKey, target, value, paths: [{ chain, value }] });
  };
  // The control character keeps Other apart from a real group whose ID is "other".
  const otherKey = (depth: number) => `${depth}:\u0002other`;
  const other = (depth: number) => add({ key: otherKey(depth), depth, id: null, label: 'Other', value: 0, other: true });
  /** Top groups plus an Other bucket holding the rest of the parent's cost. */
  function fold(groups: UsageGroup[], depth: number, limit: number) {
    const priced = groups.map((group) => ({ group, ...amountOf(group) })).filter((item) => item.value > 0).sort((a, b) => b.value - a.value);
    currency ??= priced.find((item) => item.currency)?.currency ?? null;
    const head = priced.slice(0, limit).map(({ group, value }) => ({
      key: `${depth}:${group.id ?? '\u0000'}`, depth, id: group.id, label: group.label || group.id || emptyGroupLabel(levels[depth]), value
    }));
    const rest = priced.slice(limit).reduce((acc, item) => acc + item.value, 0);
    return { head, rest };
  }

  // Level 0.
  const roots = fold(await ranking(query, levels[0], {}, {}, signal), 0, ROOTS);
  roots.head.forEach(add);
  if (roots.rest > 0) add({ key: otherKey(0), depth: 0, id: null, label: 'Other', value: roots.rest, other: true });

  // Deeper levels: expand the largest identified paths with their full ancestor filters;
  // the cost of every other path continues into the next level's Other.
  let frontier: Branch[] = roots.head.map((node) => ({
    key: node.key, value: node.value, chain: [node.key], filters: node.id === null ? null : { [FILTER[levels[0]]]: [node.id] }
  }));
  if (roots.rest > 0) frontier.push({ key: otherKey(0), value: roots.rest, filters: null, chain: [otherKey(0)] });
  for (let depth = 1; depth < levels.length; depth++) {
    const ordered = [...frontier].sort((a, b) => b.value - a.value);
    const parents = ordered.filter((branch) => branch.filters).slice(0, EXPAND[depth - 1] ?? 4);
    const next: Branch[] = [];
    const results = await Promise.all(parents.map(({ filters }) => ranking(query, levels[depth], filters!, {}, signal).catch((error: unknown) => {
      if (signal.aborted) throw error;
      return null;
    })));
    const expanded = new Map(parents.map((branch, index) => [branch, results[index]]));
    for (const branch of ordered) {
      const groups = expanded.get(branch);
      if (!groups) {
        // Not broken down (Other, unidentified, beyond the read budget, or a failed read).
        const chain = [...branch.chain, other(depth)];
        link(branch.key, chain.at(-1)!, branch.value, chain);
        next.push({ key: chain.at(-1)!, value: branch.value, filters: null, chain });
        continue;
      }
      const children = fold(groups, depth, CHILDREN);
      // Reads are not one snapshot: scale children that outgrew their parent (usage recorded in between) back to it.
      const sum = children.head.reduce((acc, child) => acc + child.value, 0) + children.rest;
      const factor = sum > branch.value ? branch.value / sum : 1;
      for (const child of children.head) {
        const value = child.value * factor;
        const chain = [...branch.chain, add({ ...child, value })];
        link(branch.key, child.key, value, chain);
        next.push({ key: child.key, value, chain, filters: child.id === null ? null : { ...branch.filters, [FILTER[levels[depth]]]: [child.id] } });
      }
      // The folded tail plus any cost the next level does not attribute.
      const rest = branch.value - children.head.reduce((acc, child) => acc + child.value * factor, 0);
      if (rest > 1e-9) {
        const chain = [...branch.chain, other(depth)];
        link(branch.key, chain.at(-1)!, rest, chain);
        next.push({ key: chain.at(-1)!, value: rest, filters: null, chain });
      }
    }
    frontier = next;
  }
  // Level-0 nodes keep their own totals; deeper node totals are the sum of their incoming links.
  for (const node of nodes.values()) if (node.depth > 0) node.value = [...links.values()].filter((item) => item.target === node.key).reduce((acc, item) => acc + item.value, 0);
  return { levels, nodes: [...nodes.values()], links: [...links.values()], currency };
}

/** A hovered node, or a hovered link given by its source and target node keys. */
export type FlowFocus = { node: string } | { source: string; target: string };

/** Links and nodes on every full root-to-leaf path that passes through the focus. */
export function flowPaths(flow: Flow, focus: FlowFocus): { links: Set<string>; nodes: Set<string> } {
  const last = flow.levels.length - 1;
  const depth = (key: string) => flow.nodes.find((node) => node.key === key)?.depth ?? -1;
  const through = 'node' in focus
    ? (chain: string[]) => chain.includes(focus.node)
    : ((at: number) => (chain: string[]) => chain[at] === focus.source && chain[at + 1] === focus.target)(depth(focus.source));
  const links = new Set<string>(), nodes = new Set<string>();
  for (const item of flow.links) {
    if (depth(item.target) !== last) continue;
    for (const { chain } of item.paths) {
      if (!through(chain)) continue;
      chain.forEach((key, index) => {
        nodes.add(key);
        if (index) links.add(`${chain[index - 1]}\u0001${key}`);
      });
    }
  }
  return { links, nodes };
}

export interface FlowLayout {
  width: number; height: number;
  nodes: (FlowNode & { x: number; y: number; h: number; color: string })[];
  links: (FlowLink & { path: string; color: string; width: number })[];
}

/** Columns per level; node height and link width are proportional to cost on one shared scale. */
export function layoutFlow(flow: Flow, width: number, height: number, colors: readonly string[], nodeWidth = 12, gap = 10): FlowLayout {
  const columns = flow.levels.map((_, depth) => flow.nodes.filter((node) => node.depth === depth).sort((a, b) => Number(Boolean(a.other)) - Number(Boolean(b.other)) || b.value - a.value));
  // Crowded columns tighten their gaps so gaps never take more than a quarter of the height.
  const gapOf = (column: FlowNode[]) => Math.min(gap, height / 4 / Math.max(1, column.length - 1));
  const usable = (column: FlowNode[]) => height - gapOf(column) * Math.max(0, column.length - 1);
  const scale = Math.min(...columns.filter((column) => column.length).map((column) => usable(column) / Math.max(1e-9, column.reduce((acc, node) => acc + node.value, 0))));
  const step = flow.levels.length > 1 ? (width - nodeWidth) / (flow.levels.length - 1) : 0;
  const placed = new Map<string, FlowLayout['nodes'][number]>();
  const rootColor = new Map<string, string>();
  columns.forEach((column, depth) => {
    let y = 0;
    column.forEach((node, index) => {
      const h = Math.max(2, node.value * scale);
      const color = depth === 0 ? (node.other ? 'rgb(var(--color-secondary))' : colors[index % colors.length]) : 'rgb(var(--color-secondary))';
      placed.set(node.key, { ...node, x: depth * step, y, h, color });
      if (depth === 0) rootColor.set(node.key, color);
      y += h + gapOf(column);
    });
  });
  // Links and deeper nodes take the color of the root that carries most of their cost.
  const neutral = 'rgb(var(--color-secondary))';
  const dominant = (paths: FlowLink['paths']) => {
    const byRoot = new Map<string, number>();
    for (const { chain, value } of paths) byRoot.set(chain[0], (byRoot.get(chain[0]) ?? 0) + value);
    const root = [...byRoot].sort((a, b) => b[1] - a[1])[0]?.[0];
    return (root && rootColor.get(root)) ?? neutral;
  };
  const linkColor = new Map(flow.links.map((item) => [`${item.source}\u0001${item.target}`, dominant(item.paths)]));
  for (const node of placed.values()) {
    if (node.depth > 0 && !node.other) node.color = dominant(flow.links.filter((item) => item.target === node.key).flatMap((item) => item.paths));
  }
  const outOffset = new Map<string, number>(), inOffset = new Map<string, number>();
  const sorted = [...flow.links].sort((a, b) => (placed.get(a.source)!.y - placed.get(b.source)!.y) || (placed.get(a.target)!.y - placed.get(b.target)!.y));
  const links = sorted.map((item) => {
    const from = placed.get(item.source)!, to = placed.get(item.target)!;
    const w = Math.max(1, item.value * scale);
    const y0 = from.y + (outOffset.get(item.source) ?? 0), y1 = to.y + (inOffset.get(item.target) ?? 0);
    outOffset.set(item.source, (outOffset.get(item.source) ?? 0) + w);
    inOffset.set(item.target, (inOffset.get(item.target) ?? 0) + w);
    const x0 = from.x + nodeWidth, x1 = to.x, mid = (x0 + x1) / 2;
    const path = `M${x0},${y0}C${mid},${y0} ${mid},${y1} ${x1},${y1}L${x1},${y1 + w}C${mid},${y1 + w} ${mid},${y0 + w} ${x0},${y0 + w}Z`;
    return { ...item, path, color: linkColor.get(`${item.source}\u0001${item.target}`) ?? neutral, width: w };
  });
  return { width, height, nodes: [...placed.values()], links };
}
