<script lang="ts">
  import { renderInlineMarkdown } from '$lib/markdown';
  import { blockDescription, blockText, blockTitle, type RichBlock } from '$lib/rich-deliverable';
  import { blockSpan, blockSurface, blockTone, deltaText, valueText } from '../block-helpers';
  import RichIcon from '../RichIcon.svelte';
  import RichProgressBar from '../RichProgressBar.svelte';
  import { changedCell } from '../data-motion';
  import { getRichViewerContext } from '../viewer-context';
  import { formatValue, resolveNumberFormat, unitSpec } from '$lib/rich-value-format';
  import { tweened } from 'svelte/motion';
  import { cubicOut } from 'svelte/easing';
  import RichToneMarker from '../RichToneMarker.svelte';

  export let block: RichBlock;
  const viewer = getRichViewerContext();
  const animated = tweened(0, { duration: 350, easing: cubicOut });
  let initialized = false;
  $: numeric = typeof block.value === 'number' ? block.value : null;
  $: if (numeric !== null) {
    const reduce = typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;
    void animated.set(numeric, { duration: !initialized || reduce ? 0 : 350 });
    initialized = true;
  }

  $: tone = blockTone(block);
  // A unit ID or custom notation formats the number; any other unit text stays a suffix label.
  $: metricUnit = unitSpec(block.unit);
  $: formatted = numeric !== null && (metricUnit !== null || typeof block.decimals === 'number');
  $: numberFormat = resolveNumberFormat(viewer?.numberFormat(), block.number_format);
  $: displayed = numeric === null
    ? valueText(block.value ?? blockText(block))
    : formatted
      // While tweening toward an integer, format whole intermediate values so digits do not
      // flicker; the final value uses the same automatic precision as the static exports.
      ? formatValue(Number.isInteger(numeric) ? Math.round($animated) : $animated, { unit: metricUnit, decimals: typeof block.decimals === 'number' ? block.decimals : null, numberFormat })
      : valueText(Number($animated.toFixed(Number.isInteger(numeric) ? 0 : 2)));
  $: delta = deltaText(block.delta);
  $: surface = blockSurface(block);
  $: span = blockSpan(block);
  $: progress = block.progress && typeof block.progress === 'object' && !Array.isArray(block.progress)
    ? block.progress as Record<string, unknown>
    : null;
</script>

<article
  class="rich-metric tone-{tone}"
  data-rich-block-type="metric"
  data-rich-surface={surface}
  style:grid-column={span ? `span ${span}` : undefined}
>
  <div class="rich-metric-heading">
    {#if block.icon}<RichIcon icon={block.icon} label={blockText(block, 'icon_label')} />{/if}
    <span>{@html renderInlineMarkdown(blockTitle(block) || 'Metric')}</span>
    {#if blockText(block, 'timestamp') || blockText(block, 'time')}<time>{blockText(block, 'timestamp') || blockText(block, 'time')}</time>{/if}
  </div>
  <div class="metric-reading" aria-busy={block.__data_status === 'loading'}>
    {#if block.__data_status === 'loading'}
      <strong class="rich-metric-value rich-value-placeholder" aria-label="Loading value">&nbsp;</strong>
    {:else}
    <RichToneMarker {tone} size={18} />
    <strong class="rich-metric-value" use:changedCell={block.value}>{#if formatted}{displayed}{:else}{@html renderInlineMarkdown(displayed)}{/if}</strong>
    {#if metricUnit === null && blockText(block, 'unit')}<span>{blockText(block, 'unit')}</span>{/if}
    {#if block.delta !== undefined && block.delta !== null && block.delta !== ''}<em class="metric-delta">{@html renderInlineMarkdown(delta)}</em>{/if}
    {/if}
  </div>
  {#if blockDescription(block)}<p>{@html renderInlineMarkdown(blockDescription(block))}</p>{/if}
  {#if progress}
    <RichProgressBar
      value={progress.value}
      max={progress.max}
      label={typeof progress.label === 'string' ? progress.label : ''}
      {tone}
    />
  {/if}
</article>

<style>
  .rich-metric .metric-reading { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: flex-start; gap: .5rem; }
  .rich-metric .metric-delta { margin: 0; font-style: normal; color: var(--rich-muted); }
  .tone-positive .rich-metric-value, .tone-success .rich-metric-value,
  .tone-critical .rich-metric-value, .tone-danger .rich-metric-value,
  .tone-warning .rich-metric-value, .tone-info .rich-metric-value { color: var(--rich-tone-fg); }
  .tone-success .metric-delta, .tone-positive .metric-delta { color: var(--rich-tone-success-fg); }
  .tone-danger .metric-delta, .tone-critical .metric-delta { color: var(--rich-tone-danger-fg); }
  .tone-warning .metric-delta { color: var(--rich-tone-warning-fg); }
</style>
