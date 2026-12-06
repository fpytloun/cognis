<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '$lib/api/client';
  import { auth } from '$lib/stores/auth';
  import Button from '$lib/components/ui/Button.svelte';
  import DataTable, { type DataColumn } from '$lib/components/ui/DataTable.svelte';
  import Panel from '$lib/components/ui/Panel.svelte';
  import SegmentedControl from '$lib/components/ui/SegmentedControl.svelte';
  import Select from '$lib/components/ui/Select.svelte';
  import Stat from '$lib/components/ui/Stat.svelte';
  import { formatBytes } from '$lib/knowledge/format';
  import Donut, { type DonutSlice } from '$lib/usage/Donut.svelte';
  import StackedBars from '$lib/usage/StackedBars.svelte';
  import { seriesColors, type BarBucket } from '$lib/usage/bars';
  import { compositionColors } from '$lib/usage/composition';
  import {
    formatLabel, formatPercent, formatRatio, storageCompression, storageCount, storageCoverage, storageKeyLabel,
    type LibraryKind, type StorageBreakdown, type StorageCategoryName, type StorageDimension, type StorageGrowth,
    type StorageLineage, type StorageLineages, type StorageScope, type StorageSummary,
  } from '$lib/library';

  /**
   * Where the space goes: totals, the biggest and most revised documents, breakdowns and growth for one scope.
   * Titles of other people's content are never sent for the instance scope; their rows show the owner only.
   */
  let { projectId, isAdmin, onOpen }: {
    /** Inside a project the Project scope means that project. */
    projectId?: string;
    isAdmin: boolean;
    onOpen: (kind: LibraryKind, id: string) => void;
  } = $props();

  type Mode = 'mine' | 'project' | 'instance';
  let mode = $state<Mode>(untrack(() => projectId) ? 'project' : 'mine');
  let chosenProject = $state('');
  /** Null until the project list has loaded. */
  let projects = $state<{ value: string; label: string }[] | null>(null);
  let projectsFailed = $state(false);
  let projectsLoading = $state(false);
  let projectsAttempt = $state(0);
  const project = $derived(projectId ?? chosenProject);
  const scope = $derived<StorageScope | null>(mode === 'project' ? (project ? `project:${project}` : null) : mode);
  const modes = $derived<{ value: Mode; label: string }[]>([
    { value: 'mine', label: 'Mine' },
    { value: 'project', label: projectId ? 'This project' : 'Project' },
    ...(isAdmin ? [{ value: 'instance' as const, label: 'Instance' }] : []),
  ]);

  $effect(() => {
    void projectsAttempt;
    if (mode !== 'project' || projectId || projects !== null) return;
    let cancelled = false;
    projectsFailed = false;
    projectsLoading = true;
    api.projects.list({ status: 'active' }).then((found) => {
      if (cancelled) return;
      projectsLoading = false;
      const loaded = found.map((item) => ({ value: item.project_id, label: item.name })).sort((a, b) => a.label.localeCompare(b.label));
      if (!chosenProject && loaded.length) chosenProject = loaded[0].value;
      projects = loaded;
    }).catch(() => {
      if (cancelled) return;
      projectsLoading = false;
      projectsFailed = true;
    });
    return () => { cancelled = true; };
  });

  /** Sections load independently; a failed one says so in place and in one alert with a retry. */
  type Section = 'totals' | 'biggest' | 'heavy' | 'growth' | `breakdown:${StorageDimension}`;
  interface View {
    summary?: StorageSummary;
    biggest?: StorageLineages;
    heavy?: StorageLineages;
    breakdowns: Partial<Record<StorageDimension, StorageBreakdown>>;
    growth?: StorageGrowth;
    failed: Section[];
  }
  let view = $state<View>({ breakdowns: {}, failed: [] });
  let attempt = $state(0);
  const failedNames: Record<string, string> = { totals: 'totals', biggest: 'biggest documents', heavy: 'revision-heavy documents', growth: 'growth' };
  const dimensions = $derived<{ dimension: StorageDimension; title: string }[]>([
    { dimension: 'kind', title: 'By kind' },
    { dimension: 'purpose', title: 'By purpose' },
    { dimension: 'mime', title: 'By file type' },
    { dimension: 'project', title: 'By project' },
    ...(scope === 'instance' ? [{ dimension: 'owner' as const, title: 'By owner' }] : []),
    { dimension: 'access_age', title: 'By last opened' },
  ]);

  $effect(() => {
    const current = scope;
    const wanted = dimensions;
    void attempt;
    view = { breakdowns: {}, failed: [] };
    if (!current) return;
    let cancelled = false;
    function load<T>(section: Section, request: Promise<T>, apply: (value: T) => void) {
      request.then((value) => { if (!cancelled) apply(value); })
        .catch(() => { if (!cancelled) view.failed = [...view.failed, section]; });
    }
    load('totals', api.library.storage.summary(current), (value) => { view.summary = value; });
    load('biggest', api.library.storage.lineages(current, 'total_bytes'), (value) => { view.biggest = value; });
    load('heavy', api.library.storage.lineages(current, 'revision_count'), (value) => { view.heavy = value; });
    for (const { dimension } of wanted) {
      load(`breakdown:${dimension}`, api.library.storage.breakdown(current, dimension), (value) => { view.breakdowns[dimension] = value; });
    }
    load('growth', api.library.storage.growth(current, 30), (value) => { view.growth = value; });
    return () => { cancelled = true; };
  });

  const category = (name: StorageCategoryName) => view.summary?.categories.find((item) => item.category === name);
  const original = $derived({ label: 'Original size', bytes: view.summary?.original_bytes, objects: view.summary?.objects });
  const categories = $derived([
    { label: 'Latest revisions', bytes: category('head')?.original_bytes, objects: category('head')?.objects },
    { label: 'Older revisions', bytes: category('older')?.original_bytes, objects: category('older')?.objects },
    { label: 'Temporary uploads', bytes: category('temporary')?.original_bytes, objects: category('temporary')?.objects },
  ]);
  /** Stored bytes and the ratio cover measured rows only; coverage says how much of the scope that is. */
  const compression = $derived.by(() => {
    const summary = view.summary;
    const none = { value: '—', baseline: undefined, title: undefined, tone: 'neutral' as const };
    if (!summary) return { stored: none, ratio: none };
    const ratio = storageCompression(summary);
    if (ratio === null) {
      const unknown = { value: '—', baseline: summary.objects ? 'Not measured yet' : undefined, title: undefined, tone: 'unknown' as const };
      return { stored: unknown, ratio: unknown };
    }
    const coverage = storageCoverage(summary);
    const title = `${summary.measured_original_bytes.toLocaleString()} bytes stored as ${summary.stored_bytes.toLocaleString()} bytes`;
    return {
      stored: {
        value: formatBytes(summary.stored_bytes),
        baseline: coverage >= 1 ? 'After compression' : `${formatPercent(coverage)} measured`,
        title, tone: 'neutral' as const,
      },
      ratio: {
        value: formatRatio(ratio),
        baseline: `${formatBytes(Math.max(0, summary.measured_original_bytes - summary.stored_bytes))} saved`,
        title, tone: 'neutral' as const,
      },
    };
  });
  const measuredDay = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  const inventory = $derived(view.summary?.inventory ?? null);
  const failures = $derived([...new Set(view.failed.map((section) => failedNames[section] ?? 'breakdowns'))]);
  const failed = (section: Section) => view.failed.includes(section);
  const computedAt = $derived(view.summary ? new Date(view.summary.computed_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '');

  // Narrow screens reflow the owner, revisions and latest size under the title.
  let narrow = $state(false);
  $effect(() => {
    const query = window.matchMedia('(max-width: 639.98px)');
    const sync = () => { narrow = query.matches; };
    sync();
    query.addEventListener('change', sync);
    return () => query.removeEventListener('change', sync);
  });
  const columns = $derived<DataColumn[]>([
    { key: 'document', label: 'Document' },
    ...(narrow ? [] : [
      ...(scope === 'mine' ? [] : [{ key: 'owner', label: 'Owner' }]),
      { key: 'revisions', label: 'Revisions', numeric: true },
      { key: 'latest', label: 'Latest', numeric: true },
    ]),
    { key: 'total', label: 'All revisions', numeric: true },
  ]);
  function details(row: StorageLineage): string {
    const parts = [formatLabel(row.format)];
    if (narrow) parts.push(`${row.revision_count.toLocaleString()} ${row.revision_count === 1 ? 'revision' : 'revisions'}`, `latest ${formatBytes(row.head_bytes)}`);
    return parts.join(' · ');
  }

  const axisDay = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
  const fullDay = new Intl.DateTimeFormat(undefined, { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
  const growth = $derived<BarBucket[]>((view.growth?.days ?? []).map((day) => {
    const at = new Date(`${day.day}T00:00:00Z`);
    return {
      key: day.day, label: axisDay.format(at), title: `${fullDay.format(at)} (UTC)`, partial: false,
      segments: [{ key: 'added', label: 'Added', value: day.original_bytes, color: seriesColors[0] }],
      display: formatBytes(day.original_bytes), point: null,
    };
  }));
  const stored = $derived<BarBucket[]>((view.growth?.snapshots ?? []).map((day) => {
    const at = new Date(`${day.day}T00:00:00Z`);
    const coverage = storageCoverage(day);
    return {
      key: day.day, label: axisDay.format(at), partial: false,
      title: `${fullDay.format(at)} (UTC): ${formatBytes(day.stored_bytes)} stored for ${formatBytes(day.measured_original_bytes)}${coverage < 1 ? `, ${formatPercent(coverage)} measured` : ''}`,
      segments: [{ key: 'stored', label: 'Stored', value: day.stored_bytes, color: seriesColors[0] }],
      display: formatBytes(day.stored_bytes), point: null,
    };
  }));

  /** The largest rows as slices, the rest summed into one; zero rows never get a slice. */
  const SLICES = 5;
  function slices(dimension: StorageDimension, data: StorageBreakdown): DonutSlice[] {
    const sized = data.rows.filter((row) => row.original_bytes > 0);
    const head = sized.slice(0, SLICES), tail = sized.slice(SLICES);
    const display = (original: number, kept: number) => kept ? `${formatBytes(original)} original · ${formatBytes(kept)} stored` : formatBytes(original);
    const result = head.map((row, index) => ({
      key: row.key ?? '', label: storageKeyLabel(dimension, row), value: row.original_bytes,
      display: display(row.original_bytes, row.stored_bytes), color: compositionColors[index % compositionColors.length],
    }));
    const keys = tail.length + (data.other?.keys ?? 0);
    const original = tail.reduce((sum, row) => sum + row.original_bytes, data.other?.original_bytes ?? 0);
    const kept = tail.reduce((sum, row) => sum + row.stored_bytes, data.other?.stored_bytes ?? 0);
    if (keys && original > 0) {
      result.push({ key: '\u0000other', label: `Other (${keys.toLocaleString()})`, value: original, display: display(original, kept), color: 'rgb(var(--color-quiet))' });
    }
    return result;
  }
  const total = (data: StorageBreakdown) => formatBytes(data.rows.reduce((sum, row) => sum + row.original_bytes, data.other?.original_bytes ?? 0));
  /** Breakdowns whose full ranked list is open. */
  let expanded = $state<Partial<Record<StorageDimension, boolean>>>({});

  function share(data: StorageBreakdown, bytes: number): number {
    const top = Math.max(0, ...data.rows.map((row) => row.original_bytes), data.other?.original_bytes ?? 0);
    return top > 0 ? Math.max(bytes > 0 ? 1.5 : 0, bytes / top * 100) : 0;
  }
</script>

{#snippet lineageCell(row: StorageLineage, column: DataColumn)}
  {#if column.key === 'document'}
    {#if scope === 'instance' && row.owner_email !== $auth.user?.email}
      <span class="text-secondary">Title not shown</span>
    {:else}
      <Button variant="link" size="inline" class="max-w-56 justify-start text-left sm:max-w-xs" title={row.title || undefined} onclick={() => onOpen(row.kind, row.id)}><span class="min-w-0 truncate">{row.title || 'Untitled'}</span></Button>
    {/if}
    <span class="block text-xs text-secondary">{details(row)}</span>
    {#if narrow && scope !== 'mine'}<span class="block break-all text-xs text-secondary">{row.owner_email ?? '—'}</span>{/if}
  {:else if column.key === 'owner'}
    <span class="break-all text-secondary">{row.owner_email ?? '—'}</span>
  {:else if column.key === 'revisions'}{row.revision_count.toLocaleString()}
  {:else if column.key === 'latest'}{formatBytes(row.head_bytes)}
  {:else}{formatBytes(row.original_bytes)}{/if}
{/snippet}

{#snippet sizeStat(stat: { label: string; bytes: number | undefined; objects: number | undefined })}
  <Stat label={stat.label} value={formatBytes(stat.bytes)} baseline={stat.objects == null ? undefined : storageCount(stat.objects)}
    title={stat.bytes == null ? undefined : `${stat.bytes.toLocaleString()} bytes before compression`} />
{/snippet}

{#snippet pending(section: Section)}
  {#if failed(section)}<p class="text-sm text-secondary">Unavailable</p>
  {:else}<p class="text-sm text-secondary" role="status">Loading…</p>{/if}
{/snippet}

{#snippet lineageTable(title: string, section: Section, data: StorageLineages | undefined, empty: string)}
  <Panel {title}>
    {#if data}
      <DataTable label={title} {columns} rows={data.items} rowKey={(row) => `${row.kind}:${row.lineage_id}`} cell={lineageCell} {empty} />
    {:else}{@render pending(section)}{/if}
  </Panel>
{/snippet}

<div class="space-y-4" data-testid="storage-analysis">
  <div class="flex flex-wrap items-center gap-3">
    <SegmentedControl label="Storage scope" options={modes} value={mode} onchange={(value) => { mode = value; }} />
    {#if mode === 'project' && !projectId}
      {#if projects?.length}
        <Select label="Project" options={projects} value={chosenProject} onchange={(value) => { chosenProject = value; }} />
      {:else if projectsFailed}
        <span class="text-xs text-danger" role="alert">Projects could not be loaded. <Button variant="link" size="inline" onclick={() => { projectsAttempt += 1; }}>Retry</Button></span>
      {:else if projectsLoading}<span class="text-xs text-secondary" role="status">Loading projects…</span>
      {:else}<span class="text-xs text-secondary">No projects</span>{/if}
    {/if}
    {#if computedAt}<span class="ml-auto text-xs text-secondary">Computed at {computedAt}</span>{/if}
  </div>

  {#if failures.length}
    <p role="alert" class="text-sm text-danger">
      Could not load {failures.join(', ')}. <Button variant="link" size="inline" onclick={() => { attempt += 1; }}>Retry</Button>
    </p>
  {/if}

  {#if scope}
    <div class="space-y-2">
      <div class="grid grid-cols-2 gap-2 md:grid-cols-3 md:gap-3 xl:grid-cols-6">
        {@render sizeStat(original)}
        <Stat label="Stored size" value={compression.stored.value} baseline={compression.stored.baseline} title={compression.stored.title} tone={compression.stored.tone} />
        <Stat label="Compression ratio" value={compression.ratio.value} baseline={compression.ratio.baseline} title={compression.ratio.title} tone={compression.ratio.tone} />
        {#each categories as stat (stat.label)}{@render sizeStat(stat)}{/each}
      </div>
      <p class="text-xs text-secondary">Sizes are original, before compression. Stored size is what object storage holds after compression.</p>
    </div>

    {#if scope === 'instance' && view.summary}
      <Panel title="Object storage">
        {#snippet actions()}<span class="text-xs text-secondary">{inventory ? `Inventory ${measuredDay.format(new Date(inventory.computed_at))}` : 'No inventory yet'}</span>{/snippet}
        {#if inventory}
          <dl class="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-3" aria-label="Object storage">
            <div class="min-w-0"><dt class="text-secondary">Other files</dt><dd class="tabular-nums" title="Metadata sidecars, render caches, system files and rows awaiting deletion">{formatBytes(inventory.other_bytes)} · {storageCount(inventory.other_objects)}</dd></div>
            <div class="min-w-0"><dt class="text-secondary">Orphaned objects</dt><dd class="tabular-nums" title="Objects no row refers to">{formatBytes(inventory.orphan_bytes)} · {storageCount(inventory.orphan_objects)}</dd></div>
            <div class="min-w-0"><dt class="text-secondary">Missing objects</dt><dd class="tabular-nums" title="Rows whose stored object is gone">{storageCount(inventory.missing_objects)} · {formatBytes(inventory.missing_original_bytes)} original</dd></div>
          </dl>
          <p class="mt-2 text-xs text-secondary">Reported only; nothing is deleted.</p>
        {:else}
          <p class="text-sm text-secondary">The daily storage inventory has not run yet.</p>
        {/if}
      </Panel>
    {/if}

    <div class="grid gap-4 lg:grid-cols-2">
      {@render lineageTable('Biggest documents', 'biggest', view.biggest, 'No documents')}
      {@render lineageTable('Revision-heavy documents', 'heavy', view.heavy, 'No document has more than one revision')}
    </div>

    <div class="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
      {#each dimensions as { dimension, title } (dimension)}
        {@const data = view.breakdowns[dimension]}
        <Panel {title}>
          {#if !data}{@render pending(`breakdown:${dimension}`)}
          {:else if !data.rows.some((row) => row.objects > 0)}<p class="text-sm text-secondary">No content</p>
          {:else}
            {@const pie = slices(dimension, data)}
            <Donut slices={pie} total={total(data)} caption="original" label={title} size={132} />
            {#if data.rows.filter((row) => row.objects > 0).length > SLICES || data.other}
              <Button variant="link" size="inline" class="mt-3 text-xs" aria-expanded={!!expanded[dimension]}
                onclick={() => { expanded[dimension] = !expanded[dimension]; }}>{expanded[dimension] ? 'Hide full list' : 'Show full list'}</Button>
            {/if}
            {#if expanded[dimension]}
            <ol class="mt-3 space-y-2.5" aria-label={`${title}, full list`}>
              {#each data.rows as row (row.key ?? '')}
                <li class="min-w-0 space-y-1">
                  <div class="flex items-baseline justify-between gap-3 text-sm">
                    <span class={['min-w-0 truncate', dimension === 'purpose' && row.key ? 'font-mono text-xs' : '']} title={row.key ?? undefined}>{storageKeyLabel(dimension, row)}</span>
                    <span class="shrink-0 tabular-nums text-secondary" title={storageCount(row.objects)}>{formatBytes(row.original_bytes)}{#if row.stored_bytes}<span class="text-quiet">{` original · ${formatBytes(row.stored_bytes)} stored`}</span>{/if}</span>
                  </div>
                  <div class="h-1.5 overflow-hidden rounded-full bg-inset" aria-hidden="true">
                    <div class="h-full rounded-full" style:width={`${share(data, row.original_bytes)}%`} style:background-color={seriesColors[0]}></div>
                  </div>
                </li>
              {/each}
              {#if data.other}
                <li class="flex items-baseline justify-between gap-3 text-sm text-secondary">
                  <span>Other ({data.other.keys.toLocaleString()})</span><span class="tabular-nums">{formatBytes(data.other.original_bytes)}{#if data.other.stored_bytes}<span class="text-quiet">{` original · ${formatBytes(data.other.stored_bytes)} stored`}</span>{/if}</span>
                </li>
              {/if}
            </ol>
            {/if}
            {#if dimension === 'access_age'}
              <p class="mt-3 text-xs text-quiet">{data.access_tracking_started_at ? `Opening is recorded since ${new Date(data.access_tracking_started_at).toLocaleDateString()}.` : 'Nothing has been opened since tracking began.'}</p>
            {/if}
          {/if}
        </Panel>
      {/each}
    </div>

    <Panel title="Added per day">
      {#snippet actions()}<span class="text-xs text-secondary">Last 30 days, by creation day (UTC)</span>{/snippet}
      {#if view.growth}
        <StackedBars buckets={growth} format={formatBytes} legend={false} label="Added per day" />
      {:else}{@render pending('growth')}{/if}
    </Panel>

    <Panel title="Stored over time">
      {#snippet actions()}<span class="text-xs text-secondary">Daily storage inventory, last 30 days</span>{/snippet}
      {#if !view.growth}{@render pending('growth')}
      {:else if stored.length}<StackedBars buckets={stored} format={formatBytes} legend={false} label="Stored over time" />
      {:else}<p class="text-sm text-secondary">No inventory in this period yet</p>{/if}
    </Panel>
  {/if}
</div>
