import { get } from 'svelte/store';
import { resolveDataResponse, type RichDataResponse, type RichParameter } from '$lib/rich-deliverable';
import type { RichDetails } from './details';
import type { CustomAsset, DocumentChange, DocumentDataClient, LiveContext } from './live-data';

/** One mounted view owns generations, aborts, parameters and its event subscription. */
export function startLiveData(options: {
  id: string; payload: Record<string, unknown>; context: LiveContext;
  endpoint: string; embedded: boolean; mode: 'follow' | 'pinned';
  /** Show the followed head's payload and its revision ID, whose media URLs it references. */
  definition: (value: unknown, revisionId: string) => void;
  /**
   * Get the view ready for a followed head's payload before it is shown (renderers it adds).
   * The load waits for it, then shows the definition only if it is still current.
   */
  prepareDefinition?: (value: unknown) => Promise<void> | null;
  client?: DocumentDataClient;
  actionsChanged?: () => void;
  /** The `pages` page the view shows; ignored for a document without pages. */
  page?: () => string;
  /**
   * The owner's conversation the document is read in. A managed child's output is readable
   * only in its conversation until a regular chat publishes it.
   */
  accessorConversationId?: string;
}): () => void {
  const { context, payload } = options;
  let generation = 0, abort: AbortController | undefined, disposed = false;
  let shownId = options.id, endpoint = options.endpoint, previousHeads = '';
  // A followed head whose definition is not loaded yet; a newer load that aborts its
  // request takes it over, so a page switch never drops a head change.
  let pendingHead: string | undefined;
  let definitionPages = pageIds(payload);
  /**
   * A document URL scoped to the reader's conversation, when there is one. Endpoints are
   * query-free bases (a share link carries its token in the path).
   */
  function scoped(path: string, search: Record<string, string> = {}): string {
    const url = new URL(path, location.origin);
    for (const [name, value] of Object.entries(search)) url.searchParams.set(name, value);
    if (options.accessorConversationId) url.searchParams.set('accessor_conversation_id', options.accessorConversationId);
    return url.origin === location.origin ? `${url.pathname}${url.search}` : url.href;
  }
  // Evaluated pages of the shown revision for the current params. Returning to a current
  // page reuses its data; a source change marks every page for revalidation by ETag.
  const pages = new Map<string, { result: RichDataResponse; etag: string; current: boolean }>();
  /** The page a load evaluates: the shown one, or the first page if the definition lacks it. */
  function activePage(): string | null {
    if (!definitionPages.length) return null;
    const wanted = options.page?.();
    return wanted && definitionPages.includes(wanted) ? wanted : definitionPages[0];
  }
  /** Blocks and media of every evaluated page, with document-level fields of the latest response. */
  function merged(latest: RichDataResponse): RichDataResponse {
    const results = [...pages.values()].map(entry => entry.result);
    return {
      ...latest,
      blocks: Object.assign({}, ...results.map(result => result.blocks), latest.blocks),
      media_manifest: Object.assign({}, ...results.map(result => result.media_manifest ?? {}), latest.media_manifest ?? {}),
    };
  }
  /**
   * Access ended. Every load in flight is dropped, even one authorized earlier, and no
   * loaded page is shown again; only a new request may show data.
   */
  function endAccess(error: string) {
    generation += 1;
    abort?.abort();
    pages.clear();
    stop();
    context.state.update(state => ({ ...state, result: null, options: {}, error, loading: false }));
  }
  /** Address prefix of a page's blocks; every block for a document without pages. */
  function pagePrefix(page: string | null): string {
    return page === null ? '' : `$.pages[${definitionPages.indexOf(page)}].`;
  }
  const storageKey = `cognis-rich-params:${options.id}`;
  let params: Record<string, unknown> = {};
  /** Transient params (a selected person) live in the URL only, never in remembered filters. */
  const remembered = (values: Record<string, unknown>) => Object.fromEntries(Object.entries(values)
    .filter(([name]) => !transientParam(get(context.state).definitions, name)));
  try {
    const linked = new URL(location.href).searchParams.get('params');
    const encoded = linked ?? localStorage.getItem(storageKey);
    if (encoded) params = JSON.parse(encoded);
    if (!linked) params = Object.fromEntries(Object.entries(params)
      .filter(([name]) => !transientParam((payload.params ?? {}) as Record<string, RichParameter>, name)));
  } catch { /* Corrupt or unavailable optional view preferences do not grant access. */ }
  // Load sequence numbers outlive a restart of this view so pending actions keep comparing against them.
  let loadSeq = get(context.state).requested ?? 0;
  context.state.set({
    definitions: (payload.params ?? {}) as Record<string, RichParameter>, params,
    options: {}, invalid: [], result: null, error: '', loading: true,
    requested: loadSeq, applied: get(context.state).applied ?? 0,
  });
  function persist() {
    const url = new URL(location.href);
    url.searchParams.set('params', JSON.stringify(params));
    history.replaceState(history.state, '', url);
    try { localStorage.setItem(storageKey, JSON.stringify(remembered(params))); } catch { /* Optional persistence. */ }
  }
  async function load(followed?: string) {
    const headId = followed ?? pendingHead;
    pendingHead = headId;
    const ownGeneration = ++generation;
    const ownLoad = ++loadSeq;
    abort?.abort();
    abort = new AbortController();
    const signal = abort.signal;
    context.state.update(state => ({ ...state, loading: true, error: '', requested: ownLoad }));
    let page: string | null = null;
    try {
      if (headId && headId !== shownId && options.mode === 'follow') {
        context.state.update(state => ({ ...state, result: null }));
        const definitionUrl = scoped(options.embedded
          ? `/api/v1/deliverables/${encodeURIComponent(headId)}/definition`
          : `${endpoint}/definition`);
        let definition;
        if (options.client) definition = await options.client.definition();
        else {
          const response = await fetch(definitionUrl, { credentials: 'same-origin', signal });
          if (!response.ok) throw new Error('Document is unavailable.');
          definition = await response.json();
        }
        if (ownGeneration !== generation || disposed) return;
        // The head may have moved again since the notification: the definition names its
        // own revision, which then owns the data and source endpoints too.
        const revisionId: string = definition.deliverable_id;
        const ready = options.prepareDefinition?.(definition.rich_payload);
        if (ready) {
          await ready;
          // A newer head, ended access or unmount supersedes this definition.
          if (ownGeneration !== generation || disposed) return;
        }
        options.definition(definition.rich_payload, revisionId);
        definitionPages = pageIds(definition.rich_payload);
        pages.clear();
        params = Object.fromEntries(Object.entries(params).filter(([name]) => name in (definition.rich_payload?.params ?? {})));
        context.state.update(state => ({
          ...state, definitions: definition.rich_payload?.params ?? {},
        }));
        // An endpoint that names the shown revision (embedded, or an owner's standalone page)
        // follows to the head, so data and custom sources match the definition now shown.
        // A share link's endpoint already resolves to the head.
        const named = endpoint === `/api/v1/deliverables/${encodeURIComponent(shownId)}`;
        shownId = revisionId;
        if (options.embedded || named) endpoint = `/api/v1/deliverables/${encodeURIComponent(revisionId)}`;
      }
      pendingHead = undefined;
      page = activePage();
      const key = page ?? '';
      const cached = pages.get(key);
      let response: Response | undefined;
      let result: RichDataResponse;
      if (options.client) result = resolveDataResponse(await options.client.evaluate(params, page ?? undefined));
      else {
        // A live app has a data client and may have no origin (file:// in Firefox).
        const url = scoped(`${endpoint}/data`, { params: JSON.stringify(params), ...(page ? { page } : {}), choices: 'shared' });
        response = await fetch(url, {
          credentials: 'same-origin', signal, headers: cached?.etag ? { 'If-None-Match': cached.etag } : {},
        });
        if (response.status === 304 && cached) {
          if (ownGeneration === generation && !disposed) {
            cached.current = true;
            context.state.update(state => ({ ...state, result: merged(cached.result), applied: ownLoad, page }));
          }
          return;
        }
        if (!response.ok) {
          throw Object.assign(
            new Error(response.status === 422 ? 'Invalid filter values.' : 'Data is unavailable.'),
            { status: response.status },
          );
        }
        result = resolveDataResponse(await response.json());
      }
      if (ownGeneration !== generation || disposed) return;
      if (options.client && options.mode === 'follow' && result.deliverable_id !== shownId) {
        await load(result.deliverable_id);
        return;
      }
      // A followed source can advance to a new artifact without a new document revision.
      artifacts = null;
      const degraded = Object.values(result.blocks).some(block => block.status !== 'fresh' && block.status !== 'empty');
      if (degraded) previousHeads = '';
      const definitions = get(context.state).definitions;
      for (const [name, value] of Object.entries(result.params)) {
        if (!(name in params) && definitions[name]?.type !== 'date_range') params[name] = value;
      }
      // A degraded page is shown but evaluated again when the reader returns to it.
      pages.set(key, { result, etag: response?.headers.get('ETag') ?? '', current: !degraded });
      const shown = merged(result);
      context.state.update(state => ({
        // The reader may have left this page while it loaded; `page` stays the shown one.
        ...state, result: shown, page: activePage() === page ? page : state.page,
        params: { ...params }, options: result.options, invalid: result.invalid_params,
        // Only a load whose blocks are all fresh can confirm a saved action value.
        applied: degraded ? state.applied : ownLoad, degraded: degraded ? ownLoad : state.degraded,
        defaults: result.default_params,
        canEdit: response?.headers.get('X-Rich-Can-Edit') === 'true',
        canExportLive: response?.headers.get('X-Rich-Can-Export-Live') === 'true',
      }));
    } catch (error) {
      // The fetch above and a document data client both carry the HTTP status.
      if ([401, 403, 404].includes((error as { status?: unknown }).status as number)) {
        if (!disposed) endAccess(String(error));
        return;
      }
      if (ownGeneration === generation && !disposed && !signal.aborted) {
        previousHeads = '';
        const failed = pages.get(page ?? '');
        if (failed) Object.assign(failed, { current: false, etag: '' });
        // Only the requested page failed; other loaded pages keep their fresh data.
        const prefix = pagePrefix(page);
        context.state.update(state => ({
          ...state, error: String(error), page,
          result: state.result ? {
            ...state.result,
            blocks: Object.fromEntries(Object.entries(state.result.blocks).map(([key, block]) => [
              key, block.status === 'fresh' && key.startsWith(prefix) ? { ...block, status: 'stale', error: String(error) } : block,
            ])),
          } : null,
        }));
      }
    } finally {
      if (ownGeneration === generation && !disposed) context.state.update(state => ({ ...state, loading: false }));
    }
  }
  // Every page shares the document params, so a new value retires all evaluated pages.
  context.change = (name, value) => {
    params = { ...params, [name]: value };
    pages.clear();
    // Navigation keeps the current data on screen until the new selection's data arrives.
    const keep = transientParam(get(context.state).definitions, name);
    context.state.update(state => ({ ...state, params, result: keep ? state.result : null, error: '' }));
    persist();
    void load();
  };
  context.refresh = async () => {
    for (const entry of pages.values()) Object.assign(entry, { current: false, etag: '' });
    await load();
  };
  context.showPage = () => {
    if (disposed) return;
    const page = activePage();
    const cached = pages.get(page ?? '');
    if (pendingHead !== undefined || !cached?.current) {
      void load();
      return;
    }
    // The page's data is current. A load still running for the page the reader left is
    // dropped; that page loads again when it is shown. The page's own response wins over
    // blocks another page marked stale, such as the shared document header.
    generation += 1;
    abort?.abort();
    context.state.update(state => ({ ...state, result: merged(cached.result), page, error: '', loading: false }));
  };
  context.customSource = async artifactId => {
    if (options.client) {
      if (!options.client.customSource) throw new Error('Custom block sources are unavailable.');
      return (await options.client.customSource(artifactId)).source;
    }
    const response = await fetch(scoped(`${endpoint}/custom-sources/${encodeURIComponent(artifactId)}`), { credentials: 'same-origin' });
    if (!response.ok) throw new Error('The custom view source is unavailable.');
    return (await response.json()).source;
  };
  context.customAsset = async artifactId => {
    let asset: CustomAsset;
    if (options.client) {
      if (!options.client.customAsset) throw new Error('Custom block assets are unavailable.');
      asset = await options.client.customAsset(artifactId);
    } else {
      const response = await fetch(scoped(`${endpoint}/custom-assets/${encodeURIComponent(artifactId)}`), { credentials: 'same-origin' });
      if (!response.ok) throw new Error('A custom view asset is unavailable.');
      asset = await response.json();
    }
    return `data:${asset.mime_type};base64,${asset.data}`;
  };
  // Fetched once per shown revision, only when a reader opens a chart's provenance.
  let artifacts: { id: string; value: Promise<Record<string, string>> } | null = null;
  context.sourceArtifacts = () => {
    if (artifacts?.id !== shownId) {
      const details: Promise<RichDetails | null> = options.client
        ? options.client.details?.() ?? Promise.resolve(null)
        // Scoped to the shown page so provenance never evaluates the whole document.
        : fetch(scoped(`${endpoint}/details`, activePage() ? { page: activePage()! } : {}), { credentials: 'same-origin' })
          .then(response => response.ok ? response.json() : null);
      artifacts = {
        id: shownId,
        value: details.then(value => Object.fromEntries((value?.data ?? [])
          .filter(entry => entry.artifact_id)
          .map(entry => [entry.name, entry.artifact_id as string]))),
      };
    }
    return artifacts.value;
  };
  context.saveDefaults = async (names) => {
    if (disposed || get(context.state).savingDefaults) return;
    const saved = Object.fromEntries(names.map(name => [name, get(context.state).result?.params[name]]));
    context.state.update(state => ({ ...state, savingDefaults: true }));
    try {
      const response = await fetch(scoped(`${endpoint}/defaults`), {
        method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ params: saved }),
      });
      if (!response.ok) throw new Error('Could not save defaults.');
      if (!disposed) context.state.update(state => ({ ...state, defaults: { ...state.defaults, ...saved } }));
    } catch {
      if (!disposed) context.state.update(state => ({ ...state, error: 'Could not save defaults.' }));
    } finally {
      if (!disposed) context.state.update(state => ({ ...state, savingDefaults: false }));
    }
  };
  function changed(event: DocumentChange) {
    if (disposed) return;
    if (event.action_runs_changed || event.unavailable) options.actionsChanged?.();
    const heads = JSON.stringify(event.heads);
    if (heads === previousHeads && !event.unavailable) return;
    previousHeads = heads;
    // Sources may have changed: every evaluated page revalidates before it is reused.
    for (const entry of pages.values()) entry.current = false;
    if (event.unavailable) endAccess('Source unavailable.');
    else void load(event.head_id ?? undefined);
  }
  let stop = () => {};
  if (options.client) {
    stop = options.client.watch(changed);
  } else if (options.embedded) {
    const viewId = crypto.randomUUID();
    if (context.watchDocument) stop = context.watchDocument(viewId, options.id, options.mode, changed, options.accessorConversationId);
    else context.state.update(state => ({ ...state, error: 'Live app connection unavailable.' }));
  } else {
    const events = new EventSource(scoped(`${endpoint}/events`));
    events.addEventListener('document_changed', event => changed(JSON.parse((event as MessageEvent).data)));
    events.addEventListener('expired', () => {
      changed({ head_id: null, heads: {}, unavailable: true });
    });
    stop = () => events.close();
  }
  void load();
  return () => {
    disposed = true; generation += 1; abort?.abort(); stop();
    context.change = () => {};
    context.refresh = undefined;
    context.showPage = undefined;
    context.customSource = undefined;
    context.customAsset = undefined;
    context.sourceArtifacts = undefined;
  };
}

function transientParam(definitions: Record<string, RichParameter>, name: string): boolean {
  const definition = definitions[name];
  return definition?.type === 'text' && definition.transient === true;
}

function pageIds(definition: unknown): string[] {
  const pages = (definition as { pages?: unknown } | null)?.pages;
  return Array.isArray(pages) ? pages.map(page => String((page as { id?: unknown }).id)) : [];
}
