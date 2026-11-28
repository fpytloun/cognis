import { get, writable } from 'svelte/store';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { RichDataResponse } from '$lib/rich-deliverable';
import { PublicFeedbackClient } from '$lib/feedback/public-api';
import { startLiveData } from './live-data-controller';
import type { DocumentChange, DocumentDataClient, LiveContext, LiveState } from './live-data';

const first = 'dlv_' + 'a'.repeat(32);
const second = 'dlv_' + 'b'.repeat(32);
const payload = {
  data_sources: { s: { artifact: 'art_' + 'c'.repeat(32) } },
  pages: [
    { id: 'one', title: 'One', blocks: [{ type: 'metric', label: 'A', value: { query: 'SELECT 1 AS value FROM s' } }] },
    { id: 'two', title: 'Two', blocks: [{ type: 'metric', label: 'B', value: { query: 'SELECT 2 AS value FROM s' } }] },
    { id: 'three', title: 'Three', blocks: [{ type: 'metric', label: 'C', value: { query: 'SELECT 3 AS value FROM s' } }] },
  ],
};

function response(id: string, page: string, value = 1): RichDataResponse {
  const index = ['one', 'two', 'three'].indexOf(page);
  return {
    deliverable_id: id, source_vector: {}, params: {}, options: {}, invalid_params: [],
    evaluated_at: '2026-11-26T00:00:00Z', evaluator_version: 'rich-data-2',
    blocks: { [`$.pages[${index}].blocks[0]`]: { status: 'fresh', fields: { value }, error: null, source_time: null } },
    media_manifest: { [`image-${page}`]: { mime_type: 'image/png' } },
  };
}

let shown = 'one';
let changed: (event: DocumentChange) => void = () => {};
let stop = () => {};
function context(): LiveContext {
  return {
    state: writable<LiveState>({ definitions: {}, params: {}, options: {}, invalid: [], result: null, error: '', loading: false }),
    filterParams: writable([]),
    change: () => {},
    saveDefaults: async () => {},
    watchDocument: (_view, _id, _mode, onChange) => { changed = onChange; return () => {}; },
  };
}
function start(live: LiveContext, definition = vi.fn(), prepareDefinition?: (value: unknown) => Promise<void> | null) {
  stop = startLiveData({
    id: first, payload, context: live, endpoint: `/api/v1/deliverables/${first}`,
    embedded: true, mode: 'follow', definition, prepareDefinition, page: () => shown,
  });
  return definition;
}
function show(live: LiveContext, page: string) {
  shown = page;
  live.showPage?.();
}
const settled = (live: LiveContext) => vi.waitFor(() => expect(get(live.state).loading).toBe(false));
const requests = () => vi.mocked(fetch).mock.calls.map(([input]) => {
  const url = new URL(String(input), location.origin);
  return `${url.pathname.split('/').at(-1)}:${url.searchParams.get('page') ?? ''}`;
});

beforeEach(() => {
  shown = 'one';
  localStorage.clear();
  history.replaceState({}, '', '/library');
});
afterEach(() => { stop(); vi.unstubAllGlobals(); });

it('keeps blocks and media of loaded pages and reuses a loaded page without a request', async () => {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const page = new URL(String(input), location.origin).searchParams.get('page')!;
    return Response.json(response(first, page));
  }));
  const live = context();
  start(live);
  await settled(live);
  show(live, 'two');
  await vi.waitFor(() => expect(get(live.state).page).toBe('two'));
  await settled(live);
  show(live, 'one');

  expect(requests()).toEqual(['data:one', 'data:two']);
  const state = get(live.state);
  expect(state.page).toBe('one');
  expect(Object.keys(state.result!.blocks).sort()).toEqual(['$.pages[0].blocks[0]', '$.pages[1].blocks[0]']);
  expect(Object.keys(state.result!.media_manifest!).sort()).toEqual(['image-one', 'image-two']);
});

it('a failed page load leaves a loaded page fresh and its error ends when that page is shown', async () => {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const page = new URL(String(input), location.origin).searchParams.get('page')!;
    return page === 'two' ? new Response('', { status: 503 }) : Response.json(response(first, page));
  }));
  const live = context();
  start(live);
  await settled(live);
  show(live, 'two');
  await vi.waitFor(() => expect(get(live.state).error).not.toBe(''));
  await settled(live);
  expect(get(live.state).result!.blocks['$.pages[0].blocks[0]'].status).toBe('fresh');

  show(live, 'one');
  expect(get(live.state).error).toBe('');
  expect(get(live.state).page).toBe('one');
  expect(requests()).toEqual(['data:one', 'data:two']);
  // The failed page is evaluated again when it is shown next.
  show(live, 'two');
  await vi.waitFor(() => expect(requests()).toEqual(['data:one', 'data:two', 'data:two']));
});

it('a failed first page leaves the shared header of a loaded later page fresh', async () => {
  let failOne = false;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const page = new URL(String(input), location.origin).searchParams.get('page')!;
    if (page === 'one' && failOne) return new Response('', { status: 503 });
    const value = response(first, page);
    // A later page also returns the document header hoisted from the first page.
    if (page === 'two') value.blocks['$.pages[0].blocks[0]'] = { status: 'fresh', fields: { value: 10 }, error: null, source_time: null };
    return Response.json(value);
  }));
  const live = context();
  start(live);
  await settled(live);
  show(live, 'two');
  await vi.waitFor(() => expect(get(live.state).page).toBe('two'));
  await settled(live);
  // A source change reloads the shown page; page one revalidates when shown and fails.
  changed({ head_id: null, heads: { s: 'art_new' } });
  await vi.waitFor(() => expect(requests()).toEqual(['data:one', 'data:two', 'data:two']));
  await settled(live);
  failOne = true;
  show(live, 'one');
  await vi.waitFor(() => expect(get(live.state).error).not.toBe(''));
  await settled(live);
  expect(get(live.state).result!.blocks['$.pages[0].blocks[0]'].status).toBe('stale');

  show(live, 'two');
  const state = get(live.state);
  expect(state.error).toBe('');
  expect(state.result!.blocks['$.pages[0].blocks[0]']).toMatchObject({ status: 'fresh', fields: { value: 10 } });
  expect(requests()).toEqual(['data:one', 'data:two', 'data:two', 'data:one']);
});

it('after access is denied a loaded page is not shown again without asking the server', async () => {
  let denied = false;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const page = new URL(String(input), location.origin).searchParams.get('page')!;
    return denied ? new Response('', { status: 403 }) : Response.json(response(first, page));
  }));
  const live = context();
  start(live);
  await settled(live);
  denied = true;
  show(live, 'two');
  await vi.waitFor(() => expect(get(live.state).error).not.toBe(''));
  await settled(live);
  expect(get(live.state).result).toBeNull();

  show(live, 'one');
  await vi.waitFor(() => expect(requests()).toEqual(['data:one', 'data:two', 'data:one']));
  await settled(live);
  expect(get(live.state).result).toBeNull();
  expect(get(live.state).error).not.toBe('');
});

it('a document data client reporting lost access also forgets loaded pages', async () => {
  let denied = false;
  const evaluate = vi.fn(async (_params: Record<string, unknown>, page?: string) => {
    if (denied) throw Object.assign(new Error('Public feedback unavailable (404).'), { status: 404 });
    return response(first, page!);
  });
  const client: DocumentDataClient = {
    evaluate,
    definition: async () => ({ deliverable_id: first, rich_payload: payload as never }),
    watch: () => () => {},
  };
  const live = context();
  stop = startLiveData({
    id: first, payload, context: live, endpoint: '/api/v1/public/feedback',
    embedded: false, mode: 'follow', definition: vi.fn(), page: () => shown, client,
  });
  await settled(live);
  denied = true;
  show(live, 'two');
  await vi.waitFor(() => expect(get(live.state).error).not.toBe(''));
  await settled(live);

  show(live, 'one');
  await vi.waitFor(() => expect(evaluate.mock.calls.map(([, page]) => page)).toEqual(['one', 'two', 'one']));
  await settled(live);
  expect(get(live.state).result).toBeNull();
});

it('a response authorized before access ended is dropped when it arrives after the denial', async () => {
  const pending: Record<string, { resolve: (value: RichDataResponse) => void; reject: (error: unknown) => void }> = {};
  const evaluate = vi.fn((_params: Record<string, unknown>, page?: string) => page === 'one'
    ? Promise.resolve(response(first, 'one'))
    : new Promise<RichDataResponse>((resolve, reject) => { pending[page!] = { resolve, reject }; }));
  const client: DocumentDataClient = {
    evaluate,
    definition: async () => ({ deliverable_id: first, rich_payload: payload as never }),
    watch: () => () => {},
  };
  const live = context();
  stop = startLiveData({
    id: first, payload, context: live, endpoint: '/api/v1/public/feedback',
    embedded: false, mode: 'follow', definition: vi.fn(), page: () => shown, client,
  });
  await settled(live);
  show(live, 'two');
  show(live, 'three');
  await vi.waitFor(() => expect(Object.keys(pending).sort()).toEqual(['three', 'two']));

  pending.two.reject(Object.assign(new Error('Public feedback unavailable (404).'), { status: 404 }));
  await vi.waitFor(() => expect(get(live.state).error).not.toBe(''));
  pending.three.resolve(response(first, 'three'));
  await Promise.resolve();
  await new Promise(resolve => setTimeout(resolve, 0));

  expect(get(live.state).result).toBeNull();
  show(live, 'one');
  await vi.waitFor(() => expect(evaluate.mock.calls.map(([, page]) => page)).toEqual(['one', 'two', 'three', 'one']));
});

it('an expired share link ends access like a denial from the server', async () => {
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const page = new URL(String(input), location.origin).searchParams.get('page')!;
    return Response.json(response(first, page));
  });
  const publicClient = new PublicFeedbackClient(fetcher as typeof fetch);
  publicClient.resume({ capability: 'cap', expires_at: new Date(Date.now() + 60_000).toISOString() } as never);
  const client: DocumentDataClient = { ...publicClient.data(), watch: () => () => {} };
  const live = context();
  stop = startLiveData({
    id: first, payload, context: live, endpoint: '/api/v1/public/feedback',
    embedded: false, mode: 'follow', definition: vi.fn(), page: () => shown, client,
  });
  await settled(live);
  expect(get(live.state).result).not.toBeNull();

  publicClient.resume({ capability: 'cap', expires_at: new Date(Date.now() - 1000).toISOString() } as never);
  show(live, 'two');
  await vi.waitFor(() => expect(get(live.state).error).toContain('expired'));
  show(live, 'one');
  await settled(live);
  expect(get(live.state).result).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it('a head change still loads when the reader switches to a loaded page meanwhile', async () => {
  let releaseDefinition = () => {};
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), location.origin);
    if (url.pathname.endsWith('/definition')) {
      if (vi.mocked(fetch).mock.calls.filter(([item]) => String(item).endsWith('/definition')).length === 1) {
        // The first definition request is still running when the reader switches pages.
        await new Promise<void>((resolve, reject) => {
          releaseDefinition = resolve;
          init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
        });
      }
      return Response.json({ deliverable_id: second, rich_payload: payload });
    }
    const id = url.pathname.split('/').at(-2)!;
    return Response.json(response(id, url.searchParams.get('page')!, id === second ? 2 : 1));
  }));
  const live = context();
  const definition = start(live);
  await settled(live);
  show(live, 'two');
  await settled(live);

  changed({ head_id: second, heads: { s: 'art_new' } });
  await vi.waitFor(() => expect(requests()).toContain('definition:'));
  show(live, 'one');
  releaseDefinition();

  await vi.waitFor(() => expect(definition).toHaveBeenCalledWith(payload, second));
  await settled(live);
  expect(get(live.state).result!.deliverable_id).toBe(second);
  expect(get(live.state).result!.blocks['$.pages[0].blocks[0]'].fields.value).toBe(2);
});

/** Definitions name the head the notification announced; data answers for the revision asked. */
function stubHeads() {
  let head = second;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), location.origin);
    if (url.pathname.endsWith('/definition')) return Response.json({ deliverable_id: head, rich_payload: payload });
    const id = url.pathname.split('/').at(-2)!;
    return Response.json(response(id, url.searchParams.get('page')!, id === first ? 1 : 2));
  }));
  return { moveHead: (id: string) => { head = id; } };
}

it('shows and evaluates a followed head only once the view is ready for it', async () => {
  stubHeads();
  // The viewer is still loading a renderer the head adds.
  let ready = () => {};
  const prepare = vi.fn(() => new Promise<void>((resolve) => { ready = resolve; }));
  const live = context();
  const definition = start(live, vi.fn(), prepare);
  await settled(live);

  changed({ head_id: second, heads: { s: 'art_new' } });
  await vi.waitFor(() => expect(prepare).toHaveBeenCalledWith(payload));
  await new Promise((resolve) => setTimeout(resolve, 50));
  // Neither the definition nor its data reach the view yet.
  expect(definition).not.toHaveBeenCalled();
  expect(requests()).toEqual(['data:one', 'definition:']);

  ready();
  await vi.waitFor(() => expect(get(live.state).result!.deliverable_id).toBe(second));
  expect(definition).toHaveBeenCalledWith(payload, second);
  expect(get(live.state).result!.blocks['$.pages[0].blocks[0]'].fields.value).toBe(2);
});

it('never shows a followed head superseded while the view got ready for it', async () => {
  const heads = stubHeads();
  const third = 'dlv_' + 'd'.repeat(32);
  const releases: Array<() => void> = [];
  const prepare = vi.fn(() => new Promise<void>((resolve) => { releases.push(resolve); }));
  const live = context();
  const definition = start(live, vi.fn(), prepare);
  await settled(live);

  changed({ head_id: second, heads: { s: 'art_2' } });
  await vi.waitFor(() => expect(prepare).toHaveBeenCalledTimes(1));
  heads.moveHead(third);
  changed({ head_id: third, heads: { s: 'art_3' } });
  await vi.waitFor(() => expect(prepare).toHaveBeenCalledTimes(2));
  // The older head's renderers arrive after the newer head was announced.
  releases[0]();
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(definition).not.toHaveBeenCalled();

  releases[1]();
  await vi.waitFor(() => expect(get(live.state).result!.deliverable_id).toBe(third));
  expect(definition.mock.calls).toEqual([[payload, third]]);
});
