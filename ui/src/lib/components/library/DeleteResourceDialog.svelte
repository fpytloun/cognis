<script lang="ts">
  import { untrack } from 'svelte';
  import TriangleAlert from 'lucide-svelte/icons/triangle-alert';
  import { api, ApiError } from '$lib/api/client';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { formatBytes } from '$lib/knowledge/format';
  import { contentUseRows, type ContentUseItem, type DeletionImpact, type LibraryKind, type TrashResult, type TrashScope } from '$lib/library';

  /**
   * Delete with a preview: what moves to Trash, which links break, and whether anything
   * still uses it. Content in use cannot be deleted; the dialog then lists every use.
   */
  let { kind, id, scope = 'document', name, onClose, onDeleted }: {
    kind: LibraryKind; id: string; scope?: TrashScope; name: string;
    onClose: () => void; onDeleted: (result: TrashResult) => void;
  } = $props();

  let impact = $state<DeletionImpact | null>(null);
  let loadError = $state('');
  let submitError = $state('');
  let changed = $state(false);
  let busy = $state(false);
  let withFiles = $state(false);

  async function preview(): Promise<void> {
    loadError = '';
    try {
      impact = await api.library.deletionImpact(kind, id, scope);
    } catch (error) {
      impact = null;
      loadError = error instanceof Error ? error.message : 'Could not check what this delete affects.';
    }
  }
  $effect(() => { void kind; void id; void scope; untrack(() => void preview()); });

  const blocked = $derived(impact ? contentUseRows(impact.in_use) : []);
  // Links to the optional files break only when they go too.
  const links = $derived(impact ? contentUseRows([...impact.links, ...(withFiles ? impact.dependency_links : [])]) : []);
  const fileBytes = $derived(impact?.exclusive_dependencies.reduce((sum, item) => sum + item.original_bytes, 0) ?? 0);
  const files = $derived(new Set(impact?.exclusive_dependencies.map((item) => item.lineage_id) ?? []).size);
  const what = $derived(scope === 'revision' ? 'this revision' : kind === 'deliverable' ? 'this document' : 'this file');

  async function remove(): Promise<void> {
    if (!impact || busy) return;
    busy = true;
    submitError = '';
    changed = false;
    try {
      const result = await api.library.trash(kind, id, { scope, include_exclusive_dependencies: withFiles, impact_digest: impact.impact_digest });
      onDeleted(result);
    } catch (error) {
      if (error instanceof ApiError && error.code === 'in_use' && impact) {
        impact = { ...impact, in_use: (error.details?.in_use as ContentUseItem[] | undefined) ?? impact.in_use };
      } else if (error instanceof ApiError && error.code === 'impact_changed') {
        changed = true;
        await preview();
      } else {
        submitError = error instanceof Error ? error.message : 'Could not delete it.';
      }
    } finally {
      busy = false;
    }
  }
</script>

<BlockingDialog label={`Delete ${name}`} titleId="delete-resource-title" {onClose} class="z-[2147483100]">
  {#snippet header()}
    <h2 class="text-lg font-semibold text-strong" id="delete-resource-title">
      {blocked.length ? `${name} is in use` : `Delete ${name}?`}
    </h2>
  {/snippet}
  {#snippet children()}
    <div class="space-y-4 text-sm leading-6 text-secondary" data-testid="delete-resource-dialog">
      {#if loadError}
        <p role="alert" class="text-danger">{loadError}</p>
      {:else if !impact}
        <p role="status" class="text-muted">Checking what uses {what}…</p>
      {:else if blocked.length}
        <p>Nothing in use can be deleted. Remove {what} from these first, then delete it:</p>
        <ul class="divide-y divide-separator/70 rounded-xl border border-separator" data-testid="delete-in-use">
          {#each blocked as use (use.key)}
            <li class="flex min-w-0 items-baseline gap-2 px-3 py-2">
              <span class="shrink-0 text-muted">{use.noun}{use.count > 1 ? `s (${use.count})` : ''}</span>
              {#if use.href}
                <a class="min-w-0 truncate text-accent underline-offset-2 hover:underline" href={use.href}>{use.name}</a>
              {:else}
                <span class="min-w-0 truncate">{use.name}</span>
              {/if}
            </li>
          {/each}
        </ul>
        {#if impact.in_use.some((use) => use.user_kind === 'chat')}
          <p>A file attached in a chat stays while that chat exists. Delete the chat to remove its attachments.</p>
        {/if}
      {:else}
        {#if changed}<p role="status" class="text-warning">What this delete affects changed. Check it again.</p>{/if}
        <p>
          {#if impact.items.length > 1}All {impact.items.length} revisions ({formatBytes(impact.original_bytes)}) move to Trash.
          {:else}It moves to Trash ({formatBytes(impact.original_bytes)}).{/if}
          You can restore it from Trash until it is deleted permanently.
        </p>
        {#if links.length}
          <div class="rounded-xl border border-warning-border bg-warning-subtle px-3 py-2 text-warning" data-testid="delete-links">
            <p class="flex items-center gap-2 font-medium"><TriangleAlert size={16} aria-hidden="true" />Links to it will stop working in:</p>
            <ul class="mt-1 space-y-0.5">
              {#each links as link (link.key)}
                <li>{link.noun}{link.count > 1 ? `s (${link.count})` : ''}
                  {#if link.href}<a class="underline underline-offset-2" href={link.href}>{link.name}</a>{:else}{link.name}{/if}
                </li>
              {/each}
            </ul>
          </div>
        {/if}
        {#if files}
          <label class="flex items-start gap-2">
            <input type="checkbox" class="mt-1.5" bind:checked={withFiles} />
            <span>Also delete {files === 1 ? 'the file' : `${files} files`} only this document uses ({formatBytes(fileBytes)})</span>
          </label>
        {/if}
        {#if submitError}<p role="alert" class="text-danger">{submitError}</p>{/if}
      {/if}
    </div>
  {/snippet}
  {#snippet footer()}
    <div class="flex flex-wrap justify-end gap-3">
      {#if blocked.length || loadError}
        <Button variant="secondary" onclick={onClose}>Close</Button>
        {#if loadError}<Button onclick={() => void preview()}>Try again</Button>{/if}
      {:else}
        <Button variant="secondary" onclick={onClose}>Cancel</Button>
        <Button variant="danger" disabled={!impact || busy} onclick={() => void remove()}>{busy ? 'Deleting…' : 'Move to Trash'}</Button>
      {/if}
    </div>
  {/snippet}
</BlockingDialog>
