<script lang="ts">
  import { renderInlineMarkdown } from '$lib/markdown';
  import { blockChildren, blockText, blockTitle, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import RichBlockList from '../RichBlockList.svelte';

  export let block: RichBlock;
  export let sources: Record<string, unknown>[] = [];
  export let mediaUrlFor: RichMediaUrlFor = () => '';

  $: children = blockChildren(block);
</script>

<section class="rich-chart-card" data-rich-block-type="chart">
  {#if blockTitle(block)}<h4>{@html renderInlineMarkdown(blockTitle(block))}</h4>{/if}
  {#if blockText(block, 'description')}<p>{@html renderInlineMarkdown(blockText(block, 'description'))}</p>{/if}
  <!-- RichChart owns provenance: it closes the chart data table. -->
  {#await import('../RichChart.svelte')}
    <p class="chart-state" role="status">Loading chart…</p>
  {:then module}
    <svelte:component this={module.default} {block} />
  {:catch}
    <p class="chart-state error" role="alert">Could not load chart.</p>
  {/await}
  <RichBlockList blocks={children} {sources} {mediaUrlFor} />
</section>

<style>
  .chart-state {
    display: grid;
    min-height: 6rem;
    place-items: center;
    margin: 0.75rem 0;
    border: 1px dashed var(--rich-line);
    border-radius: var(--rich-radius-md);
    color: var(--rich-muted);
    font-size: 0.8125rem;
  }

  .chart-state.error {
    border-color: var(--rich-tone-danger-border);
    color: var(--rich-tone-danger-fg);
  }
</style>
