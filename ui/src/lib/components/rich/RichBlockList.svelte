<script lang="ts">
  import { blockTitle, RICH_FILTER_BLOCK_TYPES, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import { resolveNumberFormat } from '$lib/rich-value-tone';
  import { addDays, browserTimeRangeLocale, formatDateRange } from '$lib/time-range';
  import { blockSpan } from './block-helpers';
  import RichBlockView from './RichBlockView.svelte';
  import RichAnnotations from '../feedback/annotations/RichAnnotations.svelte';
  import FilterGroup from './FilterGroup.svelte';
  import { datePresetLabel } from './date-presets';
  import { getLiveContext } from './live-data';
  import { getRichViewerContext } from './viewer-context';

  export let blocks: RichBlock[] = [];
  export let sources: Record<string, unknown>[] = [];
  export let mediaUrlFor: RichMediaUrlFor = () => '';
  const viewer = getRichViewerContext();
  const liveState = getLiveContext()?.state;

  function snapshotValue(block: RichBlock, value: unknown, locale: string): string {
    if (block.type === 'date_range') {
      if (typeof value === 'string' && value.trim()) return datePresetLabel(value, locale.toLowerCase().startsWith('cs') ? 'cs' : 'en');
      if (!Array.isArray(value) || !value[0] || !value[1]) return '';
      return formatDateRange(String(value[0]).slice(0, 10), addDays(String(value[1]).slice(0, 10), -1), locale);
    }
    if (typeof value === 'boolean') return value ? 'On' : 'Off';
    return Array.isArray(value) ? value.map(String).join(', ') : String(value ?? '').trim();
  }
  $: groups = blocks.reduce<{ filters: boolean; items: { block: RichBlock; index: number }[] }[]>((groups, block, index) => {
    const filters = RICH_FILTER_BLOCK_TYPES.has(String(block.type));
    const previous = groups.at(-1);
    if (filters && previous?.filters) previous.items.push({ block, index });
    else groups.push({ filters, items: [{ block, index }] });
    return groups;
  }, []);

  function spanStyle(block: RichBlock): string | undefined {
    const span = blockSpan(block);
    return span ? `span ${span}` : undefined;
  }
</script>

<div class="rich-block-list">
  {#each groups as group}
    {#if group.filters && viewer?.exportMode}
      {@const locale = (resolveNumberFormat(viewer.numberFormat()).locale ?? viewer.language() ?? browserTimeRangeLocale()).replaceAll('_', '-')}
      {@const summary = group.items.flatMap(({ block }) => {
        const name = String(block.param ?? '');
        const value = snapshotValue(block, Object.hasOwn(block, 'value') ? block.value : $liveState?.params[name], locale);
        return value ? [`${blockTitle(block) || name}: ${value}`] : [];
      })}
      {#if summary.length}<p class="snapshot-filters">Snapshot · {summary.join(' · ')}</p>{/if}
    {:else if group.filters}
      <FilterGroup saveDefaults={group.items.some(({ block }) => block.__filter_defaults === true)}>
        {#each group.items as { block, index }}{@render annotated(block, index)}{/each}
      </FilterGroup>
    {:else}
      {#each group.items as { block, index }}{@render annotated(block, index)}{/each}
    {/if}
  {/each}
</div>

{#snippet annotated(block: RichBlock, index: number)}
    {#if typeof block.__legacy_anchor === 'string'}
      <span class="rich-legacy-anchor" id={block.__legacy_anchor} aria-hidden="true"></span>
    {/if}
    <RichAnnotations {block} {index} semantic={typeof block.id === 'string' && blocks.filter(b => b.id === block.id).length === 1}
      anchorId={block.type === 'markdown' ? undefined : typeof block.__publication_anchor === 'string' ? block.__publication_anchor : undefined}
      gridColumn={spanStyle(block)}>
      <RichBlockView {block} {sources} {mediaUrlFor} />
    </RichAnnotations>
{/snippet}

<style>
  .snapshot-filters { grid-column: 1 / -1; margin: 0; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm); overflow-wrap: anywhere; }

  .rich-legacy-anchor {
    display: block;
    height: 0;
    scroll-margin-top: 1rem;
  }

  /* Subtle, staggered entrance for each top-level block as the list first
     paints (initial render or a fresh client-side insert, e.g. a new
     deliverable streaming into a chat message). Nested block lists (grid
     cells, disclosure panels) restart their own stagger from 0, which reads
     naturally since each nested reveal is scoped to its own container. */
  @media (prefers-reduced-motion: no-preference) {
    .rich-block-list > :global(.rich-block-anchor) {
      animation: rich-block-reveal 420ms cubic-bezier(0.16, 1, 0.3, 1) both;
    }

    /* Stagger only the first handful of blocks; long documents shouldn't
       feel slow to finish revealing, so anything past the 6th block settles
       at the same capped delay. */
    .rich-block-list > :global(.rich-block-anchor:nth-child(1)) { animation-delay: 0ms; }
    .rich-block-list > :global(.rich-block-anchor:nth-child(2)) { animation-delay: 45ms; }
    .rich-block-list > :global(.rich-block-anchor:nth-child(3)) { animation-delay: 90ms; }
    .rich-block-list > :global(.rich-block-anchor:nth-child(4)) { animation-delay: 130ms; }
    .rich-block-list > :global(.rich-block-anchor:nth-child(5)) { animation-delay: 165ms; }
    .rich-block-list > :global(.rich-block-anchor:nth-child(n + 6)) { animation-delay: 195ms; }
  }

  @keyframes rich-block-reveal {
    from {
      opacity: 0;
      transform: translateY(5px);
    }
    to {
      opacity: 1;
      transform: translateY(0);
    }
  }
</style>
