<script lang="ts">
  import Select from '$lib/components/ui/Select.svelte';
  import { cubicOut } from 'svelte/easing';
  import { Tween, prefersReducedMotion } from 'svelte/motion';
  import Panel from '$lib/components/ui/Panel.svelte';
  import type { UsageDataSource } from './api';
  import { seriesColors } from './bars';
  import { formatCompactDecimalMoney } from './decimal';
  import { flowPaths, layoutFlow, loadFlow, type Flow, type FlowFocus, type FlowLevel, type FlowNode } from './flow';
  import type { UsageQuery } from './model';

  /** Where the cost flows between attribution levels. Secondary analysis, below the main Costs views. */
  let { query, source, onfilter }: {
    query: UsageQuery;
    source: UsageDataSource;
    /** Narrows the dashboard to a node (provider, model, agent or project). */
    onfilter?: (level: FlowLevel, id: string) => void;
  } = $props();

  const presets: { value: string; label: string; levels: FlowLevel[] }[] = [
    { value: 'provider-agent-model', label: 'Provider → Agent → Model', levels: ['provider', 'agent', 'model'] },
    { value: 'provider-agent-conversation', label: 'Provider → Agent → Conversation', levels: ['provider', 'agent', 'conversation'] },
    { value: 'provider-agent-model-conversation', label: 'Provider → Agent → Model → Conversation', levels: ['provider', 'agent', 'model', 'conversation'] },
    { value: 'provider-model-agent', label: 'Provider → Model → Agent', levels: ['provider', 'model', 'agent'] },
    { value: 'project-agent-conversation', label: 'Project → Agent → Conversation', levels: ['project', 'agent', 'conversation'] },
    { value: 'model-agent', label: 'Model → Agent', levels: ['model', 'agent'] },
    { value: 'agent-model', label: 'Agent → Model', levels: ['agent', 'model'] },
    { value: 'agent-conversation', label: 'Agent → Conversation', levels: ['agent', 'conversation'] }
  ];
  const STORED = 'cognis.usage.flow-levels';
  // The saved view is a convenience: blocked storage keeps the default.
  const stored = (() => { try { return localStorage.getItem(STORED); } catch { return null; } })();
  let preset = $state(presets.some((item) => item.value === stored) ? stored! : presets[0].value);
  function choose(value: string) {
    preset = value;
    try { localStorage.setItem(STORED, value); } catch { /* not remembered */ }
  }
  let load = $state<{ status: 'loading' } | { status: 'ready'; flow: Flow } | { status: 'error' }>({ status: 'loading' });
  let width = $state(0);
  let hover = $state<FlowFocus | null>(null);
  const levels = $derived(presets.find((item) => item.value === preset)?.levels ?? presets[0].levels);
  $effect(() => {
    const chosen = levels;
    const controller = new AbortController();
    load = { status: 'loading' };
    loadFlow(source, query, chosen, controller.signal)
      .then((flow) => { load = { status: 'ready', flow }; })
      .catch(() => { if (!controller.signal.aborted) load = { status: 'error' }; });
    return () => controller.abort();
  });

  const reveal = new Tween(1, { duration: 700, easing: cubicOut });
  $effect(() => {
    if (load.status !== 'ready' || prefersReducedMotion.current) return;
    void reveal.set(0, { duration: 0 }).then(() => reveal.set(1));
  });

  const LABEL = 150, HEIGHT = 300, NODE = 12;
  const flow = $derived(load.status === 'ready' ? load.flow : null);
  const layout = $derived(flow && width ? layoutFlow(flow, Math.max(240, width - LABEL), HEIGHT, seriesColors, NODE) : null);
  function money(value: number): string {
    if (!flow?.currency) return '—';
    try { return formatCompactDecimalMoney(String(Number(value.toPrecision(6))), flow.currency); } catch { return '—'; }
  }
  const total = $derived(flow ? flow.nodes.filter((node) => node.depth === 0).reduce((acc, node) => acc + node.value, 0) : 0);
  const lit = $derived(flow && hover ? flowPaths(flow, hover) : null);
  const label = (key: string) => layout?.nodes.find((n) => n.key === key)?.label;
  /**
   * Inner-column labels fit before the next column (about 6.5 units per character, 80 for the amount).
   * Too narrow for a readable name and its amount, the amount stays in the tooltip only.
   */
  const fit = $derived.by(() => {
    const room = layout ? (layout.width - NODE) / Math.max(1, levels.length - 1) - NODE - 12 : 0;
    const amount = room >= 80 + 8 * 6.5;
    return { amount, chars: Math.max(3, Math.min(26, Math.floor((room - (amount ? 80 : 0)) / 6.5))) };
  });
  const clip = (text: string, last: boolean) => {
    const max = last ? 26 : fit.chars;
    return text.length > max ? `${text.slice(0, max - 1)}…` : text;
  };
  const filterable = (node: FlowNode) => Boolean(onfilter && node.id && !node.other && levels[node.depth] !== 'conversation' && levels[node.depth] !== 'schedule');
  const pct = (value: number) => total > 0 ? `${Math.round(value / total * 100)}%` : '';
</script>

<Panel title="Cost flow" label="Cost flow between levels">
  {#snippet actions()}
      <Select label="Flow levels" value={preset} options={presets} onchange={choose}/>
  {/snippet}
  <div class="relative min-w-0" bind:clientWidth={width}>
    {#if load.status === 'loading' && !layout}
      <div class="h-[300px] animate-pulse rounded-2xl bg-separator/30 motion-reduce:animate-none" role="status" aria-label="Loading cost flow"></div>
    {:else if load.status === 'error'}
      <p class="py-8 text-center text-sm text-secondary">Cost flow failed to load.</p>
    {:else if layout && layout.links.length}
      <svg viewBox={`0 0 ${layout.width + LABEL} ${HEIGHT}`} height={HEIGHT} class="block w-full overflow-visible" role="img"
        aria-label={`Estimated cost flow ${levels.join(' to ')}: ${layout.links.slice(0, 12).map((item) => `${layout.nodes.find((n) => n.key === item.source)?.label} to ${layout.nodes.find((n) => n.key === item.target)?.label} ${money(item.value)}`).join('; ')}`}
        class:opacity-60={load.status === 'loading'}>
        <g opacity={reveal.current}>
          {#each layout.links as item (item.source + item.target)}
            <!-- svelte-ignore a11y_no_static_element_interactions -->
            <path d={item.path} fill={item.color} fill-opacity={lit ? (lit.links.has(`${item.source}\u0001${item.target}`) ? .55 : .06) : .28}
              class="transition-[fill-opacity] duration-150"
              onmouseenter={() => hover = { source: item.source, target: item.target }} onmouseleave={() => hover = null}>
              <title>{label(item.source)} → {label(item.target)}: {money(item.value)} ({pct(item.value)})</title>
            </path>
          {/each}
        </g>
        {#each layout.nodes as node (node.key)}
          {@const last = node.depth === levels.length - 1}
          <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
          <g role={filterable(node) ? 'button' : 'img'} tabindex={filterable(node) ? 0 : undefined} aria-label={`${node.label}: ${money(node.value)}${filterable(node) ? '. Filter the dashboard' : ''}`}
            class={filterable(node) ? 'cursor-pointer focus-visible:outline-none' : ''}
            onmouseenter={() => hover = { node: node.key }} onmouseleave={() => hover = null} onfocus={() => hover = { node: node.key }} onblur={() => hover = null}
            onclick={() => { if (filterable(node)) onfilter!(levels[node.depth], node.id!); }}
            onkeydown={(event) => { if ((event.key === 'Enter' || event.key === ' ') && filterable(node)) { event.preventDefault(); onfilter!(levels[node.depth], node.id!); } }}>
            <rect x={node.x} y={node.y} width={NODE} height={node.h} rx="2" fill={node.color} opacity={lit && !lit.nodes.has(node.key) ? .35 : 1} class="transition-opacity duration-150"/>
            {#if node.h >= 9}
              <text x={node.x + NODE + 6} y={node.y + node.h / 2} dominant-baseline="middle" class="fill-foreground text-xs transition-opacity duration-150" paint-order="stroke" stroke="rgb(var(--color-surface))" stroke-width="3"
                opacity={lit && !lit.nodes.has(node.key) ? .45 : 1}>
                {clip(node.label, last)}{#if last || fit.amount}<tspan dx="6" class="fill-secondary tabular-nums">{money(node.value)}</tspan>{/if}
              </text>
            {/if}
            <title>{node.label}: {money(node.value)} ({pct(node.value)})</title>
          </g>
        {/each}
      </svg>
      <div class="mt-2 flex flex-wrap justify-between gap-2 text-xs text-secondary">
        <span>{levels.map((level) => level[0].toUpperCase() + level.slice(1)).join(' → ')} · largest groups, the rest as Other</span>
        {#if onfilter}<span>Click a node to filter</span>{/if}
      </div>
    {:else}
      <p class="py-8 text-center text-sm text-secondary">No priced usage in this range</p>
    {/if}
  </div>
</Panel>
