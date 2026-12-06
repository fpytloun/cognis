import { mount } from 'svelte';
import RichDeliverable from '../../../src/lib/components/rich/RichDeliverable.svelte';
import { DOCUMENT_DATA_CLIENT, type DocumentChange, type DocumentDataClient } from '../../../src/lib/components/rich/live-data';
import { DOCUMENT_ACTION_CLIENT, type ActionRun, type DocumentActionClient } from '../../../src/lib/components/rich/actions';
import '../../../src/app.css';

// Family anniversaries plus one-off events; the spec fixes the clock at 2026-03-10.
// Runs complete after 300 ms and add their event to the rows.
const id = 'dlv_' + 'd'.repeat(32);
type Event = { id: string | number; date: string; end?: string; title: string; category: string; detail?: string; repeat?: string; person_id?: string };
const events: Event[] = [
  { id: 'birth:1', date: '1950-03-14', title: 'Jan Novák', category: 'birth', detail: 'Born in Třebíč', person_id: 'I1' },
  { id: 'marriage:1', date: '1975-03-20', title: 'Jan & Marie', category: 'marriage', person_id: 'I1' },
  { id: 'death:2', date: '2001-03-10', title: 'Karel Novák', category: 'death', person_id: 'I2' },
  { id: 'birth:3', date: '1952-02-29', title: 'Leap Anna', category: 'birth', person_id: 'I3' },
  { id: 7, date: '2026-03-05', end: '2026-03-08', title: 'Trip to Šumava', category: 'trip', repeat: 'none' },
  // Ongoing on the fixed "today" (2026-03-10).
  { id: 8, date: '2026-03-09', end: '2026-03-12', title: 'Exhibition', category: 'trip', repeat: 'none' },
];
for (let index = 0; index < 4; index++) {
  events.push({ id: `busy${index}`, date: '2026-03-25', title: `Meeting ${index}`, category: 'trip', repeat: 'none' });
}

let runs: ActionRun[] = [];
let head = 1;
let watcher: ((event: DocumentChange) => void) | undefined;
const emit = () => watcher?.({ head_id: id, heads: { state: String(head) }, action_runs_changed: true });
const fixtureWindow = window as unknown as { __calParams: Record<string, unknown>; __calRuns: { action: string; inputs: Record<string, unknown> }[] };
fixtureWindow.__calParams = {};
fixtureWindow.__calRuns = [];

const payload = {
  title: 'Anniversaries', language: 'en', timezone: 'Europe/Prague', data_sources: { state: { artifact: 'art_' + 'b'.repeat(32) } },
  params: { person: { type: 'text', default: '' } },
  actions: {
    add_event: { label: 'Add event', inputs: { date: { type: 'text', max_length: 10 }, title: { type: 'text', max_length: 200 } } },
    edit_event: { label: 'Edit event', inputs: { id: { type: 'text', max_length: 256 }, title: { type: 'text', max_length: 200 } } },
  },
  blocks: [{
    type: 'calendar', title: 'Family calendar', events: { query: 'SELECT * FROM events' }, repeat: 'yearly',
    categories: {
      birth: { label: 'Birthdays', color: 'teal', anniversary: 'Birthday no. {n}' },
      marriage: { label: 'Weddings', color: 'rose', anniversary: '{n} years married' },
      death: { label: 'Deaths', color: 'violet' },
      trip: { label: 'Trips', color: 'amber' },
    },
    link: { param: 'person', value: 'person_id', label: 'Open person' },
    add_action: { run: 'add_event', label: 'Add event', inputs: { date: 'date' } },
    event_actions: [{ run: 'edit_event', icon: 'pencil', label: 'Edit', inputs: { id: 'id', title: 'title' } }],
  }],
};
const dataClient: DocumentDataClient = {
  async evaluate(requested) {
    const params = { person: '', ...(requested ?? {}) };
    fixtureWindow.__calParams = params;
    return {
      deliverable_id: id, source_vector: {}, params, options: {}, invalid_params: [], default_params: { person: '' },
      blocks: { '$.blocks[0]': { status: 'fresh', error: null, source_time: null, fields: { events: events.map(event => ({ ...event })) } } },
      evaluated_at: '2026-03-10T10:00:00Z', evaluator_version: 'rich-data-1',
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
    fixtureWindow.__calRuns.push({ action, inputs: input.inputs });
    const run: ActionRun = {
      run_id: `run_${runs.length + 1}`, deliverable_id: id, action, triggered_by: 'user:owner@test.invalid',
      surface: 'owner', guest_label: null, status: 'running', outcome_summary: null, error: null, task_id: null,
      submission_id: null, created_at: new Date().toISOString(), completed_at: null, conversation_id: null,
      share_id: null, inputs: input.inputs, params: {}, steps: [], owner_attention: null,
    };
    runs = [run, ...runs];
    setTimeout(() => {
      const inputs = input.inputs as Record<string, unknown>;
      if (action === 'add_event') {
        events.push({ id: `new${events.length}`, date: String(inputs.date), title: String(inputs.title || 'New event'), category: 'trip', repeat: 'none' });
      }
      run.status = 'completed'; head++;
      emit();
    }, 300);
    return { ...run };
  },
};
mount(RichDeliverable, {
  target: document.getElementById('app')!,
  props: {
    payload, instanceId: id, surface: 'standalone', title: 'Anniversaries', audioEnabled: false,
    mediaUrlFor: (key: string) => `/api/v1/deliverables/${id}/media/${key}`,
  },
  context: new Map<symbol, unknown>([[DOCUMENT_DATA_CLIENT, dataClient], [DOCUMENT_ACTION_CLIENT, actionClient]]),
});
