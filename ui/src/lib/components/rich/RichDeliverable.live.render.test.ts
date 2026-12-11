import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { request } from '$lib/feedback/transport';
import RichDeliverable from './RichDeliverable.svelte';

vi.mock('$lib/feedback/transport', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/feedback/transport')>(),
  request: vi.fn(async () => ({ items: [], can_act: false, can_inspect: false })),
}));

const id = 'dlv_' + 'a'.repeat(32);
const payload = {
  title: 'Coffee', data_sources: { state: { artifact: 'art_' + 'b'.repeat(32) } },
  params: { coffee: { type: 'enum', multiple: true, options: ['A', 'B'], default: ['A', 'B'] } },
  blocks: [
    { type: 'select', title: 'Coffee', param: 'coffee' },
    { type: 'metric', label: 'Stock', value: { bind: '{{ data.state.stock }}' } },
  ],
};
/** The Coffee multi-select option, opening its filter dropdown first. */
async function coffeeOption(name: string) {
  if (!screen.queryByRole('menu', { name: 'Coffee' })) await fireEvent.click(await screen.findByLabelText(/^Coffee: /));
  return within(await screen.findByRole('menu', { name: 'Coffee' })).getByRole('menuitemcheckbox', { name });
}
async function toggleCoffee(name: string) {
  await fireEvent.click(await coffeeOption(name));
}
function result(value: number, selected = ['A', 'B'], options = ['A', 'B'], invalid: string[] = []) {
  return {
    deliverable_id: id, source_vector: {},
    params: { coffee: selected }, options: { coffee: options }, invalid_params: invalid,
    blocks: { '$.blocks[1]': { status: invalid.length ? 'empty' : 'fresh', fields: { value }, error: null, source_time: null } },
    evaluated_at: '2026-11-14T00:00:00Z', evaluator_version: 'rich-data-1',
  };
}
class Events {
  static current: Events | undefined;
  readyState = 1;
  listeners = new Map<string, EventListener>();
  constructor(_url: string) { Events.current = this; }
  addEventListener(name: string, listener: EventListener) { this.listeners.set(name, listener); }
  close() { this.readyState = 2; }
  expire() { this.listeners.get('expired')?.(new Event('expired')); }
  change(revision: string, unavailable = false) {
    this.listeners.get('document_changed')?.(new MessageEvent('document_changed', {
      data: JSON.stringify({ head_id: unavailable ? null : id, heads: { state: revision }, unavailable }),
    }));
  }
}
beforeEach(() => {
  Events.current = undefined;
  localStorage.clear();
  history.replaceState({}, '', '/dashboard');
  vi.stubGlobal('EventSource', Events);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('Rich live viewer', () => {
  beforeAll(async () => {
    await Promise.all([
      import('./blocks/MetricBlock.svelte'),
      import('./blocks/FilterBlock.svelte'),
      import('../ui/ChoiceMenu.svelte'),
      import('../ui/TimeRangePicker.svelte'),
      import('./blocks/DataTableBlock.svelte'),
      import('./ActionControl.svelte'),
      import('./blocks/CardBlock.svelte'),
      import('./ActionRunsPanel.svelte'),
    ]);
  });
  it('resolves a datetime default when a row form opens, using sentence-case labels', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    try {
      vi.setSystemTime(new Date(2030, 6, 2, 7, 0));
      vi.mocked(request).mockResolvedValueOnce({ items: [], can_act: true, can_inspect: true });
      render(RichDeliverable, { props: {
        instanceId: id, surface: 'standalone',
        payload: {
          actions: { calibrate: { label: 'Calibrate stock', inputs: {
            purchase: { type: 'text', max_length: 40 },
            as_of: { type: 'datetime', default: 'now' },
          } } },
          blocks: [{
            type: 'data_table', row_key: 'id', row_action: { run: 'calibrate', input: 'purchase' },
            columns: [{ key: 'id', label: 'Purchase' }], rows: [{ id: 'A' }],
          }],
        },
      } });
      const trigger = await screen.findByLabelText('Calibrate stock · A', { selector: 'summary' });
      vi.setSystemTime(new Date(2030, 6, 2, 7, 5));
      await fireEvent.click(trigger);
      const dialog = await screen.findByRole('dialog', { name: 'Calibrate stock · A' });
      expect(await within(dialog).findByLabelText('As of')).toHaveValue('2030-07-02T07:05');
    } finally {
      vi.useRealTimers();
    }
  });
  it('loads image media of a followed newer revision from that revision', async () => {
    const headId = 'dlv_' + 'c'.repeat(32);
    const mediaKey = 'media_' + 'd'.repeat(24);
    const photo = 'art_' + 'e'.repeat(32);
    const table = (images: unknown[]) => ({
      type: 'data_table', row_key: 'id',
      columns: [{ key: 'id', label: 'Bag' }, { key: 'photo', label: 'Photo', format: 'image', images }],
      rows: { bind: '{{ data.state.bags }}' },
    });
    const head = {
      data_sources: payload.data_sources, blocks: [table([{ key: mediaKey, alt: 'Bag label' }])],
      media_manifest: { [mediaKey]: { artifact_ref: photo, mime_type: 'image/jpeg' } },
    };
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/definition')
      ? Response.json({ deliverable_id: headId, rich_payload: head })
      : Response.json({ ...result(0), params: {}, options: {}, blocks: { '$.blocks[0]': {
        status: 'fresh', error: null, source_time: null, fields: { rows: [{ id: 'Zoban', photo }] },
      } } })));
    render(RichDeliverable, { props: {
      instanceId: id, surface: 'standalone',
      payload: { data_sources: payload.data_sources, blocks: [table([])] },
    } });
    await waitFor(() => expect(Events.current).toBeDefined());
    Events.current!.listeners.get('document_changed')?.(new MessageEvent('document_changed', {
      data: JSON.stringify({ head_id: headId, heads: { state: 'rev_2' } }),
    }));
    expect(await screen.findByRole('img', { name: 'Bag label' }))
      .toHaveAttribute('src', `/api/v1/deliverables/${headId}/media/${mediaKey}?w=160`);
  });
  it('keeps stale actions disabled and recovers current data with one Refresh', async () => {
    let recovered = false;
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({
      ...result(recovered ? 840 : 750),
      blocks: { '$.blocks[0]': {
        status: recovered ? 'fresh' : 'stale', fields: { value: recovered ? 840 : 750 },
        error: recovered ? null : 'Source read failed',
      } },
    })));
    vi.mocked(request).mockResolvedValueOnce({ items: [], can_act: true, can_inspect: true });
    render(RichDeliverable, { props: {
      instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view',
      payload: {
        ...payload, params: {},
        actions: { calibrate: { label: 'Calibrate stock', inputs: {} } },
        blocks: [payload.blocks[1], { type: 'action', run: 'calibrate' }],
      },
    } });
    const refresh = await screen.findByRole('button', { name: 'Refresh' });
    expect(screen.getByRole('button', { name: 'Calibrate stock' })).toBeDisabled();
    recovered = true;
    await fireEvent.click(refresh);
    expect(await screen.findByText('840')).toBeVisible();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Calibrate stock' })).toBeEnabled());
    expect(screen.queryByRole('button', { name: 'Refresh' })).toBeNull();
  });
  it('marks a chat action as a question to the agent and links its conversation', async () => {
    const run = {
      run_id: 'run_1', deliverable_id: id, action: 'explain', triggered_by: 'user:owner@test.invalid',
      surface: 'owner', guest_label: null, status: 'running', outcome_summary: null, error: null,
      task_id: null, submission_id: 'fbsu_1', created_at: '2026-11-16T21:00:00Z', completed_at: null,
      conversation_id: 'conv_action', share_id: null, inputs: {}, params: {}, steps: [], owner_attention: null,
    };
    vi.mocked(request).mockImplementation(async (_url: string, init?: RequestInit) => (init?.method === 'POST'
      ? run : { items: [], agent_name: 'LaForge', can_act: true, can_inspect: true }) as never);
    const fresh = { status: 'fresh', fields: {}, error: null, source_time: null };
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({
      ...result(0), params: {}, options: {}, blocks: { '$.blocks[0]': fresh, '$.blocks[1]': fresh },
    })));
    try {
      render(RichDeliverable, { props: {
        instanceId: id, surface: 'standalone',
        payload: {
          actions: {
            explain: { label: 'Explain this spike', chat: 'Explain the spike.' },
            refresh: { label: 'Refresh stock', workflow: 'wf_refresh' },
          },
          blocks: [{ type: 'action', run: 'explain' }, { type: 'action', run: 'refresh' }],
        },
      } });
      const ask = await screen.findByRole('button', { name: 'Explain this spike' }, { timeout: 5000 });
      expect(await screen.findByText('Asks LaForge · answer appears in a conversation')).toBeVisible();
      expect(ask.querySelector('svg')?.classList.contains('lucide-message-square')).toBe(true);
      const workflow = screen.getByRole('button', { name: 'Refresh stock' });
      expect(workflow.querySelector('svg')?.classList.contains('lucide-play')).toBe(true);
      expect(screen.getAllByText(/answer appears in a conversation/)).toHaveLength(1);
      await waitFor(() => expect(ask).toBeEnabled());
      await fireEvent.click(ask);
      const link = await screen.findByRole('link', { name: /Open conversation/ });
      expect(link).toHaveAttribute('href', '/chat/conv_action');
      expect(screen.getByRole('button', { name: 'In progress · View run' }).closest('[role="status"]')).not.toBeNull();
    } finally {
      vi.mocked(request).mockReset();
      vi.mocked(request).mockImplementation(async () => ({ items: [], can_act: false, can_inspect: false }) as never);
    }
  });
  it('keeps a number and its string twin as distinct short single choices', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({
      ...result(0), params: { size: 1 }, options: { size: [1, '1'] },
      blocks: { '$.blocks[1]': { status: 'fresh', fields: { value: 0 }, error: null, source_time: null } },
    })));
    render(RichDeliverable, { props: { instanceId: id, surface: 'standalone', payload: {
      ...payload, params: { size: { type: 'enum', options: [1, '1'], default: 1 } },
      blocks: [{ type: 'select', title: 'Size', param: 'size' }, payload.blocks[1]],
    } } });
    const group = (await screen.findAllByRole('group', { name: 'Size' })).at(-1)!;
    await waitFor(() => expect(within(group).getAllByRole('button').map(button => button.getAttribute('aria-pressed'))).toEqual(['true', 'false']));
  });
  it('dismisses a row action popover before its fullscreen viewer on Escape', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ ...result(0), params: {}, options: {}, blocks: {} })));
    vi.mocked(request).mockResolvedValueOnce({ items: [], can_act: true, can_inspect: true });
    render(RichDeliverable, { props: {
      instanceId: id, surface: 'embedded', title: 'Coffee',
      payload: {
        actions: { rate: { label: 'Rate purchase', inputs: {
          purchase: { type: 'enum', options: ['A'] },
          stars: { type: 'number', min: 1, max: 5, default: 4, display: 'stars' },
        } } },
        blocks: [{
          type: 'data_table', row_key: 'id', row_action: { run: 'rate', input: 'purchase' },
          columns: [{ key: 'id', label: 'Purchase' }, { key: 'stars', label: 'Stars' }],
          rows: [{ id: 'A', stars: 3 }],
        }],
      },
    } });
    await fireEvent.click(screen.getByRole('button', { name: 'Open fullscreen' }));
    const viewer = await screen.findByRole('dialog', { name: 'Coffee' });
    const trigger = await within(viewer).findByLabelText('Rate purchase · A', { selector: 'summary' });
    await fireEvent.click(trigger);
    const popover = await within(viewer).findByRole('dialog', { name: 'Rate purchase · A' });
    expect(await within(popover).findByRole('radio', { name: '3 of 5 stars' })).toBeChecked();
    await fireEvent.keyDown(popover, { key: 'Escape' });
    expect(viewer).toBeInTheDocument();
    await waitFor(() => expect(within(viewer).queryByRole('radio', { name: '3 of 5 stars' })).toBeNull());
    await waitFor(() => expect(trigger).toHaveFocus());
    await fireEvent.keyDown(trigger, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Coffee' })).toBeNull());
  });
  it('preserves literal and evaluated rows with columns named query and bind', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({
      ...result(0),
      blocks: { '$.blocks[1]': { status: 'fresh', fields: { rows: [{ query: 'Ethiopia', bind: 'natural' }] } } },
    })));
    const columns = [{ key: 'query', label: 'Search term' }, { key: 'bind', label: 'Processing' }];
    render(RichDeliverable, { props: {
      payload: { ...payload, params: {}, blocks: [
        { type: 'data_table', title: 'Literal rows', columns, rows: [{ query: 'Kenya', bind: 'washed' }] },
        { type: 'data_table', title: 'Evaluated rows', columns, rows: { query: 'SELECT query, bind FROM state' } },
      ] },
      instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view',
    } });
    expect(await screen.findByText('Ethiopia')).toBeVisible();
    expect(screen.getByText('Kenya')).toBeVisible();
    expect(screen.getByText('washed')).toBeVisible();
    expect(screen.getByText('natural')).toBeVisible();
    expect(screen.queryByText('SELECT query, bind FROM state')).not.toBeInTheDocument();
  });

  it.each([
    ['failed', 'Data evaluation failed.'],
    ['unavailable', 'Source unavailable.'],
  ] as const)('shows a terminal %s result instead of an endless loading value', async (status, message) => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({
      ...result(0), blocks: { '$.blocks[1]': { status, fields: {}, error: 'Source read failed' } },
    })));
    render(RichDeliverable, { props: {
      payload, instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view',
    } });
    expect(await screen.findByText(message)).toBeVisible();
    expect(screen.queryByLabelText('Loading value')).not.toBeInTheDocument();
  });

  it('reserves a loading block for a bound status collection until results arrive', async () => {
    let finish!: (response: Response) => void;
    const response = new Promise<Response>(resolve => { finish = resolve; });
    vi.stubGlobal('fetch', vi.fn(() => response));
    render(RichDeliverable, { props: {
      payload: { ...payload, params: {}, blocks: [
        { type: 'status_grid', items: { bind: '{{ data.state.status }}' } },
      ] },
      instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view',
    } });
    expect(await screen.findByLabelText('Loading data')).toBeVisible();
    finish(Response.json({ ...result(0), blocks: {
      '$.blocks[0]': { status: 'fresh', fields: { items: [{ label: 'Supply', value: 'Ready' }] } },
    } }));
    expect(await screen.findByText('Ready')).toBeVisible();
    expect(screen.getByText('Supply')).toBeVisible();
    expect(screen.queryByLabelText('Loading data')).not.toBeInTheDocument();
  });

  it('offers one save-defaults action only for changed filters and clears it after saving', async () => {
    let defaults = ['A', 'B'];
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/defaults')) {
        defaults = JSON.parse(String(init?.body)).params.coffee;
        return Promise.resolve(Response.json({}));
      }
      const parameters = JSON.parse(new URL(String(input), location.origin).searchParams.get('params') ?? '{}');
      const selected = parameters.coffee ?? defaults;
      return Promise.resolve(Response.json(
        {
          ...result(selected.length === 1 ? 250 : 750, selected),
          params: { coffee: selected, query: '' },
          default_params: { coffee: defaults, query: '' },
          blocks: { '$.blocks[2]': { status: 'fresh', fields: { value: selected.length === 1 ? 250 : 750 } } },
        },
        { headers: { 'X-Rich-Can-Edit': 'true' } },
      ));
    }));
    render(RichDeliverable, { props: {
      payload: {
        ...payload, params: { ...payload.params, query: { type: 'text', default: '' } },
        blocks: [payload.blocks[0], { type: 'search', title: 'Search', param: 'query' }, payload.blocks[1]],
      },
      instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view',
    } });
    await screen.findByText('750');
    expect(screen.queryByRole('button', { name: 'Save filters as defaults' })).not.toBeInTheDocument();
    await toggleCoffee('B');
    const save = await screen.findByRole('button', { name: 'Save filters as defaults' });
    expect(screen.getAllByRole('button', { name: 'Save filters as defaults' })).toHaveLength(1);
    await fireEvent.click(save);
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Save filters as defaults' })).not.toBeInTheDocument());
    expect(defaults).toEqual(['A']);
  });

  it('keeps the resolved relative date range while another filter refreshes', async () => {
    let loading!: () => void;
    const pending = new Promise<void>(resolve => { loading = resolve; });
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const params = JSON.parse(new URL(String(input), location.origin).searchParams.get('params') ?? '{}');
      if (params.coffee?.length === 1 && !params.period) {
        loading();
        return new Promise<Response>(() => {});
      }
      if (params.period) {
        // The kept end of the resolved range, sent as a document-timezone date.
        expect(params.period).toEqual(['2026-01-01', '2026-11-17']);
      }
      return Promise.resolve(Response.json({
        ...result(params.period ? 250 : 750, params.coffee),
        params: {
          coffee: params.coffee ?? ['A', 'B'],
          period: params.period ?? ['2024-11-17T00:00:00+00:00', '2026-11-17T00:00:00+00:00'],
        },
        blocks: { '$.blocks[2]': { status: 'fresh', fields: { value: params.period ? 250 : 750 } } },
      }));
    }));
    render(RichDeliverable, { props: {
      payload: {
        ...payload,
        params: { ...payload.params, period: { type: 'date_range', default: 'last_730_days' } },
        blocks: [payload.blocks[0], { type: 'date_range', title: 'Period', param: 'period' }, payload.blocks[1]],
      },
      instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view',
    } });
    await screen.findByText('750');
    const trigger = await screen.findByLabelText('Period: Last 730 days');
    await toggleCoffee('B');
    await pending;
    await fireEvent.click(trigger);
    // The picker shows the inclusive range of the server-resolved [start, end) value.
    const to = await screen.findByLabelText('Period To');
    expect(to).toHaveValue('2026-11-16');
    expect(screen.getByLabelText('Period From')).toHaveValue('2024-11-17');
    await fireEvent.input(screen.getByLabelText('Period From'), { target: { value: '2026-01-01' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Apply' }));
    expect(await screen.findByText('250')).toBeVisible();
  });

  it('offers calendar preset chips and sends the selected preset for server resolution', async () => {
    const requested: unknown[] = [];
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const params = JSON.parse(new URL(String(input), location.origin).searchParams.get('params') ?? '{}');
      requested.push(params.period);
      const period = params.period === 'this_month'
        ? ['2026-11-01T00:00:00+01:00', '2026-11-18T00:00:00+01:00']
        : ['2026-10-19T00:00:00+02:00', '2026-11-18T00:00:00+01:00'];
      return Promise.resolve(Response.json({
        ...result(params.period ? 120 : 300), params: { coffee: ['A', 'B'], period },
        blocks: { '$.blocks[2]': { status: 'fresh', fields: { value: params.period ? 120 : 300 } } },
      }));
    }));
    render(RichDeliverable, { props: {
      payload: {
        ...payload,
        params: { ...payload.params, period: { type: 'date_range', default: 'last_30_days', max_span_days: 31 } },
        blocks: [payload.blocks[0], { type: 'date_range', title: 'Period', param: 'period' }, payload.blocks[1]],
      },
      instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view',
    } });
    await screen.findByText('300');
    await fireEvent.click(await screen.findByLabelText('Period: Last 30 days'));
    const quick = await screen.findByRole('region', { name: 'Quick ranges' });
    expect(within(quick).getAllByRole('button').map(button => button.textContent?.trim())).toEqual([
      'Last 30 days', 'Today', 'This week', 'Last week', 'This month', 'Last month',
    ]);
    expect(within(quick).getByRole('button', { name: 'Last 30 days' })).toHaveAttribute('aria-pressed', 'true');
    // The search narrows the quick ranges; Enter picks the first match.
    await fireEvent.input(within(quick).getByRole('searchbox', { name: 'Search quick ranges' }), { target: { value: 'month' } });
    expect(within(quick).getAllByRole('button').map(button => button.textContent?.trim())).toEqual(['This month', 'Last month']);
    await fireEvent.keyDown(within(quick).getByRole('searchbox'), { key: 'Enter' });

    expect(await screen.findByText('120')).toBeVisible();
    expect(requested.at(-1)).toBe('this_month');
    expect(screen.queryByRole('region', { name: 'Quick ranges' })).toBeNull();
    await fireEvent.click(await screen.findByLabelText('Period: This month'));
    expect(await screen.findByLabelText('Period From')).toHaveValue('2026-11-01');
    expect(screen.getByLabelText('Period To')).toHaveValue('2026-11-17');
    // Paging months keeps exactly one focusable day in the shown month.
    await fireEvent.click(screen.getByRole('button', { name: 'Previous month' }));
    const focusable = screen.getAllByRole('gridcell').map(cell => cell.querySelector('button')).filter(button => button?.tabIndex === 0);
    expect(focusable).toHaveLength(1);
    expect(focusable[0]?.dataset.date).toBe('2026-10-17');
    await fireEvent.keyDown(screen.getByLabelText('Period To'), { key: 'Escape' });

    // The previous arrow shifts a whole-month range by one calendar month.
    await fireEvent.click(screen.getByRole('button', { name: 'Previous range' }));
    await waitFor(() => expect(requested.at(-1)).toEqual(['2026-10-01', '2026-11-01']));
  });

  it('keeps freshness in Details: a Details toggle without a badge when fresh, and no status dot or Updated line', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json(result(750))));
    const { container } = render(RichDeliverable, { props: {
      payload, instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view',
    } });
    await screen.findByText('750');
    const toggle = await screen.findByTestId('document-details-toggle');
    expect(toggle).not.toHaveAttribute('data-badge');
    expect(toggle).toHaveAccessibleName('Show details');
    expect(screen.queryByTestId('rich-freshness')).toBeNull();
    expect(container.textContent).not.toContain('Updated just now');
    expect(screen.queryByRole('button', { name: /Refresh/ })).toBeNull();
  });
  it.each(['standalone', 'embedded'] as const)('exports the current selection from the %s viewer', async (surface) => {
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const parameters = JSON.parse(new URL(String(input), location.origin).searchParams.get('params') ?? '{}');
      const selected = parameters.coffee ?? ['A', 'B'];
      return Promise.resolve(Response.json(result(selected.length === 1 ? 250 : 750, selected)));
    }));
    render(RichDeliverable, { props: {
      payload, instanceId: id, surface, standaloneUrl: '/coffee/view',
      pdfUrl: '/coffee/download.pdf?keep=1&params=%7B%7D#export',
      htmlUrl: '/coffee/download.html',
    } });
    await vi.dynamicImportSettled();
    await screen.findByText('750');
    await toggleCoffee('B');
    await screen.findByText('250');
    await vi.dynamicImportSettled();
    // The standalone toolbar keeps downloads in its ⋯ menu; the embedded card has its own menu.
    const standalone = surface === 'standalone';
    await fireEvent.click(screen.getByLabelText(standalone ? 'More document actions' : 'Download document'));
    if (standalone) await fireEvent.click(await screen.findByRole('button', { name: /^Download$/ }));
    const pdf = new URL((await screen.findByRole('link', { name: /^PDF$/ })).getAttribute('href')!);
    const html = new URL(screen.getByRole('link', { name: standalone ? 'Single HTML (snapshot)' : 'Single HTML' }).getAttribute('href')!);
    expect(JSON.parse(pdf.searchParams.get('params')!)).toEqual({ coffee: ['A'] });
    expect(JSON.parse(html.searchParams.get('params')!)).toEqual({ coffee: ['A'] });
    expect(pdf.searchParams.getAll('params')).toHaveLength(1);
    expect(pdf.searchParams.get('keep')).toBe('1');
    expect(pdf.hash).toBe('#export');
  });

  it.each([[true, 1], [false, 0]] as const)('offers the live app to a reader who may change the document (%s)', async (writer, offered) => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json(result(750), {
      headers: { 'X-Rich-Can-Export-Live': writer ? 'true' : 'false' },
    })));
    render(RichDeliverable, { props: {
      payload, instanceId: id, surface: 'embedded', htmlUrl: `/api/v1/deliverables/${id}/download.html?accessor_conversation_id=c1`,
    } });
    await screen.findByText('750');
    await vi.dynamicImportSettled();
    await fireEvent.click(screen.getByLabelText('Download document'));
    expect(screen.queryAllByRole('button', { name: 'Live app' })).toHaveLength(offered);
    if (!writer) return;
    await fireEvent.click(screen.getByRole('button', { name: 'Live app' }));
    const dialog = await screen.findByRole('dialog', { name: 'Download live app' });
    expect(dialog).toHaveTextContent('all data of the document\'s sources (state)');
    const created: HTMLAnchorElement[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { created.push(this); });
    await fireEvent.click(screen.getByRole('checkbox', { name: /Keep the clock running/ }));
    await fireEvent.click(screen.getByRole('button', { name: 'Download' }));
    click.mockRestore();
    const url = new URL(created[0].href);
    expect(url.pathname).toBe(`/api/v1/deliverables/${id}/download-live.html`);
    expect(url.searchParams.get('accessor_conversation_id')).toBe('c1');
    expect(url.searchParams.get('live_clock')).toBe('true');
    expect(url.searchParams.has('basemap')).toBe(false);
    expect(screen.queryByRole('dialog', { name: 'Download live app' })).toBeNull();
  });

  it('downloads the followed revision the viewer shows as the live app', async () => {
    const headId = 'dlv_' + 'c'.repeat(32);
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/definition')
      ? Response.json({ deliverable_id: headId, rich_payload: payload })
      : Response.json({ ...result(750), deliverable_id: String(input).includes(headId) ? headId : id }, {
        headers: { 'X-Rich-Can-Export-Live': 'true' },
      })));
    render(RichDeliverable, { props: {
      payload, instanceId: id, surface: 'standalone', htmlUrl: `/api/v1/deliverables/${id}/download.html`,
    } });
    await waitFor(() => expect(Events.current).toBeDefined());
    Events.current!.listeners.get('document_changed')?.(new MessageEvent('document_changed', {
      data: JSON.stringify({ head_id: headId, heads: { state: 'rev_2' } }),
    }));
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([input]) => String(input).includes(`${headId}/data`))).toBe(true));
    await vi.dynamicImportSettled();
    await fireEvent.click(screen.getByLabelText('More document actions'));
    await fireEvent.click(await screen.findByRole('button', { name: /^Download$/ }));
    await fireEvent.click(await screen.findByRole('button', { name: /^Live app$/ }));
    const created: HTMLAnchorElement[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { created.push(this); });
    await fireEvent.click(await screen.findByRole('button', { name: 'Download' }));
    click.mockRestore();
    expect(new URL(created[0].href).pathname).toBe(`/api/v1/deliverables/${headId}/download-live.html`);
  });

  it('does not display the old selection when a new filter request fails', async () => {
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const parameters = JSON.parse(new URL(String(input), location.origin).searchParams.get('params') ?? '{}');
      return Promise.resolve(parameters.coffee?.length === 1
        ? new Response('', { status: 503 }) : Response.json(result(750)));
    }));
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view' } });
    await vi.dynamicImportSettled();
    await screen.findByText('750');
    await toggleCoffee('B');
    await screen.findAllByText('Data is unavailable.', { exact: false });
    expect(screen.queryByText('750')).not.toBeInTheDocument();
    expect(await coffeeOption('B')).toHaveAttribute('aria-checked', 'false');
  });

  it('discards a slow response from the previous event generation', async () => {
    let resolveOld!: (response: Response) => void;
    let first = true;
    vi.stubGlobal('fetch', vi.fn(() => {
      if (first) { first = false; return new Promise<Response>(resolve => { resolveOld = resolve; }); }
      return Promise.resolve(Response.json(result(500)));
    }));
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view' } });
    await waitFor(() => expect(Events.current).toBeTruthy());
    Events.current!.change('second');
    await screen.findByText('500');
    resolveOld(Response.json(result(750)));
    await waitFor(() => expect(screen.queryByText('750')).not.toBeInTheDocument());
    expect(screen.getByText('500')).toBeInTheDocument();
  });

  it('recovers failed filter data on an unchanged re-watch snapshot', async () => {
    let available = true;
    let stock = 750;
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const parameters = JSON.parse(new URL(String(input), location.origin).searchParams.get('params') ?? '{}');
      const selected = parameters.coffee ?? ['A', 'B'];
      return Promise.resolve(available
        ? Response.json(result(selected.length === 1 ? 250 : stock, selected))
        : new Response('', { status: 503 }));
    }));
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view' } });
    await screen.findByText('750');
    stock = 751;
    Events.current!.change('unchanged-source');
    await screen.findByText('751');
    available = false;
    await toggleCoffee('B');
    await screen.findAllByText('Data is unavailable.', { exact: false });
    available = true;
    Events.current!.change('unchanged-source');
    await screen.findByText('250');
    expect(await coffeeOption('B')).toHaveAttribute('aria-checked', 'false');
    expect(screen.queryByText('751')).not.toBeInTheDocument();
  });

  it.each(['expired', 'unavailable'])('closes a terminal %s stream instead of reconnecting', async (reason) => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(Response.json(result(750)))));
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view' } });
    await screen.findByText('750');
    if (reason === 'expired') Events.current!.expire();
    else Events.current!.change('deleted', true);
    await screen.findAllByText('Source unavailable.', { exact: false });
    expect(screen.queryByText('750')).not.toBeInTheDocument();
    expect(Events.current!.readyState).toBe(2);
  });

  it('keeps filters across refresh and shows a vanished selection without broadening it', async () => {
    let invalid = false;
    const mutations: string[] = [];
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), location.origin);
      if (init?.method && init.method !== 'GET') mutations.push(init.method);
      const parameters = JSON.parse(url.searchParams.get('params') ?? '{}');
      const selected = parameters.coffee ?? ['A', 'B'];
      return Promise.resolve(Response.json(result(
        selected.length === 1 ? 250 : 750, selected, invalid ? ['B'] : ['A', 'B'], invalid ? ['coffee'] : [],
      )));
    }));
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view' } });
    await screen.findByText('750');
    await toggleCoffee('B');
    await screen.findByText('250');
    expect(JSON.parse(new URL(location.href).searchParams.get('params')!).coffee).toEqual(['A']);
    invalid = true;
    Events.current!.change('removed-A');
    await screen.findByText('No data for this selection.');
    expect(await coffeeOption('A (unavailable)')).toHaveAttribute('aria-checked', 'true');
    expect(JSON.parse(new URL(location.href).searchParams.get('params')!).coffee).toEqual(['A']);
    expect(mutations).toEqual([]);
  });

  it('renders an empty bound markdown block as nothing and an empty metric as a notice', async () => {
    const bound = {
      ...payload,
      blocks: [
        { type: 'metric', label: 'Stock', value: { bind: '{{ data.state.stock }}' } },
        { type: 'markdown', content: { bind: '{{ data.state.note }}' } },
      ],
    };
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(Response.json({
      ...result(0),
      blocks: {
        '$.blocks[0]': { status: 'empty', fields: { value: null }, error: null, source_time: null },
        '$.blocks[1]': { status: 'empty', fields: { content: '' }, error: null, source_time: null },
      },
    }))));
    render(RichDeliverable, { props: { payload: bound, instanceId: id, surface: 'standalone', standaloneUrl: '/coffee/view' } });
    expect(await screen.findAllByText('No data for this selection.')).toHaveLength(1);
  });
});
