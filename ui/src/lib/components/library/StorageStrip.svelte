<script lang="ts">
  import { api } from '$lib/api/client';
  import Button from '$lib/components/ui/Button.svelte';
  import Stat from '$lib/components/ui/Stat.svelte';
  import { formatBytes } from '$lib/knowledge/format';
  import { storageCount, type StorageCategoryName, type StorageScope, type StorageSummary } from '$lib/library';

  /** Original size of a scope at a glance; every stat opens the Analysis tab. */
  let { scope, onOpen }: { scope: StorageScope; onOpen: () => void } = $props();
  let summary = $state<StorageSummary | null>(null);
  let failed = $state(false);
  let attempt = $state(0);
  $effect(() => {
    const current = scope;
    void attempt;
    let cancelled = false;
    summary = null;
    failed = false;
    api.library.storage.summary(current)
      .then((value) => { if (!cancelled) summary = value; })
      .catch(() => { if (!cancelled) failed = true; });
    return () => { cancelled = true; };
  });
  const category = (name: StorageCategoryName) => summary?.categories.find((item) => item.category === name);
  const stats = $derived([
    { label: 'Original size', bytes: summary?.original_bytes, objects: summary?.objects },
    { label: 'Older revisions', bytes: category('older')?.original_bytes, objects: category('older')?.objects },
    { label: 'Temporary uploads', bytes: category('temporary')?.original_bytes, objects: category('temporary')?.objects },
  ]);
</script>

{#if failed}
  <p role="alert" class="text-xs text-danger" data-testid="library-storage-strip">
    Storage totals could not be loaded. <Button variant="link" size="inline" onclick={() => { attempt += 1; }}>Retry</Button>
  </p>
{:else}
  <div class="grid grid-cols-3 gap-2 md:gap-3" role="group" aria-label="Storage" data-testid="library-storage-strip">
    {#each stats as stat (stat.label)}
      <Stat label={stat.label} value={formatBytes(stat.bytes)} baseline={stat.objects == null ? undefined : storageCount(stat.objects)}
        title={stat.bytes == null ? undefined : `${stat.bytes.toLocaleString()} bytes before compression`} onclick={onOpen} />
    {/each}
  </div>
{/if}
