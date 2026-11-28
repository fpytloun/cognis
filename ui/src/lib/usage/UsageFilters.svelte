<script lang="ts">
  import type { UsageDimension, UsageQuery, UsageView } from './model';
  import { localDate } from './local-time';
  import TimeRangePicker from '$lib/components/ui/TimeRangePicker.svelte';
  import { browserTimeRangeLocale, isWholeMonths, shiftDateRange } from '$lib/time-range';
  let { query, facets, onquery, onfacet }: { query: UsageQuery; facets?: UsageView['facets']; onquery: (query: UsageQuery) => void; onfacet?: (field: UsageDimension) => void } = $props();
  const dimensions: UsageDimension[] = ['provider', 'model', 'effort', 'agent', 'user', 'purpose', 'project'];
  const labels: Record<UsageDimension, string> = { provider: 'Provider', model: 'Model', effort: 'Effort', agent: 'Agent', user: 'User', purpose: 'Purpose', project: 'Project' };
  const advanced = $derived<UsageDimension[]>(['effort', 'agent', ...(query.mode !== 'personal' ? ['user' as const] : []), 'purpose', ...(query.projectScope ? [] : ['project' as const])]);
  const activeFilters = $derived(dimensions.filter((field) => Boolean(query.filters[field]) && !(field === 'project' && query.projectScope)));
  const advancedActive = $derived(advanced.filter((field) => Boolean(query.filters[field])).length);

  // Calendar days in the browser's time zone.
  const iso = localDate;
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  type PresetKey = 'today' | '7d' | '30d' | '90d' | 'month' | 'last_month' | 'year';
  function preset(key: PresetKey): { start: string; end: string } {
    const today = new Date();
    const end = iso(today);
    if (key === 'today') return { start: end, end };
    if (key === 'month') return { start: `${end.slice(0, 8)}01`, end };
    if (key === 'year') return { start: `${end.slice(0, 5)}01-01`, end };
    if (key === 'last_month') {
      return { start: iso(new Date(today.getFullYear(), today.getMonth() - 1, 1)), end: iso(new Date(today.getFullYear(), today.getMonth(), 0)) };
    }
    const start = new Date(today.getFullYear(), today.getMonth(), today.getDate() - ({ '7d': 6, '30d': 29, '90d': 89 } as const)[key]);
    return { start: iso(start), end };
  }
  const locale = browserTimeRangeLocale();
  const presets: { key: PresetKey; label: string }[] = locale === 'cs'
    ? [{ key: 'today', label: 'Dnes' }, { key: '7d', label: 'Posledních 7 dní' }, { key: '30d', label: 'Posledních 30 dní' }, { key: '90d', label: 'Posledních 90 dní' }, { key: 'month', label: 'Tento měsíc' }, { key: 'last_month', label: 'Minulý měsíc' }, { key: 'year', label: 'Tento rok' }]
    : [{ key: 'today', label: 'Today' }, { key: '7d', label: 'Last 7 days' }, { key: '30d', label: 'Last 30 days' }, { key: '90d', label: 'Last 90 days' }, { key: 'month', label: 'This month' }, { key: 'last_month', label: 'Last month' }, { key: 'year', label: 'This year' }];
  const activePreset = $derived(presets.find((item) => {
    const range = preset(item.key);
    return range.start === query.filters.start && range.end === query.filters.end;
  })?.key ?? null);
  function update(field: keyof UsageQuery['filters'], value: string) { onquery({ ...query, filters: { ...query.filters, [field]: value } }); }
  function range(key: PresetKey) { onquery({ ...query, filters: { ...query.filters, ...preset(key) } }); }
  function dates(start: string, end: string) { onquery({ ...query, filters: { ...query.filters, start, end } }); }
  function shift(direction: -1 | 1) {
    const { start: from, end: to } = query.filters;
    const unit = activePreset === 'month' || activePreset === 'last_month' || activePreset === 'year'
      || (!activePreset && isWholeMonths(from, to)) ? 'month' : 'days';
    const [start, end] = shiftDateRange(from, to, direction, unit);
    dates(start, end);
  }
</script>
{#snippet select(field: UsageDimension)}
  <label class="field"><span>{labels[field]}</span><select aria-label={`Filter ${field}`} value={query.filters[field]} onfocus={() => onfacet?.(field)} onchange={(event) => update(field, event.currentTarget.value)}>
    <option value="">All</option>
    {#if query.filters[field] && !facets?.[field]?.some((item) => item.value === query.filters[field])}<option value={query.filters[field]}>{query.filters[field]}</option>{/if}
    {#each facets?.[field] ?? [] as item}<option value={item.value}>{item.label}</option>{/each}
  </select></label>
{/snippet}
<section class="filters" aria-label="Usage filters">
  <div class="row">
    <div class="dates">
      <TimeRangePicker label={locale === 'cs' ? 'Období' : 'Date range'} {locale} quickRanges={presets.map(item => ({ id: item.key, label: item.label }))}
        selected={activePreset} from={query.filters.start} to={query.filters.end}
        onquick={(id) => range(id as PresetKey)} onapply={dates}
        onshift={query.filters.start && query.filters.end ? shift : undefined} />
      <span class="tz" title={zone}>{zone.split('/').pop()?.replaceAll('_', ' ')}</span>
    </div>
    <div class="selects">
      {#if query.projectScope}<div class="field"><span>Project</span><span class="scope-fixed project-scope-value">{query.projectScope.label} · fixed scope</span></div>{/if}
      {@render select('provider')}{@render select('model')}
    </div>
    <details class="more">
      <summary>More filters{advancedActive ? ` (${advancedActive})` : ''}</summary>
      <div class="advanced">
        {#each advanced as field}{@render select(field)}{/each}
      </div>
    </details>
  </div>
  {#if activeFilters.length}
    <div class="chips" aria-label="Active usage filters">
      {#each activeFilters as field}
        <button type="button" aria-label={`Clear ${field} filter`} onclick={() => update(field, '')}><span>{labels[field]}: <strong>{query.filters[field]}</strong></span><span aria-hidden="true">×</span></button>
      {/each}
      {#if activeFilters.length > 1}<button type="button" class="clear" onclick={() => onquery({ ...query, filters: { ...query.filters, ...Object.fromEntries(activeFilters.map((field) => [field, ''])) } })}>Clear all</button>{/if}
    </div>
  {/if}
</section>
<style>
  .filters { margin: 0 0 14px; }
  .row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; }
  .dates { display: flex; align-items: center; gap: 6px; color: rgb(var(--color-secondary)); font-size: 12px; }
  .tz { font-size: 10.5px; font-weight: 600; letter-spacing: .04em; }
  .selects { display: flex; gap: 10px; flex-wrap: wrap; }
  .field { display: flex; align-items: center; gap: 6px; font-size: 12px; color: rgb(var(--color-secondary)); min-width: 0; }
  select, .scope-fixed { min-height: 32px; min-width: 0; max-width: 220px; padding: 4px 8px; border: 1px solid rgb(var(--color-control-border)); border-radius: 7px; background: rgb(var(--color-surface)); color: rgb(var(--color-foreground)); font: inherit; font-size: 12px; }
  .scope-fixed { display: inline-flex; align-items: center; }
  .more { position: relative; }
  .more summary { min-height: 32px; display: flex; align-items: center; padding: 0 4px; font-size: 12px; font-weight: 550; color: rgb(var(--color-accent)); cursor: pointer; list-style: none; }
  .more summary::-webkit-details-marker { display: none; }
  .advanced { display: flex; flex-wrap: wrap; gap: 10px 14px; padding: 10px 0 2px; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
  .chips button { display: inline-flex; align-items: center; gap: 10px; min-height: 28px; max-width: 100%; padding: 2px 10px; border: 1px solid rgb(var(--color-accent) / .25); border-radius: 999px; background: rgb(var(--color-accent) / .07); color: rgb(var(--color-accent)); font: inherit; font-size: 11.5px; cursor: pointer; }
  .chips button span:first-child { overflow-wrap: anywhere; }
  .chips .clear { border-color: transparent; background: transparent; color: rgb(var(--color-secondary)); }
  :is(select, summary, button):focus-visible { outline: 2px solid rgb(var(--color-accent)); outline-offset: 2px; }
  @media (max-width: 767px), (pointer: coarse) {
    select, .more summary, .chips button { min-height: 44px; }
    .row { align-items: stretch; }
    .dates { width: 100%; }
    .selects, .advanced { width: 100%; } .field { flex: 1 1 140px; } .field select { flex: 1; max-width: none; }
  }
</style>
