<script lang="ts">
  import '../rich-controls.css';
  import { writable } from 'svelte/store';
  import { getLiveContext, type LiveState } from '../live-data';
  import { blockTitle, type RichBlock } from '$lib/rich-deliverable';
  import Input from '../../ui/Input.svelte';
  import Button from '../../ui/Button.svelte';
  import DateRangeControl from '../DateRangeControl.svelte';
  import ChoiceMenu from '../../ui/ChoiceMenu.svelte';
  import { isRichPhoneViewport } from '$lib/stores/viewport';
  import { browserTimeRangeLocale } from '$lib/time-range';
  const locale = browserTimeRangeLocale();
  export let block: RichBlock;
  const live = getLiveContext();
  const state = live?.state ?? writable<LiveState>({
    definitions: {}, params: {}, options: {}, invalid: [], result: null, error: '', loading: false,
  });
  $: name = String(block.param ?? '');
  $: definition = $state.definitions[name];
  let resolvedDate: { name: string; value: unknown[] } | undefined;
  $: if (definition?.type === 'date_range' && Array.isArray($state.result?.params[name])) {
    resolvedDate = { name, value: $state.result.params[name] as unknown[] };
  }
  $: value = $state.params[name] ?? $state.result?.params[name]
    ?? (definition?.type === 'date_range' && resolvedDate?.name === name ? resolvedDate.value : undefined)
    ?? definition?.default;
  $: options = $state.options[name] ?? (definition?.type === 'enum' && Array.isArray(definition.options) ? definition.options : []);
  $: selected = Array.isArray(value) ? value : [];
  $: displayedOptions = [...options, ...(definition?.type === 'enum' && definition.multiple ? selected : value == null ? [] : [value]).filter(item => !options.includes(item))];
  $: label = blockTitle(block) || name;
  $: optionLabel = (option: unknown) => String(option) + (options.includes(option) || !$state.result ? '' : locale === 'cs' ? ' (nedostupné)' : ' (unavailable)');
  // Segmented buttons only for a few short single choices; everything else is one compact dropdown.
  $: segmentedChoice = definition?.type === 'enum' && !definition.multiple && displayedOptions.length <= 3
    && displayedOptions.every(option => String(option).length <= 14);
  function choose(option: unknown) {
    if (definition?.type === 'enum' && definition.multiple) {
      live?.change(name, selected.includes(option) ? selected.filter(item => item !== option) : [...selected, option]);
    } else live?.change(name, option);
  }
  // An unchanged preset default stays symbolic in params; the server resolves it.
  $: datePreset = typeof $state.params[name] === 'string' ? $state.params[name] as string
    : $state.params[name] === undefined && typeof definition?.default === 'string' ? definition.default : null;
</script>

<fieldset class="rich-filter" data-rich-block-type={block.type} data-filter-type={definition?.type}
  disabled={!live}>
  <!-- Desktop shows the name inside each control, so the bar stays one line; phones keep a visible label. -->
  <legend class:sr-only={!$isRichPhoneViewport}>{label}</legend>
  {#if definition?.type === 'enum'}
    {#if segmentedChoice}
      <div class="choices" role="group" aria-label={label}>
        {#each displayedOptions as option (JSON.stringify(option))}
          <Button variant="secondary" size="sm" aria-pressed={value === option} onclick={() => choose(option)}>{optionLabel(option)}</Button>
        {/each}
      </div>
    {:else}
      <ChoiceMenu {label} {locale} multiple={!!definition.multiple} disabled={!live} inlineLabel={!$isRichPhoneViewport}
        options={displayedOptions.map(option => ({ value: JSON.stringify(option), label: optionLabel(option) }))}
        selected={(definition.multiple ? selected : value == null ? [] : [value]).map(option => JSON.stringify(option))}
        onchange={values => definition.multiple ? live?.change(name, values.map(item => JSON.parse(item))) : values.length && choose(JSON.parse(values[0]))} />
    {/if}
  {:else if definition?.type === 'boolean'}
    <Button variant="secondary" size="sm" aria-pressed={Boolean(value)} onclick={() => live?.change(name, !value)}>
      <span class="toggle-track" class:checked={Boolean(value)} aria-hidden="true"><span></span></span>
      {value ? 'On' : 'Off'}
    </Button>
  {:else if definition?.type === 'text'}
    <Input type="search" aria-label={label} placeholder={`${label}…`} value={String(value ?? '')} maxlength={definition.max_length}
      oninput={event => live?.change(name, event.currentTarget.value)} />
  {:else if definition?.type === 'date_range'}
    <DateRangeControl {label} {definition} preset={datePreset}
      dates={Array.isArray(value) ? value : resolvedDate?.name === name ? resolvedDate.value : null}
      onchange={next => live?.change(name, next)} />
  {/if}
  {#if $state.invalid.includes(name)}<p role="alert">This selection is no longer available. Choose another value.</p>{/if}
  {#if $state.error}<p role="alert">{$state.error}</p>{/if}
</fieldset>

<style>
  .rich-filter { border: 0; padding: 0; margin: 0; min-width: 0; }
  legend { margin-block-end: .5rem; font-size: .85rem; font-weight: 600; }
  legend.sr-only { position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; border: 0; }
  .rich-filter[data-filter-type="text"] :global(input) { width: 13rem; height: 34px; }
  .choices :global(button) { white-space: nowrap; }
  .choices { display: flex; flex-wrap: wrap; gap: .5rem; }
  .rich-filter { width: max-content; max-width: 100%; }
  .choices :global(input) { width: auto; max-width: 100%; }
  .toggle-track { display: inline-flex; align-items: center; width: 2rem; height: 1.125rem; padding: 2px; margin-inline-end: .5rem; border-radius: 999px; background: var(--rich-muted); }
  .toggle-track span { width: .875rem; height: .875rem; border-radius: 50%; background: var(--rich-surface-solid); }
  .toggle-track.checked { justify-content: end; background: var(--rich-accent); }
  @media (min-width: 768px) {
    /* Every control in the bar shares the 34px height of the dropdowns and range picker. */
    .choices { gap: .25rem; }
    .choices :global(button) { height: 34px; min-height: 34px; padding-block: 0; font-size: .8125rem; }
  }
  @media (max-width: 767px) {
    .rich-filter { width: 100%; }
    /* In the phone Filters sheet a dropdown is a full-width 44px row like the search field. */
    .rich-filter :global(.choice-menu) { display: flex; width: 100%; }
    .rich-filter :global(.choice-menu details) { flex: 1; }
    .rich-filter :global(.choice-menu summary) { display: flex; justify-content: space-between; max-width: none; min-height: 44px; font-size: 1rem; }
    .rich-filter[data-filter-type="text"] :global(input) { height: 40px; min-width: 0; width: 100%; }
    .choices { flex-wrap: nowrap; overflow-x: auto; max-width: 100%; padding: 2px; }
    .choices :global(button) { flex-shrink: 0; white-space: nowrap; }
  }
</style>
