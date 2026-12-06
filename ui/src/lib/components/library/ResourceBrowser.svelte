<script lang="ts">
  import { findTarget } from '$lib/find';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { onDestroy } from 'svelte';
  import { auth } from '$lib/stores/auth';
  import { preferenceKey, preferenceKeys, readPreferences, savePreferences } from '$lib/library-preferences';
  import { api } from '$lib/api/client';
  import Search from 'lucide-svelte/icons/search';
  import SlidersHorizontal from 'lucide-svelte/icons/sliders-horizontal';
  import X from 'lucide-svelte/icons/x';
  import Button from '$lib/components/ui/Button.svelte';
  import Sheet from '$lib/components/ui/Sheet.svelte';
  import AccessibleTabs from '$lib/components/ui/AccessibleTabs.svelte';
  import Badge from '$lib/components/ui/Badge.svelte';
  import ResourceBranch from './ResourceBranch.svelte';
  import StorageAnalysis from './StorageAnalysis.svelte';
  import TrashView from './TrashView.svelte';
  import LifecycleRulesView from './LifecycleRulesView.svelte';
  import StorageStrip from './StorageStrip.svelte';
  import ViewMenu from './ViewMenu.svelte';
  import ResourceModal from './ResourceModal.svelte';
  import NewArtifactModal from './NewArtifactModal.svelte';
  import UploadRecordingModal from './UploadRecordingModal.svelte';
  import RecordAudioModal from './RecordAudioModal.svelte';
  import { recorderStore, type RecordingDraft } from '$lib/recorder-store';
  import { formatClock } from '$lib/recordings';
  import AudioLines from 'lucide-svelte/icons/audio-lines';
  // Not the chat composer's mic icon: sharing it splits icon chunks on the chat critical path.
  import MicVocal from 'lucide-svelte/icons/mic-vocal';
  import Plus from 'lucide-svelte/icons/plus';
  import Star from 'lucide-svelte/icons/star';
  import TimeRangePicker from '$lib/components/ui/TimeRangePicker.svelte';
  import { addDays, browserTimeRangeLocale, localToday } from '$lib/time-range';
  import { favoriteRevision } from '$lib/document-favorites';
  import { formatLabel, type LibraryFilters, type LibraryGrouping, type LibraryGroup, type LibraryItem, type LibraryKind } from '$lib/library';

  let { projectId }: { projectId?: string } = $props();
  const selectedRef = $derived(page.url.searchParams.get('lib_item') ?? '');
  const selectedKind = $derived(page.url.searchParams.get('lib_item_kind') === 'artifact' ? 'artifact' : 'deliverable');
  let readyScope = $state('');
  let creating = $state(false);
  let uploading = $state(false);
  let revision = $state(0);
  // Recording in the browser; `draft` continues one found on this device.
  // Raw: drafts go back into IndexedDB, which cannot clone reactive proxies.
  let recording = $state.raw<{ account: string; draft?: RecordingDraft } | null>(null);
  let drafts = $state.raw<RecordingDraft[]>([]);
  const canRecord = typeof MediaRecorder !== 'undefined' && typeof navigator !== 'undefined' && !!navigator.mediaDevices?.getUserMedia;
  const account = $derived($auth.user?.email ?? '');
  async function loadDrafts() {
    const current = account;
    if (!current || !canRecord) { drafts = []; return; }
    const found = await recorderStore().drafts(current).catch(() => []);
    if (account === current) drafts = found;
  }
  $effect(() => { void account; void loadDrafts(); });
  // A draft keeps the destination it was recorded for; a project shows only its own.
  const shownDrafts = $derived(projectId ? drafts.filter((d) => d.projectId === projectId) : drafts);
  const draftDestination = (draft: RecordingDraft) => draft.projectId
    ? ` · ${projects.find((p) => p.id === draft.projectId)?.label ?? 'a project'}`
    : '';
  const draftLength = (draft: RecordingDraft) => draft.sessions.reduce((sum, s) => sum + (s.durationMs ?? s.recordedMs), 0);
  function changed(item: LibraryItem) {
    revision++;
    const url = new URL(page.url);
    url.searchParams.set('lib_item', item.id);
    url.searchParams.set('lib_item_kind', item.kind);
    void goto(url, { replaceState: true, noScroll: true, keepFocus: true });
  }
  const scope = $derived($auth.user?.email ? preferenceKey($auth.user.email, projectId) : '');
  $effect(() => {
    const current = scope;
    if (!current || readyScope === current) return;
    const url = new URL(page.url);
    const explicit = preferenceKeys.some((name) => url.searchParams.has(`lib_${name}`));
    let stored: URLSearchParams;
    try { stored = readPreferences(localStorage, current); } catch { stored = new URLSearchParams(); }
    if (!explicit && stored.size) {
      for (const [key, value] of stored) url.searchParams.set(key, value);
      void goto(url, { replaceState: true, noScroll: true, keepFocus: true }).then(() => { readyScope = current; });
    } else readyScope = current;
  });
  $effect(() => {
    if (!scope || readyScope !== scope) return;
    const params = page.url.searchParams;
    try { savePreferences(localStorage, scope, params); } catch { /* Storage may be unavailable. */ }
  });
  const param = (name: string) => page.url.searchParams.get(`lib_${name}`) ?? '';
  const kind = $derived(param('kind') === 'artifact' ? 'artifact' : 'deliverable');
  // Analysis and Trash are views of their own; they are not saved with the browsing preferences.
  const view = $derived(['analysis', 'trash', 'rules'].includes(param('tab')) ? param('tab') as 'analysis' | 'trash' | 'rules' : null);
  const analysis = $derived(view === 'analysis');
  const isAdmin = $derived($auth.user?.role === 'admin');
  // Lifecycle rules: Mine for everyone, Instance for admins (lib_rules=instance).
  const rulesScope = $derived(isAdmin && param('rules') === 'instance' ? 'instance' : 'user');
  function openRulesScope(scope: 'user' | 'instance') {
    const url = new URL(page.url);
    if (scope === 'instance') url.searchParams.set('lib_rules', 'instance');
    else url.searchParams.delete('lib_rules');
    void goto(url, { keepFocus: true, noScroll: true });
  }
  // A project-scoped browser has no project level, so the project groupings fall back to the list.
  const grouping = $derived((((projectId ? ['conversation'] : ['project', 'conversation', 'project_conversation']).includes(param('group')) ? param('group') : 'none')) as LibraryGrouping);
  const levels = $derived(grouping === 'project_conversation' ? ['project', 'conversation'] as const : grouping === 'none' ? [] : [grouping] as ('project' | 'conversation')[]);
  // Modal query parameters must not invalidate loaded list pages or folders.
  const filterKey = $derived(JSON.stringify({
    kind, q: param('q'),
    favorites: param('favorites') === 'true',
    project_id: projectId ?? (param('project') || undefined),
    agent_id: param('agent') || undefined,
    origin: kind === 'artifact' && ['user', 'agent', 'other'].includes(param('origin')) ? param('origin') as LibraryFilters['origin'] : 'all',
    ownership: ['mine', 'shared'].includes(param('ownership')) ? param('ownership') as LibraryFilters['ownership'] : 'all',
    format: param('format') || undefined,
    after: param('after') ? `${param('after')}T00:00:00Z` : undefined,
    before: param('before') ? `${param('before')}T23:59:59.999Z` : undefined,
    sort: param('sort') === 'created' ? 'created' : 'updated',
  }));
  const filters: LibraryFilters = $derived(JSON.parse(filterKey));
  let search = $state('');
  let timer: ReturnType<typeof setTimeout>;
  let showFilters = $state(false);
  let projects = $state<LibraryGroup[]>([]);
  let agents = $state<LibraryGroup[]>([]);
  let formats = $state<LibraryGroup[]>([]);
  let facetError = $state('');
  const activeFilterCount = $derived(['project', 'agent', 'origin', 'ownership', 'format', 'after', 'before'].filter((key) => param(key)).length);

  let wide = $state(false);
  $effect(() => {
    const query = window.matchMedia('(min-width: 768px)');
    const sync = () => { wide = query.matches; };
    sync();
    query.addEventListener('change', sync);
    return () => query.removeEventListener('change', sync);
  });
  const groupLabels: Record<string, string> = { project: 'By project', conversation: 'By conversation / task', project_conversation: 'Project / conversation / task' };
  const originLabels: Record<string, string> = { user: 'User uploads', agent: 'Agent outputs', other: 'Other files' };
  const ownershipLabels: Record<string, string> = { mine: 'My work', shared: 'Shared with me' };
  // Everything set outside the default is visible here and removable in one tap.
  const chips = $derived.by(() => {
    const found: { key: string; label: string; clear: () => void }[] = [];
    const add = (key: string, label: string | undefined, name = key) => {
      if (param(key) && label) found.push({ key, label, clear: () => void change(name, '') });
    };
    if (!projectId) add('project', `Project: ${projects.find((p) => p.id === param('project'))?.label ?? param('project')}`);
    add('agent', `Agent: ${agents.find((a) => a.id === param('agent'))?.label ?? param('agent')}`);
    add('ownership', ownershipLabels[param('ownership')]);
    add('format', `Format: ${formatLabel(param('format'))}`);
    if (kind === 'artifact') add('origin', originLabels[param('origin')]);
    if (param('after') || param('before')) {
      const range = createdRanges.find((r) => r.id === createdSelected)?.label ?? `${param('after') || '…'} – ${param('before') || '…'}`;
      found.push({ key: 'created', label: `Created: ${range}`, clear: () => void changeCreated('', '') });
    }
    add('group', groupLabels[grouping]);
    if (filters.sort === 'created') add('sort', 'Recently created');
    return found;
  });
  $effect(() => { search = param('q'); });
  async function change(name: string, value: string) {
    clearTimeout(timer);
    const url = new URL(page.url);
    url.searchParams.set('lib_view', '1');
    if (value) url.searchParams.set(`lib_${name}`, value); else url.searchParams.delete(`lib_${name}`);
    if (name === 'kind') {
      url.searchParams.delete('lib_format');
      url.searchParams.delete('lib_origin');
      url.searchParams.delete('lib_tab');
    }
    await goto(url, { keepFocus: true, noScroll: true, replaceState: name === 'q' });
  }
  function searchChanged(value: string) {
    search = value;
    clearTimeout(timer);
    timer = setTimeout(() => void change('q', value.trim()), 250);
  }
  async function changeCreated(after: string, before: string) {
    const url = new URL(page.url);
    url.searchParams.set('lib_view', '1');
    for (const [key, value] of [['lib_after', after], ['lib_before', before]]) {
      if (value) url.searchParams.set(key, value); else url.searchParams.delete(key);
    }
    await goto(url, { keepFocus: true, noScroll: true });
  }
  const createdLocale = browserTimeRangeLocale();
  const createdRanges = createdLocale === 'cs'
    ? [{ id: 'any', label: 'Kdykoli' }, { id: 'today', label: 'Dnes' }, { id: '7', label: 'Posledních 7 dní' },
      { id: '30', label: 'Posledních 30 dní' }, { id: 'month', label: 'Tento měsíc' }, { id: 'year', label: 'Tento rok' }]
    : [{ id: 'any', label: 'Any time' }, { id: 'today', label: 'Today' }, { id: '7', label: 'Last 7 days' },
      { id: '30', label: 'Last 30 days' }, { id: 'month', label: 'This month' }, { id: 'year', label: 'This year' }];
  function createdRange(id: string): [string, string] {
    const today = localToday();
    if (id === 'any') return ['', ''];
    if (id === 'month') return [`${today.slice(0, 8)}01`, today];
    if (id === 'year') return [`${today.slice(0, 5)}01-01`, today];
    return [addDays(today, id === 'today' ? 0 : 1 - Number(id)), today];
  }
  const createdSelected = $derived(createdRanges.find(range => {
    const [after, before] = createdRange(range.id);
    return after === param('after') && before === param('before');
  })?.id ?? null);
  async function clearFilters() {
    clearTimeout(timer);
    const url = new URL(page.url);
    for (const key of [...url.searchParams.keys()]) {
      if (key.startsWith('lib_') && !['lib_kind', 'lib_group'].includes(key)) url.searchParams.delete(key);
    }
    url.searchParams.set('lib_view', '1');
    await goto(url, { keepFocus: true, noScroll: true });
  }
  function openResource(item: LibraryItem) {
    const url = new URL(page.url);
    url.searchParams.set('lib_item', item.id);
    url.searchParams.set('lib_item_kind', item.kind);
    void goto(url, { noScroll: true, keepFocus: true });
  }
  function openView(tab: 'analysis' | 'trash' | 'rules') {
    const url = new URL(page.url);
    url.searchParams.set('lib_tab', tab);
    void goto(url, { keepFocus: true, noScroll: true });
  }
  const openAnalysis = () => openView('analysis');
  function openStored(kind: LibraryKind, id: string) {
    const url = new URL(page.url);
    url.searchParams.set('lib_item', id);
    url.searchParams.set('lib_item_kind', kind);
    void goto(url, { noScroll: true, keepFocus: true });
  }
  function openRecording(id: string) {
    const url = new URL(page.url);
    url.searchParams.set('lib_kind', 'artifact');
    url.searchParams.set('lib_item', id);
    url.searchParams.set('lib_item_kind', 'artifact');
    void goto(url, { noScroll: true, keepFocus: true, invalidateAll: true });
  }
  function closeResource() {
    const url = new URL(page.url);
    url.searchParams.delete('lib_item');
    url.searchParams.delete('lib_item_kind');
    void goto(url, { noScroll: true, keepFocus: true, replaceState: true });
  }
  $effect(() => {
    const base: LibraryFilters = { kind, project_id: projectId };
    let cancelled = false;
    facetError = '';
    async function collect(by: 'project' | 'agent' | 'format') {
      const result: LibraryGroup[] = [];
      let cursor: string | undefined;
      do {
        const next = await api.library.groups(base, by, cursor);
        if (cancelled) return [];
        result.push(...next.groups);
        cursor = next.next_cursor ?? undefined;
      } while (cursor);
      return result.filter((item) => item.id).sort((a, b) => a.label.localeCompare(b.label));
    }
    void Promise.all([collect('project'), collect('agent'), collect('format')]).then(([p, a, f]) => {
      if (!cancelled) { projects = p; agents = a; formats = f; }
    }).catch(() => { if (!cancelled) facetError = 'Filter choices could not be loaded. Reload to retry.'; });
    return () => { cancelled = true; };
  });
  onDestroy(() => clearTimeout(timer));
</script>

<div class="min-w-0 space-y-3" data-testid="resource-browser">
  {#if !view}<StorageStrip scope={projectId ? `project:${projectId}` : 'mine'} onOpen={openAnalysis} />{/if}
  <div class="flex items-end justify-between gap-3 border-b border-separator">
    <!-- The tabs scroll sideways on narrow screens so the actions stay in reach. -->
    <div class="min-w-0 flex-1">
      <AccessibleTabs tabs={[{ id: 'deliverable', label: 'Deliverables' }, { id: 'artifact', label: 'Files' }, { id: 'analysis', label: 'Analysis' }, { id: 'trash', label: 'Trash' }, { id: 'rules', label: 'Lifecycle rules' }]} activeId={view ?? kind}
        idPrefix="library-kind" ariaLabel="Resource type" divider={false} edgeFade={false} onChange={(id) => id === 'analysis' || id === 'trash' || id === 'rules' ? openView(id) : change('kind', id)} />
    </div>
    <div class="mb-1.5 flex shrink-0 items-center gap-3">
      <span class="hidden truncate text-xs text-quiet lg:block">Latest revision of each document</span>
      {#if $auth.user?.role !== 'viewer'}
        {#if canRecord}<Button variant="secondary" size="sm" class="gap-2" aria-label="Record audio" onclick={() => { recording = { account }; }}><MicVocal size={16} aria-hidden="true" /><span class="hidden md:inline">Record</span></Button>{/if}
        <Button variant="secondary" size="sm" class="gap-2" aria-label="Upload recording" onclick={() => { uploading = true; }}><AudioLines size={16} aria-hidden="true" /><span class="hidden md:inline">Upload recording</span></Button>
        <Button size="sm" class="gap-2" aria-label="New artifact" onclick={() => { creating = true; }}><Plus size={16} aria-hidden="true" /><span class="hidden md:inline">New artifact</span></Button>
      {/if}
    </div>
  </div>
  {#each shownDrafts as draft (draft.draftId)}
    <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning-border bg-warning-subtle px-3 py-2 text-sm" data-testid="recording-draft">
      <span class="text-secondary">Recording not uploaded: {new Date(draft.startedAt).toLocaleString()}, <span class="tabular-nums">{formatClock(draftLength(draft))}</span>{draftDestination(draft)}</span>
      <Button variant="secondary" size="sm" onclick={() => { recording = { account, draft }; }}>Review</Button>
    </div>
  {/each}
  {#if analysis}
  <div class="min-w-0" role="tabpanel" id="library-kind-panel-analysis" aria-labelledby="library-kind-tab-analysis">
    <StorageAnalysis {projectId} isAdmin={$auth.user?.role === 'admin'} onOpen={openStored} />
  </div>
  {:else if view === 'trash'}
  <div class="min-w-0" role="tabpanel" id="library-kind-panel-trash" aria-labelledby="library-kind-tab-trash">
    <TrashView {projectId} onOpen={openStored} />
  </div>
  {:else if view === 'rules'}
  <div class="min-w-0" role="tabpanel" id="library-kind-panel-rules" aria-labelledby="library-kind-tab-rules">
    <LifecycleRulesView scope={rulesScope} {isAdmin} readOnly={$auth.user?.role === 'viewer'} onScope={openRulesScope} />
  </div>
  {:else}
  <div class="flex items-center gap-2">
    <label class="relative block min-w-0 flex-1">
      <span class="sr-only">Search titles and filenames</span>
      <Search size={16} class="pointer-events-none absolute left-3 top-3 text-quiet md:top-2.5" />
      <input use:findTarget type="search" value={search} oninput={(event) => searchChanged(event.currentTarget.value)} placeholder={kind === 'deliverable' ? 'Search deliverables…' : 'Search files…'} class="h-10 w-full min-w-0 rounded-xl border border-control-border bg-canvas/60 py-2 pl-9 pr-3 text-sm text-foreground outline-none focus:border-accent md:h-9" />
    </label>
    <Button variant="secondary" size="icon" aria-label="Favorites" title="Favorites" aria-pressed={filters.favorites ?? false} class={filters.favorites ? 'border-warning-border text-warning' : ''} onclick={() => change('favorites', filters.favorites ? '' : 'true')}><Star size={18} fill={filters.favorites ? 'currentColor' : 'none'} aria-hidden="true" /></Button>
    <ViewMenu value={grouping} scoped={!!projectId} onchange={(value) => change('group', value)} />
    <Button variant="secondary" size="icon" class={`relative ${activeFilterCount ? 'border-accent/50 text-accent' : ''}`} aria-label={`Filters${activeFilterCount ? ` (${activeFilterCount})` : ''}`} title="Filters and sort" aria-haspopup="dialog" aria-expanded={showFilters} onclick={() => { showFilters = true; }}>
      <SlidersHorizontal size={18} aria-hidden="true" />
      {#if activeFilterCount}<Badge class="absolute -right-1 -top-1 min-w-4 justify-center border-transparent bg-accent px-1 py-0 text-on-accent">{activeFilterCount}</Badge>{/if}
    </Button>
  </div>
  {#if chips.length}
    <ul class="flex flex-wrap gap-2" aria-label="Active filters" data-testid="library-chips">
      {#each chips as chip (chip.key)}
        <li><Button variant="secondary" size="sm" class="min-h-7 gap-1 rounded-full px-2.5 md:min-h-7" aria-label={`Remove ${chip.label}`} onclick={chip.clear}>{chip.label}<X size={12} aria-hidden="true" /></Button></li>
      {/each}
    </ul>
  {/if}
  <Sheet open={showFilters} onClose={() => { showFilters = false; }} label="Library filters" side={wide ? 'right' : 'bottom'}>
    {#snippet header()}<h2 class="text-base font-semibold text-foreground">Filters</h2>{/snippet}
    <div class="grid grid-cols-1 gap-3">
      <label class="min-w-0 space-y-1 text-xs text-muted">
        <span class="block">Sort</span>
        <select aria-label="Sort resources" value={filters.sort} onchange={(event) => change('sort', event.currentTarget.value)} class="min-h-11 w-full rounded-md border border-control-border bg-canvas px-2 text-sm text-foreground">
          <option value="updated">Recently updated</option><option value="created">Recently created</option>
        </select>
      </label>
      {#each [
        ...(!projectId ? [{ key: 'project', label: 'Project', choices: projects.map((p) => [p.id, p.label]) }] : []),
        { key: 'agent', label: 'Agent', choices: agents.map((a) => [a.id, a.label]) },
        { key: 'ownership', label: 'Ownership', choices: [['mine', 'My work'], ['shared', 'Shared with me']] },
        { key: 'format', label: 'Format', choices: formats.map((f) => [f.id, formatLabel(f.label)]) },
        ...(kind === 'artifact' ? [{ key: 'origin', label: 'File source', choices: [['user', 'User uploads'], ['agent', 'Agent outputs'], ['other', 'Other files']] }] : []),
      ] as field (field.key)}
        <label class="min-w-0 space-y-1 text-xs text-muted">
          <span class="block">{field.label}</span>
          <select aria-label={field.label} value={param(field.key)} onchange={(event) => change(field.key, event.currentTarget.value)} class="min-h-11 w-full rounded-md border border-control-border bg-canvas px-2 text-sm text-foreground">
            <option value="">All</option>
            {#each field.choices as [value, label]}<option {value}>{label}</option>{/each}
          </select>
        </label>
      {/each}
      <div class="min-w-0 space-y-1 text-xs text-muted"><span class="block">Created</span>
        <TimeRangePicker label="Created" locale={createdLocale} required={false} quickRanges={createdRanges} selected={createdSelected}
          from={param('after')} to={param('before')} onquick={(id) => changeCreated(...createdRange(id))} onapply={changeCreated} />
      </div>
      {#if facetError}<p class="text-xs text-danger" role="alert">{facetError}</p>{/if}
    </div>
    {#snippet footer()}
      <div class="flex items-center justify-between gap-3">
        <Button variant="link" size="inline" class="min-h-11" onclick={clearFilters}>Clear filters</Button>
        <Button onclick={() => { showFilters = false; }}>Done</Button>
      </div>
    {/snippet}
  </Sheet>
  <div class="min-w-0 overflow-hidden rounded-xl border border-separator bg-canvas/25" role="tabpanel" id={`library-kind-panel-${kind}`} aria-labelledby={`library-kind-tab-${kind}`}>
    {#if scope && readyScope === scope}{#key `${revision}:${filters.favorites ? $favoriteRevision : ''}`}<ResourceBranch {filters} levels={[...levels]} onOpen={openResource} />{/key}{:else}<p role="status" class="p-5 text-sm text-muted">Loading preferences…</p>{/if}
  </div>
  {/if}
</div>
{#if page.url.searchParams.get('lib_item') && ['deliverable', 'artifact'].includes(page.url.searchParams.get('lib_item_kind') ?? '')}
  <ResourceModal ref={selectedRef} kind={selectedKind} onClose={closeResource} onChanged={changed} onTrashed={() => { revision++; }} />
{/if}
{#if uploading}<UploadRecordingModal {projectId} onClose={() => { uploading = false; }} onUploaded={(recording) => { uploading = false; openRecording(recording.recording_id); }} />{/if}
<!-- Signing out or switching accounts unmounts the recorder, which ends capture and stops its upload. -->
{#if recording && recording.account === account}<RecordAudioModal account={recording.account} {projectId} draft={recording.draft}
  onClose={() => { recording = null; void loadDrafts(); }}
  onUploaded={(view) => { recording = null; void loadDrafts(); openRecording(view.recording_id); }} />{/if}
{#if creating}<NewArtifactModal {projectId} onClose={() => { creating = false; }} onCreated={(item) => { creating = false; changed(item); }} />{/if}
