<script lang="ts">
  import { getContext, onDestroy, onMount, tick } from 'svelte';
  import { get, writable } from 'svelte/store';
  import { blockTitle, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { connectCustomFrame, type CustomFrameConnection, type CustomFrameRun, type CustomFrameState } from '$lib/rich-custom/bridge';
  import {
    CUSTOM_FRAME_PATH, DEFAULT_FRAME_HEIGHT, MAX_FRAME_HEIGHT, MIN_FRAME_HEIGHT,
    actionInputsError, allowedLink, frameActionMetadata, offsetInstant, paramValueError,
  } from '$lib/rich-custom/protocol';
  import { loadCustomLibrary, type CustomLibrary } from '$lib/rich-custom/libraries';
  import { customFrameTheme } from '$lib/rich-custom/theme';
  import { getLiveContext, type LiveState } from '../live-data';
  import { ACTION_OVERLAY_TARGET, getActionsContext, type ActionDefinition, type ActionState } from '../actions';
  import { observeViewerTheme } from '../viewer-theme';
  import type { RichViewerContext } from '../viewer-context';
  import type CustomFallbackView from './CustomFallback.svelte';

  /** Agent HTML/CSS/JS in the opaque-origin frame, connected to declared data, params and actions. */
  export let block: RichBlock;
  export let mediaUrlFor: RichMediaUrlFor = () => '';
  // Passed in rather than read here, so this lazy chunk does not split the viewer context
  // module out of the chat's critical path.
  export let viewer: RichViewerContext | undefined = undefined;
  // The viewer's own fallback component: importing it here would split its media helpers out
  // of the chat's critical chunk.
  export let fallback: typeof CustomFallbackView;

  const live = getLiveContext();
  const liveState = live?.state ?? writable<LiveState>({ definitions: {}, params: {}, options: {}, invalid: [], result: null, error: '', loading: false });
  const actions = getActionsContext();
  const actionState = actions?.state ?? writable<ActionState>({
    definitions: {}, items: [], pending: [], canAct: false, canInspect: false, interactive: false, open: false, selected: null, error: '', agentName: null,
  });
  const overlayTarget = getContext<(() => HTMLElement | null) | undefined>(ACTION_OVERLAY_TARGET);
  const strings = (value: unknown) => Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];

  $: title = blockTitle(block) || 'Custom view';
  $: declaredParams = strings(block.params);
  $: declaredActions = strings(block.actions);
  $: declaredLinks = strings(block.links);
  $: aspectRatio = typeof block.aspect_ratio === 'string' ? block.aspect_ratio.replace(':', ' / ') : '';
  $: fill = block.fill === true;
  $: declaredHeight = typeof block.height === 'number' ? block.height : DEFAULT_FRAME_HEIGHT;

  let container: HTMLElement;
  let connection: CustomFrameConnection | null = null;
  let prepared: { source: string; libraries: string[]; assets: Record<string, string> } | null = null;
  let failure = '';
  let height = 0;
  let fillHeight = 0;
  let growth = { count: 0, since: 0 };
  let loads = 0;
  let stopTheme = () => {};
  let confirmation: { label: string; fields: { label: string; value: string }[]; resolve: (confirmed: boolean) => void } | null = null;
  let run: { label: string; status: CustomFrameRun['status']; runId: string | null; error: string } | null = null;
  let statusLine: HTMLElement;
  const running = new Set<string>();
  const followers = new Set<() => void>();
  const FAILED_RUN = new Set(['failed', 'cancelled', 'rejected', 'denied', 'error']);

  // Results evaluated for another revision than the one rendered (a share link's head
  // moved on) never reach this code: not their data, params, defaults or choices. The
  // viewer retires the rendered revision for good once it sees one (`superseded`, set by
  // RichDeliverable), so a remount cannot reopen it: the view keeps what its revision
  // last gave it, cannot set params or act, and a new revision gets a new frame.
  let ownData: Record<string, unknown> = {};
  let ownParams: Record<string, unknown> = {};
  const matches = (state: LiveState) => !viewer?.superseded.has(viewer.revision())
    && (!state.result || !viewer?.revision() || state.result.deliverable_id === viewer.revision());
  $: ownRevision = matches($liveState);
  $: ownResult = ownRevision ? $liveState.result : null;
  $: if (!ownRevision) settleConfirmation(false);

  function state(): CustomFrameState {
    const evaluated = typeof block.__data_status === 'string' ? block.__data_status : 'fresh';
    // A refresh keeps the shown result until the next one arrives; the view hears it is loading.
    const status = !ownRevision ? 'stale' : $liveState.loading && evaluated === 'fresh' ? 'loading' : evaluated;
    if (ownRevision) {
      ownParams = Object.fromEntries(declaredParams.map(name => [
        name, ownResult?.params[name] ?? $liveState.params[name] ?? $liveState.definitions[name]?.default ?? null,
      ]));
    }
    // Only an evaluated result replaces the data; while a reload is pending or failed the view
    // keeps the last values and learns the state from `status`, like the blocks around it.
    if (ownRevision && ['fresh', 'stale', 'empty'].includes(evaluated) && block.data !== undefined) {
      ownData = block.data && typeof block.data === 'object' && !Array.isArray(block.data)
        ? Object.fromEntries(Object.entries(block.data).filter(([name]) => !name.startsWith('__'))) : {};
    }
    return {
      data: ownData, params: ownParams, status,
      error: !ownRevision ? 'A newer version of this document is available. Reload to update this view.'
        : typeof block.__data_error === 'string' ? block.__data_error : null,
      can_act: ownRevision && declaredActions.length > 0 && $actionState.canAct,
    };
  }

  function resize(requested: number) {
    if (aspectRatio || fill) return;
    const next = Math.round(Math.min(MAX_FRAME_HEIGHT, Math.max(MIN_FRAME_HEIGHT, requested)));
    const now = performance.now();
    // A view sized in viewport units grows with every resize; stop following it.
    if (next > height) {
      growth = now - growth.since < 2000 ? { count: growth.count + 1, since: growth.since } : { count: 1, since: now };
      if (growth.count > 8) return;
    }
    height = next;
  }

  async function setParams(values: Record<string, unknown>) {
    if (!live) throw new Error('Parameters are unavailable in this view.');
    if (!matches(get(liveState))) throw new Error('A newer version of this document is available. Reload to update this view.');
    for (const [name, value] of Object.entries(values)) {
      if (!declaredParams.includes(name)) throw new Error(`Parameter ${name} is not declared for this view.`);
      const definition = $liveState.definitions[name];
      const options = definition?.type === 'enum'
        ? Array.isArray(definition.options) ? definition.options : $liveState.options[name] ?? []
        : null;
      const error = paramValueError(name, definition, value, options, viewer?.timezone() ?? 'UTC');
      if (error) throw new Error(error);
    }
    for (const [name, value] of Object.entries(values)) live.change(name, value);
  }

  function confirmRun(label: string, fields: { label: string; value: string }[]): Promise<boolean> {
    return new Promise(resolve => { confirmation = { label, fields, resolve }; });
  }

  const shown = (value: unknown) => typeof value === 'string' ? value : JSON.stringify(value);
  function settleConfirmation(confirmed: boolean) {
    confirmation?.resolve(confirmed);
    confirmation = null;
  }

  /** Every declared input with the value admission would use when the view leaves it out. */
  function defaults(name: string, definition: ActionDefinition): Record<string, unknown> {
    const bound = ownResult?.action_defaults?.[name] ?? {};
    return Object.fromEntries(Object.entries(definition.inputs ?? {}).flatMap(([key, input]) => {
      if (input.type === 'file') return [];
      if (input.type === 'datetime' && input.default === 'now') return [[key, new Date().toISOString()]];
      const value = 'default' in input ? input.default : undefined;
      if (value && typeof value === 'object' && 'bind' in value) return [[key, Object.hasOwn(bound, key) ? bound[key] : null]];
      if (value !== undefined && value !== null) return [[key, value]];
      if (input.type === 'enum') {
        // As in evaluation: a single choice falls back to the first available one.
        const evaluated = ownResult?.action_options ?? {};
        const choices = Array.isArray(input.options) ? input.options
          : Object.hasOwn(evaluated, name) && Object.hasOwn(evaluated[name], key) ? evaluated[name][key] : [];
        return [[key, input.multiple ? [] : choices[0] ?? null]];
      }
      return [[key, input.type === 'boolean' ? false : input.type === 'text' ? '' : null]];
    }));
  }

  async function runAction(name: string, inputs: Record<string, unknown>, activated: boolean,
    progress: (run: CustomFrameRun) => void): Promise<CustomFrameRun> {
    if (!declaredActions.includes(name)) throw new Error(`Action ${name} is not declared for this view.`);
    const runtime = actions?.runtime;
    const current = get(actionState);
    if (!runtime || !current.canAct || !matches(get(liveState))) throw new Error('Running actions is not permitted for this view.');
    const definition = current.definitions[name];
    const error = actionInputsError(name, definition, inputs, ownResult?.action_options?.[name] ?? {}, viewer?.timezone() ?? 'UTC');
    if (error) throw new Error(error);
    // As with the action form, a person starts every run; the frame cannot run actions on its own.
    if (!activated) throw new Error('Start actions from a click or key press inside the view.');
    // Consume the gesture before any other frame message is handled: the next run
    // needs another click inside the view. Focus lands on the run status.
    statusLine.focus({ preventScroll: true });
    if (confirmation) throw new Error('Another action is waiting for confirmation.');
    if (running.has(name)) throw new Error('This action is already running.');
    if (!ownRevision || $liveState.loading || $liveState.error || $liveState.invalid.length) throw new Error('Data is unavailable. Refresh and try again.');
    running.add(name);
    try {
      // The view draws its own controls, so the viewer asks the reader for every run,
      // showing exactly what will be submitted: every input and the params as the server
      // evaluated them (date presets as absolute ranges). Nothing is recomputed afterwards.
      // Only a result whose parameter evaluation succeeded resolved what admission will use. Its
      // evidence: the evaluator computes defaults for every param and choices and bound defaults
      // for every action, which degraded results never carry (rich_data.py). Each date range
      // must then be two absolute instants. Names are author-chosen, so only own entries count
      // (`constructor` is a valid name).
      const params = ownResult?.params ?? {};
      if (!ownResult || !Object.hasOwn(ownResult.action_options ?? {}, name) || !Object.hasOwn(ownResult.action_defaults ?? {}, name)
        || Object.entries($liveState.definitions).some(([key, parameter]) => !Object.hasOwn(params, key)
          || !Object.hasOwn(ownResult.default_params ?? {}, key)
          || (parameter.type === 'date_range' && !(Array.isArray(params[key]) && params[key].every(offsetInstant))))) {
        throw new Error('Data is unavailable. Refresh and try again.');
      }
      const values = { ...defaults(name, definition), ...inputs };
      for (const [key, input] of Object.entries(definition.inputs ?? {})) {
        // A preset default would resolve only at admission; the view must give the range.
        if (input.type === 'date_range' && !Array.isArray(values[key])) throw new Error(`Input ${key} needs an absolute date range from the view.`);
        // Admission would pick a choice the reader never saw.
        if (input.type === 'enum' && !input.multiple && (values[key] === null || values[key] === undefined)) {
          throw new Error(`Input ${key} has no choice to confirm.`);
        }
      }
      const owner = connection;
      // The author may make an action one-click for this view: then the click inside the
      // view is the person's consent, and admission joins or skips identical requests.
      if (definition.confirm_in_view !== false) {
        const confirmed = JSON.stringify([definition, $liveState.params, params]);
        const fields = [
          ...Object.entries(values).map(([key, value]) => ({
            label: (definition.inputs?.[key] as { label?: string | null } | undefined)?.label || key, value: shown(value),
          })),
          ...Object.entries(params).map(([key, value]) => ({ label: `Filter: ${key}`, value: shown(value ?? null) })),
        ];
        if (!(await confirmRun(definition.label, fields))) throw new Error('The run was cancelled.');
        if (connection !== owner || !get(actionState).canAct || !matches(get(liveState))) {
          throw new Error('Running actions is not permitted for this view.');
        }
        const after = get(liveState);
        if (JSON.stringify([get(actionState).definitions[name], after.params, after.result?.params]) !== confirmed) {
          throw new Error('The document changed while the confirmation was open.');
        }
      }
      const chat = typeof definition.chat === 'string';
      const pendingId = chat ? undefined : runtime.begin(name, {}, values);
      run = { label: definition.label, status: 'submitted', runId: null, error: '' };
      let admitted;
      try {
        admitted = await runtime.run(name, values, params, crypto.randomUUID(), pendingId);
      } catch (caught) {
        if (pendingId) runtime.discard(pendingId);
        run = { ...run, status: 'failed', error: caught instanceof Error ? caught.message : 'Could not run the action.' };
        // Server diagnostics stay in the viewer; the view learns only that admission failed.
        throw new Error('The action could not start. See the status below the view.');
      }
      const joined = admitted.joined ?? undefined;
      const ended = admitted.status === 'completed' ? 'completed' : FAILED_RUN.has(admitted.status) ? 'failed' : null;
      if (joined && ended) {
        // An earlier identical run answered the request; the reply carries its outcome.
        const own = admitted.error_source === 'document' ? admitted.error : null;
        run = { label: definition.label, status: ended, runId: admitted.run_id, error: ended === 'failed' ? admitted.error || 'The run did not complete.' : '' };
        return { status: ended, run_id: admitted.run_id, error: ended === 'failed' ? own || 'The run did not complete.' : null, joined };
      }
      const started: CustomFrameRun = { status: 'running', run_id: admitted.run_id, error: null, ...(joined ? { joined } : {}) };
      run = { label: definition.label, status: started.status, runId: admitted.run_id, error: '' };
      if (connection === owner) followRun(admitted.run_id, definition.label, progress);
      return started;
    } finally {
      running.delete(name);
    }
  }

  /**
   * Follow one admitted run by its ID in the run list until it ends, for workflow and chat
   * actions alike. The data refresh after a completed run is reported through `status`.
   */
  function followRun(runId: string, label: string, progress: (run: CustomFrameRun) => void) {
    // The runtime already polls while its own pending row for this run is running.
    const poll = setInterval(() => {
      if (!get(actionState).pending.some(item => item.runId === runId && item.phase === 'running')) void actions?.runtime?.reload();
    }, 1500);
    let stop = () => {};
    const end = () => { clearInterval(poll); queueMicrotask(() => stop()); followers.delete(end); };
    followers.add(end);
    stop = actionState.subscribe(value => {
      const item = value.items.find(entry => entry.run_id === runId);
      const status = item?.status === 'completed' ? 'completed' : item && FAILED_RUN.has(item.status) ? 'failed' : null;
      if (!status) return;
      if (run?.runId === runId) run = { label, status, runId, error: status === 'failed' ? item?.error || 'The run did not complete.' : '' };
      // The view gets the document's own error() text, never a server diagnostic.
      const own = item?.error_source === 'document' ? item.error : null;
      progress({ status, run_id: runId, error: status === 'failed' ? own || 'The run did not complete.' : null });
      end();
    });
  }

  /**
   * Open a link the block declared, in a new tab without opener or referrer. Like a link
   * block's: the author chose the hosts, a person's click inside the view opens each one.
   */
  function openLink(url: string, activated: boolean) {
    const href = allowedLink(url, declaredLinks);
    if (!href) throw new Error('This link is not declared for this view.');
    if (!activated) throw new Error('Open links from a click or key press inside the view.');
    // One gesture opens at most one tab: the next link needs another click inside the view.
    statusLine.focus({ preventScroll: true });
    // noopener makes window.open return null even when it opened the tab.
    window.open(href, '_blank', 'noopener,noreferrer');
  }

  function measureFill() {
    if (!fill || !container) return;
    const scope = container.closest('.rich-full, .rich-deliverable');
    const bar = scope?.querySelector<HTMLElement>('.rich-page-navigation');
    const stickyBottom = bar ? (parseFloat(getComputedStyle(bar).top) || 0) + bar.offsetHeight : 0;
    fillHeight = Math.max(360, Math.round((window.visualViewport?.height ?? window.innerHeight) - stickyBottom - 24));
  }

  const LEFT = 'The view tried to leave the document and was closed.';

  function bridge(node: HTMLIFrameElement) {
    loads = 0;
    connection = connectCustomFrame(node, {
      source: prepared!.source, libraries: prepared!.libraries, assets: prepared!.assets,
      // The document's own declarations: the action runtime is configured lazily and may not be yet.
      actions: frameActionMetadata(declaredActions, viewer?.actions() ?? $actionState.definitions, ownResult?.action_options ?? {}),
      state, theme: () => customFrameTheme(container), resize, setParams, runAction, openLink,
      error: () => {}, navigated: () => close(LEFT),
    });
    // The shell loads once and the block cannot navigate it; a second load is not ours.
    const loaded = () => { if (++loads > 1) close(LEFT); };
    node.addEventListener('load', loaded);
    stopTheme = observeViewerTheme(container, () => connection?.theme());
    return { destroy() { node.removeEventListener('load', loaded); } };
  }

  function close(message: string) {
    for (const end of [...followers]) end();
    connection?.dispose();
    connection = null;
    prepared = null;
    failure = message;
    settleConfirmation(false);
  }

  function push(..._dependencies: unknown[]) { connection?.update(); }
  $: push(connection, block, $liveState, $actionState);

  let mounted = false, requested = false, cancelled = false;
  $: declaredAssets = block.assets && typeof block.assets === 'object' && !Array.isArray(block.assets)
    ? Object.entries(block.assets as Record<string, unknown>).filter((entry): entry is [string, string] => typeof entry[1] === 'string')
    : [];
  // An artifact source or asset loads through the live data endpoint, which starts after the viewer mounts.
  $: if (mounted && !requested && ((typeof block.source === 'string' && !declaredAssets.length) || ($liveState && live?.customSource))) {
    requested = true;
    void prepare();
  }
  async function prepare() {
    try {
      const source = typeof block.source === 'string' ? block.source
        : typeof block.source_artifact === 'string' && live?.customSource ? await live.customSource(block.source_artifact)
          : null;
      if (source === null) throw new Error('The custom view source is unavailable.');
      const [libraries, assets] = await Promise.all([
        Promise.all(strings(block.libraries).map(name => loadCustomLibrary(name as CustomLibrary))),
        Promise.all(declaredAssets.map(async ([name, artifactId]) => {
          if (!live?.customAsset) throw new Error('A custom view asset is unavailable.');
          return [name, await live.customAsset(artifactId)] as const;
        })),
      ]);
      if (cancelled) return;
      prepared = { source, libraries, assets: Object.fromEntries(assets) };
      await tick();
    } catch (caught) {
      if (!cancelled) failure = caught instanceof Error ? caught.message : 'The custom view could not be loaded.';
    }
  }

  onMount(() => {
    if (viewer?.exportMode) return;
    height = declaredHeight;
    measureFill();
    window.addEventListener('resize', measureFill);
    mounted = true;
    const unavailable = setTimeout(() => { if (!requested) failure = 'The custom view source is unavailable.'; }, 15_000);
    return () => { cancelled = true; clearTimeout(unavailable); window.removeEventListener('resize', measureFill); };
  });

  onDestroy(() => {
    for (const end of [...followers]) end();
    connection?.dispose();
    // A run admitted after this point finds no connection and starts no follower.
    connection = null;
    stopTheme();
    confirmation?.resolve(false);
  });
</script>

{#if viewer?.exportMode || failure}
  <svelte:component this={fallback} {block} {mediaUrlFor} notice={failure} />
{:else}
  <section class="rich-custom" data-rich-block-type="custom" data-custom-state={prepared ? 'live' : 'loading'}
    bind:this={container}>
    <div class="frame" class:fill style:aspect-ratio={aspectRatio || undefined}
      style:height={aspectRatio ? undefined : `${fill ? fillHeight : height}px`}>
      {#if prepared}
        <iframe use:bridge src={CUSTOM_FRAME_PATH} {title} sandbox="allow-scripts" referrerpolicy="no-referrer"
          allow="" data-testid="rich-custom-frame"></iframe>
      {:else}
        <p class="note" role="status">Loading {title}…</p>
      {/if}
    </div>
    <p class="run" role="status" tabindex="-1" data-run-status={run?.status} bind:this={statusLine}>{#if run}<span>{run.label} · {run.status === 'failed' ? `Failed: ${run.error}` : run.status === 'completed' ? 'Done' : run.status === 'submitted' && !run.runId ? 'Starting…' : 'Running…'}</span>{#if run.runId}<Button variant="link" size="inline" onclick={() => actions?.runtime?.open(true, run?.runId ?? null)}>View run</Button>{/if}{/if}</p>
  </section>
{/if}

{#if confirmation}
  <BlockingDialog label="Confirm action" portalTarget={overlayTarget?.() ?? undefined} onClose={() => settleConfirmation(false)}>
    {#snippet header()}<h2 class="text-lg font-semibold">Run {confirmation?.label}?</h2>{/snippet}
    {#snippet children()}
      <p class="text-sm text-secondary">{title} asks to run this action.</p>
      {#if confirmation?.fields.length}
        <dl class="mt-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
          {#each confirmation.fields as field}<dt class="text-secondary">{field.label}</dt><dd class="whitespace-pre-wrap break-words font-medium tabular-nums">{field.value}</dd>{/each}
        </dl>
      {/if}
    {/snippet}
    {#snippet footer()}
      <Button variant="secondary" onclick={() => settleConfirmation(false)}>Cancel</Button>
      <Button onclick={() => settleConfirmation(true)}>Confirm and run</Button>
    {/snippet}
  </BlockingDialog>
{/if}

<style>
  .rich-custom { display: flex; flex-direction: column; min-width: 0; max-width: 100%; }
  .frame { position: relative; width: 100%; min-width: 0; overflow: hidden; border-radius: var(--rich-radius-md, .5rem); }
  /* Must equal the scheme the frame shell pins on its root (`light`, cognis/rendering/custom_frame.py).
     A browser paints an opaque canvas behind an iframe whose scheme differs from its document's, and
     `normal` resolves from the host page's color-scheme meta and the OS, which differ per client. */
  iframe { display: block; width: 100%; height: 100%; border: 0; background: transparent; color-scheme: light; }
  .note { margin: 0; padding: var(--rich-space-3, .75rem); color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); }
  .run { display: flex; flex-wrap: wrap; align-items: center; gap: var(--rich-space-2, .5rem); margin: 0;
    color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); }
  .run:not(:empty) { margin-top: var(--rich-space-2, .5rem); }
  .run:focus:not(:focus-visible) { outline: none; }
  .run[data-run-status='failed'] { color: var(--rich-tone-danger-fg); }
</style>
