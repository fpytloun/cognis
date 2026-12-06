<script lang="ts">
  import { api, ApiError } from '$lib/api/client';
  import Button from '$lib/components/ui/Button.svelte';
  import StatusBadge from '$lib/components/ui/StatusBadge.svelte';
  import type { TrashedContent } from '$lib/library';
  import { restoreDeadline } from '$lib/library-trash';

  /**
   * What someone who could see a document reads once it is in Trash: the deadline and,
   * for people who may restore it, Restore.
   */
  let { error, onRestored }: { error: ApiError; onRestored: () => void } = $props();
  const trashed = $derived((error.details ?? {}) as Partial<TrashedContent>);
  let busy = $state(false);
  let failure = $state('');

  async function restore(): Promise<void> {
    if (!trashed.trash_id) return;
    busy = true;
    failure = '';
    try {
      await api.library.restore(trashed.trash_id);
      onRestored();
    } catch (caught) {
      failure = caught instanceof Error ? caught.message : 'Could not restore it.';
    } finally {
      busy = false;
    }
  }
</script>

<div class="rounded-xl border border-separator p-6" data-testid="resource-in-trash">
  <div class="flex flex-wrap items-center gap-3">
    <h1 class="text-lg text-foreground">This item is in Trash</h1>
    <StatusBadge status="in_trash" />
  </div>
  <p class="mt-2 text-sm text-secondary">
    {#if trashed.purge_after}It can be restored until {restoreDeadline(trashed.purge_after)}, then it is deleted permanently.
    {:else}It is no longer available.{/if}
    {#if trashed.purge_after && !trashed.trash_id}Ask its owner to restore it.{/if}
  </p>
  {#if failure}<p role="alert" class="mt-2 text-sm text-danger">{failure}</p>{/if}
  {#if trashed.trash_id && trashed.purge_after}
    <Button class="mt-4" disabled={busy} onclick={() => void restore()}>{busy ? 'Restoring…' : 'Restore'}</Button>
  {/if}
</div>
