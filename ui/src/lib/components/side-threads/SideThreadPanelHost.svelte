<script lang="ts">
  import X from 'lucide-svelte/icons/x';
  import Sparkles from 'lucide-svelte/icons/sparkles';
  import Button from '$lib/components/ui/Button.svelte';
  import AnchoredPanel from '$lib/components/ui/AnchoredPanel.svelte';
  import StatusBadge from '$lib/components/ui/StatusBadge.svelte';
  import SideThreadChat from './SideThreadChat.svelte';
  import { getSideThreads } from '$lib/side-threads/context';

  /** The single open Explain panel of the chat, anchored to its mark. */
  const store = getSideThreads()?.store;
  const thread = $derived(store?.openPanelId ? store.threads[store.openPanelId] : undefined);
</script>

{#if store && thread}
  <AnchoredPanel open label="Explanation" onClose={() => store.closePanel()}
    anchor={() => store.rectsOf(thread.thread_id)}>
    {#snippet header()}
      <div class="flex items-center gap-2">
        <Sparkles class="h-4 w-4 shrink-0 text-accent" aria-hidden="true" />
        <h2 class="min-w-0 flex-1 truncate text-sm font-semibold">Explanation</h2>
        {#if thread.status !== 'completed'}<StatusBadge status={thread.status} />{/if}
        <Button variant="ghost" size="inline" class="rounded-md p-1" aria-label="Close explanation"
          onclick={() => store.closePanel()}><X class="h-4 w-4" aria-hidden="true" /></Button>
      </div>
    {/snippet}
    <SideThreadChat {thread} {store} transcriptClass="max-h-60 sm:max-h-64" />
  </AnchoredPanel>
{/if}
