<script lang="ts">
  import '$lib/theme/primitives.css';
  import Button from '$lib/components/ui/Button.svelte';
  import ActionInputField from './ActionInputField.svelte';
  import Play from 'lucide-svelte/icons/play';
  import MessageSquare from 'lucide-svelte/icons/message-square';
  import ActionConversationLink from './ActionConversationLink.svelte';
  import Check from 'lucide-svelte/icons/check';
  import Star from 'lucide-svelte/icons/star';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Sheet from '$lib/components/ui/Sheet.svelte';
  import Card from '$lib/components/ui/Card.svelte';
  import { anchoredMenu } from '$lib/actions/anchored-menu';
  import { isCompactViewport } from '$lib/stores/viewport';
  import StatusBadge from '$lib/components/ui/StatusBadge.svelte';
  import { statusPresentation } from '$lib/status';
  import { getContext, tick, type ComponentType } from 'svelte';
  import {
    ACTION_OVERLAY_TARGET, ACTIVE_PENDING_PHASES, actionInputFilled, actionInputLabel, chatActionSubtitle, getActionsContext,
    unmetRequireAny,
  } from './actions';
  import { getLiveContext } from './live-data';
  import ActionFilePicker from './ActionFilePicker.svelte';
  import type { ActionFileRef, ActionInput, ImageCropPrefill } from './actions';
  import { getRichViewerContext } from './viewer-context';
  import { richMediaDisplayUrl } from '$lib/rich-deliverable';
  import { cropRegion, type Crop } from './image-crop';

  export let name: string;
  export let fixedInputs: Record<string, unknown> = {};
  export let rowLabel = '';
  export let compact = false;
  export let iconOnly = false;
  export let rowValues: Record<string, unknown> = {};
  /** Row-action trigger overrides; the form keeps the action's own label. */
  export let icon: ComponentType | undefined = undefined;
  export let triggerLabel = '';
  /** A launcher button opens the form in a dialog (desktop) or sheet (phone). */
  export let launcher = false;
  /** A launcher whose form opens on mount without a trigger button (map add and move). */
  export let autoOpen = false;
  /** Called once an auto-opened form closes, with the admitted run's ID or '' when nothing ran. */
  export let onclose: ((runId: string) => void) | undefined = undefined;
  const actions = getActionsContext();
  const overlayTarget = getContext<(() => HTMLElement | null) | undefined>(ACTION_OVERLAY_TARGET);
  const state = actions?.state;
  const liveContext = getLiveContext();
  const live = liveContext?.state;
  const viewer = getRichViewerContext();
  let values: Record<string, unknown> = {};
  let form: HTMLFormElement;
  let declaration = '', requestKey = '', error = '', resultId = '', pendingId = '';
  let busy = false, confirming = false;
  let files: Record<string, File[]> = {};
  let uploaded: Record<string, ActionFileRef[]> = {};
  let progress: number | null = null;
  let expanded = autoOpen;
  let launcherWrap: HTMLElement | undefined;
  let menu: HTMLDetailsElement;
  let advancedOpen = false;
  let advancedSection: HTMLDetailsElement | undefined;
  // Inputs the person edited; later data refreshes never replace their values.
  let touched = new Set<string>();
  $: definition = $state?.definitions[name];
  $: isChat = typeof definition?.chat === 'string';
  $: subtitle = isChat ? chatActionSubtitle($state?.agentName ?? null) : '';
  $: triggerIcon = icon ?? (isChat ? MessageSquare
    : Object.values(definition?.inputs ?? {}).some(input => input.type === 'number' && input.display === 'stars') ? Star : Play);
  $: hasFileInput = Object.values(definition?.inputs ?? {}).some(input => input.type === 'file');
  // An image_crop input edits the photo its row action mapped it to; without one there is nothing to crop.
  $: cropImages = Object.fromEntries(Object.entries(definition?.inputs ?? {}).flatMap(([key, input]) => {
    const prefill = input.type === 'image_crop' ? rowValues[key] as ImageCropPrefill | undefined : undefined;
    const src = prefill?.image ? viewer?.mediaUrl(`media_${prefill.image.slice(4)}`) ?? '' : '';
    return src ? [[key, richMediaDisplayUrl(src, 1280)]] : [];
  })) as Record<string, string>;
  // The photo each crop was chosen on: a crop is dropped once its photo is no longer the one shown.
  let cropShown: Record<string, string> = {};
  $: clearStaleCrops(cropImages);
  function clearStaleCrops(images: Record<string, string>) {
    const stale = Object.keys(cropShown).filter(key => cropShown[key] !== images[key]);
    if (!stale.length) return;
    cropShown = Object.fromEntries(Object.entries(cropShown).filter(([key]) => !stale.includes(key)));
    values = { ...values, ...Object.fromEntries(stale.map(key => [key, null])) };
  }
  $: hasExtraInputs = Object.keys(definition?.inputs ?? {}).some(key => !Object.hasOwn(fixedInputs, key));
  $: triggerText = triggerLabel || definition?.label || '';
  $: formLabel = rowLabel ? `${triggerText} · ${rowLabel}` : triggerText;
  $: visibleInputs = Object.entries(definition?.inputs ?? {}).filter(([key]) => !Object.hasOwn(fixedInputs, key));
  $: basicInputs = visibleInputs.filter(([, input]) => !input.advanced);
  $: advancedInputs = visibleInputs.filter(([, input]) => input.advanced);
  $: boundDefaults = $live?.result?.action_defaults?.[name];
  $: if ($live?.result) applyBoundDefaults(boundDefaults ?? {});
  $: result = $state?.items.find(run => run.run_id === resultId);
  $: mine = $state?.pending.find(item => item.id === pendingId);
  $: working = !!mine && ACTIVE_PENDING_PHASES.includes(mine.phase);
  $: runFailed = ['failed', 'cancelled', 'rejected', 'denied', 'error'].includes(result?.status ?? '') || mine?.phase === 'failed';
  // Chat actions answer in their own conversation and never wait for data; the rest are done once the
  // saved value is shown, so a completed run whose data is still loading stays in progress.
  $: runActive = busy || working
    || (!!resultId && !runFailed && !(result?.status === 'completed' && (!mine || mine.phase === 'saved')));
  $: runStatus = !resultId ? null : runFailed ? statusPresentation('failed')
    : runActive ? statusPresentation('running') : { ...statusPresentation('completed'), label: 'Done' };
  $: statusText = runStatus?.label ?? (busy ? 'Starting…' : '');
  $: failure = error || (mine?.phase === 'failed' ? mine.error : '');
  $: if (autoOpen && !expanded) onclose?.(resultId);
  $: {
    const next = JSON.stringify([name, definition, fixedInputs]);
    if (next !== declaration) {
      declaration = next;
      values = initialValues();
      files = {}; uploaded = {}; touched = new Set(); advancedOpen = false;
      requestKey = ''; error = ''; resultId = ''; confirming = false;
    }
  }
  $: dataUnavailable = Boolean($live?.error || $live?.loading || $live?.invalid.length
    || Object.values($live?.result?.blocks ?? {}).some(block => !['fresh', 'empty'].includes(block.status)));
  $: invalidFixedInput = Object.values(fixedInputs).some(value =>
    typeof value !== 'string' && !(typeof value === 'number' && Number.isFinite(value)));
  $: disabled = busy || !$state?.canAct || !definition || dataUnavailable || invalidFixedInput;
  function initialDefault(key: string, input: ActionInput) {
    if (input.type === 'datetime' && input.default === 'now') return new Date().toISOString();
    if (!('default' in input)) return undefined;
    const value = input.default;
    // A bound default prefills only after the server evaluated it successfully.
    return value && typeof value === 'object' && 'bind' in value ? boundDefaults?.[key] : value;
  }
  function initialValues() {
    return {
      ...Object.fromEntries(Object.entries(definition?.inputs ?? {}).map(([key, input]) => [
        // A crop exists only once the editor showed it on a loaded photo; the row's crop only seeds it.
        key, input.type === 'image_crop' ? null
          : input.type !== 'file' && Object.hasOwn(rowValues, key) ? rowValues[key]
          : initialDefault(key, input)
            ?? (input.type === 'boolean' ? false : input.type === 'number' ? null : ''),
      ])),
      ...fixedInputs,
    };
  }
  // Untouched bound fields follow each evaluation; a binding that no longer
  // evaluates clears its field instead of keeping a stale prefill.
  function applyBoundDefaults(defaults: Record<string, unknown>) {
    let next = values;
    for (const [key, input] of Object.entries(definition?.inputs ?? {})) {
      if (!('default' in input) || !input.default || typeof input.default !== 'object' || !('bind' in input.default)) continue;
      if (touched.has(key) || Object.hasOwn(fixedInputs, key) || Object.hasOwn(rowValues, key)) continue;
      const value = defaults[key] ?? (input.type === 'number' ? null : '');
      if (next[key] !== value) next = { ...next, [key]: value };
    }
    if (next !== values) values = next;
  }
  function prepareOpen() {
    // Reopening during an active run keeps it, so its status and duplicate guard survive.
    if (busy || runActive) return;
    const next = initialValues();
    if (JSON.stringify(next) !== JSON.stringify(values)) {
      values = next; requestKey = ''; uploaded = {}; files = {}; touched = new Set();
      resultId = ''; error = ''; confirming = false;
    }
  }
  function closeMenu(event: KeyboardEvent) {
    if (event.key !== 'Escape' || !expanded || confirming) return;
    event.preventDefault(); event.stopPropagation();
    expanded = false;
    menu?.querySelector('summary')?.focus();
  }
  function outsideMenu(event: PointerEvent) {
    if (menu?.open && event.target instanceof Node && !menu.contains(event.target)) expanded = false;
  }
  function change(key: string, value: unknown) {
    values = { ...values, [key]: value }; requestKey = ''; resultId = ''; confirming = false;
    uploaded = {}; touched = new Set(touched).add(key);
    if (error && !unmetRequireAny(definition!, currentValues())) error = '';
  }
  function currentValues(): Record<string, unknown> {
    return { ...values, ...Object.fromEntries(Object.entries(files).map(([key, selected]) => [key, selected])) };
  }
  async function validate(): Promise<boolean> {
    if (!form.checkValidity()) {
      // Reveal a collapsed field before the browser points at it.
      if (advancedSection?.querySelector(':invalid')) { advancedOpen = true; await tick(); }
      form.reportValidity();
      return false;
    }
    const uncropped = Object.entries(definition!.inputs ?? {}).find(([key, input]) =>
      input.type === 'image_crop' && input.required !== false && !cropRegion(values[key]));
    if (uncropped) {
      error = `${actionInputLabel(uncropped[0], uncropped[1])} needs a photo to crop.`;
      return false;
    }
    const missing = unmetRequireAny(definition!, currentValues());
    if (missing) {
      error = missing;
      if (definition!.require_any?.some(group => group.some(key => definition!.inputs?.[key]?.advanced))) advancedOpen = true;
      return false;
    }
    return true;
  }
  function cancelConfirmation() {
    confirming = false;
    if (menu) expanded = true;
  }
  async function submit(confirmed = false) {
    // Enter in an input reaches here too, so an active run blocks a second one like the disabled button.
    if (disabled || runActive || !actions || !definition || !(await validate())) return;
    if (definition.confirm && !confirmed) { confirming = true; return; }
    // A finished run is never replayed: submitting again starts a new run.
    if (resultId) { resultId = ''; requestKey = ''; uploaded = {}; }
    busy = true; error = ''; requestKey ||= crypto.randomUUID();
    if (!isChat) pendingId = actions.runtime!.begin(name, fixedInputs, values);
    try {
      const inputs = { ...values };
      for (const [key, input] of Object.entries(definition.inputs ?? {})) {
        // An empty optional number reaches the workflow as null, never as zero.
        if (input.type === 'number' && !actionInputFilled(inputs[key])) inputs[key] = null;
        if (input.type !== 'file') continue;
        if (!files[key]?.length) {
          if (input.required === false) { inputs[key] = []; continue; }
          throw new Error(`Choose a file for ${actionInputLabel(key, input)}.`);
        }
        uploaded[key] ??= [];
        for (let index = uploaded[key].length; index < files[key].length; index++) {
          progress = 0;
          uploaded[key].push(await actions.runtime!.upload(name, key, requestKey, index, files[key][index], value => progress = value));
        }
        inputs[key] = uploaded[key].map(file => file.artifact_id);
      }
      progress = null;
      const result = await actions.runtime!.run(name, inputs, $live?.params ?? {}, requestKey, isChat ? undefined : pendingId);
      resultId = result.run_id; confirming = false;
      // The launcher's badge reports the admitted run; the form is done.
      if (launcher) expanded = false;
    } catch (value) {
      actions.runtime?.discard(pendingId); pendingId = '';
      error = value instanceof Error ? value.message : 'Could not run action.';
      if (value && typeof value === 'object' && 'details' in value && value.details
        && typeof value.details === 'object' && 'latest_deliverable_id' in value.details) {
        error += ` Latest revision: ${String(value.details.latest_deliverable_id)}.`;
      }
      if (value && typeof value === 'object' && 'retryAfter' in value && value.retryAfter) error += ` Retry after ${value.retryAfter} seconds.`;
    } finally { busy = false; progress = null; }
  }
  function inputKeydown(event: KeyboardEvent) {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      void submit();
    }
  }
</script>

<svelte:window on:pointerdown={outsideMenu} />

{#if definition && $state?.interactive && (!hasFileInput || $state.canAct)}
  {#snippet actionForm(inSheet = false)}
  <form bind:this={form} class="rich-action-form" class:direct-row-action={compact && !hasExtraInputs} class:mt-3={!compact} on:submit|preventDefault={() => submit()} aria-label={formLabel}>
    {#if subtitle && !compact}<p class="action-chat-subtitle text-xs text-muted">{subtitle}</p>{/if}
    {#if definition.description && !compact}<p class="text-sm text-secondary">{definition.description}</p>{/if}
    {#each basicInputs as [key, input] (key)}{@render actionInput(key, input)}{/each}
    {#if advancedInputs.length}
      <details class="action-advanced" bind:this={advancedSection} bind:open={advancedOpen}>
        <summary>More options</summary>
        <div class="action-advanced-fields">
          {#each advancedInputs as [key, input] (key)}{@render actionInput(key, input)}{/each}
        </div>
      </details>
    {/if}
    {#if progress !== null}<label class="text-sm flex flex-col gap-1">Uploading… {Math.round(progress * 100)}%<progress max="1" value={progress}></progress></label>{/if}
    {#if !inSheet}{@render actionSubmit()}{/if}
    {#if failure}<p class="text-sm text-danger" role="alert">{failure}</p>
      {#if mine?.phase === 'failed' && liveContext?.refresh}<Button variant="secondary" size="sm" onclick={() => liveContext?.refresh?.()}>Refresh</Button>{/if}
    {:else if !compact || hasExtraInputs}
    {#if invalidFixedInput}<p class="text-sm text-muted">This row has no valid action key.</p>
    {:else if dataUnavailable}
      <p class="text-sm text-muted" role="status">{$live?.loading ? 'Loading data…' : $live?.invalid.length ? 'Check the selected filters before running.' : 'Data is unavailable. Refresh to try again.'}</p>
      {#if !$live?.loading && !$live?.invalid.length && liveContext?.refresh}
        <Button variant="secondary" size="sm" onclick={() => liveContext?.refresh?.()}>Refresh</Button>
      {/if}
    {:else if !$state?.canAct}<p class="text-sm text-muted">Running actions is not permitted for this view.</p>{/if}{/if}
  </form>
  {/snippet}
  {#snippet actionInput(key: string, input: ActionInput)}
    {@const label = actionInputLabel(key, input)}
    {#if input.type === 'image_crop'}
      {#if cropImages[key]}
        <!-- A new photo gets a new editor, which hands over a crop only once that photo loaded. -->
        {#key cropImages[key]}
        {#await import('./ImageCropEditor.svelte') then editor}
          <editor.default {label} description={input.description ?? ''} src={cropImages[key]} value={cropRegion(values[key])}
            seed={(rowValues[key] as ImageCropPrefill | undefined)?.crop ?? null}
            disabled={busy || !$state?.canAct} onchange={(crop: Crop) => change(key, crop)}
            oninit={(crop: Crop) => { cropShown = { ...cropShown, [key]: cropImages[key] }; values = { ...values, [key]: crop }; }}
            onerror={() => { cropShown = Object.fromEntries(Object.entries(cropShown).filter(([shown]) => shown !== key)); values = { ...values, [key]: null }; }} />
        {/await}
        {/key}
      {:else}
        <p class="text-sm text-muted">{label}: there is no photo to crop.</p>
      {/if}
    {:else if input.type === 'file'}
      <ActionFilePicker {label} description={input.description ?? ''} {input} disabled={busy || !$state?.canAct}
        onchange={selected => { change(key, []); files = { ...files, [key]: selected }; }} />
    {:else}
      <ActionInputField {label} description={input.description ?? ''} {input} value={values[key]} disabled={busy || !$state?.canAct}
        choices={$live?.result?.action_options?.[name]?.[key] ?? (input.type === 'enum' && Array.isArray(input.options) ? input.options : [])}
        onkeydown={inputKeydown} onchange={value => change(key, value)} />
    {/if}
  {/snippet}
  {#snippet actionSubmit()}
    <div class="flex flex-wrap items-center gap-2">
      <Button class={compact && !hasExtraInputs ? `row-action-submit gap-1.5${iconOnly ? ' row-action-icon' : ''}` : 'gap-1.5'} variant="primary" size={compact && !hasExtraInputs ? 'inline' : 'sm'}
        aria-label={compact && !hasExtraInputs && iconOnly ? formLabel : undefined}
        title={compact && !hasExtraInputs ? subtitle || undefined : undefined}
        aria-haspopup={definition.confirm ? 'dialog' : undefined}
        aria-busy={runActive}
        disabled={disabled || runActive}
        onclick={() => void submit()}>
        {#if resultId && !runActive && !runFailed && compact && !hasExtraInputs}<Check size={16} aria-hidden="true" />{:else}<svelte:component this={triggerIcon} size={16} aria-hidden="true" />{/if}
        <span class:sr-only={compact && !hasExtraInputs && iconOnly}>{busy ? 'Starting…' : compact && !hasExtraInputs ? triggerText : definition.label}</span>
      </Button>
      {#if compact && !hasExtraInputs}<span role="status" class="sr-only">{statusText}</span>
      {:else}
      {@render runBadge()}
      {/if}
    </div>
  {/snippet}
  {#snippet runBadge()}
    <!-- The disabled button is the only progress indicator; the badge reports and opens the run. -->
    <span role="status">{#if runStatus}<Button class="action-run-status" variant="ghost" size="inline" aria-haspopup="dialog"
      aria-label={`${runStatus.label} · View run`} onclick={() => actions?.runtime?.open(true, resultId)}><StatusBadge status="" presentation={runStatus} /></Button>{/if}</span>
    {#if result?.conversation_id}<ActionConversationLink conversationId={result.conversation_id} />{/if}
  {/snippet}
  {#snippet formHeader()}
    <div class="flex items-center justify-between gap-3">
      <h2 class="text-lg font-semibold">{definition.label}</h2>
      <Button variant="ghost" size="sm" onclick={() => expanded = false}>Close</Button>
    </div>
  {/snippet}
  {#if launcher}
    {#if !autoOpen}
    <span class="action-launcher" bind:this={launcherWrap}>
      <Button class="gap-1.5" variant="secondary" size="sm" aria-haspopup="dialog" disabled={runActive}
        title={subtitle || undefined} onclick={() => { prepareOpen(); expanded = true; }}>
        <svelte:component this={triggerIcon} size={16} aria-hidden="true" /><span>{triggerText}</span>
      </Button>
      {@render runBadge()}
    </span>
    {/if}
    {#if expanded && $isCompactViewport}
      <Sheet open label={definition.label} portalTarget={overlayTarget?.() ?? undefined} onClose={() => expanded = false}>
        {#snippet header()}{@render formHeader()}{/snippet}
        {#snippet children()}{@render actionForm(true)}{/snippet}
        {#snippet footer()}{@render actionSubmit()}{/snippet}
      </Sheet>
    {:else if expanded}
      <BlockingDialog label={definition.label} portalTarget={overlayTarget?.() ?? undefined} returnFocus={launcherWrap?.querySelector('button') ?? undefined}
        onClose={() => expanded = false}>
        {#snippet header()}{@render formHeader()}{/snippet}
        {#snippet children()}{@render actionForm(true)}{/snippet}
        {#snippet footer()}{@render actionSubmit()}{/snippet}
      </BlockingDialog>
    {/if}
  {:else if compact && hasExtraInputs}
    {#if $isCompactViewport}
      <Button class={`row-action-trigger${iconOnly ? ' row-action-icon' : ''}`} variant={iconOnly ? 'ghost' : 'link'} size={iconOnly ? 'icon' : 'inline'} aria-label={formLabel} aria-haspopup="dialog"
        title={subtitle ? `${formLabel} · ${subtitle}` : formLabel}
        onclick={() => { prepareOpen(); expanded = true; }}>{#if iconOnly}<svelte:component this={triggerIcon} size={16} aria-hidden="true" />{/if}<span class:sr-only={iconOnly}>{triggerText}</span></Button>
      <Sheet open={expanded} label={formLabel} portalTarget={overlayTarget?.() ?? undefined} onClose={() => expanded = false}>
        {#snippet header()}{@render formHeader()}{/snippet}
        {#snippet children()}{@render actionForm(true)}{/snippet}
        {#snippet footer()}{@render actionSubmit()}{/snippet}
      </Sheet>
    {:else}
      <details class="row-action-menu" bind:this={menu} bind:open={expanded}>
        <summary class:row-action-icon={iconOnly} aria-label={formLabel} title={subtitle ? `${formLabel} · ${subtitle}` : formLabel} aria-haspopup="dialog" on:keydown={closeMenu} on:click={prepareOpen}>{#if iconOnly}<svelte:component this={triggerIcon} size={16} aria-hidden="true" />{/if}<span class:sr-only={iconOnly}>{triggerText}</span></summary>
        <div class="row-action-panel"
          role="dialog" tabindex="-1" aria-label={formLabel} on:keydown={closeMenu} use:anchoredMenu>
          {#if expanded || confirming}<Card class="p-4 shadow-overlay">{@render actionForm()}</Card>{/if}
        </div>
      </details>
    {/if}
  {:else}
    {@render actionForm()}
  {/if}
  {#if confirming}
    <BlockingDialog label="Confirm action" portalTarget={overlayTarget?.() ?? undefined}
      returnFocus={menu?.querySelector<HTMLElement>('summary') ?? undefined} onClose={cancelConfirmation}>
      {#snippet header()}<h2 class="text-lg font-semibold">Run {definition.label}?</h2>{/snippet}
      {#snippet children()}<p class="text-sm text-secondary">Run this action with the selected values?</p>{/snippet}
      {#snippet footer()}
        <Button variant="secondary" onclick={cancelConfirmation}>Cancel</Button>
        <Button onclick={() => { confirming = false; void submit(true); }}>Confirm and run</Button>
      {/snippet}
    </BlockingDialog>
  {/if}
{:else if definition && hasFileInput && $state?.interactive && !$state.canAct}
  <p class="text-sm text-muted">Running actions is not permitted for this view.</p>
{:else if !definition}
  <Button disabled>Action unavailable</Button>
{/if}

<style>
  .rich-action-form { display: flex; flex-direction: column; gap: .9rem; min-width: 0; text-align: start; }
  .direct-row-action { flex-direction: row; align-items: center; gap: .5rem; }
  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; }
  summary { display: inline-flex; list-style: none; cursor: pointer; color: var(--rich-accent); }
  summary::-webkit-details-marker { display: none; }
  summary:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: 2px; }
  .action-advanced > summary { color: var(--rich-text-secondary, inherit); font-size: .875rem; font-weight: 600; }
  .action-advanced-fields { display: flex; flex-direction: column; gap: .9rem; margin-top: .75rem; }
  .action-launcher { display: inline-flex; flex-wrap: wrap; align-items: center; gap: .5rem; }
  .row-action-panel { --primitive-card-bg: var(--rich-surface-solid); --primitive-card-border: var(--rich-line); width: min(20rem, calc(100vw - 1rem)); border: 0; padding: 0; background: transparent; white-space: normal; color: var(--rich-text); }
</style>
