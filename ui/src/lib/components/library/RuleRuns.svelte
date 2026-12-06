<script lang="ts">
  import Button from '$lib/components/ui/Button.svelte';
  import SegmentedControl from '$lib/components/ui/SegmentedControl.svelte';
  import StatusBadge from '$lib/components/ui/StatusBadge.svelte';
  import { api } from '$lib/api/client';
  import { formatBytes } from '$lib/knowledge/format';
  import {
    describeUses, formatWhen, itemGroup, itemOutcomeLabel, ruleErrorMessage, runStatus, runSummary,
    type LifecycleRun, type LifecycleRunItem,
  } from '$lib/library-rules';

  /** Run history of one rule and what each run did with every item it planned. */
  let { ruleId }: { ruleId: string } = $props();

  type Filter = 'all' | 'acted' | 'kept' | 'skipped';
  const FILTERS: { value: Filter; label: string }[] = [
    { value: 'all', label: 'All' }, { value: 'acted', label: 'Moved' }, { value: 'kept', label: 'Kept' }, { value: 'skipped', label: 'Skipped' },
  ];

  let runs = $state<LifecycleRun[]>([]);
  let runsCursor = $state<string | null>(null);
  let selected = $state<LifecycleRun | null>(null);
  let items = $state<LifecycleRunItem[]>([]);
  let itemsCursor = $state<string | null>(null);
  let filter = $state<Filter>('all');
  let loading = $state(true);
  let itemsLoading = $state(false);
  let error = $state('');

  const shown = $derived(filter === 'all' ? items : items.filter((item) => itemGroup(item.outcome) === filter));

  async function loadRuns(more = false): Promise<void> {
    const forRule = ruleId;
    loading = true;
    error = '';
    try {
      const page = await api.library.rules.runs(forRule, more ? (runsCursor ?? undefined) : undefined);
      if (forRule !== ruleId) return;
      runs = more ? [...runs, ...page.runs] : page.runs;
      runsCursor = page.next_cursor;
    } catch (failure) {
      if (forRule === ruleId) error = ruleErrorMessage(failure);
    } finally {
      if (forRule === ruleId) loading = false;
    }
  }
  async function openRun(run: LifecycleRun, more = false): Promise<void> {
    if (!more) {
      // Another run's items never show under this one, not even while its page loads.
      items = [];
      itemsCursor = null;
      itemsLoading = true;
    }
    selected = run;
    error = '';
    try {
      const page = await api.library.rules.runItems(run.run_id, more ? (itemsCursor ?? undefined) : undefined);
      if (selected?.run_id !== run.run_id) return;
      items = more ? [...items, ...page.items] : page.items;
      itemsCursor = page.next_cursor;
    } catch (failure) {
      if (selected?.run_id === run.run_id) error = ruleErrorMessage(failure);
    } finally {
      if (selected?.run_id === run.run_id) itemsLoading = false;
    }
  }

  $effect(() => {
    void ruleId;
    selected = null;
    items = [];
    void loadRuns();
  });
</script>

<section class="flex flex-col gap-3" aria-label="Run history" data-testid="rule-runs">
  {#if error}<p class="text-sm text-danger" role="alert">{error}</p>{/if}
  {#if selected}
    <div class="flex flex-wrap items-center gap-2">
      <Button variant="ghost" size="sm" onclick={() => (selected = null)}>All runs</Button>
      <span class="text-sm">{formatWhen(selected.started_at)} · {runSummary(selected)}</span>
    </div>
    <SegmentedControl label="Show" value={filter} options={FILTERS} onchange={(value: Filter) => (filter = value)} />
    {#if itemsLoading}
      <p class="text-sm text-secondary">Loading items…</p>
    {:else if shown.length === 0}
      <p class="text-sm text-secondary">{items.length ? 'Nothing in this group.' : 'This run planned nothing.'}</p>
    {:else}
      <ul class="flex flex-col divide-y divide-border rounded-md border border-border" aria-label="Items">
        {#each shown as item (item.item_id)}
          <li class="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 px-3 py-2 text-sm">
            <span class="w-full min-w-0 truncate sm:w-auto sm:flex-1">
              {item.content_kind === 'deliverable' ? 'Document' : 'File'} {item.lineage_id}
              {#if item.revision}<span class="text-secondary"> · revision {item.revision}</span>{/if}
            </span>
            <span class="text-xs {itemGroup(item.outcome) === 'acted' ? 'text-foreground' : 'text-secondary'}">
              {itemOutcomeLabel(item)}{item.uses.length ? ` by ${describeUses(item.uses)}` : ''}
            </span>
            <span class="text-xs tabular-nums text-secondary">{formatBytes(item.original_bytes)}</span>
          </li>
        {/each}
      </ul>
    {/if}
    {#if selected.items_truncated}
      <p class="text-xs text-secondary">{selected.items_truncated} more kept or skipped items were not recorded.</p>
    {/if}
    {#if itemsCursor}<Button variant="secondary" size="sm" onclick={() => selected && openRun(selected, true)}>Show more</Button>{/if}
  {:else if loading && !runs.length}
    <p class="text-sm text-secondary">Loading runs…</p>
  {:else if !runs.length}
    <p class="text-sm text-secondary">This rule has not run yet. Rules run about once an hour while lifecycle rules are turned on.</p>
  {:else}
    <ul class="flex flex-col divide-y divide-border rounded-md border border-border" aria-label="Runs">
      {#each runs as run (run.run_id)}
        <li>
          <Button variant="ghost" class="w-full flex-wrap justify-between gap-x-3 gap-y-1 rounded-none px-3 py-2 text-left text-sm font-normal text-foreground"
            onclick={() => openRun(run)}>
            <span>{formatWhen(run.started_at)}</span>
            <span class="flex-1 text-xs text-secondary">{runSummary(run)}</span>
            <StatusBadge status={runStatus(run)} />
          </Button>
        </li>
      {/each}
    </ul>
    {#if runsCursor}<Button variant="secondary" size="sm" onclick={() => loadRuns(true)}>Show older runs</Button>{/if}
  {/if}
</section>
