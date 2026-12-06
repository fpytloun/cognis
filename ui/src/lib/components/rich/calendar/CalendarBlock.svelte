<script lang="ts">
  import { untrack } from 'svelte';
  import { get } from 'svelte/store';
  import { overlayStack } from '$lib/stores/overlays';
  import '../rich-chart-hues.css';
  import ChevronLeft from 'lucide-svelte/icons/chevron-left';
  import ChevronRight from 'lucide-svelte/icons/chevron-right';
  import Plus from 'lucide-svelte/icons/plus';
  import Search from 'lucide-svelte/icons/search';
  import X from 'lucide-svelte/icons/x';
  import Button from '$lib/components/ui/Button.svelte';
  import Sheet from '$lib/components/ui/Sheet.svelte';
  import { isCompactViewport } from '$lib/stores/viewport';
  import { browserTimeRangeLocale } from '$lib/time-range';
  import { blockTitle, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import { getActionsContext, rowActionValues, type TableRowAction } from '../actions';
  import { getLiveContext } from '../live-data';
  import { getRichViewerContext } from '../viewer-context';
  import ProfileAction from '../genealogy/ProfileAction.svelte';
  import ActionControl from '../ActionControl.svelte';
  import {
    addDays, anniversaryLabel, calendarCategories, calendarCopy, filterEvents, formatDay, formatRange, monthOf, monthTitle,
    monthWeeks, occurrences, rowsOf, shiftMonth, todayIn, toEvents, weekdayNames, type CalendarCategory, type Occurrence,
    type Row,
  } from './calendar';

  // Rendered by RichBlockView with the same props as every live block; the calendar has no media.
  let { block }: { block: RichBlock; mediaUrlFor: RichMediaUrlFor } = $props();
  const live = getLiveContext();
  const liveState = live?.state;
  const actionState = getActionsContext()?.state;
  const viewer = getRichViewerContext();
  const language = $derived(viewer?.language() ?? browserTimeRangeLocale());
  const copy = $derived(calendarCopy(language));
  const status = $derived(String(block.__data_status ?? 'fresh'));
  const events = $derived(toEvents(rowsOf(block.events), block.repeat, copy));
  const categories = $derived(calendarCategories(block.categories, events));
  const categoryOf = $derived(new Map(categories.map(category => [category.value, category])));
  const title = $derived(blockTitle(block) || copy.calendar);
  const weekStart = $derived(block.week_start === 'sunday' ? 'sunday' : 'monday');
  const agendaDays = $derived(typeof block.agenda_days === 'number' ? block.agenda_days : 365);
  const link = $derived(block.link && typeof block.link === 'object' ? block.link as { param?: string; value?: string; label?: string } : null);
  const eventActions = $derived(Array.isArray(block.event_actions) ? block.event_actions as TableRowAction[] : []);
  const addAction = $derived(block.add_action && typeof block.add_action === 'object' ? block.add_action as TableRowAction : null);
  const canRun = (action: TableRowAction | null): action is TableRowAction =>
    !!action && !!$actionState?.interactive && !!$actionState?.canAct && !!$actionState?.definitions[action.run];

  // Today in the document's time zone, kept current for a document left open across midnight.
  let today = $state(todayIn(viewer?.timezone() ?? 'UTC'));
  $effect(() => {
    const timer = setInterval(() => { today = todayIn(viewer?.timezone() ?? 'UTC'); }, 60_000);
    return () => clearInterval(timer);
  });
  // The authored view is only the initial one; the reader switches afterwards.
  let view = $state<'month' | 'agenda'>(untrack(() => block.view) === 'agenda' ? 'agenda' : 'month');
  let month = $state(monthOf(untrack(() => today)));
  let hidden = $state(new Set<string>());
  let query = $state('');
  const shown = $derived(filterEvents(events, categories, hidden, query));
  const weeks = $derived(monthWeeks(month, weekStart));
  const monthItems = $derived(occurrences(shown, weeks[0][0], weeks.at(-1)!.at(-1)!));
  const byDay = $derived.by(() => {
    const days = new Map<string, Occurrence[]>();
    for (const item of monthItems) {
      for (let day = item.start; day <= item.end; day = addDays(day, 1)) {
        if (!days.has(day)) days.set(day, []);
        days.get(day)!.push(item);
      }
    }
    return days;
  });
  const agenda = $derived(occurrences(shown, today, addDays(today, agendaDays - 1)));
  const agendaMonths = $derived.by(() => {
    const groups: { month: string; items: Occurrence[] }[] = [];
    for (const item of agenda) {
      const key = monthOf(agendaDay(item));
      if (groups.at(-1)?.month !== key) groups.push({ month: key, items: [] });
      groups.at(-1)!.items.push(item);
    }
    return groups;
  });

  let selectedDay = $state('');
  let selectedKey = $state('');
  const selected = $derived(selectedKey ? [...monthItems, ...agenda].find(item => item.key === selectedKey) ?? null : null);
  const dayItems = $derived(selectedDay ? byDay.get(selectedDay) ?? [] : []);
  let addMode = $state(false);
  /** The open add form: the action and the clicked day it is prefilled from. */
  let pending = $state<{ action: TableRowAction; row: Row; label: string } | null>(null);

  /** An ongoing event is listed on today, not on its past start day; details keep the full range. */
  const agendaDay = (item: Occurrence) => (item.start < today ? today : item.start);
  // Escape closes the add mode or the detail card only while no dialog opened from it is on top.
  let overlaysBelow = 0;
  const MAX_CHIPS = 3;
  const hue = (category: CalendarCategory | undefined) => category ? `rgb(var(--chart-hue-${category.color}))` : 'var(--rich-muted)';

  function move(delta: number) { month = shiftMonth(month, delta); selectedDay = ''; }
  function goToday() { month = monthOf(today); selectedDay = view === 'month' ? today : ''; }
  function toggleCategory(value: string) {
    const next = new Set(hidden);
    if (next.has(value)) next.delete(value); else next.add(value);
    hidden = next;
  }
  function pickDay(day: string) {
    if (addMode && addAction) {
      addMode = false;
      pending = { action: addAction, row: { date: day }, label: formatDay(day, language) };
      return;
    }
    selectedKey = '';
    selectedDay = selectedDay === day ? '' : day;
    if (monthOf(day) !== month) month = monthOf(day);
  }
  function open(item: Occurrence) {
    overlaysBelow = get(overlayStack).length;
    selectedKey = item.key;
  }
  function startAdd() {
    overlaysBelow = get(overlayStack).length;
    addMode = !addMode;
    selectedKey = '';
    selectedDay = '';
  }
  const linkable = (value: unknown): value is string | number =>
    (typeof value === 'string' && value.trim() !== '') || (typeof value === 'number' && Number.isFinite(value));
  function keydown(event: KeyboardEvent) {
    if (event.key !== 'Escape' || get(overlayStack).length > overlaysBelow) return;
    if (addMode) { event.preventDefault(); addMode = false; }
    else if (selectedKey && !$isCompactViewport) { event.preventDefault(); selectedKey = ''; }
  }
</script>

<svelte:window onkeydown={keydown} />

<section class="rich-calendar" data-rich-block-type="calendar" aria-label={title}>
  <div class="cal-toolbar">
    <div class="cal-nav">
      {#if view === 'month'}
        <Button variant="ghost" size="icon" aria-label={copy.previous} title={copy.previous} onclick={() => move(-1)}><ChevronLeft size={18} aria-hidden="true" /></Button>
        <h3 class="cal-month" aria-live="polite">{monthTitle(month, language)}</h3>
        <Button variant="ghost" size="icon" aria-label={copy.next} title={copy.next} onclick={() => move(1)}><ChevronRight size={18} aria-hidden="true" /></Button>
        <Button variant="secondary" size="sm" onclick={goToday}>{copy.today}</Button>
      {/if}
    </div>
    <div class="cal-views" role="group" aria-label={copy.calendar}>
      <Button variant={view === 'month' ? 'primary' : 'secondary'} size="sm" aria-pressed={view === 'month'} onclick={() => view = 'month'}>{copy.month}</Button>
      <Button variant={view === 'agenda' ? 'primary' : 'secondary'} size="sm" aria-pressed={view === 'agenda'} onclick={() => { view = 'agenda'; addMode = false; }}>{copy.agenda}</Button>
    </div>
    <div class="cal-search">
      <Search size={16} aria-hidden="true" />
      <input type="search" bind:value={query} placeholder={copy.search} aria-label={copy.search} />
    </div>
    {#if canRun(addAction) && view === 'month'}
      <Button class="gap-1.5" variant={addMode ? 'primary' : 'secondary'} size="sm" aria-pressed={addMode} disabled={!!pending}
        onclick={startAdd}>
        <Plus size={16} aria-hidden="true" /><span>{addAction.label ?? copy.add}</span>
      </Button>
    {/if}
  </div>
  {#if categories.length >= 2}
    <div class="cal-categories" role="group" aria-label={copy.filter}>
      {#each categories as category (category.value)}
        <Button class="cal-category" variant="ghost" size="inline" aria-pressed={!hidden.has(category.value)} onclick={() => toggleCategory(category.value)}>
          <span class="cal-dot" style:--hue={hue(category)} aria-hidden="true"></span>
          <span>{category.label}</span><span class="cal-count">{category.count}</span>
        </Button>
      {/each}
    </div>
  {/if}
  {#if addMode}
    <div class="cal-hint" role="status">
      <span>{copy.addHint}</span>
      <Button variant="secondary" size="sm" onclick={() => addMode = false}>{copy.cancel}</Button>
    </div>
  {/if}

  {#if status === 'failed' || status === 'unavailable'}
    <p class="cal-message" role="status">{status === 'failed' ? copy.failed : copy.unavailable}</p>
  {:else if status === 'loading' && !events.length}
    <p class="cal-message" role="status">{copy.loading}</p>
  {:else if view === 'month'}
    <div class="cal-grid" class:adding={addMode} class:compact={$isCompactViewport} role="grid" aria-label={monthTitle(month, language)}>
      <div class="cal-row cal-weekdays" role="row">
        {#each weekdayNames(weekStart, language) as name (name)}<span role="columnheader">{name}</span>{/each}
      </div>
      {#each weeks as week (week[0])}
        <div class="cal-row" role="row">
          {#each week as day (day)}
            {@const items = byDay.get(day) ?? []}
            <div class="cal-day" role="gridcell" class:outside={monthOf(day) !== month} class:today={day === today}
              class:selected={day === selectedDay} data-day={day}>
              <Button class="cal-day-button" variant="ghost" size="inline" aria-pressed={day === selectedDay}
                aria-label={`${formatDay(day, language, { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })}${items.length ? `, ${copy.events(items.length)}` : ''}`}
                onclick={() => pickDay(day)}>
                <span class="cal-day-number">{Number(day.slice(8))}</span>
              </Button>
              {#if $isCompactViewport}
                {#if items.length}
                  <span class="cal-dots" aria-hidden="true">
                    {#each items.slice(0, 4) as item (item.key)}<span class="cal-dot" style:--hue={hue(categoryOf.get(item.event.category))}></span>{/each}
                  </span>
                {/if}
              {:else}
                {#each items.slice(0, items.length > MAX_CHIPS ? MAX_CHIPS - 1 : MAX_CHIPS) as item (item.key)}
                  {@const category = categoryOf.get(item.event.category)}
                  <Button class="cal-chip" variant="ghost" size="inline" style={`--hue:${hue(category)}`}
                    title={[item.event.title, anniversaryLabel(item, category, copy)].filter(Boolean).join(' · ')} onclick={() => (addMode ? pickDay(day) : open(item))}>
                    <span class="cal-chip-title">{item.event.title}</span>
                  </Button>
                {/each}
                {#if items.length > MAX_CHIPS}
                  <Button class="cal-more" variant="ghost" size="inline" onclick={() => pickDay(day)}>{copy.more(items.length - MAX_CHIPS + 1)}</Button>
                {/if}
              {/if}
            </div>
          {/each}
        </div>
      {/each}
    </div>
    {#if selectedDay}
      <div class="cal-day-list" aria-label={formatDay(selectedDay, language, { weekday: 'long', day: 'numeric', month: 'long' })}>
        <h4>{formatDay(selectedDay, language, { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })}</h4>
        {#each dayItems as item (item.key)}
          {@render entry(item)}
        {:else}
          <p class="cal-empty">{copy.empty}</p>
        {/each}
      </div>
    {/if}
  {:else}
    <div class="cal-agenda">
      {#each agendaMonths as group (group.month)}
        <h4>{monthTitle(group.month, language)}</h4>
        {#each group.items as item (item.key)}{@render entry(item, true)}{/each}
      {:else}
        <p class="cal-empty">{events.length ? copy.noUpcoming(agendaDays) : copy.empty}</p>
      {/each}
    </div>
  {/if}

  {#if selected && !$isCompactViewport}
    <div class="cal-details-card" role="dialog" aria-label={selected.event.title}>{@render details(selected)}</div>
  {/if}
</section>

{#if selected && $isCompactViewport}
  <Sheet open label={selected.event.title} onClose={() => selectedKey = ''} side="bottom" maxHeight="70dvh">
    {#snippet children()}{@render details(selected)}{/snippet}
  </Sheet>
{/if}

<!-- Each form is its own item, so an outgoing form never reads the next (or no) pending form. -->
{#each pending ? [pending] : [] as form (form)}
  <ActionControl name={form.action.run} launcher autoOpen rowLabel={form.label}
    rowValues={rowActionValues($actionState?.definitions[form.action.run], form.action, form.row, $liveState?.result?.action_options?.[form.action.run])}
    onclose={() => pending = null} />
{/each}

{#snippet entry(item: Occurrence, withDate = false)}
  {@const category = categoryOf.get(item.event.category)}
  {@const label = anniversaryLabel(item, category, copy)}
  <Button class="cal-entry" variant="ghost" size="inline" aria-pressed={item.key === selectedKey} onclick={() => open(item)}>
    {#if withDate}
      <span class="cal-entry-date">
        <span class="cal-entry-day">{Number(agendaDay(item).slice(8))}</span>
        <span class="cal-entry-weekday">{formatDay(agendaDay(item), language, { weekday: 'short' })}</span>
      </span>
    {/if}
    <span class="cal-dot" style:--hue={hue(category)} aria-hidden="true"></span>
    <span class="cal-entry-text">
      <span class="cal-entry-title">{item.event.title}</span>
      {#if label || item.start !== item.end || category}
        <span class="cal-entry-meta">{[label, item.start !== item.end ? formatRange(item.start, item.end, language) : '', category?.label ?? ''].filter(Boolean).join(' · ')}</span>
      {/if}
    </span>
  </Button>
{/snippet}

{#snippet details(item: Occurrence)}
  {@const category = categoryOf.get(item.event.category)}
  {@const label = anniversaryLabel(item, category, copy)}
  <div class="cal-details">
    <div class="cal-details-head">
      <div>
        <h3>{item.event.title}</h3>
        <p class="cal-details-meta">{formatRange(item.start, item.end, language)}{#if label} · <strong>{label}</strong>{/if}</p>
        {#if item.n}<p class="cal-details-meta">{copy.since(formatDay(item.event.start, language))}</p>{/if}
        {#if category}<p class="cal-details-meta"><span class="cal-dot" style:--hue={hue(category)} aria-hidden="true"></span>{category.label}</p>{/if}
      </div>
      {#if !$isCompactViewport}<Button variant="ghost" size="icon" aria-label={copy.close} title={copy.close} onclick={() => selectedKey = ''}><X size={16} aria-hidden="true" /></Button>{/if}
    </div>
    {#if item.event.detail}<p class="cal-details-text">{item.event.detail}</p>{/if}
    <div class="cal-details-actions">
      {#if link?.param && link.value}
        {@const target = item.event.row[link.value]}
        {#if linkable(target)}
          <Button variant="primary" size="sm" onclick={() => live?.change(link.param ?? '', String(target))}>{link.label || copy.open}</Button>
        {/if}
      {/if}
      {#each eventActions as action, index (index)}
        <ProfileAction {action} row={item.event.row} label={item.event.title} launcher />
      {/each}
    </div>
  </div>
{/snippet}

<style>
  .rich-calendar { position: relative; display: flex; min-width: 0; flex-direction: column; gap: .6rem; }
  .cal-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; }
  .cal-nav { display: flex; align-items: center; gap: .25rem; margin-inline-end: auto; }
  .cal-month { min-width: 9.5rem; margin: 0; text-align: center; font-size: var(--rich-fs-md, 1rem); font-weight: var(--rich-fw-semibold, 600); text-transform: capitalize; }
  .cal-views { display: flex; gap: .25rem; }
  .cal-search {
    display: flex; flex: 1 1 11rem; align-items: center; gap: .4rem; max-width: 18rem; padding: 0 .65rem;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-raised); color: var(--rich-muted);
  }
  .cal-search input {
    flex: 1; min-width: 0; min-height: 2.25rem; border: 0; background: transparent; color: var(--rich-text); font-size: max(16px, var(--rich-fs-sm, .875rem)); outline: none;
  }
  .cal-search:focus-within { border-color: var(--rich-accent); }
  .cal-categories { display: flex; flex-wrap: wrap; gap: .35rem; }
  .cal-categories :global(.cal-category) {
    display: inline-flex; align-items: center; gap: .4rem; min-height: 2rem; padding: .2rem .65rem;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-pill, 999px); color: var(--rich-text); font-size: var(--rich-fs-sm, .875rem);
  }
  .cal-categories :global(.cal-category[aria-pressed='false']) { opacity: .5; }
  .cal-categories :global(.cal-category[aria-pressed='false'] .cal-dot) { background: transparent; }
  .cal-count { color: var(--rich-text-secondary); font-size: var(--rich-fs-xs, .75rem); }
  .cal-dot { display: inline-block; flex: none; width: .6rem; height: .6rem; border: 2px solid var(--hue); border-radius: 50%; background: var(--hue); }
  .cal-hint {
    display: flex; align-items: center; justify-content: space-between; gap: .6rem; padding: .45rem .5rem .45rem .85rem;
    border: 1px solid var(--rich-accent); border-radius: var(--rich-radius-md, .5rem); background: var(--rich-accent-soft); font-size: var(--rich-fs-sm, .875rem);
  }
  .cal-message, .cal-empty { margin: 0; padding: 1rem 0; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); }
  .cal-grid { display: flex; flex-direction: column; overflow: hidden; border: 1px solid var(--rich-line); border-radius: var(--rich-radius-lg, .75rem); }
  .cal-row { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); }
  .cal-row + .cal-row { border-top: 1px solid var(--rich-line); }
  .cal-weekdays span { padding: .4rem .5rem; color: var(--rich-text-secondary); font-size: var(--rich-fs-xs, .75rem); text-transform: capitalize; }
  .compact .cal-weekdays span { padding: .35rem 0; text-align: center; }
  .cal-day { position: relative; display: flex; min-width: 0; min-height: 6.25rem; flex-direction: column; gap: .15rem; padding: 1.85rem .3rem .35rem; }
  .cal-day + .cal-day { border-left: 1px solid var(--rich-line); }
  .compact .cal-day { min-height: 3.25rem; align-items: center; padding: 1.9rem 0 .35rem; }
  .cal-day.outside { background: var(--rich-surface-wash); }
  .cal-day.outside .cal-day-number { color: var(--rich-text-secondary); }
  .cal-day.selected { box-shadow: inset 0 0 0 2px var(--rich-accent); }
  /* The day button covers the cell, so a click anywhere outside an event picks the day. */
  .cal-day :global(.cal-day-button) {
    position: absolute; inset: 0; z-index: 0; align-items: flex-start; justify-content: flex-start; padding: .35rem .45rem; border-radius: 0;
  }
  .compact .cal-day :global(.cal-day-button) { justify-content: center; }
  .cal-day :global(.cal-day-button:hover) { background: var(--rich-accent-soft); }
  .cal-day-number { display: inline-grid; place-items: center; min-width: 1.5rem; height: 1.5rem; border-radius: 999px; color: var(--rich-text); font-size: var(--rich-fs-sm, .875rem); font-variant-numeric: tabular-nums; }
  .cal-day.today .cal-day-number { background: var(--rich-accent); color: var(--rich-on-accent, white); font-weight: 600; }
  .adding .cal-day :global(.cal-day-button) { cursor: copy; }
  .cal-dots { position: relative; z-index: 1; display: flex; gap: .2rem; pointer-events: none; }
  .cal-dots .cal-dot { width: .4rem; height: .4rem; border-width: 1px; }
  .cal-day :global(.cal-chip), .cal-day :global(.cal-more) {
    position: relative; z-index: 1; display: flex; justify-content: flex-start; width: 100%; min-width: 0; padding: .1rem .35rem;
    border-radius: var(--rich-radius-sm, .375rem); font-size: var(--rich-fs-xs, .75rem); text-align: start;
  }
  .cal-day :global(.cal-chip) {
    border-left: 3px solid var(--hue); background: color-mix(in srgb, var(--hue) 14%, var(--rich-surface-raised)); color: var(--rich-text);
  }
  .cal-day :global(.cal-chip:hover) { background: color-mix(in srgb, var(--hue) 24%, var(--rich-surface-raised)); }
  .cal-day :global(.cal-more) { color: var(--rich-text-secondary); }
  .cal-chip-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .cal-day-list, .cal-agenda { display: flex; flex-direction: column; gap: .15rem; }
  .cal-day-list h4, .cal-agenda h4 {
    margin: .6rem 0 .2rem; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); font-weight: var(--rich-fw-semibold, 600); text-transform: capitalize;
  }
  .rich-calendar :global(.cal-entry) {
    display: flex; align-items: center; justify-content: flex-start; gap: .65rem; width: 100%; min-height: 2.75rem; padding: .35rem .5rem;
    border-radius: var(--rich-radius-md, .5rem); color: var(--rich-text); text-align: start;
  }
  .rich-calendar :global(.cal-entry:hover), .rich-calendar :global(.cal-entry[aria-pressed='true']) { background: var(--rich-accent-soft); }
  .cal-entry-date { display: flex; flex: none; flex-direction: column; align-items: center; width: 2.5rem; line-height: 1.1; }
  .cal-entry-day { font-size: var(--rich-fs-md, 1rem); font-weight: 600; font-variant-numeric: tabular-nums; }
  .cal-entry-weekday { color: var(--rich-text-secondary); font-size: var(--rich-fs-xs, .75rem); }
  .cal-entry-text { display: flex; min-width: 0; flex-direction: column; }
  .cal-entry-title { overflow-wrap: anywhere; }
  .cal-entry-meta { color: var(--rich-text-secondary); font-size: var(--rich-fs-xs, .75rem); }
  .cal-details-card {
    position: absolute; top: 3.25rem; right: .5rem; z-index: 20; width: min(21rem, calc(100% - 1rem)); max-height: 28rem; overflow-y: auto; padding: .85rem;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-raised); color: var(--rich-text);
    box-shadow: 0 10px 30px color-mix(in srgb, var(--rich-text) 18%, transparent);
  }
  .cal-details { display: flex; flex-direction: column; gap: .65rem; min-width: 0; }
  .cal-details-head { display: flex; align-items: flex-start; justify-content: space-between; gap: .5rem; }
  .cal-details h3 { margin: 0; font-size: var(--rich-fs-md, 1rem); font-weight: var(--rich-fw-semibold, 600); overflow-wrap: anywhere; }
  .cal-details-meta { display: flex; flex-wrap: wrap; align-items: center; gap: .35rem; margin: .2rem 0 0; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); }
  .cal-details-meta strong { color: var(--rich-text); }
  .cal-details-text { margin: 0; white-space: pre-line; overflow-wrap: anywhere; font-size: var(--rich-fs-sm, .875rem); }
  .cal-details-actions { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; }
</style>
