<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '$lib/api/client';
  import { auth } from '$lib/stores/auth';
  import { addToast } from '$lib/stores/toasts';
  import { confirmAction } from '$lib/stores/confirm';
  import Button from '$lib/components/ui/Button.svelte';
  import DataTable, { type DataColumn } from '$lib/components/ui/DataTable.svelte';
  import { formatBytes } from '$lib/knowledge/format';
  import { daysUntil, trashActorLabel, type LibraryKind, type TrashEntry } from '$lib/library';
  import { restoreDeadline, trashChanges } from '$lib/library-trash';

  /**
   * Restorable Trash entries of the person and of projects they own or manage.
   * Only the content owner may delete an entry permanently before its time.
   */
  let { projectId = null, onOpen }: { projectId?: string | null; onOpen: (kind: LibraryKind, id: string) => void } = $props();

  let entries = $state<TrashEntry[]>([]);
  let cursor = $state<string | null>(null);
  let loading = $state(true);
  let error = $state('');
  let busy = $state<string | null>(null);

  // Only the newest request may write: an older answer must not bring back an entry
  // that was restored meanwhile.
  let generation = 0;
  async function load(after?: string): Promise<void> {
    const current = ++generation;
    loading = true;
    error = '';
    try {
      const page = await api.library.trashList({ projectId, cursor: after });
      if (current !== generation) return;
      entries = after ? [...entries, ...page.entries] : page.entries;
      cursor = page.next_cursor;
    } catch (failure) {
      if (current === generation) error = failure instanceof Error ? failure.message : 'Trash could not be loaded.';
    } finally {
      if (current === generation) loading = false;
    }
  }
  $effect(() => { void projectId; void $trashChanges; untrack(() => void load()); });

  const columns: DataColumn[] = [
    { key: 'title', label: 'Name' },
    { key: 'size', label: 'Size', numeric: true },
    { key: 'removed', label: 'Removed' },
    { key: 'purge', label: 'Deleted permanently' },
    { key: 'actions', label: 'Actions' }
  ];

  function what(entry: TrashEntry): string {
    const noun = entry.kind === 'deliverable' ? 'Document' : 'File';
    if (entry.scope === 'revision') return `${noun}, ${entry.item_count === 1 ? 'one older revision' : `${entry.item_count} older revisions`}`;
    return entry.item_count > 1 ? `${noun}, ${entry.item_count} revisions` : noun;
  }

  async function restore(entry: TrashEntry): Promise<void> {
    busy = entry.trash_id;
    try {
      const result = await api.library.restore(entry.trash_id);
      entries = entries.filter((item) => item.trash_id !== entry.trash_id);
      addToast(`${entry.title || 'Item'} is back.`, 'success', 6_000, 'Restored',
        result.head_id ? { label: 'Open', run: () => onOpen(entry.kind, result.head_id as string) } : null);
    } catch (failure) {
      addToast(failure instanceof Error ? failure.message : 'Could not restore it.', 'error', 8_000, 'Restore failed');
    } finally {
      busy = null;
    }
  }

  async function deleteNow(entry: TrashEntry): Promise<void> {
    const confirmed = await confirmAction({
      title: `Delete ${entry.title || 'this item'} now?`,
      message: 'It is deleted permanently and cannot be restored.',
      confirmLabel: 'Delete permanently'
    });
    if (!confirmed) return;
    busy = entry.trash_id;
    try {
      await api.library.deleteNow(entry.trash_id);
      entries = entries.filter((item) => item.trash_id !== entry.trash_id);
      addToast(`${entry.title || 'Item'} is deleted permanently.`, 'success');
    } catch (failure) {
      addToast(failure instanceof Error ? failure.message : 'Could not delete it.', 'error', 8_000, 'Delete failed');
    } finally {
      busy = null;
    }
  }
</script>

{#snippet cell(entry: TrashEntry, column: DataColumn)}
  {#if column.key === 'title'}
    <span class="block max-w-64 truncate font-medium text-foreground sm:max-w-sm" title={entry.title || undefined}>{entry.title || 'Untitled'}</span>
    <span class="block text-xs text-secondary">{what(entry)}{entry.owner_email !== $auth.user?.email ? ` · ${entry.owner_email}` : ''}</span>
    {#if entry.chat_attachments_allowed}
      <span class="block text-xs text-secondary">Chat attachment; restoring puts it back in its chat.</span>
    {/if}
  {:else if column.key === 'size'}{formatBytes(entry.original_bytes)}
  {:else if column.key === 'removed'}
    <span class="block">{trashActorLabel(entry, $auth.user?.email)}</span>
    <span class="block text-xs text-secondary">{new Date(entry.trashed_at).toLocaleDateString()}</span>
  {:else if column.key === 'purge'}
    {@const days = daysUntil(entry.purge_after)}
    <span class="block">{days === 0 ? 'Today' : days === 1 ? 'In 1 day' : `In ${days} days`}</span>
    <span class="block text-xs text-secondary">{restoreDeadline(entry.purge_after)}</span>
  {:else}
    <div class="flex flex-wrap justify-end gap-2">
      <Button size="sm" variant="secondary" disabled={busy === entry.trash_id} onclick={() => void restore(entry)}>Restore</Button>
      {#if entry.owner_email === $auth.user?.email && $auth.user?.role !== 'viewer'}
        <Button size="sm" variant="ghost" class="text-danger" disabled={busy === entry.trash_id} onclick={() => void deleteNow(entry)}>Delete now</Button>
      {/if}
    </div>
  {/if}
{/snippet}

<div class="space-y-3" data-testid="trash-view">
  <p class="text-sm text-secondary">Deleted documents and files stay here until the date shown, then they are deleted permanently. Restoring brings back sharing, links and labels.</p>
  {#if error}
    <p role="alert" class="text-sm text-danger">{error} <Button variant="link" size="inline" onclick={() => void load()}>Retry</Button></p>
  {:else if loading && !entries.length}
    <p role="status" class="text-sm text-secondary">Loading…</p>
  {:else}
    <DataTable label="Trash" {columns} rows={entries} rowKey={(entry) => entry.trash_id} {cell} empty="Trash is empty" />
    {#if cursor}
      <Button variant="secondary" size="sm" disabled={loading} onclick={() => void load(cursor ?? undefined)}>Show more</Button>
    {/if}
  {/if}
</div>
