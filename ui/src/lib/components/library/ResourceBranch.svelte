<script lang="ts">
  import { api } from '$lib/api/client';
  import Folder from 'lucide-svelte/icons/folder';
  import MessageSquare from 'lucide-svelte/icons/message-square';
  import ChevronRight from 'lucide-svelte/icons/chevron-right';
  import ListTodo from 'lucide-svelte/icons/list-todo';
  import Button from '$lib/components/ui/Button.svelte';
  import ResourceRow from './ResourceRow.svelte';
  import ResourceBranch from './ResourceBranch.svelte';
  import DeleteResourceDialog from './DeleteResourceDialog.svelte';
  import { announceTrashed } from '$lib/library-trash';
  import type { LibraryFilters, LibraryGroup, LibraryItem } from '$lib/library';
  import { foldsRuns, groupLabel, runLabel } from '$lib/library-runs';

  type Level = 'project' | 'conversation' | 'run';
  // `pageSize` makes a long list show its latest runs first; `total` is how many exist, for "Show N older".
  let { filters, levels = [], onOpen, pageSize, total, datedItems = false }: {
    filters: LibraryFilters; levels?: Level[]; onOpen?: (item: LibraryItem) => void;
    pageSize?: number; total?: number; datedItems?: boolean;
  } = $props();
  const RUNS_SHOWN = 20;
  let items = $state<LibraryItem[]>([]);
  let groups = $state<LibraryGroup[]>([]);
  let expanded = $state<Set<string>>(new Set());
  let collapsed = $state<Set<string>>(new Set());
  let loading = $state(false);
  let error = $state('');
  let cursor = $state<string | null>(null);
  let generation = 0;
  let deleting = $state<LibraryItem | null>(null);
  // The plain "By project" view keeps its folders closed; trees open down to the matching files.
  const searching = $derived(!!filters.q?.trim() && (levels.length > 1 || levels[0] === 'conversation' || levels[0] === 'run'));
  const storageKey = () => `cognis.library.folders:${JSON.stringify([filters, levels])}`;
  async function load(append = false) {
    const current = ++generation;
    loading = true;
    error = '';
    try {
      if (levels.length) {
        const after = append ? cursor ?? undefined : undefined;
        const result = pageSize ? await api.library.groups(filters, levels[0], after, pageSize) : await api.library.groups(filters, levels[0], after);
        if (current !== generation) return;
        groups = append ? [...groups, ...result.groups] : result.groups;
        cursor = result.next_cursor;
      } else {
        const after = append ? cursor ?? undefined : undefined;
        const result = pageSize ? await api.library.list(filters, after, pageSize) : await api.library.list(filters, after);
        if (current !== generation) return;
        items = append ? [...items, ...result.items] : result.items;
        cursor = result.next_cursor;
      }
    } catch (caught) {
      if (current === generation) error = caught instanceof Error ? caught.message : 'Could not load resources.';
    } finally {
      if (current === generation) loading = false;
    }
  }
  $effect(() => {
    // Track only query inputs, not the loading state modified by load().
    const key = JSON.stringify([filters, levels]);
    void key;
    items = [];
    groups = [];
    collapsed = new Set();
    try {
      const saved: unknown = JSON.parse(sessionStorage.getItem(storageKey()) ?? '[]');
      expanded = new Set(Array.isArray(saved) ? saved.filter((id): id is string => typeof id === 'string') : []);
    } catch { expanded = new Set(); }
    void load();
    return () => { generation += 1; };
  });
  // A search opens every loaded folder of a tree: each holds a match, and a page has at most 40 folders per level.
  const isOpen = (id: string) => expanded.has(id) || (searching && !collapsed.has(id));
  function toggle(id: string) {
    const open = isOpen(id);
    const next = new Set(expanded);
    const hidden = new Set(collapsed);
    if (open) { next.delete(id); hidden.add(id); } else { next.add(id); hidden.delete(id); }
    expanded = next;
    collapsed = hidden;
    try { sessionStorage.setItem(storageKey(), JSON.stringify([...next])); } catch { /* Browsing remains available without storage. */ }
  }
  const loaded = $derived(levels.length ? groups.length : items.length);
  const older = $derived(total && pageSize ? Math.min(Math.max(total - loaded, 0), pageSize) : 0);
  const label = (group: LibraryGroup) => levels[0] === 'run' ? (group.at ? runLabel(group.at) : group.label) : groupLabel(group);
  // Children of a folded schedule: the files directly when every run made exactly one, else its runs.
  function childProps(group: LibraryGroup) {
    if (levels[0] === 'conversation') {
      const scoped = { ...filters, group_id: group.id };
      if (!foldsRuns(group)) return { filters: scoped, levels: levels.slice(1) as Level[] };
      return group.count === group.runs
        ? { filters: scoped, levels: [] as Level[], pageSize: RUNS_SHOWN, total: group.count, datedItems: true }
        : { filters: scoped, levels: ['run'] as Level[], pageSize: RUNS_SHOWN, total: group.runs ?? undefined };
    }
    return { filters: { ...filters, [levels[0] === 'run' ? 'source_id' : 'project_id']: group.id }, levels: levels.slice(1) as Level[] };
  }
</script>

<div class="min-w-0" aria-busy={loading}>
  {#each groups as group (group.id)}
    {@const open = isOpen(group.id)}
    <div class="min-w-0 border-b border-separator/70">
      <Button variant="ghost" data-testid="library-folder" class="min-h-14 w-full justify-start gap-3 rounded-none px-3 py-3 text-left font-normal hover:bg-raised/40 sm:px-4 md:min-h-14 md:py-3" aria-expanded={open} onclick={() => toggle(group.id)}>
        <ChevronRight size={16} class={`shrink-0 text-quiet ${open ? 'rotate-90' : ''}`} />
        {#if levels[0] === 'project'}<Folder size={19} class="shrink-0 text-accent" />{:else if levels[0] === 'run' || group.kind === 'schedule' || group.kind === 'title'}<ListTodo size={18} class="shrink-0 text-muted" />{:else}<MessageSquare size={18} class="shrink-0 text-muted" />{/if}
        <span class="min-w-0 flex-1 break-words text-sm font-medium text-foreground">{label(group)}</span>
        <span class="shrink-0 text-xs tabular-nums text-quiet">{group.count}</span>
      </Button>
      {#if open}
        <div data-testid="library-branch" class="ml-4 min-w-0 border-l border-control-border/70 sm:ml-7">
          <ResourceBranch {...childProps(group)} {onOpen} />
        </div>
      {/if}
    </div>
  {/each}
  {#each items as item (item.id)}<ResourceRow {item} {onOpen} onDelete={(target) => { deleting = target; }} runStart={datedItems ? runLabel(item.run_at ?? item.created_at) : ''} />{/each}
  {#if deleting}
    {@const target = deleting}
    <DeleteResourceDialog kind={target.kind} id={target.id} name={target.title || 'this item'} onClose={() => { deleting = null; }}
      onDeleted={(result) => {
        // `target` is derived from `deleting`: read it before clearing.
        const removed = target.id;
        deleting = null;
        items = items.filter((item) => item.id !== removed);
        announceTrashed(result, () => void load());
      }} />
  {/if}
  {#if error}
    <div role="alert" class="p-5 text-sm text-danger">{error} <button class="ml-2 underline" onclick={() => load(items.length > 0 || groups.length > 0)}>Retry</button></div>
  {:else if loading}
    <p class="p-5 text-sm text-muted" role="status">Loading resources…</p>
  {:else if !items.length && !groups.length}
    <div class="px-5 py-12 text-center">
      <p class="text-sm font-medium text-secondary">No matching resources</p>
      <p class="mt-2 text-xs text-quiet">Try another search or clear the filters. Temporary uploads and internal tool files are not listed.</p>
    </div>
  {/if}
  {#if cursor && !loading && !error}
    <Button variant="ghost" class="min-h-12 w-full rounded-none px-4 py-3 text-accent hover:bg-raised/40" onclick={() => load(true)}>{older ? `Show ${older} older` : `Load more ${levels.length ? 'folders' : 'resources'}`}</Button>
  {/if}
</div>
