<script lang="ts">
  import { Plus, X } from 'lucide-svelte';

  import { api, ApiError } from '$lib/api/client';
  import Badge from '$lib/components/ui/Badge.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import Input from '$lib/components/ui/Input.svelte';
  import { labelSetError, MAX_LABELS, type LibraryItem } from '$lib/library';

  /**
   * Labels of the whole document in the reader's Details: read-only for readers,
   * an inline editor for people who can edit it. Saving replaces the whole set
   * against the version it was read at; a conflict reloads the current labels.
   */
  let { item, canEdit, onSaved } = $props<{
    item: Pick<LibraryItem, 'id' | 'kind' | 'labels' | 'labels_version'>;
    canEdit: boolean;
    onSaved?: (item: LibraryItem) => void;
  }>();

  type Row = { key: string; value: string };
  const toRows = (labels: Record<string, string> | undefined): Row[] =>
    Object.entries(labels ?? {}).map(([key, value]) => ({ key, value }));

  let editing = $state(false);
  let rows = $state<Row[]>([]);
  // The version the draft was started from, not whatever the item shows when saving.
  let baseVersion = '';
  let saving = $state(false);
  let error = $state<string | null>(null);
  const current = $derived(toRows(item.labels));
  const problem = $derived(editing ? labelSetError(rows.map((row) => ({ key: row.key.trim(), value: row.value }))) : null);

  function edit() {
    rows = current.length ? current.map((row) => ({ ...row })) : [{ key: '', value: '' }];
    baseVersion = item.labels_version ?? '';
    error = null;
    editing = true;
  }

  async function save() {
    if (problem || saving) return;
    saving = true;
    error = null;
    const labels = Object.fromEntries(rows.map((row) => [row.key.trim(), row.value]));
    try {
      const updated = await api.library.labels(item.kind, item.id, labels, baseVersion);
      editing = false;
      onSaved?.(updated);
    } catch (cause) {
      if (cause instanceof ApiError && cause.code === 'labels_version_conflict') {
        error = 'Someone changed the labels meanwhile. The current labels are loaded; apply your change again.';
        const details = (cause.details ?? {}) as { labels?: Record<string, string>; labels_version?: string };
        if (details.labels && details.labels_version) {
          onSaved?.({ ...(item as LibraryItem), labels: details.labels, labels_version: details.labels_version });
          rows = toRows(details.labels);
          baseVersion = details.labels_version;
        }
      } else {
        error = cause instanceof Error ? cause.message : 'Labels could not be saved.';
      }
    } finally {
      saving = false;
    }
  }
</script>

<div data-testid="document-sidebar-labels">
  <dt class="flex items-center justify-between gap-2 text-quiet">
    <span>Labels</span>
    {#if canEdit && !editing}
      <Button variant="link" size="inline" type="button" onclick={edit}>{current.length ? 'Edit' : 'Add'}</Button>
    {/if}
  </dt>
  <dd class="mt-1 text-secondary">
    {#if editing}
      <form class="space-y-2" onsubmit={(event) => { event.preventDefault(); void save(); }}>
        {#each rows as row, index (index)}
          <div class="flex items-center gap-1.5">
            <Input bind:value={row.key} aria-label={`Label ${index + 1} key`} placeholder="key" class="font-mono" autocomplete="off" />
            <Input bind:value={row.value} aria-label={`Label ${index + 1} value`} placeholder="value" autocomplete="off" />
            <Button variant="ghost" size="icon" type="button" aria-label={`Remove label ${row.key || index + 1}`} onclick={() => { rows = rows.filter((_, other) => other !== index); }}><X size={16} /></Button>
          </div>
        {/each}
        {#if rows.length < MAX_LABELS}
          <Button variant="ghost" size="sm" type="button" onclick={() => { rows = [...rows, { key: '', value: '' }]; }}><Plus size={16} />Add label</Button>
        {/if}
        {#if problem || error}<p class="text-xs text-danger" role="alert">{error ?? problem}</p>{/if}
        <div class="flex justify-end gap-2">
          <Button variant="ghost" size="sm" type="button" onclick={() => { editing = false; error = null; }}>Cancel</Button>
          <Button size="sm" type="submit" disabled={!!problem || saving}>{saving ? 'Saving…' : 'Save labels'}</Button>
        </div>
      </form>
    {:else if current.length}
      <ul class="flex flex-wrap gap-1.5" aria-label="Labels">
        {#each current as label (label.key)}
          <li><Badge class="max-w-full font-normal"><span class="truncate"><span class="font-mono">{label.key}</span>{label.value ? `: ${label.value}` : ''}</span></Badge></li>
        {/each}
      </ul>
    {:else}
      No labels
    {/if}
  </dd>
</div>
