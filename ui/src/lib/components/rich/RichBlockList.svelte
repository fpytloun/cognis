<script lang="ts">
  import type { RichBlock, RichMediaUrlFor } from '$lib/rich-deliverable';
  import { blockSpan } from './block-helpers';
  import RichBlockView from './RichBlockView.svelte';
  import RichAnnotations from '../feedback/annotations/RichAnnotations.svelte';
  import FilterGroup from './FilterGroup.svelte';
  import { RICH_FILTER_BLOCK_TYPES } from '$lib/rich-deliverable';

  export let blocks: RichBlock[] = [];
  export let sources: Record<string, unknown>[] = [];
  export let mediaUrlFor: RichMediaUrlFor = () => '';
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
    {#if group.filters}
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
