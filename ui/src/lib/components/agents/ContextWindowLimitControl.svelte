<script lang="ts">
  import { untrack } from 'svelte';
  import { api } from '$lib/api/client';
  import Input from '$lib/components/ui/Input.svelte';
  import {
    contextWindowAxis,
    contextWindowPreviewRequest,
    contextWindowTicks,
    effectiveLimit,
    formatKiloInput,
    formatTargetTokens,
    hasNoEffect,
    keyboardValue,
    missingLimits,
    optionForLimit,
    parseKiloInput,
    positionForValue,
    sliderValueAt,
    storedLimit,
    type ContextWindowScope
  } from '$lib/context-window-limit';
  import { formatTokenCount } from '$lib/providers';
  import type { ContextWindowPreview } from '$lib/types/api';

  let {
    id,
    providerId,
    model,
    maxTokens = null,
    value = $bindable(null),
    inheritedValue = undefined,
    disabled = false
  } = $props<{
    id: string;
    providerId: string;
    model: string;
    maxTokens?: number | null;
    value?: number | null;
    /** Set for runtime profiles: the agent value the profile inherits. */
    inheritedValue?: number | null;
    disabled?: boolean;
  }>();

  const POSITION_SCALE = 1000;
  // Matches --cwl-thumb (1.125rem); ticks are laid out over the thumb's travel.
  const THUMB_PX = 18;

  let preview = $state<ContextWindowPreview | null>(null);
  let loadError = $state(false);
  // Stored values off the slider grid; requested once so their budget can be shown unchanged.
  let extraLimits = $state<number[]>(untrack(() => missingLimits(null, [value, inheritedValue])));
  let trackWidth = $state(0);
  let kiloText = $state('');
  let kiloEditing = $state(false);
  let kiloError = $state('');
  let requestSeq = 0;

  const isProfile = $derived(inheritedValue !== undefined);
  const scope = $derived<ContextWindowScope>(
    isProfile ? { kind: 'profile', inheritedValue: inheritedValue ?? null } : { kind: 'agent' }
  );
  const inheriting = $derived(isProfile && value === null);
  const requestKey = $derived(
    JSON.stringify(contextWindowPreviewRequest({ providerId, model, maxTokens, includeLimits: extraLimits }))
  );

  $effect(() => {
    const payload = JSON.parse(requestKey);
    const seq = ++requestSeq;
    const timer = setTimeout(() => {
      api.agents
        .contextWindowPreview(payload)
        .then((result) => {
          if (seq !== requestSeq) return;
          preview = result;
          loadError = false;
        })
        .catch(() => {
          if (seq !== requestSeq) return;
          preview = null;
          loadError = true;
        });
    }, 250);
    return () => clearTimeout(timer);
  });

  $effect(() => {
    if (!preview) return;
    const missing = missingLimits(preview, [value, inheritedValue]).filter(
      (limit) => !untrack(() => extraLimits).includes(limit)
    );
    if (missing.length > 0) extraLimits = [...untrack(() => extraLimits), ...missing].slice(-8);
  });

  const axis = $derived(preview ? contextWindowAxis(preview) : null);
  const catalogWindow = $derived(preview?.catalog_context_window ?? 0);
  const limit = $derived(preview ? effectiveLimit(value, scope, catalogWindow) : null);
  const option = $derived(preview && limit !== null ? optionForLimit(preview, limit) : null);
  const inheritedLimit = $derived(
    preview && isProfile ? effectiveLimit(inheritedValue ?? null, { kind: 'agent' }, catalogWindow) : null
  );
  const position = $derived(axis && limit !== null ? positionForValue(axis, limit) : 1);
  const noEffectFrom = $derived(
    axis && preview?.no_effect_from_limit != null && preview.no_effect_from_limit < axis.max
      ? preview.no_effect_from_limit
      : null
  );
  const noEffectPosition = $derived(axis && noEffectFrom !== null ? positionForValue(axis, noEffectFrom) : null);
  const ticks = $derived(axis && preview ? contextWindowTicks(axis, preview.anchors, Math.max(0, trackWidth - THUMB_PX)) : null);
  const valueText = $derived(
    limit === null
      ? 'Loading'
      : `${limit >= catalogWindow ? `Model max, ${formatTokenCount(catalogWindow)}` : formatTokenCount(limit)}, prompt budget ${formatTargetTokens(option?.available_prompt_tokens)}`
  );

  $effect(() => {
    if (!kiloEditing && limit !== null) kiloText = formatKiloInput(limit);
  });

  function choose(next: number): void {
    if (!preview) return;
    value = storedLimit(next, scope, preview.catalog_context_window);
    kiloError = '';
  }

  function onSlide(event: Event): void {
    if (!axis || !preview) return;
    const raw = Number((event.currentTarget as HTMLInputElement).value) / POSITION_SCALE;
    choose(sliderValueAt(axis, raw, preview.anchors));
  }

  function onSliderKey(event: KeyboardEvent): void {
    if (!axis || !preview || limit === null) return;
    const next = keyboardValue(axis, limit, event.key, preview.anchors);
    if (next === null) return;
    event.preventDefault();
    choose(next);
  }

  function commitKilo(): void {
    kiloEditing = false;
    if (!preview) return;
    const tokens = parseKiloInput(kiloText);
    if (tokens === null || tokens < preview.minimum_context_window_limit) {
      kiloError = `Enter at least ${Math.ceil(preview.minimum_context_window_limit / 1_000)}k.`;
      if (limit !== null) kiloText = formatKiloInput(limit);
      return;
    }
    choose(tokens);
  }

  function onKiloInput(event: Event): void {
    kiloText = (event.currentTarget as HTMLInputElement).value;
  }

  function onKiloKey(event: KeyboardEvent): void {
    if (event.key === 'Enter') {
      event.preventDefault();
      commitKilo();
    }
  }

  function setInherit(event: Event): void {
    if ((event.currentTarget as HTMLInputElement).checked) {
      value = null;
    } else if (preview && inheritedLimit !== null) {
      value = storedLimit(inheritedLimit, scope, preview.catalog_context_window) ?? preview.catalog_context_window;
    }
  }

  function at(fraction: number): string {
    return `calc(var(--cwl-thumb) / 2 + ${fraction} * (100% - var(--cwl-thumb)))`;
  }
</script>

<div class="cwl space-y-2 text-sm font-medium text-foreground md:col-span-2">
  <div class="flex items-end justify-between gap-3">
    <label for={id}>Context window limit</label>
    <span class="text-right tabular-nums" aria-live="polite">
      <span class="text-xs font-normal text-muted">Prompt budget</span>
      <span class="ml-1 text-lg font-semibold text-strong">{option ? formatTargetTokens(option.available_prompt_tokens) : '…'}</span>
    </span>
  </div>

  {#if preview && axis && limit !== null}
    {#if isProfile}
      <label class="flex items-center gap-2 text-xs font-normal text-secondary">
        <input
          type="checkbox"
          class="h-4 w-4 rounded border-control-border bg-canvas"
          checked={inheriting}
          onchange={setInherit}
          {disabled}
        />
        Use agent setting ({inheritedLimit !== null && inheritedLimit >= catalogWindow ? 'model max' : formatTokenCount(inheritedLimit)})
      </label>
    {/if}

    <div class="flex items-start gap-3">
      <div class="min-w-0 flex-1" bind:clientWidth={trackWidth}>
        <div class="cwl-track" class:cwl-inactive={disabled || inheriting}>
          <div class="cwl-rail"></div>
          {#if noEffectPosition !== null}
            <div class="cwl-no-effect" style:left={at(noEffectPosition)} style:right="calc(var(--cwl-thumb) / 2)"></div>
          {/if}
          <div class="cwl-fill" style:width={`calc(${noEffectPosition === null ? position : Math.min(position, noEffectPosition)} * (100% - var(--cwl-thumb)))`}></div>
          {#each ticks?.ticks ?? [] as tick (tick.value)}
            <span class="cwl-tick" style:left={at(tick.position)}></span>
          {/each}
          <input
            {id}
            type="range"
            min="0"
            max={POSITION_SCALE}
            step="1"
            value={Math.round(position * POSITION_SCALE)}
            oninput={onSlide}
            onkeydown={onSliderKey}
            disabled={disabled || inheriting}
            aria-valuetext={valueText}
            aria-describedby={`${id}-detail`}
          />
        </div>
        <div class="cwl-labels text-xs font-normal tabular-nums" aria-hidden="true">
          {#each ticks?.ticks ?? [] as tick (tick.value)}
            {#if ticks?.labelled.has(tick.value)}
              <span
                class={`cwl-label cwl-label-${tick.align} ${tick.value === limit || (tick.position === 1 && limit >= catalogWindow) ? 'text-accent' : 'text-quiet'}`}
                style:left={at(tick.position)}
              >{tick.label}</span>
            {/if}
          {/each}
        </div>
      </div>
      <label class="flex shrink-0 items-center gap-1 text-xs font-normal text-secondary">
        <span class="sr-only">Context window limit in thousands of tokens</span>
        <Input
          type="text"
          inputmode="decimal"
          class="w-20 text-right tabular-nums"
          value={kiloText}
          disabled={disabled || inheriting}
          onfocus={() => (kiloEditing = true)}
          oninput={onKiloInput}
          onblur={commitKilo}
          onkeydown={onKiloKey}
          aria-invalid={kiloError ? 'true' : undefined}
        />
        k
      </label>
    </div>

    <p id={`${id}-detail`} class="text-xs font-normal text-muted tabular-nums">
      {#if option}
        Projects history at {formatTargetTokens(option.trigger_tokens)} · down to {formatTargetTokens(option.cross_turn_target_tokens)} at turn start, {formatTargetTokens(option.within_turn_target_tokens)} within a turn
      {:else}
        Loading budget for {formatTokenCount(limit)}…
      {/if}
    </p>
    {#if noEffectFrom !== null}
      <p class={`text-xs font-normal ${hasNoEffect(preview, limit) ? 'text-warning' : 'text-muted'}`}>
        No effect above {formatTargetTokens(noEffectFrom)}: the model's {preview.catalog_max_input_tokens ? `${formatTokenCount(preview.catalog_max_input_tokens)} ` : ''}input limit already caps the budget.
      </p>
    {/if}
    {#if kiloError}
      <p class="text-xs font-normal text-warning" role="alert">{kiloError}</p>
    {/if}
  {:else if preview}
    <p class="text-xs font-normal text-muted">This model's window ({formatTokenCount(catalogWindow)}) is too small to limit.</p>
  {:else if loadError}
    <p class="text-xs font-normal text-muted">
      Model limits unavailable. Current value: {value === null ? (isProfile ? 'agent setting' : 'model maximum') : formatTokenCount(value)}.
    </p>
  {:else}
    <p class="text-xs font-normal text-muted">Loading model limits…</p>
  {/if}
</div>

<style>
  .cwl {
    --cwl-thumb: 1.125rem;
  }
  .cwl-track {
    position: relative;
    height: 1.5rem;
  }
  .cwl-rail,
  .cwl-fill,
  .cwl-no-effect {
    position: absolute;
    top: 50%;
    height: 0.375rem;
    transform: translateY(-50%);
    border-radius: 9999px;
  }
  .cwl-rail {
    left: calc(var(--cwl-thumb) / 2);
    right: calc(var(--cwl-thumb) / 2);
    background: rgb(var(--color-separator));
  }
  .cwl-fill {
    left: calc(var(--cwl-thumb) / 2);
    background: rgb(var(--color-accent));
  }
  .cwl-no-effect {
    background: repeating-linear-gradient(
      -45deg,
      rgb(var(--color-separator)),
      rgb(var(--color-separator)) 3px,
      rgb(var(--color-inset)) 3px,
      rgb(var(--color-inset)) 6px
    );
  }
  .cwl-tick {
    position: absolute;
    top: calc(50% + 0.375rem);
    width: 1px;
    height: 0.375rem;
    transform: translateX(-50%);
    background: rgb(var(--color-control-border));
  }
  .cwl-inactive .cwl-fill {
    opacity: 0.45;
  }
  .cwl-track input[type='range'] {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    margin: 0;
    background: transparent;
    appearance: none;
    -webkit-appearance: none;
    cursor: pointer;
  }
  .cwl-track input[type='range']:disabled {
    cursor: default;
  }
  .cwl-track input[type='range']::-webkit-slider-runnable-track {
    background: transparent;
    height: 100%;
  }
  .cwl-track input[type='range']::-moz-range-track {
    background: transparent;
  }
  .cwl-track input[type='range']::-webkit-slider-thumb {
    -webkit-appearance: none;
    width: var(--cwl-thumb);
    height: var(--cwl-thumb);
    margin-top: calc((1.5rem - var(--cwl-thumb)) / 2);
    border-radius: 9999px;
    border: 2px solid rgb(var(--color-accent));
    background: rgb(var(--color-surface));
  }
  .cwl-track input[type='range']::-moz-range-thumb {
    width: var(--cwl-thumb);
    height: var(--cwl-thumb);
    box-sizing: border-box;
    border-radius: 9999px;
    border: 2px solid rgb(var(--color-accent));
    background: rgb(var(--color-surface));
  }
  .cwl-track input[type='range']:disabled::-webkit-slider-thumb {
    border-color: rgb(var(--color-control-border));
  }
  .cwl-track input[type='range']:disabled::-moz-range-thumb {
    border-color: rgb(var(--color-control-border));
  }
  .cwl-track input[type='range']:focus-visible {
    outline: none;
  }
  .cwl-track input[type='range']:focus-visible::-webkit-slider-thumb {
    box-shadow: 0 0 0 3px rgb(var(--color-accent) / 0.35);
  }
  .cwl-track input[type='range']:focus-visible::-moz-range-thumb {
    box-shadow: 0 0 0 3px rgb(var(--color-accent) / 0.35);
  }
  .cwl-labels {
    position: relative;
    height: 1rem;
  }
  .cwl-label {
    position: absolute;
    top: 0;
    white-space: nowrap;
  }
  .cwl-label-center {
    transform: translateX(-50%);
  }
  .cwl-label-start {
    transform: translateX(calc(var(--cwl-thumb) / -2));
  }
  .cwl-label-end {
    transform: translateX(calc(-100% + var(--cwl-thumb) / 2));
  }
</style>
