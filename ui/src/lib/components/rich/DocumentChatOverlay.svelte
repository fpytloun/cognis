<script lang="ts">
  import type { DocumentChatView } from './document-chat-view.svelte';
  /** Without a host sidebar tab the open chat floats; its panel loads only when first opened. */
  let { view, params }: { view: DocumentChatView; params: () => Record<string, unknown> } = $props();
</script>
{#if view.open && view.docks === 0}
  {#await import('./DocumentChatFloat.svelte') then module}
    <module.default {view} {params} />
  {/await}
{/if}
