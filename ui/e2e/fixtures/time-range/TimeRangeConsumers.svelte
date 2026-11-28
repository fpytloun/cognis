<script lang="ts">
  import UsageFilters from '$lib/usage/UsageFilters.svelte';
  import type { UsageQuery } from '$lib/usage/model';
  import WorkView from '$lib/components/work/WorkView.svelte';
  import ResourceBrowser from '$lib/components/library/ResourceBrowser.svelte';
  import RichDeliverable from '$lib/components/rich/RichDeliverable.svelte';
  import { DOCUMENT_ACTION_CLIENT, type DocumentActionClient } from '$lib/components/rich/actions';
  import { DOCUMENT_DATA_CLIENT, type DocumentDataClient } from '$lib/components/rich/live-data';
  import { conversationTimelineScope, type WorkProjectionResponse } from '$lib/chat-v2/types';
  import { setContext } from 'svelte';

  let { surface }: { surface: string } = $props();

  // Each consumer renders inside an app-like shell: fixed sidebar, scrolling main, sticky header.
  let usageQuery = $state<UsageQuery>({
    mode: 'personal', groupBy: 'model',
    filters: { start: '', end: '', provider: '', model: '', effort: '', agent: '', user: '', purpose: '', project: '' },
  });

  const scope = conversationTimelineScope('time-range-fixture');
  const projection: WorkProjectionResponse = {
    schema_version: 2, projection_version: 'fixture', scope,
    mutations: [], commands: [], artifacts: [],
    summary: { mutations: 0, commands: 0, changed_files: 0, artifacts: 0 },
    has_more_before: false, server_time: '',
  };

  const id = 'dlv_' + 'c'.repeat(32);
  const period = { type: 'date_range', default: 'last_30_days', max_span_days: 366 };
  const payload = {
    title: 'Range consumers',
    data_sources: { state: { artifact: 'art_' + 'd'.repeat(32) } },
    params: { period },
    actions: { report: { label: 'Build report', inputs: { window: period, note: { type: 'text', max_length: 80 } } } },
    blocks: surface === 'rich-action'
      ? [{ type: 'data_table', title: 'Reports', row_key: 'name', row_action: { run: 'report', input: 'note' },
        columns: [{ key: 'name', label: 'Name', priority: 1 }], rows: { query: 'SELECT name FROM state' } }]
      : [{ type: 'date_range', title: 'Period', param: 'period' }, { type: 'markdown', content: 'Content below the filter.' }],
  };
  const dataClient: DocumentDataClient = {
    async evaluate() {
      return {
        deliverable_id: id, source_vector: {}, params: {}, options: {}, invalid_params: [], default_params: {},
        blocks: { '$.blocks[0]': { status: 'fresh', error: null, source_time: null, fields: { rows: [{ name: 'Weekly' }, { name: 'Monthly' }] } } },
        evaluated_at: '2026-11-18T10:00:00Z', evaluator_version: 'rich-data-1',
      } as never;
    },
    async definition() { return { deliverable_id: id, rich_payload: payload as never }; },
    watch() { return () => {}; },
  };
  const actionClient: DocumentActionClient = {
    async list() { return { items: [], can_act: true, can_inspect: true }; },
    async upload() { throw new Error('No uploads.'); },
    async file() { throw new Error('No files.'); },
    async run() { throw new Error('Visual fixture does not run actions.'); },
  };
  setContext(DOCUMENT_DATA_CLIENT, dataClient);
  setContext(DOCUMENT_ACTION_CLIENT, actionClient);
</script>

<div class="shell">
  <aside class="sidebar" data-testid="sidebar">Sidebar</aside>
  <main class="main" data-testid="main">
    <header class="sticky-header">Page header</header>
    <div class="content">
      {#if surface === 'usage'}
        <UsageFilters query={usageQuery} onquery={next => { usageQuery = next; }} />
      {:else if surface === 'work'}
        <WorkView {scope} initialTab="history" forceInitialTab live={false} refreshIntervalMs={0}
          loadWork={async () => projection} refreshWork={async () => undefined} />
      {:else if surface === 'library'}
        <ResourceBrowser />
      {:else}
        <RichDeliverable {payload} instanceId={id} surface="standalone" title="Range consumers" audioEnabled={false} />
      {/if}
      <div class="filler">Page content that the open picker must cover.</div>
    </div>
  </main>
</div>

<style>
  .shell { display: flex; height: 100dvh; }
  .sidebar { position: relative; z-index: 20; flex: 0 0 240px; border-right: 1px solid rgb(var(--color-separator)); background: rgb(var(--color-surface)); }
  .main { flex: 1; min-width: 0; overflow: auto; background: rgb(var(--color-canvas)); }
  .sticky-header { position: sticky; top: 0; z-index: 10; padding: 12px 16px; background: rgb(var(--color-surface)); }
  .content { padding: 16px; }
  .filler { position: relative; z-index: 5; height: 1200px; margin-top: 16px; background: rgb(var(--color-surface)); }
  @media (max-width: 639px) { .sidebar { display: none; } }
</style>
