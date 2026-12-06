<script lang="ts">
  import { getContext, type ComponentProps } from 'svelte';
  import { DOCUMENT_DATA_CLIENT, getLiveContext, type DocumentDataClient } from './live-data';
  import { getActionsContext } from './actions';
  import Button from '../ui/Button.svelte';
  import Sheet from '../ui/Sheet.svelte';
  import RichDetails from './RichDetails.svelte';

  // Loaded on demand so Details stays out of the viewer's startup bundle; it is always
  // rendered inside RichDeliverable, which owns the live, action and data-client contexts.
  // `viewUrl` is the hosted standalone view or PDF URL; it carries the share token for guests.
  let { sheet = false, onClose, viewUrl = '', ...details }: Pick<ComponentProps<typeof RichDetails>, 'id' | 'payload' | 'onOpenRun' | 'openLive' | 'accessorConversationId'> & {
    sheet?: boolean; onClose: () => void; viewUrl?: string;
  } = $props();
  const live = getLiveContext()!;
  const actions = getActionsContext()!;
  const client = getContext<DocumentDataClient | undefined>(DOCUMENT_DATA_CLIENT);
  const endpoint = $derived(viewUrl
    ? viewUrl.replace(/\/(?:view|download\.pdf)(?:\?.*)?$/, '')
    : `/api/v1/deliverables/${encodeURIComponent(details.id)}`);
</script>

{#if sheet}
  <Sheet open onClose={onClose} side="right" label="Details">
    {#snippet header()}
      <div class="rich-details-heading">
        <h2>Details</h2>
        <Button variant="ghost" size="sm" onclick={onClose}>Close</Button>
      </div>
    {/snippet}
    <RichDetails {...details} {endpoint} {live} {actions} {client} />
  </Sheet>
{:else}
  <RichDetails {...details} {endpoint} {live} {actions} {client} />
{/if}

<style>
  .rich-details-heading { display: flex; align-items: center; justify-content: space-between; gap: .75rem; }
  .rich-details-heading h2 { margin: 0; font-size: 1.125rem; font-weight: 600; }
</style>
