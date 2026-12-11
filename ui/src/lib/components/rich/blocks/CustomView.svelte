<script lang="ts">
  import type { RichBlock, RichMediaUrlFor } from '$lib/rich-deliverable';
  import type { RichViewerContext } from '../viewer-context';
  import CustomBlock from './CustomBlock.svelte';
  import type CustomFallbackView from './CustomFallback.svelte';

  /** Lazy entry of a custom block: everything it needs stays off the chat's critical path. */
  export let block: RichBlock;
  export let mediaUrlFor: RichMediaUrlFor = () => '';
  export let viewer: RichViewerContext | undefined = undefined;
  export let fallback: typeof CustomFallbackView;

  // A custom view's code and grants are fixed for the life of its frame: another
  // revision, or other code or grants in the same slot, get a new frame. Only
  // definition fields count, never evaluated values.
  $: identity = JSON.stringify([
    viewer?.revision() ?? '', block.source, block.source_artifact, block.libraries, block.params, block.actions,
    block.links, block.assets,
  ]);
</script>

{#key identity}
  <CustomBlock {block} {mediaUrlFor} {viewer} {fallback} />
{/key}
