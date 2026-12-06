<script lang="ts">
  import type { RichBlock, RichMediaUrlFor } from '$lib/rich-deliverable';
  import CustomFallback from '../blocks/CustomFallback.svelte';
  import { getRichViewerContext } from '../viewer-context';

  /**
   * Exports and offline publications carry no map rows or tiles: they show the block's fallback,
   * or the same note PDF and Markdown exports print.
   */
  let { block, mediaUrlFor }: { block: RichBlock; mediaUrlFor: RichMediaUrlFor } = $props();
  const viewer = getRichViewerContext();
  const note = $derived(viewer?.language() === 'cs'
    ? 'Interaktivní mapa je k dispozici v živém dokumentu.'
    : 'The interactive map is available in the live document.');
</script>

{#if typeof block.fallback === 'string' && block.fallback.trim()}
  <CustomFallback {block} {mediaUrlFor} />
{:else}
  <p class="rich-map-offline" role="note">{note}</p>
{/if}
