<script lang="ts">
  import { onDestroy, onMount, tick } from 'svelte';
  import type { ChartConfiguration, ChartType as ChartJsType } from 'chart.js';
  import type Chart from 'chart.js/auto';
  import Button from '../ui/Button.svelte';
  import { renderInlineMarkdown } from '$lib/markdown';
  import { blockText, blockTitle, safeUrl, type RichBlock } from '$lib/rich-deliverable';
  import { formatPercentShare } from '$lib/rich-value-format';
  import { CHART_HUE_TOKENS, DEFAULT_PALETTE_BASIS, parseCssColor, type ChartHueColors, type ChartPaletteBasis } from '$lib/rich-chart-colors';
  import './rich-chart-hues.css';
  import { observeViewerTheme } from './viewer-theme';
  import { getLiveContext } from './live-data';
  import { getRichViewerContext } from './viewer-context';
  import {
    chartCategoryColors, chartLegendMode, chartPointSummary, chartRangeOptions, chartSeriesColors, chartSeriesHeading, chartSeriesStats,
    chartValueText, chartXLabel, DEFAULT_CHART_THEME, documentSeriesColors, donutShares, hiddenSeriesFor, LEGEND_COLUMN_LABELS, legendColumns,
    MISSING_CHART_VALUE, neutralChartConfig, normalizeChartData, sortLegendRows, toggleSeriesIsolation,
    type ChartThemeColors, type LegendColumn, type PinnedChartPoint,
  } from '$lib/rich-data';

  export let block: RichBlock;

  const viewer = getRichViewerContext();
  const live = getLiveContext();
  const exportMode = viewer?.exportMode ?? false;
  const COMPACT_WIDTH = 560;
  const LONG_PRESS_MS = 450;
  const legendId = `rich-chart-legend-${Math.random().toString(36).slice(2, 9)}`;

  let canvas: HTMLCanvasElement;
  let wrapperEl: HTMLDivElement;
  let layoutEl: HTMLDivElement;
  let tooltipEl: HTMLDivElement;
  let chart: Chart<ChartJsType> | null = null;

  /** Resolve live `--rich-*` design tokens into concrete canvas-safe colors.
   * Chart.js draws on <canvas> and cannot read CSS custom properties itself,
   * so colors are resolved here at render time and again on every theme or skin
   * change. A probe element turns any token into the computed rgb() the canvas
   * and the palette generator understand. */
  /** A computed colour as sRGB. Skins may use oklch() or color(), which computed style keeps as written. */
  function toRgb(value: string): ChartPaletteBasis['accent'] | null {
    const direct = parseCssColor(value);
    if (direct || !value) return direct;
    const context = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
    if (!context) return null;
    context.clearRect(0, 0, 1, 1);
    context.fillStyle = value;
    context.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = context.getImageData(0, 0, 1, 1).data;
    return a === 0 ? null : { r, g, b };
  }

  function resolveChartTheme(el: Element | undefined): ChartThemeColors {
    if (typeof window === 'undefined' || !el) return DEFAULT_CHART_THEME;
    const probe = document.createElement('span');
    probe.style.display = 'none';
    el.appendChild(probe);
    const resolve = (token: string, channels = false): string => {
      probe.style.color = '';
      probe.style.color = channels ? `rgb(var(${token}))` : `var(${token})`;
      return getComputedStyle(probe).color;
    };
    const color = (token: string, fallback: string) => resolve(token) || fallback;
    const rgb = (token: string, fallback: ChartPaletteBasis[keyof ChartPaletteBasis]) => toRgb(resolve(token)) ?? fallback;
    const basis: ChartPaletteBasis = {
      accent: rgb('--rich-accent', DEFAULT_PALETTE_BASIS.accent),
      danger: rgb('--rich-tone-danger-fg', DEFAULT_PALETTE_BASIS.danger),
      warning: rgb('--rich-tone-warning-fg', DEFAULT_PALETTE_BASIS.warning),
      surface: rgb('--rich-surface', DEFAULT_PALETTE_BASIS.surface),
    };
    // A palette without its own rendition of a token leaves it out; the chart derives it from the basis.
    const declared = getComputedStyle(el);
    const hues: ChartHueColors = Object.fromEntries(CHART_HUE_TOKENS
      .filter((token) => declared.getPropertyValue(`--chart-hue-${token}`).trim())
      .map((token) => [token, resolve(`--chart-hue-${token}`, true)]));
    const theme: ChartThemeColors = {
      hues,
      gridColor: color('--rich-line', DEFAULT_CHART_THEME.gridColor),
      tickColor: color('--rich-text-secondary', DEFAULT_CHART_THEME.tickColor),
      textColor: color('--rich-text', DEFAULT_CHART_THEME.textColor),
      mutedColor: color('--rich-muted', DEFAULT_CHART_THEME.tickColor),
      surfaceColor: color('--rich-surface', DEFAULT_CHART_THEME.surfaceColor ?? ''),
      fontFamily: getComputedStyle(el).fontFamily,
      basis,
    };
    probe.remove();
    return theme;
  }

  let chartTheme: ChartThemeColors = DEFAULT_CHART_THEME;
  let activeRange = 'all';
  /** Series the reader isolated in the legend; empty shows every series. */
  let selected = new Set<string>();
  let pinnedPoint: PinnedChartPoint | null = null;
  let destroyed = false;
  let stopThemeObservation: (() => void) | undefined;
  let stopSchemeObservation: (() => void) | undefined;
  let stopLayoutObservation: (() => void) | undefined;
  let layoutWidth = 0;
  let legendOpen = false;
  let sortKey: 'name' | LegendColumn | null = null;
  let sortDirection: 'asc' | 'desc' = 'desc';

  $: ranges = chartRangeOptions(block);
  $: if (ranges.length > 0 && !ranges.some((range) => range.id === activeRange)) {
    activeRange = ranges[0].id;
  }
  $: documentNumberFormat = viewer?.numberFormat();
  $: normalized = normalizeChartData(block, activeRange, documentNumberFormat);
  $: hasData = normalized.series.length > 0;
  $: isProgress = normalized.chartType === 'progress';
  $: isDonut = normalized.chartType === 'donut';
  $: isTimeSeries = normalized.xAxis.type === 'time';
  $: compact = layoutWidth > 0 && layoutWidth < COMPACT_WIDTH;
  // Trend baseline and click-to-pin only make sense for a real time series
  // rendered as a continuous shape. On categorical/linear or bar-shaped
  // charts they produce a meaningless diagonal line and awkward "pinned"
  // chrome (see docs/specs — rich deliverable chart correctness).
  $: showBaseline = isTimeSeries && ['line', 'area', 'sparkline'].includes(normalized.chartType);
  $: allowPinning = isTimeSeries;
  $: hiddenSeries = hiddenSeriesFor(normalized.series.map((series) => series.id), selected);
  $: visibleSeries = normalized.series.filter((series) => !hiddenSeries.has(series.id));
  $: filtered = hiddenSeries.size > 0;
  $: showLegend = normalized.legendPosition !== 'none' && (isDonut ? normalized.labels.length > 1 : normalized.series.length > 1);
  // Re-read with every block: a new evaluation replaces the block and may bring a new map.
  $: documentColors = chartDocumentColors(block);
  $: seriesColors = chartSeriesColors(normalized, chartTheme, documentColors);
  $: sliceColorList = chartCategoryColors(normalized.labels, normalized.paletteToken, chartTheme, documentColors, normalized.colorPins);
  $: shares = donutShares(normalized);
  $: legendLabels = isDonut ? normalized.labels : normalized.series.map((series) => series.label);
  $: legendMode = chartLegendMode(legendLabels, layoutWidth);
  $: fallbackRows = normalized.labels.map((label) => ({
      label,
      values: visibleSeries.map((series) => {
        // A repeated label shows its last point, the one the chart plots.
        const value = series.points.findLast((point) => chartXLabel(point.x) === label)?.y ?? null;
        return { label: series.label, text: value === null ? MISSING_CHART_VALUE : chartValueText(normalized, series, value) };
      }),
      share: shares.has(label) ? formatPercentShare(shares.get(label) ?? 0, normalized.numberFormat) : null,
  }));
  $: legendValues = new Map(isDonut && normalized.series.length === 1
    ? normalized.series[0].points.map((point) => [
        chartXLabel(point.x),
        `${chartValueText(normalized, normalized.series[0], point.y)} · ${formatPercentShare(shares.get(chartXLabel(point.x)) ?? 0, normalized.numberFormat)}`,
      ])
    : []);

  interface LegendRow {
    id: string;
    name: string;
    color: string;
    interactive: boolean;
    stats: Record<LegendColumn, number | null>;
    texts: Record<LegendColumn, string>;
  }
  $: columns = (isDonut ? ['last'] : legendColumns(normalized)) as LegendColumn[];
  const columnLabel = (column: LegendColumn) => (isDonut ? 'Value' : LEGEND_COLUMN_LABELS[column]);
  $: legendRows = (isDonut
    ? normalized.labels.map((label, index): LegendRow => {
        const raw = normalized.series[0]?.points.findLast((point) => chartXLabel(point.x) === label)?.y;
        const amount = raw === undefined ? null : Math.abs(typeof raw === 'number' ? raw : (raw[0] + raw[1]) / 2);
        const none = { last: amount, max: null, total: null, avg: null };
        return { id: label, name: label, color: sliceColorList[index], interactive: false, stats: none,
          texts: { last: legendValues.get(label) ?? '—', max: '', total: '', avg: '' } };
      })
    : normalized.series.map((series, index): LegendRow => {
        const stats = chartSeriesStats(normalized, series);
        const text = (column: LegendColumn) => {
          const value = stats[column];
          return value === null ? '—' : chartValueText(normalized, series, value, true);
        };
        return { id: series.id, name: series.label, color: seriesColors[index], interactive: true, stats,
          texts: { last: text('last'), max: text('max'), total: text('total'), avg: text('avg') } };
      }));
  $: sortedRows = sortLegendRows(legendRows, sortKey, sortDirection);

  // Provenance closes the chart data table: source label/link, observation time,
  // and the Library artifact behind a bound or queried series when the reader may open it.
  $: sourceUrl = safeUrl(block.source_url);
  $: sourceLabel = blockText(block, 'source') || blockText(block, 'source_label');
  $: observedAt = blockText(block, 'observed_at') || blockText(block, 'timestamp');
  $: dataSourceNames = Array.isArray(block.__data_sources) ? block.__data_sources.map(String) : [];
  $: hasProvenance = Boolean(sourceLabel || sourceUrl || observedAt || dataSourceNames.length);
  let sourceArtifacts: Record<string, string> = {};
  let provenanceOpen = false;
  // Reload whenever an evaluation replaces the block while the table is open; the
  // controller caches the lookup until the next evaluation.
  $: if (provenanceOpen && block) loadSourceArtifacts();
  let artifactsRequest = 0;
  function loadSourceArtifacts() {
    if (!dataSourceNames.length || !live?.sourceArtifacts) return;
    // Only the newest lookup may apply; an older response finishing last is stale.
    const request = ++artifactsRequest;
    void live.sourceArtifacts()
      .then((value) => { if (request === artifactsRequest) sourceArtifacts = value; })
      .catch(() => { if (request === artifactsRequest) sourceArtifacts = {}; });
  }
  $: libraryLinks = dataSourceNames
    .filter((name) => sourceArtifacts[name])
    .map((name) => ({ name, href: `/library/artifact/${encodeURIComponent(sourceArtifacts[name])}` }));
  $: baselinePoints = showBaseline ? staticPoints(normalized.series[0]?.points.map((point) =>
    typeof point.y === 'number' ? point.y : (point.y[0] + point.y[1]) / 2,
  ) ?? []) : '';

  function prefersReducedMotion(): boolean {
    return typeof window !== 'undefined' && (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false);
  }

  const coarsePointer = () => typeof window !== 'undefined' && (window.matchMedia?.('(pointer: coarse)').matches ?? false);

  /** A tap outside the chart dismisses the tooltip a previous tap left open. */
  function dismissTooltip(event: PointerEvent) {
    if (!chart || wrapperEl?.contains(event.target as Node)) return;
    chart.tooltip?.setActiveElements([], { x: 0, y: 0 });
    chart.setActiveElements([]);
    chart.update('none');
  }

  function buildConfig(theme: ChartThemeColors, isCompact: boolean, currentBlock = block, range = activeRange, hidden = hiddenSeries) {
    return neutralChartConfig(currentBlock, range, hidden, theme, prefersReducedMotion(), documentNumberFormat,
      { compact: isCompact, touch: coarsePointer(), externalTooltip }, chartDocumentColors(currentBlock));
  }

  /** The document map: the evaluation's, else derived from the definition, else none (a lone chart). */
  function chartDocumentColors(_block: RichBlock): Record<string, number | string> {
    const source = viewer?.chartColors();
    return source?.evaluated ?? documentSeriesColors(source?.definition);
  }

  function updateChart(currentBlock = block, range = activeRange, hidden = hiddenSeries, theme = chartTheme, isCompact = compact) {
    const config = buildConfig(theme, isCompact, currentBlock, range, hidden);
    if (!config || !chart) return;
    chart.data.labels = config.data.labels;
    chart.data.datasets = config.data.datasets;
    chart.options = config.options ?? {};
    (chart.config as ChartConfiguration<ChartJsType>).type = config.type;
    normalized.series.forEach((series, index) => {
      chart?.setDatasetVisibility?.(index, !hidden.has(series.id));
    });
    chart.update(prefersReducedMotion() ? 'none' : 'default');
    if (pinnedPoint) {
      pinnedPoint = normalized.labels.includes(pinnedPoint.label)
        ? chartPointSummary({ labels: normalized.labels, series: normalized.series.filter(series => !hidden.has(series.id)) }, pinnedPoint.label)
        : null;
    }
  }

  $: if (chart && normalized) updateChart(block, activeRange, hiddenSeries, chartTheme, compact);
  $: if (!allowPinning && pinnedPoint) pinnedPoint = null;

  function refreshTheme() {
    chartTheme = resolveChartTheme(wrapperEl);
  }

  onMount(() => {
    refreshTheme();
    stopThemeObservation = observeViewerTheme(wrapperEl, refreshTheme);
    // System light/dark changes recolour the document without touching an attribute.
    const scheme = window.matchMedia?.('(prefers-color-scheme: dark)');
    scheme?.addEventListener?.('change', refreshTheme);
    stopSchemeObservation = () => scheme?.removeEventListener?.('change', refreshTheme);
    if (layoutEl) {
      layoutWidth = Math.round(layoutEl.getBoundingClientRect().width);
      if (typeof ResizeObserver !== 'undefined') {
        // Publish on the next frame: changing layout inside the observer callback
        // raises "ResizeObserver loop completed with undelivered notifications".
        let frame = 0;
        const observer = new ResizeObserver((entries) => {
          const width = Math.round(entries[0].contentRect.width);
          if (frame) cancelAnimationFrame(frame);
          frame = requestAnimationFrame(() => { frame = 0; layoutWidth = width; });
        });
        observer.observe(layoutEl);
        stopLayoutObservation = () => { observer.disconnect(); if (frame) cancelAnimationFrame(frame); };
      }
    }
    if (coarsePointer()) {
      document.addEventListener('pointerdown', dismissTooltip);
      stopTouchDismissal = () => document.removeEventListener('pointerdown', dismissTooltip);
    }
    mounted = true;
  });

  let stopTouchDismissal: (() => void) | undefined;

  let mounted = false;
  let creating = false;
  let chartFailed = false;
  $: if (mounted && hasData && !chart && !creating && !chartFailed) void createChart();

  async function createChart() {
    const config = buildConfig(chartTheme, compact);
    if (!config || !canvas || !canRenderCanvas(canvas)) return;
    creating = true;
    try {
      const { default: Chart } = await import('chart.js/auto');
      if (destroyed || chart || !canvas) return;
      chart = new Chart(canvas, config);
    } catch {
      // Stop here: retrying a failed import on every reactive pass would loop.
      chartFailed = true;
    } finally {
      creating = false;
    }
  }

  onDestroy(() => {
    destroyed = true;
    stopThemeObservation?.();
    stopSchemeObservation?.();
    stopLayoutObservation?.();
    stopTouchDismissal?.();
    clearPress();
    chart?.destroy();
  });

  // --- Legend interaction: click isolates, Cmd/Ctrl-click or long-press adds/removes ---
  let pressTimer: ReturnType<typeof setTimeout> | undefined;
  let pressFired = false;

  function clearPress() {
    if (pressTimer) clearTimeout(pressTimer);
    pressTimer = undefined;
  }

  function pressStart(event: PointerEvent, id: string) {
    // Every new gesture starts clean, so a hold that never produced a click cannot swallow a later one.
    pressFired = false;
    clearPress();
    if (event.pointerType === 'mouse') return;
    pressTimer = setTimeout(() => {
      pressFired = true;
      selected = toggleSeriesIsolation(selected, id, true);
    }, LONG_PRESS_MS);
  }

  function activateSeries(event: MouseEvent, id: string) {
    // The click that ends a long-press has already toggled the series.
    // Keyboard activation (detail 0) is never part of that gesture.
    if (pressFired && event.detail !== 0) { pressFired = false; return; }
    pressFired = false;
    selected = toggleSeriesIsolation(selected, id, event.metaKey || event.ctrlKey || event.shiftKey);
  }

  async function showAll() {
    selected = new Set();
    await tick();
    // The reset button disappears with the filter; keep keyboard focus inside the legend.
    layoutEl?.querySelector<HTMLElement>('.rich-chart-legend button:not(.rich-chart-reset)')?.focus();
  }

  function sortBy(key: 'name' | LegendColumn) {
    if (sortKey === key) sortDirection = sortDirection === 'desc' ? 'asc' : 'desc';
    else { sortKey = key; sortDirection = key === 'name' ? 'asc' : 'desc'; }
  }

  const ariaSort = (key: 'name' | LegendColumn) =>
    sortKey === key ? (sortDirection === 'asc' ? 'ascending' : 'descending') : 'none';

  // --- Tooltip: DOM surface shared with popovers, filled from Chart.js' sorted, filtered model ---
  interface TooltipModel {
    opacity: number;
    caretX: number;
    caretY: number;
    title?: string[];
    footer?: string[];
    body?: { lines: string[] }[];
    labelColors?: { backgroundColor: string }[];
  }

  function externalTooltip({ tooltip }: { chart: unknown; tooltip: unknown }) {
    const model = tooltip as TooltipModel;
    if (!tooltipEl || !wrapperEl) return;
    if (model.opacity === 0 || !model.body?.length) {
      tooltipEl.hidden = true;
      return;
    }
    const element = (tag: string, className: string, text = '') => {
      const node = document.createElement(tag);
      node.className = className;
      if (text) node.textContent = text;
      return node;
    };
    const split = (line: string): [string, string] => {
      const at = line.lastIndexOf(': ');
      return at < 0 ? [line, ''] : [line.slice(0, at), line.slice(at + 2)];
    };
    const nodes: HTMLElement[] = [];
    if (model.title?.[0]) nodes.push(element('div', 'tip-title', model.title[0]));
    model.body.forEach((entry, index) => {
      const row = element('div', 'tip-row');
      const swatch = element('span', 'tip-swatch');
      swatch.style.background = model.labelColors?.[index]?.backgroundColor ?? 'transparent';
      const [name, value] = split(entry.lines.join(' '));
      row.append(swatch, element('span', 'tip-name', name), element('span', 'tip-value', value));
      nodes.push(row);
    });
    (model.footer ?? []).forEach((line, index) => {
      const [name, value] = split(line);
      const row = element('div', index === (model.footer?.length ?? 0) - 1 && value ? 'tip-row tip-total' : 'tip-row tip-more');
      row.append(element('span', 'tip-name', name), element('span', 'tip-value', value));
      nodes.push(row);
    });
    tooltipEl.replaceChildren(...nodes);
    tooltipEl.hidden = false;
    const width = wrapperEl.clientWidth;
    const height = wrapperEl.clientHeight;
    const box = { width: tooltipEl.offsetWidth, height: tooltipEl.offsetHeight };
    // A phone chart is short: park the panel in the top corner away from the touch.
    const left = compact
      ? (model.caretX > width / 2 ? 4 : width - box.width - 4)
      : model.caretX + 14 + box.width > width ? model.caretX - 14 - box.width : model.caretX + 14;
    const top = compact ? 4 : model.caretY - box.height / 2;
    tooltipEl.style.left = `${Math.max(0, left)}px`;
    tooltipEl.style.top = `${Math.max(0, Math.min(top, height - box.height))}px`;
  }

  function pointFromEvent(event: MouseEvent): PinnedChartPoint | null {
    if (!canvas || normalized.labels.length === 0) return null;
    const elements = chart?.getElementsAtEventForMode(event, 'index', { axis: isProgress ? 'y' : 'x', intersect: false }, false) ?? [];
    const index = elements[0]?.index ?? fallbackIndexFromMouse(event);
    const label = String(normalized.labels[index] ?? '');
    if (!label) return null;
    return chartPointSummary({ labels: normalized.labels, series: visibleSeries }, label);
  }

  function fallbackIndexFromMouse(event: MouseEvent): number {
    const rect = canvas.getBoundingClientRect();
    const size = isProgress ? rect.height : rect.width;
    const coordinate = isProgress ? event.clientY - rect.top : event.clientX - rect.left;
    const ratio = size > 0 ? Math.min(1, Math.max(0, coordinate / size)) : 0;
    return Math.min(normalized.labels.length - 1, Math.max(0, Math.round(ratio * (normalized.labels.length - 1))));
  }

  function handleClick(event: MouseEvent) {
    if (!allowPinning) return;
    pinnedPoint = pointFromEvent(event);
  }

  function pinnedValueText(seriesLabel: string, value: PinnedChartPoint['values'][number]['value']): string {
    const series = normalized.series.find((item) => item.label === seriesLabel) ?? null;
    return chartValueText(normalized, series, value);
  }

  function handleKeydown(event: KeyboardEvent) {
    if (!allowPinning) return;
    if (event.key !== 'Enter' && event.key !== ' ') return;
    event.preventDefault();
    const label = normalized.labels[normalized.labels.length - 1];
    if (label) pinnedPoint = chartPointSummary({ labels: normalized.labels, series: visibleSeries }, label);
  }

  function canRenderCanvas(target: HTMLCanvasElement): boolean {
    if (typeof navigator !== 'undefined' && navigator.userAgent.toLowerCase().includes('jsdom')) return false;
    try {
      return Boolean(target.getContext('2d'));
    } catch {
      return false;
    }
  }

  function staticPoints(values: unknown[]): string {
    const numbers = values.map(Number).filter(Number.isFinite);
    if (numbers.length === 0) return '';
    const min = Math.min(...numbers);
    const span = Math.max(...numbers) - min || 1;
    return numbers.map((value, index) => {
      const x = numbers.length === 1 ? 50 : 4 + (index / (numbers.length - 1)) * 92;
      const y = 34 - ((value - min) / span) * 28;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(' ');
  }
</script>

<div class="rich-chart-controls" aria-label="Chart controls">
  {#if ranges.length > 1}
    <div class="rich-chart-ranges" role="group" aria-label="Chart range">
      {#each ranges as range}
        <button type="button" class:active={range.id === activeRange} aria-pressed={range.id === activeRange} on:click={() => activeRange = range.id}>
          {range.label}
        </button>
      {/each}
    </div>
  {/if}
</div>

{#snippet legendTable()}
  <div class="rich-chart-legend-table" data-testid="rich-chart-legend-table">
    <table>
      <thead>
        <tr>
          <th scope="col" aria-sort={ariaSort('name')}>
            <Button variant="link" size="inline" class="sort" onclick={() => sortBy('name')}>{isDonut ? 'Category' : 'Series'}<span aria-hidden="true" class="arrow">{sortKey === 'name' ? (sortDirection === 'asc' ? '↑' : '↓') : ''}</span></Button>
          </th>
          {#each columns as column}
            <th scope="col" class="num" aria-sort={ariaSort(column)}>
              <Button variant="link" size="inline" class="sort" onclick={() => sortBy(column)}>{columnLabel(column)}<span aria-hidden="true" class="arrow">{sortKey === column ? (sortDirection === 'asc' ? '↑' : '↓') : ''}</span></Button>
            </th>
          {/each}
        </tr>
      </thead>
      <tbody>
        {#each sortedRows as row (row.id)}
          <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_noninteractive_element_interactions -- the
               name cell holds the real button; its click bubbles here so the whole row is one target. -->
          <tr
            class:inactive={row.interactive && hiddenSeries.has(row.id)}
            class:static={!row.interactive}
            data-series-id={row.id}
            on:click={row.interactive ? (event) => activateSeries(event, row.id) : undefined}
            on:pointerdown={row.interactive ? (event) => pressStart(event, row.id) : undefined}
            on:pointerup={clearPress}
            on:pointercancel={clearPress}
            on:pointerleave={clearPress}
          >
            <th scope="row" class="name">
              {#if row.interactive}
                <Button variant="link" size="inline" class="row-name" aria-pressed={!hiddenSeries.has(row.id)} title="Click to show only this series. Ctrl/⌘-click or long-press to add or remove it.">
                  <span class="swatch" style:background={row.color} aria-hidden="true"></span><span class="label">{row.name}</span>
                </Button>
              {:else}
                <span class="swatch" style:background={row.color} aria-hidden="true"></span><span class="label">{row.name}</span>
              {/if}
            </th>
            {#each columns as column}<td class="num">{row.texts[column]}</td>{/each}
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
{/snippet}

<div bind:this={layoutEl} class="rich-chart-root" class:compact>
{#if !hasData}
  <p class="rich-chart-state" role="status" data-testid="rich-chart-empty">No data to chart.</p>
{/if}
{#if chartFailed}
  <p class="rich-chart-state" role="alert" data-testid="rich-chart-failed">Could not draw this chart. The data table below has the values.</p>
{/if}
<div hidden={!hasData} class="rich-chart-layout {legendMode === 'inline' ? `legend-${normalized.legendPosition}` : `mode-${legendMode}`}">
  {#if showLegend}
    <div class="rich-chart-legend" class:inline={legendMode === 'inline'} role="group" aria-label="Chart series" data-legend-mode={legendMode}>
      {#if legendMode === 'inline'}
        {#if isDonut}
          {#each normalized.labels as label, index}
            <span class="rich-chart-legend-item" style:--legend-color={sliceColorList[index]} data-chart-category={label}>{label}{#if legendValues.get(label)}<span class="rich-chart-legend-value">{legendValues.get(label)}</span>{/if}</span>
          {/each}
        {:else}
          {#each normalized.series as series, index}
            <Button
              variant="secondary"
              size="sm"
              class={`rich-chart-legend-pill${hiddenSeries.has(series.id) ? ' inactive' : ''}`}
              style={`--legend-color:${seriesColors[index]}`}
              aria-pressed={!hiddenSeries.has(series.id)}
              title="Click to show only this series. Ctrl/⌘-click or long-press to add or remove it."
              onclick={(event) => activateSeries(event, series.id)}
              onpointerdown={(event) => pressStart(event, series.id)}
              onpointerup={clearPress}
              onpointercancel={clearPress}
              onpointerleave={clearPress}
            >
              <span class="swatch" aria-hidden="true"></span>{series.label}
            </Button>
          {/each}
        {/if}
        {#if filtered}<Button variant="ghost" size="sm" class="rich-chart-reset" onclick={showAll}>Show all</Button>{/if}
      {:else}
        <div class="rich-chart-legend-bar">
          {#if legendMode === 'collapsed'}
            <Button variant="secondary" size="sm" class="rich-chart-legend-toggle" aria-expanded={legendOpen} aria-controls={legendId} onclick={() => legendOpen = !legendOpen}>
              {legendLabels.length} {isDonut ? 'categories' : 'series'}<span class="chevron" class:open={legendOpen} aria-hidden="true">▾</span>
            </Button>
          {:else}
            <span class="rich-chart-legend-count">{legendLabels.length} {isDonut ? 'categories' : 'series'}</span>
          {/if}
          {#if filtered}
            <span class="rich-chart-legend-count" data-testid="rich-chart-legend-filter">{visibleSeries.length} shown</span>
            <Button variant="ghost" size="sm" class="rich-chart-reset" onclick={showAll}>Show all</Button>
          {/if}
        </div>
        {#if legendMode !== 'collapsed' || legendOpen}
          <div id={legendId} class="rich-chart-legend-body">{@render legendTable()}</div>
        {/if}
      {/if}
    </div>
  {/if}
  <!-- svelte-ignore a11y_no_noninteractive_tabindex -- role and tabindex are
       always set in lockstep below (button+0 when pinning is allowed,
       img+-1 otherwise), so the noninteractive+tabindex combination the
       linter flags can never actually occur at runtime. -->
  <div
    bind:this={wrapperEl}
    class:chart-ready={Boolean(chart)}
    data-chart-ready={chart ? 'true' : 'false'}
    class="rich-chart-canvas"
    role={allowPinning ? 'button' : 'img'}
    tabindex={allowPinning ? 0 : -1}
    aria-label={allowPinning ? 'Interactive chart area' : 'Chart area'}
    on:click={handleClick}
    on:keydown={handleKeydown}
  >
    {#if showBaseline && baselinePoints}
      <svg class="rich-chart-baseline" viewBox="0 0 100 40" preserveAspectRatio="none" aria-hidden="true" data-testid="rich-chart-baseline">
        <path d="M4 35.5H96M4 21H96M4 6.5H96" />
        <polyline points={baselinePoints} />
      </svg>
    {/if}
    <canvas bind:this={canvas} aria-label="Interactive chart"></canvas>
    <div bind:this={tooltipEl} class="rich-chart-tooltip" data-testid="rich-chart-tooltip" aria-hidden="true" hidden></div>
  </div>
</div>
</div>

{#snippet provenance()}
  <p class="rich-data-source" data-testid="rich-chart-provenance">
    {#if sourceLabel || sourceUrl}<span>Source: {#if sourceUrl}<a href={sourceUrl} target="_blank" rel="noreferrer">{sourceLabel || sourceUrl}</a>{:else}{@html renderInlineMarkdown(sourceLabel)}{/if}</span>{/if}
    {#each libraryLinks as link}<span>Data: <a href={link.href}>{link.name}</a></span>{/each}
    {#if observedAt}<span>Updated: {observedAt}</span>{/if}
  </p>
{/snippet}

{#if fallbackRows.length > 0}
  <details class="rich-chart-fallback" on:toggle={(event) => { provenanceOpen = event.currentTarget.open; }}>
    <summary>Chart data table</summary>
    <!-- svelte-ignore a11y_no_noninteractive_tabindex -- a scrollable region must be reachable by keyboard. -->
    <div tabindex="0" role="region" aria-label="Chart data table">
      {#if filtered}<p class="rich-chart-fallback-note">Showing {visibleSeries.length} of {normalized.series.length} series.</p>{/if}
      <table>
        <thead><tr><th>{normalized.xAxis.label || 'Category'}</th>{#each visibleSeries as series}<th>{chartSeriesHeading(normalized, series, blockTitle(block))}</th>{/each}{#if shares.size}<th>Share</th>{/if}</tr></thead>
        <tbody>
          {#each fallbackRows as row}
            <tr><th>{row.label}</th>{#each row.values as item}<td>{item.text}</td>{/each}{#if shares.size}<td>{row.share ?? MISSING_CHART_VALUE}</td>{/if}</tr>
          {/each}
        </tbody>
      </table>
    </div>
    {#if hasProvenance && !exportMode}{@render provenance()}{/if}
  </details>
{/if}
<!-- Exports never expand the disclosure, so provenance follows it as a compact line. -->
{#if hasProvenance && (exportMode || fallbackRows.length === 0)}{@render provenance()}{/if}

{#if pinnedPoint}
  <div class="rich-chart-pinned" data-testid="rich-chart-pinned">
    <span>Pinned datapoint</span>
    <strong>{pinnedPoint.label}</strong>
    {#each pinnedPoint.values as item}
      <em>{item.series}: {pinnedValueText(item.series, item.value)}</em>
    {/each}
  </div>
{/if}

<style>
  .rich-chart-controls {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 0.75rem;
    margin: 1rem 0 0.75rem;
  }

  .rich-chart-ranges,
  .rich-chart-legend.inline {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
  }

  .rich-chart-controls button,
  .rich-chart-legend-item {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    border: 1px solid var(--rich-line);
    border-radius: var(--rich-radius-pill);
    background: var(--rich-surface-raised);
    color: var(--rich-text-secondary);
    padding: 0.32rem 0.65rem;
    font: inherit;
    font-size: 0.75rem;
    font-weight: 600;
    line-height: 1.2;
  }

  .rich-chart-controls button.active,
  .rich-chart-controls button:hover {
    border-color: color-mix(in srgb, var(--rich-accent) 42%, transparent);
    background: color-mix(in srgb, var(--rich-accent) 14%, transparent);
    color: var(--rich-text);
  }

  .rich-chart-controls button:focus-visible,
  .rich-chart-canvas:focus-visible {
    outline: 2px solid var(--rich-accent);
    outline-offset: 2px;
  }

  /* Legend buttons are the shared Button; the Rich tokens restyle them to match the chart cards. */
  .rich-chart-legend :global(button) {
    gap: 0.4rem;
    border-radius: var(--rich-radius-pill);
    font-size: 0.75rem;
    font-weight: 600;
    -webkit-touch-callout: none;
    -webkit-user-select: none;
    user-select: none;
    touch-action: manipulation;
  }

  .rich-chart-legend :global(button.rich-chart-legend-pill),
  .rich-chart-legend :global(button.rich-chart-legend-toggle) {
    border: 1px solid var(--rich-line);
    background: var(--rich-surface-raised);
    color: var(--rich-text-secondary);
  }

  .rich-chart-legend :global(button.rich-chart-legend-pill:hover),
  .rich-chart-legend :global(button.rich-chart-legend-toggle:hover) {
    border-color: color-mix(in srgb, var(--rich-accent) 42%, transparent);
    background: color-mix(in srgb, var(--rich-accent) 14%, transparent);
    color: var(--rich-text);
  }

  .rich-chart-legend :global(button:focus-visible) {
    outline: 2px solid var(--rich-accent);
    outline-offset: 2px;
  }

  .rich-chart-legend-body tbody tr:not(.static) {
    -webkit-touch-callout: none;
    -webkit-user-select: none;
    user-select: none;
    touch-action: manipulation;
  }

  .rich-chart-legend :global(button.rich-chart-legend-pill.inactive .swatch) { background: transparent; box-shadow: inset 0 0 0 1.5px var(--legend-color); }

  .rich-chart-legend :global(button.rich-chart-reset) {
    min-height: 0;
    border: 1px dashed var(--rich-line);
    color: var(--rich-accent);
    padding: 0.2rem 0.55rem;
  }

  .swatch,
  .rich-chart-legend-item::before {
    flex: none;
    width: 0.65rem;
    height: 0.65rem;
    border-radius: var(--rich-radius-xs);
    background: var(--legend-color);
    content: '';
  }

  .rich-chart-legend-value {
    color: var(--rich-muted);
    font-variant-numeric: tabular-nums;
    font-weight: 500;
  }

  .rich-chart-legend-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.5rem;
    margin-bottom: 0.4rem;
  }

  .rich-chart-legend-count {
    color: var(--rich-muted);
    font-size: 0.75rem;
    font-weight: 600;
  }

  .chevron { display: inline-block; transition: transform 0.15s ease; }
  .chevron.open { transform: rotate(180deg); }

  .rich-chart-legend-table {
    max-height: 12rem;
    overflow: auto;
    border: 1px solid var(--rich-line);
    border-radius: var(--rich-radius-md);
    background: var(--rich-surface);
  }

  .rich-chart-legend-table table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.75rem;
  }

  .rich-chart-legend-table table :is(th, td),
  .rich-chart-legend-table table tbody th.name {
    border-bottom: 1px solid var(--rich-line);
    padding: 0.28rem 0.5rem;
    font-family: inherit;
    font-size: 0.75rem;
    font-weight: 500;
    letter-spacing: 0;
    line-height: 1.3;
    text-align: left;
    text-transform: none;
    white-space: nowrap;
  }

  .rich-chart-legend-table tbody tr:last-child td { border-bottom: 0; }

  .rich-chart-legend-table table thead th {
    position: sticky;
    top: 0;
    z-index: 1;
    background: var(--rich-surface-raised);
    color: var(--rich-muted);
    font-weight: 600;
  }

  .rich-chart-legend-table .num {
    text-align: right;
    font-variant-numeric: tabular-nums;
  }

  .rich-chart-legend-table :global(button.sort) {
    display: inline-flex;
    gap: 0.2rem;
    border: 0;
    background: none;
    color: inherit;
    padding: 0;
    font: inherit;
    letter-spacing: inherit;
    text-transform: inherit;
    cursor: pointer;
  }

  .rich-chart-legend-table .arrow { min-width: 0.6rem; }

  .rich-chart-legend-table .name {
    width: 100%;
    min-width: 7rem;
    max-width: 0;
    color: var(--rich-text);
  }

  .rich-chart-legend-table .name {
    display: table-cell;
  }

  .rich-chart-legend-table .name :global(button) {
    display: inline-flex;
    max-width: 100%;
    align-items: center;
    gap: 0.45rem;
    border: 0;
    background: none;
    color: inherit;
    padding: 0;
    font: inherit;
    text-align: left;
    cursor: pointer;
  }

  .rich-chart-legend-table .label {
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* A phone has no width to spare: wrap a long name instead of cutting it. */
  .rich-chart-root.compact .rich-chart-legend-table .label {
    overflow: visible;
    white-space: normal;
    overflow-wrap: anywhere;
  }

  .rich-chart-root.compact .rich-chart-legend-table .name { white-space: normal; }

  .rich-chart-legend-table tbody tr:not(.static):hover { background: color-mix(in srgb, var(--rich-accent) 8%, transparent); cursor: pointer; }
  .rich-chart-legend-table tr.inactive .swatch { background: transparent !important; box-shadow: inset 0 0 0 1.5px var(--rich-muted); }

  .rich-chart-fallback .rich-data-source {
    display: flex;
    flex-wrap: wrap;
    gap: 0.3rem 0.9rem;
    margin: 0.55rem 0 0;
  }

  .rich-chart-fallback td {
    font-variant-numeric: tabular-nums;
  }

  .rich-chart-fallback-note { margin: 0.55rem 0 0; }

  .rich-chart-state {
    display: grid;
    min-height: 6rem;
    place-items: center;
    border: 1px dashed var(--rich-line);
    border-radius: var(--rich-radius-md);
    color: var(--rich-muted);
    font-size: 0.8125rem;
  }

  .rich-chart-layout[hidden] { display: none; }

  .rich-chart-layout {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
  }

  .rich-chart-layout.legend-top .rich-chart-legend { order: 0; }
  .rich-chart-layout.legend-top .rich-chart-canvas { order: 1; }
  .rich-chart-layout.legend-bottom .rich-chart-canvas { order: 0; }
  .rich-chart-layout.legend-bottom .rich-chart-legend { order: 1; }
  .rich-chart-layout.mode-collapsed .rich-chart-legend { order: 0; }
  .rich-chart-layout.mode-collapsed .rich-chart-canvas { order: 1; }
  .rich-chart-layout.mode-table-bottom .rich-chart-canvas { order: 0; }
  .rich-chart-layout.mode-table-bottom .rich-chart-legend { order: 1; }

  .rich-chart-layout.legend-right,
  .rich-chart-layout.mode-table-right {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: start;
  }

  .rich-chart-layout.mode-table-right { grid-template-columns: minmax(0, 1fr) minmax(18rem, 26rem); }
  .rich-chart-layout.mode-table-right .rich-chart-legend-table { max-height: 18rem; }

  /* Explicit grid-row is required alongside grid-column: without it, both
     items get an auto row position and the legend (first in DOM order)
     claims row 1 entirely for itself before the canvas is placed, pushing
     the canvas onto row 2 instead of sharing row 1 side-by-side. That
     silently doubled the card height for legend-right (donut) charts. */
  .rich-chart-layout.legend-right .rich-chart-canvas,
  .rich-chart-layout.mode-table-right .rich-chart-canvas {
    grid-column: 1;
    grid-row: 1;
  }
  .rich-chart-layout.legend-right .rich-chart-legend,
  .rich-chart-layout.mode-table-right .rich-chart-legend {
    grid-column: 2;
    grid-row: 1;
  }
  .rich-chart-layout.legend-right .rich-chart-legend { flex-direction: column; }

  .rich-chart-canvas {
    position: relative;
    min-height: 16rem;
    height: 18rem;
    border: 0;
    border-radius: 0;
    background: transparent;
    padding: 0;
  }

  @media (max-width: 560px) {
    .rich-chart-canvas { height: 20rem; }
  }

  .rich-chart-canvas canvas {
    display: block;
    position: relative;
    z-index: 1;
    width: 100% !important;
    height: 100% !important;
    max-height: none;
  }

  /* Same surface, border, radius and shadow as popovers and menus. */
  .rich-chart-tooltip {
    position: absolute;
    z-index: 3;
    display: grid;
    gap: 0.15rem;
    min-width: 9rem;
    max-width: min(24rem, calc(100% - 8px));
    border: 1px solid var(--rich-line);
    border-radius: var(--rich-radius-md);
    background: var(--rich-surface-raised);
    box-shadow: 0 6px 20px var(--rich-shadow-lg);
    color: var(--rich-text);
    padding: 0.45rem 0.6rem;
    font-size: 0.75rem;
    pointer-events: none;
  }

  .rich-chart-tooltip[hidden] { display: none; }
  .rich-chart-tooltip :global(.tip-title) { margin-bottom: 0.1rem; color: var(--rich-muted); font-weight: 600; }
  .rich-chart-tooltip :global(.tip-row) { display: flex; align-items: center; gap: 0.4rem; }
  .rich-chart-tooltip :global(.tip-swatch) { flex: none; width: 0.6rem; height: 0.6rem; border-radius: var(--rich-radius-xs); }
  .rich-chart-tooltip :global(.tip-name) { min-width: 0; flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .rich-chart-tooltip :global(.tip-value) { font-variant-numeric: tabular-nums; font-weight: 600; white-space: nowrap; }
  .rich-chart-tooltip :global(.tip-more) { color: var(--rich-muted); }
  .rich-chart-tooltip :global(.tip-total) { margin-top: 0.15rem; border-top: 1px solid var(--rich-line); padding-top: 0.25rem; font-weight: 600; }

  .rich-chart-baseline {
    position: absolute;
    inset: 1rem;
    width: calc(100% - 2rem);
    height: calc(100% - 2rem);
    color: color-mix(in srgb, var(--rich-accent) 72%, transparent);
    transition: opacity .18s ease;
  }

  .rich-chart-baseline path { stroke: var(--rich-line); stroke-width: .25; }
  .rich-chart-baseline polyline { fill: none; stroke: currentColor; stroke-width: 1.15; stroke-linejoin: round; stroke-linecap: round; }
  .chart-ready .rich-chart-baseline { opacity: .12; }

  @media (prefers-reduced-motion: reduce) {
    .rich-chart-baseline { transition: none; }
    .chevron { transition: none; }
  }

  .rich-chart-pinned {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.55rem;
    margin-top: 0.75rem;
    border: 1px solid color-mix(in srgb, var(--rich-accent) 18%, transparent);
    border-radius: 0.9rem;
    background: var(--rich-surface-raised);
    color: var(--rich-text-secondary);
    padding: 0.65rem 0.75rem;
    font-size: 0.82rem;
  }

  .rich-chart-pinned strong {
    color: var(--rich-text);
  }

  .rich-chart-pinned span {
    color: var(--rich-accent-soft);
    font-size: 0.68rem;
    font-weight: 850;
    letter-spacing: 0.14em;
    text-transform: uppercase;
  }

  .rich-chart-pinned em {
    font-style: normal;
  }

  .rich-chart-fallback {
    margin-top: 0.7rem;
    color: var(--rich-muted);
    font-size: 0.78rem;
  }

  .rich-chart-fallback summary {
    cursor: pointer;
    font-weight: 750;
  }

  .rich-chart-fallback > div {
    max-width: 100%;
    overflow-x: auto;
  }

  .rich-chart-fallback table {
    width: max-content;
    min-width: 100%;
    margin-top: 0.55rem;
    border-collapse: collapse;
  }

  .rich-chart-fallback th,
  .rich-chart-fallback td {
    border-bottom: 1px solid var(--rich-line);
    padding: 0.4rem 0.5rem;
    text-align: left;
  }

  .rich-chart-fallback td,
  .rich-chart-fallback tbody th { white-space: nowrap; }
  .rich-chart-fallback > div:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: 2px; }
</style>
