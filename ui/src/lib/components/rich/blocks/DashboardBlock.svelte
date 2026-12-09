<script lang="ts">
  import { renderInlineMarkdown, renderInlineMarkdownNoLinks } from '$lib/markdown';
  import { blockChildren, blockDescription, blockText, blockTitle, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import { blockTone, deltaText, objectList, valueText } from '../block-helpers';
  import RichBlockList from '../RichBlockList.svelte';
  import RichIcon from '../RichIcon.svelte';

  export let block: RichBlock;
  export let sources: Record<string, unknown>[] = [];
  export let type = 'dashboard';
  export let mediaUrlFor: RichMediaUrlFor = () => '';

  // `metrics`/`items`/`cards`/`data` hold plain item objects; `blocks` holds typed blocks that
  // render through the shared block views, so a metric looks the same in every container.
  $: cards = objectList(block.metrics ?? block.items ?? block.cards ?? block.data);
  $: children = blockChildren(block);

  function sparklinePoints(value: unknown): string {
    const values = Array.isArray(value)
      ? value.map((item) => Number(typeof item === 'object' && item !== null && !Array.isArray(item) ? (item as Record<string, unknown>).value : item)).filter(Number.isFinite)
      : [];
    if (values.length === 0) return '';
    const min = Math.min(...values);
    const max = Math.max(...values);
    const span = max - min || 1;
    return values
      .map((item, index) => {
        const x = values.length === 1 ? 48 : (index / (values.length - 1)) * 96;
        const y = 36 - ((item - min) / span) * 30;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(' ');
  }
</script>

<section class="rich-dashboard" data-rich-block-type={type}>
  {#if blockText(block, 'eyebrow') || blockTitle(block) || blockDescription(block) || blockText(block, 'status')}
  <div class="rich-dashboard-heading">
    <div>
      {#if blockText(block, 'eyebrow')}<span>{@html renderInlineMarkdown(blockText(block, 'eyebrow'))}</span>{/if}
      {#if blockTitle(block)}<h4>{@html renderInlineMarkdown(blockTitle(block))}</h4>{/if}
      {#if blockDescription(block)}<p>{@html renderInlineMarkdown(blockDescription(block))}</p>{/if}
    </div>
    {#if blockText(block, 'status')}
      <strong class="rich-status-pill tone-{blockTone(block)}">{@html renderInlineMarkdown(blockText(block, 'status'))}</strong>
    {/if}
  </div>
  {/if}

  {#if cards.length}
  <div class="rich-dashboard-grid">
    {#each cards as card, index}
      <article class="rich-dashboard-card tone-{String(card.tone ?? card.status ?? 'neutral')}">
        <div class="rich-dashboard-card-top">
          <span>
            {#if card.icon}<RichIcon icon={card.icon} />{/if}
            {@html renderInlineMarkdown(String(card.label ?? card.title ?? card.name ?? `Metric ${index + 1}`))}
          </span>
          {#if card.status}<strong>{@html renderInlineMarkdown(String(card.status))}</strong>{/if}
        </div>
        {#if card.__data_status === 'loading' || card.value != null || card.current != null || card.count != null || card.delta}
        <div class="rich-dashboard-value" aria-busy={card.__data_status === 'loading'}>
          {#if card.__data_status === 'loading'}
            <strong class="rich-value-placeholder" aria-label="Loading value">&nbsp;</strong>
          {:else}
          <strong>{@html renderInlineMarkdown(valueText(card.value ?? card.current ?? card.count ?? ''))}</strong>
          {#if card.delta !== undefined && card.delta !== null && card.delta !== ''}<em class="tone-{blockTone(card)}">{@html renderInlineMarkdown(deltaText(card.delta))}</em>{/if}
          {/if}
        </div>
        {/if}
        {#if sparklinePoints(card.sparkline ?? card.trend)}
          <svg class="rich-sparkline" viewBox="0 0 96 40" role="img" aria-label="Sparkline">
            <polyline points={sparklinePoints(card.sparkline ?? card.trend)} />
          </svg>
        {/if}
        {#if card.description || card.explanation || card.summary || card.dek || card.drilldown}
          <details>
            <summary>{@html renderInlineMarkdownNoLinks(String(card.detail_label ?? 'Details'))}</summary>
            {#if card.description || card.explanation || card.summary || card.dek}
              <p>{@html renderInlineMarkdown(String(card.description ?? card.explanation ?? card.summary ?? card.dek))}</p>
            {/if}
            {#if Array.isArray(card.drilldown)}
              <ul>
                {#each card.drilldown as drilldown}
                  <li>{@html renderInlineMarkdown(valueText(drilldown))}</li>
                {/each}
              </ul>
            {/if}
          </details>
        {/if}
      </article>
    {/each}
  </div>
  {/if}
  {#if children.length}
    <div
      class="rich-grid rich-dashboard-blocks"
      class:with-items={cards.length > 0}
      data-rich-metrics={children.every(child => child.type === 'metric') ? 'true' : undefined}
    >
      <RichBlockList blocks={children} {sources} {mediaUrlFor} />
    </div>
  {/if}
</section>

<style>
  .rich-dashboard {
    break-inside: avoid;
    border: 1px solid var(--rich-line);
    border-radius: var(--rich-radius-lg);
    background: var(--rich-surface);
    box-shadow: none;
    padding: clamp(1rem, 2vw, 1.45rem);
  }

  .rich-dashboard-heading {
    display: flex;
    justify-content: space-between;
    gap: 1rem;
    margin-bottom: 1rem;
  }

  .rich-dashboard-heading span {
    color: var(--rich-accent-soft);
    font-size: 0.72rem;
    font-weight: 850;
    letter-spacing: 0.16em;
    text-transform: uppercase;
  }

  .rich-dashboard-heading h4 {
    margin: 0.15rem 0 0;
    color: var(--rich-text);
    letter-spacing: -0.035em;
  }

  .rich-dashboard-heading p,
  .rich-dashboard-card p,
  .rich-dashboard-card li {
    color: var(--rich-muted);
    line-height: 1.55;
  }

  .rich-dashboard-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 13rem), 1fr));
    gap: 0.85rem;
    align-items: stretch;
  }

  .rich-dashboard-blocks.with-items {
    margin-top: 0.85rem;
  }

  .rich-dashboard-card {
    min-height: 0;
    border: 1px solid var(--rich-line);
    border-radius: var(--rich-radius-md);
    background: var(--rich-surface-raised);
    box-shadow: none;
    transition: border-color .16s ease, transform .16s ease;
    padding: 0.9rem;
  }

  .rich-dashboard-card:is(.tone-success, .tone-positive, .tone-warning, .tone-danger, .tone-critical, .tone-info) {
    border-color: var(--rich-tone-border);
    background: var(--rich-tone-bg);
  }

  .rich-status-pill:is(.tone-success, .tone-positive, .tone-warning, .tone-danger, .tone-critical, .tone-info) {
    border-color: var(--rich-tone-border);
    background: var(--rich-tone-bg);
    color: var(--rich-tone-fg);
  }

  .rich-dashboard-card-top,
  .rich-dashboard-value {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 0.75rem;
  }

  .rich-dashboard-card-top span,
  .rich-dashboard-card-top strong,
  .rich-status-pill {
    color: var(--rich-accent-soft);
    font-size: 0.72rem;
    font-weight: 850;
    letter-spacing: 0.12em;
    text-transform: uppercase;
  }

  .rich-status-pill {
    align-self: flex-start;
    border: 1px solid var(--rich-tone-info-border);
    border-radius: 999px;
    background: var(--rich-tone-info-bg);
    padding: 0.35rem 0.6rem;
  }

  .rich-dashboard-value strong {
    color: var(--rich-text);
    font-size: clamp(1.7rem, 3vw, 2.45rem);
    letter-spacing: -0.055em;
    font-variant-numeric: tabular-nums;
  }

  .rich-dashboard-value em {
    color: var(--rich-muted);
    font-style: normal;
    font-weight: 800;
  }

  .rich-dashboard-value { justify-content: flex-start; flex-wrap: wrap; }
  .rich-dashboard-value em:is(.tone-success, .tone-positive) { color: var(--rich-tone-success-fg); }
  .rich-dashboard-value em:is(.tone-danger, .tone-critical) { color: var(--rich-tone-danger-fg); }
  .rich-dashboard-value em.tone-warning { color: var(--rich-tone-warning-fg); }

  .rich-sparkline {
    width: 100%;
    height: 3rem;
    margin-top: 0.5rem;
    overflow: visible;
  }

  .rich-sparkline polyline {
    fill: none;
    stroke: var(--rich-accent);
    stroke-linecap: round;
    stroke-linejoin: round;
    stroke-width: 3;
    filter: drop-shadow(0 0 4px color-mix(in srgb, var(--rich-accent) 55%, transparent));
  }

  .rich-dashboard-card details {
    margin-top: 0.65rem;
  }

  .rich-dashboard-card summary {
    cursor: pointer;
    color: var(--rich-accent-soft);
    font-size: 0.8rem;
    font-weight: 800;
  }
</style>

