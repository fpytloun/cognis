import { mount } from 'svelte';
import RichDeliverable from '../../../src/lib/components/rich/RichDeliverable.svelte';
import { DOCUMENT_DATA_CLIENT, type DocumentChange, type DocumentDataClient } from '../../../src/lib/components/rich/live-data';
import { DOCUMENT_ACTION_CLIENT, type ActionRun, type DocumentActionClient } from '../../../src/lib/components/rich/actions';
import '../../../src/app.css';

// A slow fake run: the rating changes on the "server" only when the run completes after `delay` ms.
const query = new URLSearchParams(location.search);
const delay = Number(query.get('delay') ?? 1500);
const fail = query.get('fail') === '1';
const id = 'dlv_' + 'a'.repeat(32);
const beans = [['A', 'Ethiopia Yirgacheffe', 3], ['B', 'Kenya Kirinyaga', 4], ['C', 'Colombia Huila', 2]] as const;
const server = new Map<string, number>(beans.map(([key, , stars]) => [key, stars]));
let runs: ActionRun[] = [];
let head = 1;
let watcher: ((event: DocumentChange) => void) | undefined;
const emit = () => watcher?.({ head_id: id, heads: { state: String(head) }, action_runs_changed: true });

// `?filters=1` adds the coffee dashboard's filter row above the table.
const withFilters = query.get('filters') === '1';
const origins = ['Etiopie', 'Keňa', 'Kolumbie', 'Brazílie', 'Guatemala', 'Rwanda', 'Burundi', 'Peru', 'Honduras', 'Kostarika', 'Indonésie'];
const params = {
  search: { type: 'text', default: '', max_length: 80 },
  period: { type: 'date_range', default: 'last_365_days', max_span_days: 3660, presets: ['this_week', 'this_month', 'last_month', 'this_year', 'last_year', 'last_365_days'] },
  rated: { type: 'enum', default: 'Vše', options: ['Vše', 'Hodnocené', 'Nehodnocené'] },
  who: { type: 'enum', default: 'Všichni', options: ['Všichni', 'Agent', 'Filip'] },
  origin: { type: 'enum', multiple: true, default: [], options: origins },
  process: { type: 'enum', multiple: true, default: [], options: ['promyté', 'natural', 'anaerobní', 'honey / polopromyté', 'jiné', 'neuvedeno'] },
  roast: { type: 'enum', multiple: true, default: [], options: ['Espresso', 'Filtr', 'Omni', 'Nevím'] },
};
const filterRow = { type: 'columns', blocks: [
  { type: 'search', param: 'search', title: 'Hledat' }, { type: 'date_range', param: 'period', title: 'Období' },
  { type: 'segmented', param: 'rated', title: 'Hodnocení' }, { type: 'segmented', param: 'who', title: 'Kdo koupil' },
  { type: 'select', param: 'origin', title: 'Původ' }, { type: 'select', param: 'process', title: 'Zpracování' },
  { type: 'select', param: 'roast', title: 'Pražení' },
] };
const tablePath = withFilters ? '$.blocks[1]' : '$.blocks[0]';

const table = {
  title: 'Coffee Lab', data_sources: { state: { artifact: 'art_' + 'b'.repeat(32) } },
  actions: { rate: { label: 'Rate', inputs: {
    bean: { type: 'enum', options: beans.map(([key]) => key) },
    stars: { type: 'number', min: 1, max: 5, default: 3, display: 'stars' },
  } }, edit: { label: 'Edit', inputs: { bean: { type: 'text' }, origin: { type: 'text' } } },
  remove: { label: 'Remove', inputs: { bean: { type: 'text' } } } },
  block: {
    type: 'data_table', title: 'Ratings', row_key: 'bean', row_action: { run: 'rate', input: 'bean' },
    // `origin` and `source` are query columns the table does not display.
    row_actions: [
      { run: 'edit', icon: 'pencil', inputs: { bean: 'bean', origin: 'origin' } },
      { run: 'remove', icon: 'trash', inputs: { bean: 'bean' }, when: { column: 'source', equals: 'manual' } },
    ],
    columns: [
      { key: 'bean', label: 'Bean', priority: 1 }, { key: 'coffee', label: 'Coffee', priority: 1 },
      { key: 'stars', label: 'Stars', priority: 1 },
    ],
    rows: { query: 'SELECT bean, coffee, stars FROM state' },
  },
};
const payload = {
  title: table.title, data_sources: table.data_sources, actions: table.actions,
  ...(withFilters ? { params } : {}),
  blocks: withFilters ? [filterRow, table.block] : [table.block],
};
const dataClient: DocumentDataClient = {
  async evaluate(requested) {
    const resolved = withFilters ? { ...Object.fromEntries(Object.entries(params).map(([name, definition]) => [name, definition.default])),
      period: ['2025-11-18T00:00:00+01:00', '2026-11-19T00:00:00+01:00'], ...(requested ?? {}) } : {};
    return {
      deliverable_id: id, source_vector: {}, params: resolved, options: {}, invalid_params: [], default_params: {},
      blocks: { [tablePath]: {
        status: 'fresh', error: null, source_time: null,
        fields: { rows: beans.map(([key, coffee]) => ({
          bean: key, coffee, stars: server.get(key), origin: coffee.split(' ')[0], source: key === 'A' ? 'manual' : 'agent',
        })) },
      } },
      evaluated_at: '2026-11-17T10:00:00Z', evaluator_version: 'rich-data-1',
    } as never;
  },
  async definition() { return { deliverable_id: id, rich_payload: payload as never }; },
  watch(changed) { watcher = changed; return () => { watcher = undefined; }; },
};
const actionClient: DocumentActionClient = {
  async list() { return { items: runs, can_act: true, can_inspect: true }; },
  async upload() { throw new Error('No uploads.'); },
  async file() { throw new Error('No files.'); },
  async run(_id, action, input) {
    const run: ActionRun = {
      run_id: `run_${runs.length + 1}`, deliverable_id: id, action, triggered_by: 'user:owner@test.invalid',
      surface: 'owner', guest_label: null, status: 'running', outcome_summary: null, error: null, task_id: null,
      submission_id: null, created_at: new Date().toISOString(), completed_at: null, conversation_id: null,
      share_id: null, inputs: input.inputs, params: {}, steps: [], owner_attention: null,
    };
    runs = [run, ...runs];
    setTimeout(() => {
      if (fail) run.status = 'failed', run.error = 'Revision conflict.';
      else { server.set(String(input.inputs.bean), Number(input.inputs.stars)); run.status = 'completed'; head++; }
      emit();
    }, delay);
    return { ...run };
  },
};
mount(RichDeliverable, {
  target: document.getElementById('app')!,
  props: { payload, instanceId: id, surface: 'standalone', title: 'Coffee Lab', audioEnabled: false },
  context: new Map<symbol, unknown>([[DOCUMENT_DATA_CLIENT, dataClient], [DOCUMENT_ACTION_CLIENT, actionClient]]),
});
