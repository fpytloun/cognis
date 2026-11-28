<script lang="ts">
  import { tick } from 'svelte';
  import Check from 'lucide-svelte/icons/check';
  import ChevronDown from 'lucide-svelte/icons/chevron-down';
  import X from 'lucide-svelte/icons/x';
  import { anchoredMenu } from '$lib/actions/anchored-menu';

  /**
   * Compact dropdown choice for toolbars and filter bars: the trigger reads
   * "Label: First +2"; the menu lists the options with a search field when the list is long,
   * as checkboxes (`multiple`) or single choices. A clear button resets a selection.
   */
  interface Option { value: string; label: string }
  interface Props {
    label: string;
    options: Option[];
    selected: string[];
    multiple?: boolean;
    onchange: (values: string[]) => void;
    /** Show the label in the trigger ("Původ: Etiopie"); off when a visible label sits next to it. */
    inlineLabel?: boolean;
    /** Single choice that may be emptied, e.g. an optional filter. */
    clearable?: boolean;
    locale?: 'cs' | 'en';
    disabled?: boolean;
  }
  let {
    label, options, selected, multiple = false, onchange, inlineLabel = true, clearable = multiple,
    locale = 'en', disabled = false,
  }: Props = $props();

  const copy = $derived(locale === 'cs'
    ? { all: 'Vše', none: 'Nevybráno', search: 'Hledat', clear: 'Zrušit výběr', noMatch: 'Nic neodpovídá' }
    : { all: 'All', none: 'None', search: 'Search', clear: 'Clear selection', noMatch: 'No match' });
  const panelId = `choice-${Math.random().toString(36).slice(2, 10)}`;
  let menu = $state<HTMLDetailsElement>();
  let open = $state(false);
  let query = $state('');
  const labelOf = (value: string) => options.find(option => option.value === value)?.label ?? value;
  const summary = $derived(selected.length === 0 ? (multiple ? copy.all : copy.none)
    : selected.length === 1 ? labelOf(selected[0]) : `${labelOf(selected[0])} +${selected.length - 1}`);
  const searchable = $derived(options.length > 7);
  const shown = $derived(options.filter(option =>
    option.label.toLocaleLowerCase(locale).includes(query.trim().toLocaleLowerCase(locale))));

  function toggle(value: string) {
    if (!multiple) {
      onchange([value]);
      close();
      return;
    }
    onchange(selected.includes(value) ? selected.filter(item => item !== value) : [...selected, value]);
  }
  function close() {
    open = false;
    if (menu) menu.open = false;
    void tick().then(() => menu?.querySelector('summary')?.focus());
  }
  async function opened() {
    if (!menu?.open) return;
    query = '';
    await tick();
    menu.querySelector<HTMLElement>(searchable ? 'input[type="search"]' : '[role="menuitemcheckbox"], [role="menuitemradio"]')?.focus();
  }
  function keydown(event: KeyboardEvent) {
    if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(); return; }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    const items = [...(menu?.querySelectorAll<HTMLElement>('[role="menuitemcheckbox"], [role="menuitemradio"]') ?? [])];
    if (!items.length) return;
    event.preventDefault();
    const index = items.indexOf(document.activeElement as HTMLElement);
    items[(index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length]?.focus();
  }
  function triggerKeydown(event: KeyboardEvent) {
    if (disabled) return;
    if (event.key === 'Escape' && open) { event.preventDefault(); event.stopPropagation(); close(); return; }
    if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && !open) {
      event.preventDefault();
      open = true;
      if (menu) menu.open = true;
    }
  }
  function outside(event: PointerEvent) {
    if (menu?.open && event.target instanceof Node && !menu.contains(event.target)) { open = false; menu.open = false; }
  }
</script>

<svelte:window onpointerdown={outside} />

<span class="choice-menu" class:active={selected.length > 0}>
  <details bind:this={menu} bind:open ontoggle={opened}>
    <summary class:disabled aria-label={`${label}: ${summary}`} aria-haspopup="menu" aria-controls={panelId}
      onclick={event => { if (disabled) event.preventDefault(); }} onkeydown={triggerKeydown}>
      <span class="text">{#if inlineLabel}<span class="name">{label}:</span>&nbsp;{/if}<span class="value">{summary}</span></span>
      <ChevronDown size={14} aria-hidden="true" />
    </summary>
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <div class="panel" id={panelId} use:anchoredMenu onkeydown={keydown}>
      {#if open}
        {#if searchable}
          <input class="search" type="search" aria-label={`${copy.search}: ${label}`} placeholder={copy.search} bind:value={query} />
        {/if}
        <div role="menu" aria-label={label}>
          {#each shown as option (option.value)}
            {@const checked = selected.includes(option.value)}
            <button type="button" role={multiple ? 'menuitemcheckbox' : 'menuitemradio'} aria-checked={checked}
              onclick={() => toggle(option.value)}>
              <span class="box" class:radio={!multiple} class:checked aria-hidden="true">{#if checked}<Check size={12} />{/if}</span>
              <span>{option.label}</span>
            </button>
          {:else}
            <p class="empty">{copy.noMatch}</p>
          {/each}
        </div>
      {/if}
    </div>
  </details>
  {#if clearable && selected.length > 0 && !disabled}
    <button type="button" class="clear" aria-label={`${copy.clear}: ${label}`} onclick={() => onchange([])}><X size={13} aria-hidden="true" /></button>
  {/if}
</span>

<style>
  .choice-menu { display: inline-flex; align-items: center; max-width: 100%; min-width: 0; border: 1px solid var(--rich-control-border, rgb(var(--color-control-border))); border-radius: 8px; background: var(--rich-surface-raised, rgb(var(--color-surface))); color: var(--rich-text, rgb(var(--color-foreground))); }
  .choice-menu.active { border-color: color-mix(in srgb, var(--rich-accent, rgb(var(--color-accent))) 55%, transparent); }
  details { min-width: 0; }
  summary { display: inline-flex; align-items: center; gap: .35rem; min-height: 34px; max-width: 18rem; padding: 0 .6rem; font: inherit; font-size: .8125rem; cursor: pointer; list-style: none; white-space: nowrap; }
  summary::-webkit-details-marker { display: none; }
  summary.disabled { opacity: .6; cursor: default; }
  .text { overflow: hidden; text-overflow: ellipsis; }
  .name { color: var(--rich-muted-text, rgb(var(--color-secondary))); }
  .clear { display: inline-flex; align-items: center; align-self: stretch; padding: 0 .45rem; border: 0; border-inline-start: 1px solid var(--rich-control-border, rgb(var(--color-control-border))); background: transparent; color: inherit; cursor: pointer; }
  .panel { min-width: 12rem; max-width: 22rem; padding: .35rem; border: 1px solid var(--rich-control-border, rgb(var(--color-control-border))); border-radius: 10px; background: var(--rich-surface-solid, rgb(var(--color-elevated, var(--color-surface)))); color: var(--rich-text, rgb(var(--color-foreground))); box-shadow: 0 12px 32px rgb(0 0 0 / .18); text-align: start; }
  .search { width: 100%; min-height: 32px; margin-bottom: .3rem; padding: 0 .5rem; border: 1px solid var(--rich-control-border, rgb(var(--color-control-border))); border-radius: 6px; background: transparent; color: inherit; font: inherit; font-size: .8125rem; }
  [role="menu"] { display: grid; max-height: 18rem; overflow-y: auto; }
  [role="menu"] button { display: flex; align-items: center; gap: .5rem; width: 100%; min-height: 32px; padding: .25rem .45rem; border: 0; border-radius: 6px; background: transparent; color: inherit; font: inherit; font-size: .8125rem; text-align: start; cursor: pointer; }
  [role="menu"] button:hover, [role="menu"] button:focus-visible { background: color-mix(in srgb, var(--rich-accent, rgb(var(--color-accent))) 12%, transparent); outline: none; }
  .box { display: inline-flex; align-items: center; justify-content: center; flex: none; width: 1rem; height: 1rem; border: 1px solid currentColor; border-radius: 4px; opacity: .7; }
  .box.radio { border-radius: 50%; }
  .box.checked { border-color: var(--rich-accent, rgb(var(--color-accent))); background: var(--rich-accent, rgb(var(--color-accent))); color: var(--rich-on-accent, #fff); opacity: 1; }
  .empty { margin: 0; padding: .35rem .45rem; font-size: .8125rem; opacity: .7; }
  summary:focus-visible, .clear:focus-visible, .search:focus-visible { outline: 2px solid var(--rich-accent, rgb(var(--color-accent))); outline-offset: 2px; }
  @media (pointer: coarse) {
    summary { min-height: 44px; }
    [role="menu"] button { min-height: 44px; font-size: 1rem; }
    .search { min-height: 44px; font-size: 16px; }
  }
</style>
