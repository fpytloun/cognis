<script lang="ts">
  import { tick } from 'svelte';
  import CalendarRange from 'lucide-svelte/icons/calendar-range';
  import ChevronLeft from 'lucide-svelte/icons/chevron-left';
  import ChevronRight from 'lucide-svelte/icons/chevron-right';
  import Button from './Button.svelte';
  import Sheet from './Sheet.svelte';
  import { anchoredMenu } from '$lib/actions/anchored-menu';
  import { isCompactViewport } from '$lib/stores/viewport';
  import {
    addDays, addMonths, calendarWeeks, formatDateRange, fullDateLabel, monthTitle, parseRangeValue,
    timeRangeCopy, weekdayNames, type TimeRangeLocale,
  } from '$lib/time-range';

  /**
   * The one Cognis time-range picker: a compact trigger with the current range, optional
   * previous/next shift, and a popover (bottom sheet on phones) with searchable quick ranges
   * and an absolute From/To range with a calendar. Values are inclusive local dates
   * (`YYYY-MM-DD`) or, with `withTime`, local `YYYY-MM-DDTHH:MM`.
   */
  interface QuickRange { id: string; label: string }
  interface Props {
    label: string;
    quickRanges: QuickRange[];
    selected?: string | null;
    from?: string;
    to?: string;
    withTime?: boolean;
    /** Both bounds are needed; open-ended ranges leave a bound empty. */
    required?: boolean;
    locale?: TimeRangeLocale;
    disabled?: boolean;
    onquick: (id: string) => void;
    onapply: (from: string, to: string) => void;
    onshift?: (direction: -1 | 1) => void;
    portalTarget?: HTMLElement;
  }
  let {
    label, quickRanges, selected = null, from = '', to = '', withTime = false, required = true,
    locale = 'en', disabled = false, onquick, onapply, onshift, portalTarget,
  }: Props = $props();

  const copy = $derived(timeRangeCopy(locale));
  const triggerText = $derived(quickRanges.find(range => range.id === selected)?.label
    ?? (from || to ? formatDateRange(from, to, locale) : copy.anyTime));
  const panelId = `time-range-${Math.random().toString(36).slice(2, 10)}`;

  let open = $state(false);
  let menu = $state<HTMLDetailsElement>();
  let triggerButton = $state<HTMLElement>();
  let search = $state('');
  let draftFrom = $state('');
  let draftTo = $state('');
  let error = $state('');
  let month = $state('');
  let focusDate = $state('');
  let grid = $state<HTMLElement>();
  const matches = $derived(quickRanges.filter(range =>
    range.label.toLocaleLowerCase(locale).includes(search.trim().toLocaleLowerCase(locale))));
  const weeks = $derived(month ? calendarWeeks(month) : []);
  const weekdays = $derived(weekdayNames(locale));
  const dayFrom = $derived(draftFrom.slice(0, 10));
  const dayTo = $derived(draftTo.slice(0, 10));

  function today(): string {
    const now = new Date();
    return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  }
  function display(value: string) { return value.replace('T', ' '); }
  function prepare() {
    draftFrom = display(from); draftTo = display(to); error = ''; search = '';
    focusDate = (to || from || today()).slice(0, 10);
    month = focusDate;
  }
  function show() {
    if (disabled) return;
    prepare();
    open = true;
  }
  function close(returnFocus = true) {
    open = false;
    if (menu) menu.open = false;
    if (returnFocus) void tick().then(() => (menu?.querySelector('summary') ?? triggerButton)?.focus());
  }
  function quick(id: string) {
    onquick(id);
    close();
  }
  function apply() {
    const start = draftFrom.trim() ? parseRangeValue(draftFrom, withTime) : '';
    const end = draftTo.trim() ? parseRangeValue(draftTo, withTime) : '';
    if (start === null || end === null || (required && (!start || !end)) || (start && end && start > end)) {
      error = copy.invalid;
      return;
    }
    onapply(start, end);
    close();
  }
  function pick(date: string) {
    const time = (value: string, fallback: string) => withTime ? `${date} ${value.slice(11, 16) || fallback}` : date;
    if (!dayFrom || dayTo || date < dayFrom) {
      draftFrom = time(draftFrom, '00:00');
      draftTo = '';
    } else {
      draftTo = time(draftTo, '23:59');
    }
    focusDate = date;
    error = '';
  }
  // The roving tab stop follows the shown month so one day of it stays focusable.
  function turnMonth(direction: -1 | 1) {
    month = addMonths(month, direction);
    focusDate = addMonths(focusDate, direction);
  }
  async function moveFocus(date: string) {
    focusDate = date;
    if (date.slice(0, 7) !== month.slice(0, 7)) month = date;
    await tick();
    grid?.querySelector<HTMLElement>(`[data-date="${date}"]`)?.focus();
  }
  function gridKey(event: KeyboardEvent) {
    const steps: Record<string, () => string> = {
      ArrowLeft: () => addDays(focusDate, -1), ArrowRight: () => addDays(focusDate, 1),
      ArrowUp: () => addDays(focusDate, -7), ArrowDown: () => addDays(focusDate, 7),
      PageUp: () => addMonths(focusDate, -1), PageDown: () => addMonths(focusDate, 1),
    };
    const next = steps[event.key];
    if (!next) return;
    event.preventDefault();
    void moveFocus(next());
  }
  function searchKey(event: KeyboardEvent) {
    if (event.key === 'Enter' && matches.length) { event.preventDefault(); quick(matches[0].id); }
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      (event.currentTarget as HTMLElement).closest('.time-range-panel')?.querySelector<HTMLElement>('.quick-list button')?.focus();
    }
  }
  function panelKey(event: KeyboardEvent) {
    if (event.key === 'Escape' && !$isCompactViewport) { event.preventDefault(); event.stopPropagation(); close(); }
  }
  function outside(event: PointerEvent) {
    if (menu?.open && event.target instanceof Node && !menu.contains(event.target)) close(false);
  }
</script>

<svelte:window onpointerdown={outside} />

{#snippet panel()}
  <!-- svelte-ignore a11y_no_static_element_interactions -->
  <div class="time-range-panel" onkeydown={panelKey}>
    <section class="quick" aria-label={copy.quick}>
      <h3>{copy.quick}</h3>
      <input class="field" type="search" aria-label={copy.search} placeholder={copy.search} bind:value={search} onkeydown={searchKey} />
      <ul class="quick-list">
        {#each matches as range (range.id)}
          <li><button type="button" aria-pressed={range.id === selected} onclick={() => quick(range.id)}>{range.label}</button></li>
        {:else}
          <li class="empty">{copy.noMatch}</li>
        {/each}
      </ul>
    </section>
    <section class="absolute-range" aria-label={copy.absolute}>
      <h3>{copy.absolute}</h3>
      <div class="bounds">
        <label>{copy.from}<input class="field" inputmode="numeric" aria-label={`${label} ${copy.from}`} placeholder={withTime ? copy.dateTimePlaceholder : copy.datePlaceholder}
          bind:value={draftFrom} oninput={() => (error = '')} onkeydown={event => event.key === 'Enter' && apply()} /></label>
        <label>{copy.to}<input class="field" inputmode="numeric" aria-label={`${label} ${copy.to}`} placeholder={withTime ? copy.dateTimePlaceholder : copy.datePlaceholder}
          bind:value={draftTo} oninput={() => (error = '')} onkeydown={event => event.key === 'Enter' && apply()} /></label>
      </div>
      <div class="month">
        <button type="button" class="nav" aria-label={copy.previousMonth} onclick={() => turnMonth(-1)}><ChevronLeft size={16} aria-hidden="true" /></button>
        <span aria-live="polite">{monthTitle(month, locale)}</span>
        <button type="button" class="nav" aria-label={copy.nextMonth} onclick={() => turnMonth(1)}><ChevronRight size={16} aria-hidden="true" /></button>
      </div>
      <!-- svelte-ignore a11y_interactive_supports_focus -->
      <div class="calendar" role="grid" aria-label={monthTitle(month, locale)} bind:this={grid} onkeydown={gridKey}>
        <div role="row" class="week">{#each weekdays as name}<span role="columnheader">{name}</span>{/each}</div>
        {#each weeks as week, index (index)}
          <div role="row" class="week">
            {#each week as day (day.date)}
              <span role="gridcell" aria-selected={day.date === dayFrom || day.date === dayTo}>
                <button type="button" data-date={day.date} tabindex={day.date === focusDate ? 0 : -1}
                  aria-label={fullDateLabel(day.date, locale)}
                  class:outside={!day.inMonth} class:edge={day.date === dayFrom || day.date === dayTo}
                  class:inside={!!dayFrom && !!dayTo && day.date > dayFrom && day.date < dayTo}
                  onclick={() => pick(day.date)}>{day.day}</button>
              </span>
            {/each}
          </div>
        {/each}
      </div>
      {#if error}<p class="error" role="alert">{error}</p>{/if}
      <Button variant="primary" size="sm" onclick={apply}>{copy.apply}</Button>
    </section>
  </div>
{/snippet}

<span class="time-range-picker">
  {#if onshift}
    <button type="button" class="shift" aria-label={copy.previous} {disabled} onclick={() => onshift?.(-1)}><ChevronLeft size={16} aria-hidden="true" /></button>
  {/if}
  {#if $isCompactViewport}
    <button type="button" class="trigger" bind:this={triggerButton} aria-label={`${label}: ${triggerText}`} aria-haspopup="dialog" aria-expanded={open} {disabled} onclick={show}>
      <CalendarRange size={15} aria-hidden="true" /><span>{triggerText}</span>
    </button>
    <Sheet {open} {label} {portalTarget} onClose={() => close()}>
      {#snippet header()}
        <div class="flex items-center justify-between gap-3">
          <h2 class="text-lg font-semibold">{label}</h2>
          <Button variant="ghost" size="sm" onclick={() => close()}>{copy.close}</Button>
        </div>
      {/snippet}
      {#snippet children()}{@render panel()}{/snippet}
    </Sheet>
  {:else}
    <details class="time-range-menu" bind:this={menu} bind:open ontoggle={() => { if (menu?.open) prepare(); }}>
      <summary class="trigger" class:disabled aria-label={`${label}: ${triggerText}`} aria-haspopup="dialog" aria-controls={panelId}
        onclick={event => { if (disabled) event.preventDefault(); }}>
        <CalendarRange size={15} aria-hidden="true" /><span>{triggerText}</span>
      </summary>
      <div class="popover" id={panelId} role="dialog" aria-label={label} use:anchoredMenu={{ align: 'start' }}>
        {#if open}{@render panel()}{/if}
      </div>
    </details>
  {/if}
  {#if onshift}
    <button type="button" class="shift" aria-label={copy.next} {disabled} onclick={() => onshift?.(1)}><ChevronRight size={16} aria-hidden="true" /></button>
  {/if}
</span>

<style>
  .time-range-picker { display: inline-flex; align-items: center; gap: .25rem; min-width: 0; max-width: 100%; }
  .trigger, .shift { display: inline-flex; align-items: center; gap: .4rem; min-height: 34px; padding: 0 .65rem; border: 1px solid rgb(var(--color-control-border)); border-radius: 8px; background: rgb(var(--color-surface)); color: rgb(var(--color-foreground)); font: inherit; font-size: .8125rem; cursor: pointer; list-style: none; white-space: nowrap; min-width: 0; }
  .trigger span { overflow: hidden; text-overflow: ellipsis; }
  .trigger::-webkit-details-marker { display: none; }
  .trigger.disabled, .shift:disabled, .trigger:disabled { opacity: .6; cursor: default; }
  .shift { padding: 0 .4rem; }
  .time-range-menu { min-width: 0; }
  .popover { width: min(34rem, calc(100vw - 1rem)); border: 1px solid rgb(var(--color-control-border)); border-radius: 12px; padding: .9rem; background: rgb(var(--color-elevated, var(--color-surface))); color: rgb(var(--color-foreground)); box-shadow: 0 12px 32px rgb(0 0 0 / .18); }
  .time-range-panel { display: grid; grid-template-columns: minmax(0, 12rem) minmax(0, 1fr); gap: 1rem; text-align: start; }
  h3 { margin: 0 0 .45rem; font-size: .75rem; font-weight: 600; color: rgb(var(--color-secondary)); }
  .field { width: 100%; min-height: 34px; padding: 0 .55rem; border: 1px solid rgb(var(--color-control-border)); border-radius: 7px; background: rgb(var(--color-surface)); color: rgb(var(--color-foreground)); font: inherit; font-size: .8125rem; }
  .quick-list { margin: .45rem 0 0; padding: 0; list-style: none; max-height: 17rem; overflow-y: auto; }
  .quick-list button { width: 100%; padding: .35rem .5rem; border: 0; border-radius: 6px; background: transparent; color: inherit; font: inherit; font-size: .8125rem; text-align: start; cursor: pointer; }
  .quick-list button:hover, .quick-list button[aria-pressed="true"] { background: rgb(var(--color-accent) / .1); color: rgb(var(--color-accent)); }
  .empty { padding: .35rem .5rem; font-size: .8125rem; color: rgb(var(--color-muted, var(--color-secondary))); }
  .bounds { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .5rem; }
  .bounds label { display: grid; gap: .2rem; font-size: .75rem; color: rgb(var(--color-secondary)); }
  .month { display: flex; align-items: center; justify-content: space-between; margin: .6rem 0 .3rem; font-size: .8125rem; font-weight: 600; text-transform: capitalize; }
  .nav { display: inline-flex; padding: .3rem; border: 0; border-radius: 6px; background: transparent; color: inherit; cursor: pointer; }
  .calendar { display: grid; gap: 2px; margin-bottom: .6rem; }
  .week { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 2px; }
  [role="columnheader"] { font-size: .6875rem; text-align: center; color: rgb(var(--color-secondary)); }
  [role="gridcell"] button { width: 100%; min-height: 30px; border: 0; border-radius: 6px; background: transparent; color: inherit; font: inherit; font-size: .8125rem; cursor: pointer; }
  [role="gridcell"] button.outside { color: rgb(var(--color-secondary) / .7); }
  [role="gridcell"] button.inside { background: rgb(var(--color-accent) / .12); }
  [role="gridcell"] button.edge { background: rgb(var(--color-accent)); color: rgb(var(--color-on-accent, 255 255 255)); }
  .error { margin: 0 0 .5rem; font-size: .75rem; color: rgb(var(--color-danger)); }
  :is(button, input, summary):focus-visible { outline: 2px solid rgb(var(--color-accent)); outline-offset: 2px; }
  /* The panes stack only in the phone bottom sheet; the desktop popover keeps two columns. */
  @media (max-width: 639px) {
    .time-range-panel { grid-template-columns: 1fr; }
    .quick-list { max-height: none; }
  }
  @media (max-width: 767px), (pointer: coarse) {
    .trigger, .shift, .field { min-height: 44px; font-size: 16px; }
    [role="gridcell"] button { min-height: 40px; }
  }
</style>
