import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { request } from '$lib/feedback/transport';
import RichDeliverable from './RichDeliverable.svelte';

vi.mock('$lib/feedback/transport', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/feedback/transport')>(),
  request: vi.fn(async () => ({ items: [], can_act: false, can_inspect: false })),
}));

const id = 'dlv_' + 'c'.repeat(32);
const fresh = { status: 'fresh', fields: {}, error: null, source_time: null };
const actions = {
  add_bag: {
    label: 'Přidat balíček',
    inputs: {
      fotka_etikety: { type: 'file', accept: ['image/*'], max_bytes: 1_000_000, max_files: 1, required: false, label: 'Fotka etikety' },
      cena_kc: { type: 'number', min: 0, max: 5000, required: false, label: 'Cena (Kč)', placeholder: 'např. 320' },
      gramy_doma: {
        type: 'number', min: 0, max: 5000, integer: true, default: { bind: '{{ data.stock.grams }}' },
        label: 'Gramy doma', description: 'Předvyplněno podle aktuální zásoby.',
      },
      nazev: { type: 'text', max_length: 80, advanced: true, label: 'Název' },
      metody: { type: 'enum', multiple: true, options: ['espresso', 'filtr'], default: ['espresso'], advanced: true, label: 'Metody' },
    },
    require_any: [['fotka_etikety', 'nazev']],
    workflow: 'wf_bag',
  },
};
class Events {
  static current: Events | undefined;
  readyState = 1;
  listeners = new Map<string, EventListener>();
  constructor() { Events.current = this; }
  addEventListener(name: string, listener: EventListener) { this.listeners.set(name, listener); }
  close() { this.readyState = 2; }
  change(revision: string) {
    this.listeners.get('document_changed')?.(new MessageEvent('document_changed', {
      data: JSON.stringify({ head_id: id, heads: { stock: revision }, unavailable: false }),
    }));
  }
}
let defaults: Record<string, unknown> = { gramy_doma: 340 };
const posted: Record<string, unknown>[] = [];

beforeEach(() => {
  defaults = { gramy_doma: 340 };
  posted.length = 0;
  vi.stubGlobal('EventSource', Events);
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    deliverable_id: id, source_vector: {}, params: {}, options: {}, invalid_params: [],
    action_defaults: { add_bag: defaults },
    blocks: { '$.blocks[0]': fresh },
    evaluated_at: '2026-11-17T00:00:00Z', evaluator_version: 'rich-data-1',
  })));
  vi.mocked(request).mockImplementation(async (_url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      posted.push(JSON.parse(String(init.body)));
      return {
        run_id: 'run_1', deliverable_id: id, action: 'add_bag', triggered_by: 'user:owner@test.invalid',
        surface: 'owner', guest_label: null, status: 'queued', outcome_summary: null, error: null,
        task_id: null, submission_id: null, created_at: '2026-11-17T00:00:00Z', completed_at: null,
        conversation_id: null, share_id: null, inputs: {}, params: {}, steps: [], owner_attention: null,
      } as never;
    }
    return { items: [], can_act: true, can_inspect: true } as never;
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.mocked(request).mockReset();
  vi.mocked(request).mockImplementation(async () => ({ items: [], can_act: false, can_inspect: false }) as never);
});

function renderForm() {
  render(RichDeliverable, { props: {
    instanceId: id, surface: 'standalone',
    payload: {
      title: 'Káva', data_sources: { stock: { artifact: 'art_' + 'd'.repeat(32) } },
      actions, blocks: [{ type: 'action', run: 'add_bag' }],
    },
  } });
}

describe('Rich action input presentation', () => {
  beforeAll(async () => {
    await Promise.all([import('./ActionControl.svelte'), import('./blocks/CardBlock.svelte')]);
  });

  it('prefills bound defaults with author labels and help, keeping manual fields collapsed', async () => {
    renderForm();
    const grams = await screen.findByLabelText('Gramy doma');
    await waitFor(() => expect(grams).toHaveValue(340));
    expect(grams).toHaveAttribute('step', '1');
    expect(grams).toHaveAttribute('inputmode', 'numeric');
    expect(grams).toHaveAccessibleDescription('Předvyplněno podle aktuální zásoby.');
    const price = screen.getByLabelText('Cena (Kč)');
    expect(price).toHaveValue(null);
    expect(price).not.toBeRequired();
    expect(price).toHaveAttribute('placeholder', 'např. 320');
    expect(screen.getByRole('group', { name: 'Fotka etikety' })).toBeVisible();
    const more = screen.getByText('More options').closest('details')!;
    expect(more.open).toBe(false);
    expect(within(more).getByLabelText('Název')).not.toBeVisible();
  });

  it('refreshes an untouched bound default but keeps an edited one', async () => {
    renderForm();
    const grams = await screen.findByLabelText('Gramy doma');
    await waitFor(() => expect(grams).toHaveValue(340));
    defaults = { gramy_doma: 300 };
    Events.current!.change('2');
    await waitFor(() => expect(grams).toHaveValue(300));
    await fireEvent.input(grams, { target: { value: '250' } });
    defaults = { gramy_doma: 120 };
    const calls = vi.mocked(fetch).mock.calls.length;
    Events.current!.change('3');
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.length).toBeGreaterThan(calls));
    await new Promise(resolve => setTimeout(resolve, 50));
    expect(grams).toHaveValue(250);
  });

  it('clears an untouched prefill when its binding stops evaluating', async () => {
    renderForm();
    const grams = await screen.findByLabelText('Gramy doma');
    await waitFor(() => expect(grams).toHaveValue(340));
    defaults = {};
    Events.current!.change('2');
    await waitFor(() => expect(grams).toHaveValue(null));
    // A literal array default is not a binding and survives the refresh.
    // The dropdown trigger names the single selected method.
    expect(screen.getByLabelText(/^Metody: /)).toHaveAccessibleName('Metody: espresso');
  });

  it('requires a photo or a name before submitting and sends empty optional numbers as null', async () => {
    renderForm();
    const grams = await screen.findByLabelText('Gramy doma');
    await waitFor(() => expect(grams).toHaveValue(340));
    const submit = screen.getByRole('button', { name: 'Přidat balíček' });
    await waitFor(() => expect(submit).toBeEnabled());

    await fireEvent.click(submit);
    expect(await screen.findByRole('alert')).toHaveTextContent('Provide at least one of: Fotka etikety, Název.');
    expect(screen.getByText('More options').closest('details')!.open).toBe(true);
    expect(posted).toEqual([]);

    await fireEvent.input(screen.getByLabelText('Název'), { target: { value: 'Yirgacheffe' } });
    expect(screen.queryByRole('alert')).toBeNull();
    await fireEvent.click(submit);
    await waitFor(() => expect(posted).toHaveLength(1));
    // The literal array default survives evaluation; only bound defaults follow it.
    expect(posted[0].inputs).toEqual({
      fotka_etikety: [], cena_kc: null, gramy_doma: 340, nazev: 'Yirgacheffe', metody: ['espresso'],
    });
  });
});
