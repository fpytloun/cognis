import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { request } from '$lib/feedback/transport';
import RichDeliverable from './RichDeliverable.svelte';
import { CUSTOM_CHANNEL, CUSTOM_FRAME_PATH } from '$lib/rich-custom/protocol';
import { DOCUMENT_ACTION_CLIENT } from './actions';

vi.mock('$lib/feedback/transport', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/feedback/transport')>(),
  request: vi.fn(),
}));

const id = 'dlv_' + 'c'.repeat(32);
const payload = {
  title: 'Brew lab',
  data_sources: { brews: { artifact: 'art_' + 'd'.repeat(32) } },
  params: { process: { type: 'enum', options: ['All', 'Washed', 'Natural'], default: 'All' } },
  actions: {
    log: { label: 'Log a brew', inputs: { grams: { type: 'number', min: 1, max: 60, default: 18 } }, workflow: 'wf' },
    reorder: { label: 'Draft a reorder', workflow: 'wf' },
  },
  blocks: [
    {
      type: 'custom', title: 'Brew planner', source: '<p>planner</p>', height: 300,
      data: { stock: { bind: '{{ data.brews.stock }}' } }, params: ['process'], actions: ['log'],
      fallback: 'Plan a brew.',
    },
    { type: 'metric', label: 'Bags', value: { query: 'SELECT count(*) AS value FROM brews WHERE $process' } },
  ],
};
let process = 'All';
let revision = id;
let posted: Record<string, unknown>[] = [];

class Events {
  static current: Events | undefined;
  listeners = new Map<string, EventListener>();
  constructor(_url: string) { Events.current = this; }
  addEventListener(name: string, listener: EventListener) { this.listeners.set(name, listener); }
  close() {}
  headChanged(headId: string) {
    this.listeners.get('document_changed')?.(new MessageEvent('document_changed', {
      data: JSON.stringify({ head_id: headId, heads: {}, action_runs_changed: false }),
    }));
  }
}
let held: Promise<void> | null = null;
let runs: Record<string, unknown>[] = [];
let actionOptions: Record<string, Record<string, unknown[]>> | null = null;
let dataDown = false;

/** Like the evaluator: each choice list is sent once and inputs name it by index. */
function wireOptions(options: Record<string, Record<string, unknown[]>>) {
  const sets: unknown[][] = [];
  const indexes = Object.fromEntries(Object.entries(options).map(([action, inputs]) => [action,
    Object.fromEntries(Object.entries(inputs).map(([input, choices]) => [input, sets.push(choices) - 1]))]));
  return { action_choices: indexes, action_choice_sets: sets };
}
let degraded = false;
let sourceFree = false;

beforeAll(async () => {
  await Promise.all([import('./blocks/CustomView.svelte'), import('./blocks/MetricBlock.svelte'),
    import('./ActionRunsPanel.svelte')]);
});
beforeEach(() => {
  process = 'All'; posted = []; revision = id; runs = []; actionOptions = null; dataDown = false;
  degraded = false; sourceFree = false;
  localStorage.clear();
  history.replaceState({}, '', '/brew');
  vi.stubGlobal('EventSource', Events);
  held = null;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).endsWith('/definition')) return Response.json({ deliverable_id: revision, rich_payload: payload });
    const asset = /\/custom-assets\/(art_[0-9a-f]{32})/.exec(String(input))?.[1];
    if (asset) return Response.json({ artifact_id: asset, mime_type: asset.endsWith('f') ? 'font/woff2' : 'image/png', data: 'AAAA' });
    await held;
    if (dataDown) return new Response('', { status: 503 });
    const params = JSON.parse(new URL(String(input), location.origin).searchParams.get('params') ?? '{}');
    process = params.process ?? 'All';
    // An owner's endpoint names its revision; a share link's answers for the current head.
    const answered = /\/deliverables\/(dlv_[0-9a-f]{32})\/data/.exec(String(input))?.[1] ?? revision;
    const newer = answered !== id;
    if (sourceFree) {
      return Response.json({
        deliverable_id: answered, params: {}, source_vector: {}, options: {}, invalid_params: [], blocks: {},
        ...(degraded ? {} : { default_params: {}, action_choices: { log: {} }, action_defaults: { log: {} } }),
        evaluated_at: '2026-11-26T10:00:00Z', evaluator_version: 'rich-data-2',
      });
    }
    // Like the evaluator: a successful parameter evaluation covers every param and action;
    // a degraded result (here: evaluation failed, blocks kept stale) carries none of it.
    const evaluated = degraded ? {} : {
      default_params: { process: 'All' },
      ...wireOptions({ log: {}, ask: {}, ...(newer ? { log: { roast: ['Newer choice'] } } : actionOptions ?? {}) }),
      action_defaults: { log: newer ? { grams: 55 } : {}, ask: {} },
    };
    return Response.json({
      deliverable_id: answered, params: { process: newer ? 'Honey' : process },
      source_vector: { brews: { artifact_id: 'art_' + 'd'.repeat(32), revision: 1, source_time: '2026-11-26T09:00:00Z' } },
      options: { process: ['All', 'Washed', 'Natural'] },
      ...evaluated,
      invalid_params: [], evaluated_at: '2026-11-26T10:00:00Z', evaluator_version: 'rich-data-2',
      blocks: Object.fromEntries([['$.blocks[0]', '$.blocks[1]'], ['$.pages[1].blocks[0]', '$.pages[0].blocks[0]']]
        .flatMap(([custom, metric]) => [
          [custom, { status: 'fresh', fields: { data: { stock: newer ? 999 : 640 } }, error: null, source_time: null }],
          [metric, { status: degraded ? 'stale' : 'fresh', fields: { value: process === 'Washed' ? 3 : 9 }, error: null, source_time: null }],
        ])),
    });
  }));
  vi.mocked(request).mockClear();
  vi.mocked(request).mockImplementation((async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      return {
        run_id: 'run_7', deliverable_id: id, action: 'log', triggered_by: 'user:owner@test.invalid', surface: 'owner',
        guest_label: null, status: 'running', outcome_summary: null, error: null, task_id: null, submission_id: null,
        created_at: '2026-11-26T10:00:00Z', completed_at: null, conversation_id: null, share_id: null,
        inputs: JSON.parse(String(init.body)).inputs, params: {}, steps: [], owner_attention: null, url,
      };
    }
    return { items: runs, can_act: true, can_inspect: false };
  }) as never);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

/** A user activation is in progress; every other navigator property stays the real one. */
function activate() {
  const real = navigator;
  vi.stubGlobal('navigator', new Proxy(real, {
    get: (target, key) => key === 'userActivation' ? { isActive: true, hasBeenActive: true } : Reflect.get(target, key, target),
  }));
}

async function connectedFrame() {
  const frame = await screen.findByTestId('rich-custom-frame') as HTMLIFrameElement;
  const target = frame.contentWindow!;
  vi.spyOn(target, 'postMessage').mockImplementation(message => { posted.push(message as Record<string, unknown>); });
  // The frame shell stamps every run request with its own activation; tests model a gesture inside the view.
  const send = (data: Record<string, unknown>) => window.dispatchEvent(new MessageEvent('message', {
    data: { channel: CUSTOM_CHANNEL, ...(data.type === 'run_action' ? { activated: true } : {}), ...data }, source: target, origin: 'null',
  }));
  send({ type: 'ready' });
  await waitFor(() => expect(posted[0]?.type).toBe('init'));
  const instance = posted[0].instance as string;
  return { frame, send: (data: Record<string, unknown>) => send({ instance, ...data }) };
}

// Each case mounts the full viewer and lazy blocks, like the other render suites (15 s).
describe('custom block in the viewer', { timeout: 15_000 }, () => {
  it('runs in the opaque sandbox with only its declared data, params and actions', async () => {
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame } = await connectedFrame();
    expect(frame.getAttribute('sandbox')).toBe('allow-scripts');
    expect(frame.getAttribute('src')).toBe(CUSTOM_FRAME_PATH);
    expect(frame.getAttribute('referrerpolicy')).toBe('no-referrer');
    expect(frame.title).toBe('Brew planner');
    const init = posted[0] as { source: string; actions: Record<string, unknown>; state: Record<string, unknown> };
    expect(init.source).toBe('<p>planner</p>');
    expect(Object.keys(init.actions)).toEqual(['log']);
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { data: { stock: 640 }, params: { process: 'All' } } }));
    expect(JSON.stringify(posted)).not.toContain('reorder');
    expect(JSON.stringify(posted)).not.toContain('art_');
  });

  it('sets a declared param that filters another block and resizes itself', async () => {
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame, send } = await connectedFrame();
    expect(await screen.findByText('9')).toBeTruthy();
    send({ type: 'set_params', request: 1, params: { process: 'Washed' } });
    expect(await screen.findByText('3')).toBeTruthy();
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({ type: 'reply', request: 1, ok: true })));
    send({ type: 'set_params', request: 2, params: { process: 'Mars' } });
    send({ type: 'set_params', request: 3, params: { roaster: 'x' } });
    await waitFor(() => expect(posted.filter(item => item.type === 'reply' && item.ok === false)).toHaveLength(2));
    expect(process).toBe('Washed');
    send({ type: 'resize', height: 512 });
    await waitFor(() => expect(frame.parentElement!.style.height).toBe('512px'));
    send({ type: 'resize', height: 99_999 });
    await waitFor(() => expect(frame.parentElement!.style.height).toBe('4000px'));
  });

  it('runs a declared action only after a person activated the view', async () => {
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame, send } = await connectedFrame();
    send({ type: 'run_action', request: 1, name: 'log', inputs: { grams: 20 } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 1, ok: false, error: 'Start actions from a click or key press inside the view.',
    })));
    // A gesture elsewhere in the viewer activates the page but leaves focus outside the frame.
    activate();
    send({ type: 'run_action', request: 5, name: 'log', inputs: { grams: 20 } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 5, ok: false, error: 'Start actions from a click or key press inside the view.',
    })));
    frame.tabIndex = 0;
    frame.focus();
    send({ type: 'run_action', request: 2, name: 'reorder', inputs: {} });
    send({ type: 'run_action', request: 3, name: 'log', inputs: { grams: 600 } });
    send({ type: 'run_action', request: 4, name: 'log', inputs: { grams: 20 } });
    // The same gesture cannot start a second run.
    send({ type: 'run_action', request: 6, name: 'log', inputs: { grams: 21 } });
    // The viewer, not the view, asks the reader and shows what will be submitted.
    const dialog = await screen.findByRole('dialog', { name: 'Confirm action' });
    expect(within(dialog).getByText('Run Log a brew?')).toBeTruthy();
    expect(within(dialog).getByText('grams').nextElementSibling?.textContent).toBe('20');
    // Params the reader never touched count too: the dialog shows what admission will use.
    expect(within(dialog).getByText('Filter: process').nextElementSibling?.textContent).toBe('All');
    expect(vi.mocked(request).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm and run' }));
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 4, ok: true, result: { status: 'running', run_id: 'run_7', error: null },
    })));
    expect(posted).toContainEqual(expect.objectContaining({ type: 'reply', request: 2, ok: false }));
    expect(posted).toContainEqual(expect.objectContaining({ type: 'reply', request: 3, ok: false }));
    expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 6, ok: false, error: 'Start actions from a click or key press inside the view.',
    }));
    const posts = vi.mocked(request).mock.calls.filter(([, init]) => init?.method === 'POST');
    expect(posts).toHaveLength(1);
    expect(posts[0][0]).toBe(`/api/v1/deliverables/${id}/actions/log/runs`);
    const body = JSON.parse(String(posts[0][1]!.body));
    expect(body.inputs).toEqual({ grams: 20 });
    expect(body.params).toEqual({ process: 'All' });
    expect(body.idempotency_key).toMatch(/^[0-9a-f-]{36}$/);
    expect(await screen.findByText('Log a brew · Running…')).toBeTruthy();
    // The run completes, but the data reload after it fails: the view hears that the run
    // completed (followed by its ID) and that its data are stale, never that the run failed.
    dataDown = true;
    runs = [{ run_id: 'run_7', status: 'completed', error: null }];
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'action', run: { request: 4, status: 'completed', run_id: 'run_7', error: null },
    })), { timeout: 5000 });
    // The reload shows as loading, then the kept data as stale.
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ type: 'state', state: { data: { stock: 640 }, status: 'stale' } }));
    const after = posted.slice(posted.findIndex(item => item.type === 'action'));
    expect(after.some(item => item.type === 'state' && (item.state as { status: string }).status === 'loading')).toBe(true);
    expect(posted.some(item => item.type === 'action' && (item.run as { status: string }).status === 'failed')).toBe(false);
  });

  it('runs a one-click action on a click inside the view without a dialog', async () => {
    const oneClick = { ...payload, actions: { ...payload.actions, log: { ...payload.actions.log, confirm_in_view: false } } };
    render(RichDeliverable, { props: { payload: oneClick, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame, send } = await connectedFrame();
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { data: { stock: 640 } } }));
    // Without a gesture the request is still refused.
    send({ type: 'run_action', request: 1, name: 'log', inputs: { grams: 20 } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 1, ok: false, error: 'Start actions from a click or key press inside the view.',
    })));
    activate();
    frame.tabIndex = 0;
    frame.focus();
    send({ type: 'run_action', request: 2, name: 'log', inputs: { grams: 20 } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 2, ok: true, result: { status: 'running', run_id: 'run_7', error: null },
    })));
    expect(screen.queryByRole('dialog', { name: 'Confirm action' })).toBeNull();
    // An identical request the server answered with the earlier completed run ends at once.
    vi.mocked(request).mockImplementation((async (_url: string, init?: RequestInit) => init?.method === 'POST' ? {
      run_id: 'run_7', deliverable_id: id, action: 'log', triggered_by: 'user:owner@test.invalid', surface: 'owner',
      guest_label: null, status: 'completed', outcome_summary: null, error: null, task_id: null, submission_id: null,
      created_at: '2026-11-26T10:00:00Z', completed_at: '2026-11-26T10:00:05Z', conversation_id: null, share_id: null,
      inputs: { grams: 20 }, params: {}, steps: [], owner_attention: null, joined: 'unchanged',
    } : { items: runs, can_act: true, can_inspect: false }) as never);
    frame.focus();
    send({ type: 'run_action', request: 3, name: 'log', inputs: { grams: 20 } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 3, ok: true, result: { status: 'completed', run_id: 'run_7', error: null, joined: 'unchanged' },
    })));
    expect(vi.mocked(request).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(2);
  });

  it('opens a declared link in a new tab once per gesture inside the view', async () => {
    const linked = { ...payload, blocks: [{ ...payload.blocks[0], links: ['kofio.cz'] }, payload.blocks[1]] };
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    render(RichDeliverable, { props: { payload: linked, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame, send } = await connectedFrame();
    send({ type: 'open_link', request: 1, url: 'https://www.kofio.cz/kava/etiopie', activated: true });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 1, ok: false, error: 'Open links from a click or key press inside the view.',
    })));
    activate();
    frame.tabIndex = 0;
    frame.focus();
    // A gesture in the viewer that moved focus into the frame: the shell saw no activation.
    send({ type: 'open_link', request: 5, url: 'https://www.kofio.cz/kava/etiopie', activated: false });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({ type: 'reply', request: 5, ok: false })));
    send({ type: 'open_link', request: 2, url: 'https://evil.example/?stock=640', activated: true });
    send({ type: 'open_link', request: 3, url: 'https://www.kofio.cz/kava/etiopie', activated: true });
    // The gesture is spent: a second link needs another click inside the view.
    send({ type: 'open_link', request: 4, url: 'https://kofio.cz/', activated: true });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({ type: 'reply', request: 4, ok: false })));
    expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 2, ok: false, error: 'This link is not declared for this view.',
    }));
    expect(posted).toContainEqual(expect.objectContaining({ type: 'reply', request: 3, ok: true, result: null }));
    expect(open.mock.calls).toEqual([['https://www.kofio.cz/kava/etiopie', '_blank', 'noopener,noreferrer']]);
  });

  it('refuses a run on a degraded result and confirms one on a document without sources', async () => {
    degraded = true;
    const first = render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const view = await connectedFrame();
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { data: { stock: 640 } } }));
    activate();
    view.frame.tabIndex = 0;
    view.frame.focus();
    view.send({ type: 'run_action', request: 1, name: 'log', inputs: { grams: 20 } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 1, ok: false, error: 'Data is unavailable. Refresh and try again.',
    })));
    expect(screen.queryByRole('dialog', { name: 'Confirm action' })).toBeNull();
    first.unmount();

    // A view may declare actions without any data or params.
    sourceFree = true; degraded = false; posted = [];
    const { data_sources: _sources, params: _params, ...document } = payload;
    const plain = { ...document, blocks: [{ type: 'custom', title: 'Logger', source: '<p>log</p>', height: 200, actions: ['log'], fallback: 'Log.' }] };
    render(RichDeliverable, { props: { payload: plain, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const logger = await connectedFrame();
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { can_act: true } }));
    logger.frame.tabIndex = 0;
    logger.frame.focus();
    logger.send({ type: 'run_action', request: 2, name: 'log', inputs: { grams: 20 } });
    expect(await screen.findByRole('dialog', { name: 'Confirm action' })).toBeTruthy();
  });

  it('takes no evidence from an object prototype for an action named constructor', async () => {
    sourceFree = true; degraded = true;
    const { data_sources: _sources, params: _params, ...document } = payload;
    const named = {
      ...document, actions: { constructor: payload.actions.log },
      blocks: [{ type: 'custom', title: 'Logger', source: '<p>log</p>', height: 200, actions: ['constructor'], fallback: 'Log.' }],
    };
    render(RichDeliverable, { props: { payload: named, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame, send } = await connectedFrame();
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { can_act: true } }));
    activate();
    frame.tabIndex = 0;
    frame.focus();
    send({ type: 'run_action', request: 1, name: 'constructor', inputs: { grams: 20 } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 1, ok: false, error: 'Data is unavailable. Refresh and try again.',
    })));
    expect(screen.queryByRole('dialog', { name: 'Confirm action' })).toBeNull();
  });

  it('shows the choice admission would make and follows a chat run to its end', async () => {
    actionOptions = { ask: { bean: ['Kenya', 'Brazil'] } };
    const asking = {
      ...payload,
      actions: { ...payload.actions, ask: { label: 'Ask the roaster', chat: 'Which beans?', inputs: {
        bean: { type: 'enum', options: { bind: '{{ data.brews.beans }}' } },
      } } },
      blocks: [{ ...payload.blocks[0], actions: ['ask'] }, payload.blocks[1]],
    };
    render(RichDeliverable, { props: { payload: asking, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame, send } = await connectedFrame();
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { data: { stock: 640 } } }));
    activate();
    frame.tabIndex = 0;
    frame.focus();
    send({ type: 'run_action', request: 1, name: 'ask', inputs: {} });
    // The view left the choice out; evaluation would take the first available one.
    const dialog = await screen.findByRole('dialog', { name: 'Confirm action' });
    expect(within(dialog).getByText('bean').nextElementSibling?.textContent).toBe('Kenya');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm and run' }));
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 1, ok: true, result: { status: 'running', run_id: 'run_7', error: null },
    })));
    const body = JSON.parse(String(vi.mocked(request).mock.calls.find(([, init]) => init?.method === 'POST')![1]!.body));
    expect(body.inputs).toEqual({ bean: 'Kenya' });
    // The run fails on the server with a diagnostic; the view hears only that it failed.
    runs = [{ run_id: 'run_7', status: 'failed', error: 'Source revision conflict. Latest head: dlv_' + 'f'.repeat(32) + '.' }];
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'action', run: { request: 1, status: 'failed', run_id: 'run_7', error: 'The run did not complete.' },
    })), { timeout: 5000 });
    expect(JSON.stringify(posted)).not.toContain('dlv_' + 'f'.repeat(32));
    expect(await screen.findByText(/Ask the roaster · Failed: Source revision conflict/)).toBeTruthy();
  });

  it('passes the document check text of a refused run to the view', async () => {
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame, send } = await connectedFrame();
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { data: { stock: 640 } } }));
    activate();
    frame.tabIndex = 0;
    frame.focus();
    send({ type: 'run_action', request: 1, name: 'log', inputs: { grams: 20 } });
    await fireEvent.click(within(await screen.findByRole('dialog', { name: 'Confirm action' })).getByRole('button', { name: 'Confirm and run' }));
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({ type: 'reply', request: 1, ok: true })));
    runs = [{ run_id: 'run_7', status: 'failed', error: 'Zásoba nesmí klesnout pod nulu.', error_source: 'document' }];
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'action', run: { request: 1, status: 'failed', run_id: 'run_7', error: 'Zásoba nesmí klesnout pod nulu.' },
    })), { timeout: 5000 });
  });

  it('keeps one confirmation per view and cancels it when the view closes', async () => {
    const confirming = { ...payload, actions: { ...payload.actions, log: { ...payload.actions.log, confirm: true } } };
    render(RichDeliverable, { props: { payload: confirming, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame, send } = await connectedFrame();
    activate();
    frame.tabIndex = 0;
    frame.focus();
    send({ type: 'run_action', request: 1, name: 'log', inputs: { grams: 20 } });
    expect(await screen.findByRole('dialog', { name: 'Confirm action' })).toBeTruthy();
    frame.focus();
    send({ type: 'run_action', request: 2, name: 'log', inputs: { grams: 22 } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 2, ok: false, error: 'Another action is waiting for confirmation.',
    })));
    send({ type: 'navigated' });
    expect(await screen.findByText('The view tried to leave the document and was closed.')).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Confirm action' })).toBeNull());
    expect(vi.mocked(request).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
  });

  it('refuses a confirmed run when the view changed the params behind the dialog', async () => {
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const { frame, send } = await connectedFrame();
    activate();
    frame.tabIndex = 0;
    frame.focus();
    send({ type: 'run_action', request: 1, name: 'log', inputs: { grams: 20 } });
    const dialog = await screen.findByRole('dialog', { name: 'Confirm action' });
    send({ type: 'set_params', request: 2, params: { process: 'Washed' } });
    await waitFor(() => expect(process).toBe('Washed'));
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm and run' }));
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 1, ok: false, error: 'The document changed while the confirmation was open.',
    })));
    expect(vi.mocked(request).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
  });

  it('gives a followed revision with the same code a new frame before its data arrives', async () => {
    let finishInitialLoad!: () => void;
    held = new Promise(resolve => { finishInitialLoad = resolve; });
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const first = await connectedFrame();
    finishInitialLoad();
    await waitFor(() => expect(posted.some(item => item.type === 'state')).toBe(true));
    activate();
    first.frame.tabIndex = 0;
    first.frame.focus();
    first.send({ type: 'run_action', request: 1, name: 'log', inputs: { grams: 20 } });
    expect(await screen.findByRole('dialog', { name: 'Confirm action' })).toBeTruthy();
    // The new head's evaluation is held: the old frame and its dialog must not outlive the old definition.
    let release!: () => void;
    held = new Promise(resolve => { release = resolve; });
    revision = 'dlv_' + 'e'.repeat(32);
    Events.current!.headChanged(revision);
    await waitFor(() => expect(screen.getByTestId('rich-custom-frame')).not.toBe(first.frame));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Confirm action' })).toBeNull());
    release();
    expect(vi.mocked(request).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
  });

  it('follows a new revision on an owner standalone page with a usable new frame', async () => {
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const first = await connectedFrame();
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { data: { stock: 640 }, status: 'fresh' } }));
    revision = 'dlv_' + 'f'.repeat(32);
    Events.current!.headChanged(revision);
    await waitFor(() => expect(screen.getByTestId('rich-custom-frame')).not.toBe(first.frame));
    expect(JSON.stringify(posted)).not.toMatch(/"stock":999/);
    posted = [];
    await connectedFrame();
    // Data now comes from the followed revision's own endpoint, so its view can act.
    expect(vi.mocked(fetch).mock.calls.some(([input]) => String(input).includes(`/deliverables/${revision}/data`))).toBe(true);
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { data: { stock: 999 }, status: 'fresh', can_act: true } }));
  });

  it('labels a followed definition with its own revision when the head moved again', async () => {
    let finishInitialLoad!: () => void;
    held = new Promise(resolve => { finishInitialLoad = resolve; });
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const first = await connectedFrame();
    finishInitialLoad();
    await waitFor(() => expect(posted.some(item => item.type === 'state')).toBe(true));
    // The notification names B, but C is the head when the definition is read.
    const notified = 'dlv_' + 'b'.repeat(32);
    revision = 'dlv_' + 'd'.repeat(32);
    Events.current!.headChanged(notified);
    await waitFor(() => expect(screen.getByTestId('rich-custom-frame')).not.toBe(first.frame));
    posted = [];
    await connectedFrame();
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { status: 'fresh', can_act: true } }));
    const reads = vi.mocked(fetch).mock.calls.map(([input]) => String(input));
    expect(reads.some(url => url.includes(`/deliverables/${revision}/data`))).toBe(true);
    expect(reads.some(url => url.includes(`/deliverables/${notified}/`))).toBe(false);
  });

  it('keeps everything another revision evaluated away from the view and its confirmation', async () => {
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: '/api/v1/deliverables/share/token/view' } });
    const { frame, send } = await connectedFrame();
    await waitFor(() => expect(posted.at(-1)).toMatchObject({ state: { data: { stock: 640 }, status: 'fresh' } }));
    activate();
    frame.tabIndex = 0;
    frame.focus();
    send({ type: 'run_action', request: 1, name: 'log', inputs: { grams: 20 } });
    expect(await screen.findByRole('dialog', { name: 'Confirm action' })).toBeTruthy();
    // A share link's data follows the head; the next evaluation answers for a newer
    // revision before any change notification. Its data, params, defaults and choices
    // must not reach this code, and the open confirmation ends.
    revision = 'dlv_' + 'f'.repeat(32);
    send({ type: 'set_params', request: 2, params: { process: 'Washed' } });
    await waitFor(() => expect(posted.at(-1)).toMatchObject({
      type: 'state', state: { data: { stock: 640 }, params: { process: 'Washed' }, status: 'stale', can_act: false },
    }));
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Confirm action' })).toBeNull());
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 1, ok: false, error: 'The run was cancelled.',
    })));
    // A retired view can no longer write params, so it cannot probe the newer
    // revision's choices or clear the result to see newer cached values.
    const fetches = vi.mocked(fetch).mock.calls.length;
    send({ type: 'set_params', request: 3, params: { process: 'Natural' } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({
      type: 'reply', request: 3, ok: false,
      error: 'A newer version of this document is available. Reload to update this view.',
    })));
    await new Promise(resolve => setTimeout(resolve, 50));
    expect(vi.mocked(fetch).mock.calls.length).toBe(fetches);
    expect(JSON.stringify(posted)).not.toMatch(/"stock":999|Honey|Newer choice|"grams":55/);
    expect(vi.mocked(request).mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
  });

  it('keeps a revision retired when its view mounts after the newer result arrived', async () => {
    const { blocks: _blocks, ...document } = payload;
    const app = {
      ...document,
      pages: [
        { id: 'overview', title: 'Overview', blocks: [payload.blocks[1]] },
        { id: 'lab', title: 'Lab', blocks: [payload.blocks[0]] },
      ],
    };
    render(RichDeliverable, { props: { payload: app, instanceId: id, surface: 'standalone', standaloneUrl: '/api/v1/deliverables/share/token/view' } });
    expect(await screen.findByText('9')).toBeTruthy();
    await waitFor(() => expect(Events.current).toBeDefined());
    // While the custom view is not mounted, a reload answers for a newer revision.
    revision = 'dlv_' + 'f'.repeat(32);
    Events.current!.headChanged(id);
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.length).toBeGreaterThan(1));
    await new Promise(resolve => setTimeout(resolve, 50));
    await fireEvent.click(await screen.findByRole('tab', { name: 'Lab' }));
    posted = [];
    const { send } = await connectedFrame();
    expect(posted[0]).toMatchObject({ type: 'init', state: { status: 'stale', can_act: false } });
    send({ type: 'set_params', request: 1, params: { process: 'Natural' } });
    await waitFor(() => expect(posted).toContainEqual(expect.objectContaining({ type: 'reply', request: 1, ok: false })));
    expect(JSON.stringify(posted)).not.toMatch(/"stock":999|Honey|Newer choice|"grams":55/);
  });

  it('gives a revision that changes the code a new frame and severs the opener', async () => {
    Object.defineProperty(window, 'opener', { value: { postMessage() {} }, writable: true, configurable: true });
    const view = render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    const first = await connectedFrame();
    expect(window.opener).toBeNull();
    const old = first.frame.contentWindow!;
    const revised = { ...payload, blocks: [{ ...payload.blocks[0], source: '<p>planner v2</p>', actions: [] }, payload.blocks[1]] };
    await view.rerender({ payload: revised });
    await waitFor(() => expect(screen.getByTestId('rich-custom-frame')).not.toBe(first.frame));
    const before = posted.length;
    window.dispatchEvent(new MessageEvent('message', {
      data: { channel: CUSTOM_CHANNEL, instance: posted[0].instance, type: 'set_params', request: 9, params: { process: 'Washed' } },
      source: old, origin: 'null',
    }));
    await new Promise(resolve => setTimeout(resolve, 50));
    expect(posted.length).toBe(before);
    expect(process).toBe('All');
    posted = [];
    const second = await connectedFrame();
    expect(second.frame).not.toBe(first.frame);
    expect(posted[0]).toMatchObject({ type: 'init', source: '<p>planner v2</p>', actions: {} });
  });

  it('delivers declared assets into the frame as data URLs', async () => {
    const logo = 'art_' + 'a'.repeat(32), font = 'art_' + 'f'.repeat(32);
    const withAssets = { ...payload, blocks: [{ ...payload.blocks[0], assets: { logo, brand: font } }, payload.blocks[1]] };
    render(RichDeliverable, { props: { payload: withAssets, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` } });
    await connectedFrame();
    expect(posted[0]).toMatchObject({
      type: 'init', assets: { logo: 'data:image/png;base64,AAAA', brand: 'data:font/woff2;base64,AAAA' },
    });
    const reads = vi.mocked(fetch).mock.calls.map(([input]) => String(input));
    expect(reads).toContain(`/api/v1/deliverables/${id}/custom-assets/${logo}`);
  });

  it('lists the declared actions before the action runtime is configured', async () => {
    // Without a client the lazy action panel never configures the runtime, as while its chunk loads.
    render(RichDeliverable, {
      props: { payload, instanceId: id, surface: 'standalone', standaloneUrl: `/api/v1/deliverables/${id}/view` },
      context: new Map([[DOCUMENT_ACTION_CLIENT, null]]),
    });
    await connectedFrame();
    expect(posted[0]).toMatchObject({ type: 'init', actions: { log: { label: 'Log a brew' } } });
    expect(Object.keys(posted[0].actions as object)).toEqual(['log']);
    expect(posted[0]).toMatchObject({ state: { can_act: false } });
  });

  it('shows the declared fallback in an export and never mounts the frame', async () => {
    render(RichDeliverable, { props: { payload, instanceId: id, surface: 'standalone', exportMode: true } });
    expect(await screen.findByText('Plan a brew.')).toBeTruthy();
    expect(screen.queryByTestId('rich-custom-frame')).toBeNull();
  });
});
