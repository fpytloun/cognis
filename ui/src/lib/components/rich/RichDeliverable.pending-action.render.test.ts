import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { request } from '$lib/feedback/transport';
import RichDeliverable from './RichDeliverable.svelte';

vi.mock('$lib/feedback/transport', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/feedback/transport')>(),
  request: vi.fn(),
}));

const id = 'dlv_' + 'a'.repeat(32);
const rate = { label: 'Rate purchase', inputs: {
  purchase: { type: 'enum', options: ['A'] },
  stars: { type: 'number', min: 1, max: 5, default: 4, display: 'stars' },
} };
function payload(columns: { key: string; label: string }[]) {
  return {
    title: 'Coffee', data_sources: { state: { artifact: 'art_' + 'b'.repeat(32) } },
    actions: { rate },
    blocks: [{
      type: 'data_table', row_key: 'id', row_action: { run: 'rate', input: 'purchase' },
      columns, rows: { query: 'SELECT id, stars FROM state' },
    }],
  };
}
const bothColumns = [{ key: 'id', label: 'Purchase' }, { key: 'stars', label: 'Stars' }];
const headId = 'dlv_' + 'f'.repeat(32);
let headPayload: Record<string, unknown> = payload(bothColumns);

let stars = 3;
let runs: Record<string, unknown>[] = [];
let postGate: Promise<void> | null = null;
let dataGate: Promise<void> | null = null;
let staleData = false;
class Events {
  static current: Events | undefined;
  listeners = new Map<string, EventListener>();
  constructor(_url: string) { Events.current = this; }
  addEventListener(name: string, listener: EventListener) { this.listeners.set(name, listener); }
  close() {}
  runsChanged(revision: string, headId = id) {
    this.listeners.get('document_changed')?.(new MessageEvent('document_changed', {
      data: JSON.stringify({ head_id: headId, heads: { state: revision }, action_runs_changed: true }),
    }));
  }
}
function gate() {
  let open!: () => void;
  const promise = new Promise<void>(resolve => { open = resolve; });
  return { promise, open };
}
function runWith(status: string, error: string | null = null) {
  return {
    run_id: 'run_1', deliverable_id: id, action: 'rate', triggered_by: 'user:owner@test.invalid',
    surface: 'owner', guest_label: null, status, outcome_summary: null, error,
    task_id: null, submission_id: null, created_at: '2026-11-17T10:00:00Z', completed_at: null,
    conversation_id: null, share_id: null, inputs: {}, params: {}, steps: [], owner_attention: null,
  };
}
beforeEach(() => {
  stars = 3; runs = []; headPayload = payload(bothColumns); postGate = null; dataGate = null; staleData = false; Events.current = undefined;
  localStorage.clear();
  history.replaceState({}, '', '/dashboard');
  vi.stubGlobal('EventSource', Events);
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).endsWith('/definition')) return Response.json({ deliverable_id: headId, rich_payload: headPayload });
    await dataGate;
    return Response.json({
      deliverable_id: String(input).includes(headId) ? headId : id, source_vector: {}, params: {}, options: {}, invalid_params: [],
      blocks: { '$.blocks[0]': staleData
        ? { status: 'stale', fields: { rows: [{ id: 'A', stars: 3 }] }, error: 'Source read failed', source_time: null }
        : { status: 'fresh', fields: { rows: [{ id: 'A', stars }] }, error: null, source_time: null } },
      evaluated_at: '2026-11-17T10:00:00Z', evaluator_version: 'rich-data-1',
    });
  }));
  vi.mocked(request).mockImplementation((async (_url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      await postGate;
      runs = [runWith('running')];
      return runs[0];
    }
    return { items: runs, can_act: true, can_inspect: true };
  }) as never);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.mocked(request).mockReset(); });

async function openRatingForm(columns = bothColumns) {
  render(RichDeliverable, { props: { instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view', payload: payload(columns) } });
  const trigger = await screen.findByLabelText('Rate purchase · A', { selector: 'summary' }, { timeout: 5000 });
  await waitFor(() => expect(within(screen.getAllByRole('row')[1]).getByText('A')).toBeVisible());
  await fireEvent.click(trigger);
  const dialog = await screen.findByRole('dialog', { name: 'Rate purchase · A' });
  await fireEvent.click(await within(dialog).findByRole('radio', { name: '5 of 5 stars' }));
  return dialog;
}
const row = () => screen.getAllByRole('row')[1];
const starsCell = () => within(row()).getAllByRole('cell')[1];
// The pending marker sits in the first cell; the row action popover also lives in the row.
const marker = () => document.querySelector('.row-state');

describe('pending Rich row action', () => {
  beforeAll(async () => {
    await Promise.all([import('./blocks/DataTableBlock.svelte'), import('./ActionControl.svelte'), import('./ActionRunsPanel.svelte')]);
    Object.defineProperty(Element.prototype, 'animate', { configurable: true, value: vi.fn(() => ({
      cancel: vi.fn(), pause: vi.fn(), play: vi.fn(), finished: Promise.resolve(), currentTime: 0,
      effect: { getComputedTiming: () => ({ progress: 1 }) },
    })) });
  });

  it('shows the submitted value as pending at once and says Saved only after the new data arrived', async () => {
    const dialog = await openRatingForm();
    expect(starsCell()).toHaveTextContent('3');
    const admission = gate();
    postGate = admission.promise;
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Rate purchase' }));
    expect(starsCell()).toHaveTextContent('5');
    expect(marker()).toHaveTextContent('Saving…');
    admission.open();
    const status = await within(dialog).findByRole('button', { name: 'In progress · View run' });
    // The disabled submit button and one badge are the whole form status.
    expect(within(dialog).getByRole('button', { name: 'Rate purchase' })).toBeDisabled();
    expect(within(dialog).queryByText('Saving…')).toBeNull();
    expect(within(dialog).queryByRole('button', { name: /Run again|^View run$/ })).toBeNull();
    expect(dialog.querySelector('.animate-spin')).toBeNull();
    expect(status).toBeVisible();

    // The run completes, but the data holding the new revision has not been delivered yet.
    const data = gate();
    dataGate = data.promise;
    runs = [runWith('completed')];
    Events.current!.runsChanged('r1');
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.length).toBeGreaterThan(2));
    expect(screen.queryByText('Saved')).toBeNull();
    expect(starsCell()).toHaveTextContent('5');
    expect(marker()).toHaveTextContent('Saving…');

    expect(within(dialog).getByRole('button', { name: 'In progress · View run' })).toBeVisible();
    stars = 5; data.open();
    await waitFor(() => expect(marker()).toHaveTextContent('Saved'));
    expect(starsCell()).toHaveTextContent('5');
    expect(within(dialog).getByRole('button', { name: 'Done · View run' })).toBeVisible();
    expect(within(dialog).getByRole('button', { name: 'Rate purchase' })).toBeEnabled();
    await waitFor(() => expect(marker()).toBeNull(), { timeout: 4000 });
    expect(starsCell()).toHaveTextContent('5');
  }, 15_000);

  it('reverts the value and shows the run error when the run fails', async () => {
    const dialog = await openRatingForm();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Rate purchase' }));
    await within(dialog).findByRole('button', { name: 'In progress · View run' });
    expect(starsCell()).toHaveTextContent('5');
    runs = [runWith('failed', 'Revision conflict.')];
    Events.current!.runsChanged('r1');
    await waitFor(() => expect(marker()).toHaveTextContent('Not saved · Revision conflict. Refresh the data and try again.'));
    expect(starsCell()).toHaveTextContent('3');
    expect(screen.queryByText('Saved')).toBeNull();
    expect(within(dialog).getByRole('alert')).toHaveTextContent('Revision conflict. Refresh the data and try again.');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Failed · View run' }));
    expect(await screen.findByRole('region', { name: 'Action run' })).toBeVisible();
  });

  it('shows a document check refusal exactly as the document wrote it', async () => {
    const dialog = await openRatingForm();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Rate purchase' }));
    await within(dialog).findByRole('button', { name: 'In progress · View run' });
    const reason = 'Osoba už má vlastního otce. <b>Nic</b> nebylo uloženo.';
    runs = [{ ...runWith('failed', reason), error_source: 'document' }];
    Events.current!.runsChanged('r1');
    await waitFor(() => expect(marker()).toHaveTextContent(`Not saved · ${reason}`));
    const alert = within(dialog).getByRole('alert');
    expect(alert.textContent).toBe(reason);
    expect(alert.querySelector('b')).toBeNull();
    expect(starsCell()).toHaveTextContent('3');
  });

  it('lands an action card on Done when its workflow publishes a revision before completing', async () => {
    const card = {
      ...payload(bothColumns),
      actions: { rate, add: { label: 'Add coffee', inputs: { name: { type: 'text', max_length: 40 } } } },
      blocks: [...payload(bothColumns).blocks, { type: 'action', run: 'add' }],
    };
    headPayload = card;
    vi.mocked(request).mockImplementation((async (_url: string, init?: RequestInit) => {
      if (init?.method === 'POST') { runs = [{ ...runWith('running'), action: 'add' }]; return runs[0]; }
      return { items: runs, can_act: true, can_inspect: true };
    }) as never);
    render(RichDeliverable, { props: { instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view', payload: card } });
    const name = await screen.findByLabelText('Name', {}, { timeout: 5000 });
    await fireEvent.input(name, { target: { value: 'Zoban' } });
    const submit = screen.getByRole('button', { name: 'Add coffee' });
    await waitFor(() => expect(submit).toBeEnabled());
    await fireEvent.click(submit);
    await screen.findByRole('button', { name: 'In progress · View run' });
    const posts = () => vi.mocked(request).mock.calls.filter(call => call[1]?.method === 'POST').length;
    await fireEvent.keyDown(name, { key: 'Enter' });
    await new Promise(resolve => setTimeout(resolve, 50));
    expect(posts()).toBe(1);
    await waitFor(() => expect(Events.current).toBeDefined());
    // The workflow patches the dashboard first, then the run completes.
    Events.current!.runsChanged('r1', headId);
    await new Promise(resolve => setTimeout(resolve, 300));
    runs = [{ ...runWith('completed'), action: 'add' }];
    Events.current!.runsChanged('r2', headId);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Done · View run' })).toBeVisible(), { timeout: 5000 });
    expect(screen.getByRole('button', { name: 'Add coffee' })).toBeEnabled();
  }, 15_000);

  it('does not confirm a completed run when the reloaded data is stale', async () => {
    const dialog = await openRatingForm();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Rate purchase' }));
    await within(dialog).findByRole('button', { name: 'In progress · View run' });
    staleData = true;
    runs = [runWith('completed')];
    Events.current!.runsChanged('r1');
    await waitFor(() => expect(marker()).toHaveTextContent('Not saved · The run completed, but the data could not be reloaded. Refresh the data and try again.'));
    expect(starsCell()).toHaveTextContent('3');
    expect(screen.queryByText('Saved')).toBeNull();
  });

  it('restores the old value when admission is rejected', async () => {
    const dialog = await openRatingForm();
    vi.mocked(request).mockRejectedValueOnce(new Error('Not permitted.')).mockImplementation((async () => ({ items: [], can_act: true, can_inspect: true })) as never);
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Rate purchase' }));
    expect(await within(dialog).findByText('Not permitted.')).toBeVisible();
    expect(starsCell()).toHaveTextContent('3');
    expect(marker()).toBeNull();
  });

  it('shows only the row marker when no column matches the submitted input', async () => {
    const dialog = await openRatingForm([{ key: 'id', label: 'Purchase' }]);
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Rate purchase' }));
    expect(marker()).toHaveTextContent('Saving…');
    expect(within(row()).getAllByRole('cell')[0]).toHaveTextContent('A');
    expect(row().querySelectorAll('td')[0].textContent).not.toContain('5');
  });
});
