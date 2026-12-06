<script lang="ts">
  import Input from '$lib/components/ui/Input.svelte';
  import Select from '$lib/components/ui/Select.svelte';
  import SegmentedControl from '$lib/components/ui/SegmentedControl.svelte';
  import Star from 'lucide-svelte/icons/star';
  import DateRangeControl from './DateRangeControl.svelte';
  import ChoiceMenu from '$lib/components/ui/ChoiceMenu.svelte';
  import { browserTimeRangeLocale } from '$lib/time-range';
  import type { ActionInput } from './actions';

  export let input: Exclude<ActionInput, { type: 'file' | 'image_crop' }>;
  export let label: string;
  export let description = '';
  export let value: unknown;
  export let disabled = false;
  export let choices: unknown[] = [];
  export let onchange: (value: unknown) => void;
  export let onkeydown: ((event: KeyboardEvent) => void) | undefined = undefined;
  const group = `action-input-${crypto.randomUUID()}`;
  const help = `${group}-help`;
  $: describedBy = description ? help : undefined;
  // Number inputs are required unless opted out; text inputs only when opted in.
  $: required = input.type === 'number' ? input.required !== false
    : input.type === 'text' ? input.required === true : true;
  $: placeholder = (input.type === 'number' || input.type === 'text') && input.placeholder ? input.placeholder : undefined;
  let hovered = 0;
  $: stars = input.type === 'number' && input.display === 'stars';
  $: bounded = input.type === 'number' && Number.isInteger(input.min)
    && Number.isInteger(input.max) && Number.isInteger(input.default) && input.max - input.min <= 9
    && input.required !== false;
  $: options = input.type === 'enum'
    ? choices.map(option => ({ value: option, label: String(option) }))
    : input.type === 'number' && (stars || bounded)
      ? Array.from({ length: input.max - input.min + 1 }, (_, index) => ({
          value: input.type === 'number' ? input.min + index : index,
          label: String(input.type === 'number' ? input.min + index : index),
        }))
      : [];
  $: segmented = input.type !== 'enum' || !input.multiple;
  $: if (disabled) hovered = 0;
  function localDateTime(value: unknown) {
    if (typeof value !== 'string' || !value) return '';
    const date = new Date(value);
    return Number.isFinite(date.getTime())
      ? new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
      : '';
  }
</script>

{#if stars}
  <fieldset class="action-field" class:star-field={stars} {disabled} aria-label={label}
    on:mouseleave={() => hovered = 0}>
    <legend>{label}</legend>
    <div class="action-choices" class:star-choices={stars}>
      {#each options as option}
        {@const checked = value === option.value}
        <label class="action-choice" class:chosen={checked} class:star-choice={stars}
          on:mouseenter={() => { if (!disabled) hovered = Number(option.value); }}>
          <input type="radio" name={group} required value={String(option.value)}
            {checked} aria-label={stars ? `${option.value} of ${options.length} stars` : option.label}
            on:change={() => {
              hovered = 0;
              onchange(option.value);
            }} />
          {#if stars}
            <Star aria-hidden="true" fill={Number(option.value) <= (hovered || Number(value)) ? 'currentColor' : 'none'} />
          {:else}{option.label}{/if}
        </label>
      {/each}
    </div>
    {#if stars}<span class="action-hint">{Number(value) || 0} of {options.length}</span>{/if}
    {#if description}<small id={help} class="action-hint">{description}</small>{/if}
  </fieldset>
{:else if input.type === 'boolean'}
  <label class="action-checkbox"><input type="checkbox" checked={!!value} {disabled} aria-describedby={describedBy}
    on:change={event => onchange(event.currentTarget.checked)} />{label}</label>
  {#if description}<small id={help} class="action-hint">{description}</small>{/if}
{:else}
  <div class="action-field">
    <span>{label}{#if input.type === 'number' && !required}<span class="action-hint"> (optional)</span>{/if}</span>
    {#if segmented && options.length > 0 && options.length <= 5}
      <SegmentedControl {label} required {disabled} value={options.some(option => option.value === value) ? JSON.stringify(value) : null}
        options={options.map(option => ({ value: JSON.stringify(option.value), label: option.label }))}
        onchange={selected => onchange(JSON.parse(selected))} />
    {:else if input.type === 'enum' && input.multiple}
      <ChoiceMenu {label} multiple inlineLabel={false} {disabled} locale={browserTimeRangeLocale()}
        options={options.map(option => ({ value: JSON.stringify(option.value), label: option.label }))}
        selected={Array.isArray(value) ? value.map(item => JSON.stringify(item)) : []}
        onchange={selected => onchange(selected.map(item => JSON.parse(item)))} />
    {:else if input.type === 'enum' || options.length}
      <Select {label} required {disabled} value={options.some(option => option.value === value) ? JSON.stringify(value) : ''}
        options={[{ value: '', label: `Choose ${label}` }, ...options.map(option => ({ value: JSON.stringify(option.value), label: option.label }))]}
        onchange={selected => onchange(selected ? JSON.parse(selected) : '')} />
    {:else if input.type === 'number'}
      <Input aria-label={label} aria-describedby={describedBy} type="number" {required} {placeholder} {disabled} {onkeydown} min={input.min} max={input.max} step={input.integer ? '1' : 'any'} inputmode={input.integer ? 'numeric' : 'decimal'}
        value={typeof value === 'number' && Number.isFinite(value) ? value : ''}
        oninput={event => { const number = (event.currentTarget as HTMLInputElement).valueAsNumber; onchange(Number.isFinite(number) ? number : null); }} />
    {:else if input.type === 'datetime'}
      <Input aria-label={label} type="datetime-local" required {disabled} {onkeydown} value={localDateTime(value)}
        oninput={event => { const date = (event.currentTarget as HTMLInputElement).value; onchange(date ? new Date(date).toISOString() : ''); }} />
      <small class="action-hint">Local time</small>
    {:else if input.type === 'date_range'}
      <DateRangeControl {label} definition={input} {disabled}
        preset={typeof value === 'string' ? value : null} dates={Array.isArray(value) ? value : null} {onchange} />
    {:else}
      <Input aria-label={label} aria-describedby={describedBy} {required} {placeholder} {disabled} {onkeydown} maxlength={input.max_length} value={value as string}
        oninput={event => onchange((event.currentTarget as HTMLInputElement).value)} />
    {/if}
    {#if description}<small id={help} class="action-hint">{description}</small>{/if}
  </div>
{/if}

<style>
  .action-field { display: grid; gap: .5rem; min-width: 0; margin: 0; padding: 0; border: 0; }
  .action-field > span, legend { font-size: .875rem; font-weight: 600; }
  legend { margin-bottom: .5rem; padding: 0; }
  .action-choices { display: flex; flex-wrap: wrap; gap: .35rem; }
  .action-choice { position: relative; display: inline-flex; align-items: center; justify-content: center; min-height: 2.25rem; cursor: pointer; }
  .action-choice:has(input:focus-visible) { outline: 2px solid rgb(var(--color-accent)); outline-offset: 2px; }
  .action-choice input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: inherit; }
  .star-choice { padding: .5rem; color: rgb(var(--color-accent)); }
  .star-choice :global(svg) { width: 1.5rem; height: 1.5rem; }
  .action-hint { color: rgb(var(--color-muted)); font-size: .75rem !important; font-weight: 400 !important; }
  fieldset:disabled { opacity: .55; }
  fieldset:disabled .action-choice { cursor: default; }
  .action-checkbox { display: flex; align-items: center; gap: .5rem; }
  .action-checkbox input { width: 1rem; height: 1rem; accent-color: rgb(var(--color-accent)); }
  .action-field :global(select) { width: 100%; min-width: 0; min-height: 2.5rem; font-size: 1rem; }
  .action-field :global([role="radiogroup"]) { justify-self: start; }
  @media (pointer: coarse) { .action-choice, .action-field :global(select) { min-width: 2.75rem; min-height: 2.75rem; } }
</style>
