<script lang="ts">
  import { renderMarkdown } from '$lib/markdown';
  import { blockText, blockTitle, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import RichMedia from '../RichMedia.svelte';

  /** What a custom block shows where its code must not run: exports and unavailable frames. */
  export let block: RichBlock;
  export let mediaUrlFor: RichMediaUrlFor = () => '';
  export let notice = '';

  $: fallback = blockText(block, 'fallback');
</script>

<section class="rich-custom-fallback" data-rich-block-type="custom" data-custom-state="fallback">
  {#if blockTitle(block)}<h3>{blockTitle(block)}</h3>{/if}
  {#if block.media}<RichMedia media={block.media} fallbackAlt={blockTitle(block)} {mediaUrlFor} />{/if}
  {#if fallback}<div class="rich-markdown">{@html renderMarkdown(fallback)}</div>
  {:else}<p class="note">Interactive view. Open the live document to use it.</p>{/if}
  {#if notice}<p class="note" role="status">{notice}</p>{/if}
</section>

<style>
  .rich-custom-fallback { display: flex; flex-direction: column; gap: var(--rich-space-2, .5rem); min-width: 0; }
  h3 { margin: 0; color: var(--rich-text); font-size: var(--rich-fs-md, 1rem); font-weight: var(--rich-fw-semibold, 600); }
  .note { margin: 0; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); }
</style>
