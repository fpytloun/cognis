<script lang="ts">
  import SlidersHorizontal from 'lucide-svelte/icons/sliders-horizontal';
  import { getLiveContext } from './live-data';
  import { isRichPhoneViewport } from '$lib/stores/viewport';
  export let saveDefaults = false;
  const live = getLiveContext();
  const state = live?.state;
  const filterParams = live?.filterParams;
  $: names = $filterParams ?? [];
  $: dirty = $state?.defaults && $state.result && names.some(name =>
    JSON.stringify($state?.result?.params[name]) !== JSON.stringify($state?.defaults?.[name]));
  let buttonModule: Promise<typeof import('../ui/Button.svelte')> | undefined;
  $: showSave = live && $state?.canEdit && dirty && saveDefaults;
  $: if (showSave && !buttonModule) buttonModule = import('../ui/Button.svelte');
  let expanded = false;
  $: activeCount = $state ? names.filter(name => {
    const definition = $state?.definitions[name];
    if (!definition) return false;
    const value = $state?.result?.params[name] ?? $state?.params[name];
    if (definition.type === 'boolean') return value === true;
    if (definition.type === 'text') return typeof value === 'string' && value.trim().length > 0;
    if (definition.type === 'enum') return Array.isArray(value) ? value.length > 0
      : value !== null && value !== undefined && value !== '' && value !== definition.default;
    return $state?.defaults && JSON.stringify(value) !== JSON.stringify($state.defaults[name]);
  }).length : 0;
</script>

<details class="rich-filter-group" open={!$isRichPhoneViewport || expanded}
  on:toggle={event => { if ($isRichPhoneViewport) expanded = event.currentTarget.open; }}>
  <summary><SlidersHorizontal aria-hidden="true" /><span>Filters</span>{#if activeCount}<span class="filter-count" aria-label={`${activeCount} active filters`}>{activeCount}</span>{/if}</summary>
  <div class="filter-controls"><slot /></div>
  {#if live && $state && showSave}
    {#await buttonModule then module}
      {#if module}
        <svelte:component this={module.default} variant="secondary" size="sm"
          disabled={$state.savingDefaults || $state.loading || $state.invalid.length > 0}
          onclick={() => live.saveDefaults(names)}>{$state.savingDefaults ? 'Saving defaults…' : 'Save filters as defaults'}</svelte:component>
      {/if}
    {:catch}
      <p role="alert">The save-defaults control could not load. Reload the page to retry.</p>
    {/await}
  {/if}
</details>

<style>
  .rich-filter-group { grid-column: 1 / -1; min-width: 0; }
  /* One compact bar on desktop; it wraps only when the controls do not fit. */
  .filter-controls { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; margin-bottom: .5rem; }
  .filter-controls :global(.rich-block-anchor) { flex: 0 1 auto; width: auto; min-width: 0; max-width: 100%; }
  summary { display: none; cursor: pointer; font-family: var(--rich-font-ui); font-weight: 600; }
  summary::-webkit-details-marker { display: none; }
  summary :global(svg) { width: 1.125rem; height: 1.125rem; flex: none; }
  .filter-count {
    min-width: 1.375rem; padding: .125rem .375rem; border-radius: 999px; text-align: center;
    background: color-mix(in srgb, var(--rich-accent) 16%, transparent); color: var(--rich-accent);
    font-size: .8125rem; line-height: 1.25rem; font-variant-numeric: tabular-nums;
  }
  @media (max-width: 767px) {
    /* A bordered button with an icon, so it reads as a control even with no filter active. */
    summary {
      display: inline-flex; align-items: center; gap: .5rem; min-height: 44px; padding: .5rem 1rem;
      list-style: none; border: 1px solid color-mix(in srgb, var(--rich-text) 28%, transparent);
      border-radius: 999px; background: var(--rich-surface-raised); color: var(--rich-text); line-height: 1;
    }
    .rich-filter-group[open] > summary { border-color: var(--rich-accent); margin-bottom: .75rem; }
    summary:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: 2px; }
    .filter-controls { gap: .75rem; padding-block: .5rem; }
    .filter-controls :global(.rich-block-anchor:has([data-filter-type="date_range"], [data-filter-type="enum"])) { flex: 1 1 100%; width: 100%; }
    .filter-controls :global(.rich-block-anchor:has([data-filter-type="text"])) { flex: 1 1 10rem; }
  }
</style>
